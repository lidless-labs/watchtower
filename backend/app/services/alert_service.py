"""Shared alert collection and bounded notification delivery.

Pending transitions are acknowledged after dispatch, so delivery is at-least-once.
A crash after sending but before the Redis acknowledgement can cause a duplicate.
"""

import asyncio
from contextlib import asynccontextmanager
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

from ..cache import redis_cache
from ..config import get_config, get_settings
from ..models.alert import Alert, AlertStatus, AlertSeverity
from ..models.device import DeviceStatus
from .notification_service import notification_service

logger = logging.getLogger("watchtower.alerts")

# In-memory acknowledgment tracking (persists until service restart)
_acknowledged_alerts: set[str] = set()
CACHE_NOTIFICATION_ALERTS = "watchtower:notification_alerts"

_NOTIFICATION_QUEUE_MAXSIZE = 1000
# Override the pending snapshot cap with WATCHTOWER_NOTIFICATION_PENDING_MAXSIZE.
_NOTIFICATION_PENDING_MAXSIZE = 500
_NOTIFICATION_PENDING_MAXSIZE_ENV = "WATCHTOWER_NOTIFICATION_PENDING_MAXSIZE"
_PROXMOX_TASK_ALERT_LIMIT = 20
_PROXMOX_TASK_ALERT_LIMIT_ENV = "WATCHTOWER_PROXMOX_MAX_TASK_ALERTS"
_NOTIFICATION_SNAPSHOT_LOCK = "watchtower:notification_snapshot_lock"
_NOTIFICATION_WORKER_CONCURRENCY = 5
_NOTIFICATION_DRAIN_TIMEOUT = 10.0
NotificationJob = tuple[str, str, Callable[[], Awaitable[None]]]
_notification_queue: asyncio.Queue[NotificationJob] = asyncio.Queue(maxsize=_NOTIFICATION_QUEUE_MAXSIZE)
_notification_queue_loop: asyncio.AbstractEventLoop | None = None
_notification_queued_ids: set[str] = set()
_notification_queued_alerts: dict[str, str] = {}
_notification_worker_tasks: list[asyncio.Task[None]] = []
_notification_worker_lock = asyncio.Lock()


@asynccontextmanager
async def _notification_snapshot_guard():
    """Serialize poll snapshot writes with successful-send acknowledgements."""
    lock = redis_cache.client.lock(
        _NOTIFICATION_SNAPSHOT_LOCK,
        timeout=30,
        blocking_timeout=10,
    )
    if not await lock.acquire():
        raise TimeoutError("Timed out acquiring the alert notification snapshot lock")
    try:
        yield
    finally:
        await lock.release()


def _pending_notification_limit() -> int:
    configured = os.getenv(_NOTIFICATION_PENDING_MAXSIZE_ENV)
    if configured is None:
        return _NOTIFICATION_PENDING_MAXSIZE
    try:
        value = int(configured)
    except ValueError:
        logger.warning("Invalid %s value; using default pending limit %d", _NOTIFICATION_PENDING_MAXSIZE_ENV, _NOTIFICATION_PENDING_MAXSIZE)
        return _NOTIFICATION_PENDING_MAXSIZE
    if value < 1:
        logger.warning("%s must be positive; using default pending limit %d", _NOTIFICATION_PENDING_MAXSIZE_ENV, _NOTIFICATION_PENDING_MAXSIZE)
        return _NOTIFICATION_PENDING_MAXSIZE
    return value


def _proxmox_task_alert_limit() -> int:
    configured = os.getenv(_PROXMOX_TASK_ALERT_LIMIT_ENV)
    if configured is None:
        value = _PROXMOX_TASK_ALERT_LIMIT
    else:
        try:
            value = int(configured)
            if value < 0:
                raise ValueError("must not be negative")
        except ValueError:
            logger.warning(
                "Invalid %s value; using default task alert limit %d",
                _PROXMOX_TASK_ALERT_LIMIT_ENV,
                _PROXMOX_TASK_ALERT_LIMIT,
            )
            value = _PROXMOX_TASK_ALERT_LIMIT
    # Reserve one pending slot for the summary alert.
    return min(value, max(0, _pending_notification_limit() - 1))


def _normalize_pending_notifications(raw_pending) -> list[dict]:
    if isinstance(raw_pending, list):
        return [dict(event) for event in raw_pending if isinstance(event, dict) and event.get("id")]
    if isinstance(raw_pending, dict):
        # Migrate pending entries written by the previous map-based snapshot.
        events = []
        for event_id, raw_event in raw_pending.items():
            if isinstance(raw_event, dict):
                event = dict(raw_event)
                event.setdefault("id", event_id)
                if event.get("alert_id"):
                    events.append(event)
        return events
    return []


