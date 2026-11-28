"""Shared alert collection and bounded notification delivery."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from ..cache import redis_cache
from ..config import get_config
from ..models.alert import Alert, AlertStatus, AlertSeverity
from ..models.device import DeviceStatus
from .notification_service import notification_service

logger = logging.getLogger("watchtower.alerts")

# In-memory acknowledgment tracking (persists until service restart)
_acknowledged_alerts: set[str] = set()
CACHE_NOTIFICATION_ALERTS = "watchtower:notification_alerts"

_NOTIFICATION_QUEUE_MAXSIZE = 1000
_NOTIFICATION_WORKER_CONCURRENCY = 5
_NOTIFICATION_DRAIN_TIMEOUT = 10.0
_notification_queue: asyncio.Queue[Callable[[], Awaitable[None]]] = asyncio.Queue(maxsize=_NOTIFICATION_QUEUE_MAXSIZE)
_notification_queue_loop: asyncio.AbstractEventLoop | None = None
_notification_worker_tasks: list[asyncio.Task[None]] = []
_notification_worker_lock = asyncio.Lock()


async def _notification_worker(semaphore: asyncio.Semaphore) -> None:
    """Process queued notification jobs with bounded concurrency."""
    try:
        while True:
            async with semaphore:
                job_factory = await _notification_queue.get()
                try:
                    await job_factory()
                except Exception:
                    logger.exception("Failed to dispatch queued alert notification")
                finally:
                    _notification_queue.task_done()
    except asyncio.CancelledError:
        raise


async def ensure_notification_worker() -> None:
    """Start the queue worker once for the process lifetime."""
    global _notification_queue, _notification_queue_loop, _notification_worker_tasks

    current_loop = asyncio.get_running_loop()
    if _notification_queue_loop is not current_loop:
        _notification_queue = asyncio.Queue(maxsize=_NOTIFICATION_QUEUE_MAXSIZE)
        _notification_queue_loop = current_loop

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
    """Stop the queue worker cleanly during app shutdown."""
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


def _enqueue_notification(job_factory: Callable[[], Awaitable[None]]) -> bool:
    """Queue a notification job without evicting accepted pending jobs."""
    try:
        _notification_queue.put_nowait(job_factory)
    except asyncio.QueueFull:
        logger.warning("Notification queue full. Deferring new notification until a later poll.")
        return False
    return True


async def _notify_new_alerts(alerts: list[Alert]) -> None:
    """Queue alert transitions and retain unaccepted jobs for the next poll."""
    raw_snapshot = await redis_cache.get_json(CACHE_NOTIFICATION_ALERTS) or {}
    if "open_alerts" in raw_snapshot and "pending_notifications" in raw_snapshot:
        previous_ids = raw_snapshot.get("open_alerts") or {}
        pending = raw_snapshot.get("pending_notifications") or {}
    else:
        # Read the flat baseline written by earlier versions of Watchtower.
        previous_ids = raw_snapshot
        pending = {}

    current_ids = {
        alert.id: alert.device_id
        for alert in alerts
        if alert.status in (AlertStatus.ACTIVE, AlertStatus.ACKNOWLEDGED)
    }
    new_ids = current_ids.keys() - previous_ids.keys()
    resolved_ids = previous_ids.keys() - current_ids.keys()
    alert_map = {alert.id: alert for alert in alerts}

    for alert_id in new_ids:
        alert = alert_map.get(alert_id)
        if not alert or alert.status != AlertStatus.ACTIVE:
            continue
        severity = alert.severity.value if hasattr(alert.severity, "value") else str(alert.severity)
        pending.setdefault(f"alert:{alert_id}", {
            "type": "alert",
            "alert_id": alert.id,
            "severity": severity,
            "device": alert.device_id,
            "message": alert.message,
            "details": alert.details or "",
        })

    for alert_id in resolved_ids:
        pending.setdefault(f"recovery:{alert_id}", {
            "type": "recovery",
            "alert_id": alert_id,
            "device": previous_ids.get(alert_id) or alert_id,
        })

    if pending:
        config_dict = get_config().model_dump()
    else:
        config_dict = None

    # Persist transitions before queueing. A full queue leaves the job in this
    # snapshot so a later poll can retry it even though the alert state moved on.
    snapshot = {
        "open_alerts": current_ids,
        "pending_notifications": pending,
    }
    await redis_cache.set(CACHE_NOTIFICATION_ALERTS, snapshot)

    if not pending:
        return

    await ensure_notification_worker()
    accepted = []
    for pending_id, event in pending.items():
        if event["type"] == "alert":
            accepted_job = _enqueue_notification(lambda event=event: notification_service.dispatch(
                alert_id=event["alert_id"],
                alert_type="alert",
                severity=event["severity"],
                device=event["device"],
                message=event["message"],
                details=event["details"],
                config=config_dict,
            ))
        else:
            accepted_job = _enqueue_notification(lambda event=event: notification_service.dispatch(
                alert_id=event["alert_id"],
                alert_type="recovery",
                severity="info",
                device=event["device"],
                message=f"Alert resolved: {event['alert_id']}",
                config=config_dict,
                is_recovery=True,
            ))
        if accepted_job:
            accepted.append(pending_id)

    if accepted:
        for pending_id in accepted:
            pending.pop(pending_id, None)
        snapshot["pending_notifications"] = pending
        await redis_cache.set(CACHE_NOTIFICATION_ALERTS, snapshot)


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


async def get_alerts(*, strict: bool = False, topology_loader=None) -> list[Alert]:
    """Collect both alert sources; polling requires a complete snapshot."""
    alerts = []
    collectors = (
        lambda: _get_device_down_alerts(topology_loader),
        _get_librenms_alerts,
    )
    for collect in collectors:
        try:
            alerts.extend(await collect())
        except Exception:
            if strict:
                raise
            logger.exception("Error collecting alerts")
    return alerts