def _trim_pending_notifications(pending: list[dict], limit: int) -> tuple[list[dict], int]:
    excess = len(pending) - limit
    if excess <= 0:
        return pending, 0

    newest_index_by_alert = {
        event["alert_id"]: index
        for index, event in enumerate(pending)
    }
    protected = set(newest_index_by_alert.values())
    dropped_indices: set[int] = set()
    for index in range(len(pending)):
        if len(dropped_indices) >= excess:
            break
        if index not in protected:
            dropped_indices.add(index)
    for index in range(len(pending)):
        if len(dropped_indices) >= excess:
            break
        if index in protected:
            dropped_indices.add(index)

    return [event for index, event in enumerate(pending) if index not in dropped_indices], len(dropped_indices)


async def _acknowledge_pending_notification(notification_id: str) -> None:
    """Remove a transition only after its dispatch call succeeds."""
    async with _notification_snapshot_guard():
        snapshot = await redis_cache.get_json(CACHE_NOTIFICATION_ALERTS) or {}
        if not isinstance(snapshot, dict) or "open_alerts" not in snapshot:
            return
        pending = _normalize_pending_notifications(snapshot.get("pending_notifications"))
        remaining = [event for event in pending if event.get("id") != notification_id]
        if len(remaining) == len(pending):
            return
        snapshot["pending_notifications"] = remaining
        await redis_cache.set(CACHE_NOTIFICATION_ALERTS, snapshot)


async def _notification_worker(semaphore: asyncio.Semaphore) -> None:
    """Dispatch accepted jobs and acknowledge only successful sends."""
    try:
        while True:
            async with semaphore:
                notification_id, alert_id, job_factory = await _notification_queue.get()
                try:
                    await job_factory()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Failed to dispatch queued alert notification %s", notification_id)
                else:
                    try:
                        await _acknowledge_pending_notification(notification_id)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(
                            "Notification %s was sent but its pending acknowledgement failed; it may be retried",
                            notification_id,
                        )
                finally:
                    _notification_queue.task_done()
                    _notification_queued_ids.discard(notification_id)
                    _notification_queued_alerts.pop(notification_id, None)
    except asyncio.CancelledError:
        raise


async def ensure_notification_worker() -> None:
    """Start the queue worker once for the process lifetime."""
    global _notification_queue, _notification_queue_loop, _notification_worker_tasks

    current_loop = asyncio.get_running_loop()
    if _notification_queue_loop is not current_loop:
        _notification_queue = asyncio.Queue(maxsize=_NOTIFICATION_QUEUE_MAXSIZE)
        _notification_queue_loop = current_loop
        _notification_queued_ids.clear()
        _notification_queued_alerts.clear()

    if _notification_worker_tasks and any(not task.done() for task in _notification_worker_tasks):
        return

    async with _notification_worker_lock:
        if _notification_worker_tasks and any(not task.done() for task in _notification_worker_tasks):
            return
        semaphore = asyncio.Semaphore(_NOTIFICATION_WORKER_CONCURRENCY)
        _notification_worker_tasks = [
            asyncio.create_task(_notification_worker(semaphore))
            for _ in range(_NOTIFICATION_WORKER_CONCURRENCY)
        ]


async def shutdown_notification_worker() -> None:
    """Stop queue workers; unacknowledged Redis entries remain retryable."""
    global _notification_queue, _notification_queue_loop, _notification_worker_tasks

    if not _notification_worker_tasks:
        return

    try:
        await asyncio.wait_for(_notification_queue.join(), timeout=_NOTIFICATION_DRAIN_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning(
            "Timed out waiting %.1fs for notification queue to drain before shutdown",
            _NOTIFICATION_DRAIN_TIMEOUT,
        )

    for task in _notification_worker_tasks:
        task.cancel()

    try:
        await asyncio.gather(*_notification_worker_tasks, return_exceptions=True)
    finally:
        _notification_worker_tasks = []
        _notification_queue = asyncio.Queue(maxsize=_NOTIFICATION_QUEUE_MAXSIZE)
        _notification_queue_loop = None
        _notification_queued_ids.clear()
        _notification_queued_alerts.clear()


def _enqueue_notification(
    notification_id: str,
    alert_id: str,
    job_factory: Callable[[], Awaitable[None]],
) -> bool:
    """Queue a notification job without evicting accepted pending jobs."""
    if notification_id in _notification_queued_ids:
        return True
    try:
        _notification_queue.put_nowait((notification_id, alert_id, job_factory))
    except asyncio.QueueFull:
        logger.warning("Notification queue full. Deferring new notification until a later poll.")
        return False
    _notification_queued_ids.add(notification_id)
    _notification_queued_alerts[notification_id] = alert_id
    return True


async def _notify_new_alerts(alerts: list[Alert]) -> None:
    """Persist alert transitions and retry them until dispatch succeeds."""
    async with _notification_snapshot_guard():
        await _notify_new_alerts_locked(alerts)


async def _notify_new_alerts_locked(alerts: list[Alert]) -> None:
    raw_snapshot = await redis_cache.get_json(CACHE_NOTIFICATION_ALERTS) or {}
    if isinstance(raw_snapshot, dict) and "open_alerts" in raw_snapshot:
        previous_ids = raw_snapshot.get("open_alerts") or {}
        pending = _normalize_pending_notifications(raw_snapshot.get("pending_notifications"))
        transition_sequences = raw_snapshot.get("transition_sequences") or {}
    else:
        # Read the flat baseline written by earlier versions of Watchtower.
        previous_ids = raw_snapshot if isinstance(raw_snapshot, dict) else {}
        pending = []
        transition_sequences = {}

    current_ids = {
        alert.id: alert.device_id
        for alert in alerts
        if alert.status in (AlertStatus.ACTIVE, AlertStatus.ACKNOWLEDGED)
    }
    new_ids = [alert_id for alert_id in current_ids if alert_id not in previous_ids]
    resolved_ids = [alert_id for alert_id in previous_ids if alert_id not in current_ids]
    alert_map = {alert.id: alert for alert in alerts}

    def append_transition(alert_id: str, event: dict) -> None:
        sequence = int(transition_sequences.get(alert_id, 0)) + 1
        transition_sequences[alert_id] = sequence
        event.update({
            "id": f"{alert_id}:{sequence}",
            "alert_id": alert_id,
            "sequence": sequence,
        })
        pending.append(event)

    for alert_id in new_ids:
        alert = alert_map.get(alert_id)
        if not alert or alert.status != AlertStatus.ACTIVE:
            continue
        severity = alert.severity.value if hasattr(alert.severity, "value") else str(alert.severity)
        append_transition(alert_id, {
            "type": "alert",
            "severity": severity,
            "device": alert.device_id,
            "message": alert.message,
            "details": alert.details or "",
        })

    for alert_id in resolved_ids:
        append_transition(alert_id, {
            "type": "recovery",
            "device": previous_ids.get(alert_id) or alert_id,
        })

    pending_limit = _pending_notification_limit()
    pending, dropped_count = _trim_pending_notifications(pending, pending_limit)
    if dropped_count:
        logger.warning(
            "Dropped %d oldest pending alert notification(s) at configured cap %d",
            dropped_count,
            pending_limit,
        )

    queued_alert_ids = set(_notification_queued_alerts.values())
    retained_alert_ids = set(current_ids) | {event["alert_id"] for event in pending} | queued_alert_ids
    transition_sequences = {
        alert_id: sequence
        for alert_id, sequence in transition_sequences.items()
        if alert_id in retained_alert_ids
    }

    snapshot = {
        "open_alerts": current_ids,
        "pending_notifications": pending,
        "transition_sequences": transition_sequences,
    }
    await redis_cache.set(CACHE_NOTIFICATION_ALERTS, snapshot)

    if not pending:
        return

    config_dict = get_config().model_dump()
    await ensure_notification_worker()
    queued_alerts: set[str] = set()
    for event in pending:
        alert_id = event["alert_id"]
        # Queue one transition per alert at a time. Later transitions stay
        # ordered in Redis until the earlier send is acknowledged.
        if alert_id in queued_alerts:
            continue
        queued_alerts.add(alert_id)
        if event["type"] == "alert":
            accepted = _enqueue_notification(event["id"], alert_id, lambda event=event: notification_service.dispatch(
                alert_id=event["alert_id"],
                alert_type="alert",
                severity=event["severity"],
                device=event["device"],
                message=event["message"],
                details=event["details"],
                config=config_dict,
            ))
        else:
            accepted = _enqueue_notification(event["id"], alert_id, lambda event=event: notification_service.dispatch(
                alert_id=event["alert_id"],
                alert_type="recovery",
                severity="info",
                device=event["device"],
                message=f"Alert resolved: {event['alert_id']}",
                config=config_dict,
                is_recovery=True,
            ))
        if not accepted:
            break


async def _get_device_down_alerts(topology_loader=None) -> list[Alert]:
    """Generate alerts for devices that are currently down."""
    alerts = []

    if topology_loader is None:
        from ..polling.aggregator import get_aggregated_topology

        topology_loader = get_aggregated_topology
    topology = await topology_loader()
    from ..polling.scheduler import CACHE_ACKNOWLEDGED_ALERTS
    acknowledged_alerts = await redis_cache.smembers(CACHE_ACKNOWLEDGED_ALERTS)

    for device_id, device in topology.devices.items():
        if device.status == DeviceStatus.DOWN:
            alert_id = f"device-down-{getattr(device, 'librenms_device_id', None) or device_id}"
            alerts.append(Alert(
                id=alert_id,
                device_id=device_id,
                severity=AlertSeverity.CRITICAL,
                message=f"Device unreachable: {device.display_name}",
                details=f"IP: {device.ip or 'unknown'}",
                status=AlertStatus.ACKNOWLEDGED if alert_id in acknowledged_alerts else AlertStatus.ACTIVE,
                timestamp=device.last_seen or datetime.utcnow(),
            ))

    return alerts


async def _get_librenms_alerts() -> list[Alert]:
    """Get alerts from LibreNMS cache."""
    alerts = []

    from ..polling.scheduler import CACHE_ALERT_ACK_OVERLAY, CACHE_ALERTS

    cached_alerts = await redis_cache.get_json(CACHE_ALERTS) or []
    ack_overlay_ids = await redis_cache.smembers(CACHE_ALERT_ACK_OVERLAY)

    for alert in cached_alerts:
        alert_id = f"librenms-{alert.get('id', 'unknown')}"

        # Map LibreNMS severity to our enum
        severity_map = {
            "critical": AlertSeverity.CRITICAL,
            "warning": AlertSeverity.WARNING,
            "ok": AlertSeverity.RECOVERY,
        }
        severity_str = str(alert.get("severity", "warning")).lower()
        severity = severity_map.get(severity_str, AlertSeverity.WARNING)

        # Get timestamp
        timestamp_str = alert.get("timestamp")
        if timestamp_str:
            try:
                timestamp = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
            except Exception:
                timestamp = datetime.utcnow()
        else:
            timestamp = datetime.utcnow()

        alerts.append(Alert(
            id=alert_id,
            device_id=alert.get("hostname") or str(alert.get("device_id", "unknown")),
            severity=severity,
            message=alert.get("name") or alert.get("rule") or "LibreNMS Alert",
            details=alert.get("notes"),
            status=(
                AlertStatus.ACKNOWLEDGED
                if str(alert.get("state")) == "2" or str(alert.get("id")) in ack_overlay_ids
                else AlertStatus.ACTIVE
            ),
            timestamp=timestamp,
        ))

    return alerts


async def _get_proxmox_task_alerts(*, strict: bool = False) -> list[Alert]:
    from ..polling.scheduler import (
        CACHE_PROXMOX_FAILED_TASKS, CACHE_ACKNOWLEDGED_ALERTS, PROXMOX_TASK_WINDOW,
    )

    if not get_settings().get_all_proxmox_configs():
        return []
    snapshot = await redis_cache.get_json(CACHE_PROXMOX_FAILED_TASKS) or {}
    if strict and not snapshot.get("complete", False):
        logger.warning("Collecting retained alerts from an incomplete Proxmox task snapshot")
    acknowledged = await redis_cache.smembers(CACHE_ACKNOWLEDGED_ALERTS)
    since = int(time.time()) - PROXMOX_TASK_WINDOW
    recent_tasks = sorted(
        (task for task in snapshot.get("tasks", []) if task["endtime"] >= since),
        key=lambda task: task["endtime"],
        reverse=True,
    )
    task_alert_limit = _proxmox_task_alert_limit()
    visible_tasks = recent_tasks[:task_alert_limit]
    overflow_count = len(recent_tasks) - len(visible_tasks)
    alerts = []
    for task in visible_tasks:
        alert_id = f"proxmox-task-{task['upid']}"
        label = "Backup" if task["category"] == "backup" else "Task"
        alerts.append(Alert(
            id=alert_id,
            device_id=f"{task['instance']}:{task['node']}",
            severity=AlertSeverity.WARNING,
            message=f"{label} failed on {task['node']}: {task['type']}",
            details=task["status"],
            status=AlertStatus.ACKNOWLEDGED if alert_id in acknowledged else AlertStatus.ACTIVE,
            timestamp=datetime.utcfromtimestamp(task["endtime"]),
        ))
    if overflow_count:
        alerts.append(Alert(
            id="proxmox-task-overflow",
            device_id="Proxmox",
            severity=AlertSeverity.WARNING,
            message=f"{overflow_count} more failed tasks in the last 24h",
            details="Additional failed tasks are available in the failed tasks API.",
            status=AlertStatus.ACTIVE,
            timestamp=datetime.utcfromtimestamp(recent_tasks[task_alert_limit]["endtime"]),
        ))
    return alerts


async def get_alerts(*, strict: bool = False, topology_loader=None) -> list[Alert]:
    """Collect alert sources; incomplete Proxmox snapshots retain their known alerts."""
    alerts = []
    collectors = (
        lambda: _get_device_down_alerts(topology_loader),
        _get_librenms_alerts,
        lambda: _get_proxmox_task_alerts(strict=strict),
    )
    for collect in collectors:
        try:
            alerts.extend(await collect())
        except Exception:
            if strict:
                raise
            logger.exception("Error collecting alerts")
    return alerts
