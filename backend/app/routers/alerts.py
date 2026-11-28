"""Alert API routes - Real alerts from LibreNMS and device status."""

import httpx
from fastapi import APIRouter, Depends, HTTPException

from ..auth import require_operator
from ..cache import redis_cache
from ..models.alert import Alert, AlertStatus, AlertSummary
from ..polling.aggregator import get_aggregated_topology
from ..polling.librenms import LibreNMSAPIError, LibreNMSClient
from ..polling.scheduler import CACHE_ACKNOWLEDGED_ALERTS, CACHE_ALERT_ACK_OVERLAY, CACHE_ALERTS
from ..services import alert_service

_notify_new_alerts = alert_service._notify_new_alerts
get_alerts = alert_service.get_alerts

router = APIRouter()


async def _cache_librenms_acknowledgement(alert_id: str) -> None:
    """Keep a successful ack visible until a poll confirms it upstream."""
    await redis_cache.sadd(CACHE_ALERT_ACK_OVERLAY, alert_id)
    cached_alerts = await redis_cache.get_json(CACHE_ALERTS) or []
    changed = False
    for alert in cached_alerts:
        if str(alert.get("id")) == alert_id:
            alert["state"] = 2
            changed = True
    if changed:
        await redis_cache.set(CACHE_ALERTS, cached_alerts)


async def _clear_librenms_acknowledgement(alert_id: str) -> None:
    """Clear local acknowledgement state after a successful LibreNMS unmute."""
    await redis_cache.srem(CACHE_ALERT_ACK_OVERLAY, alert_id)
    cached_alerts = await redis_cache.get_json(CACHE_ALERTS) or []
    changed = False
    for alert in cached_alerts:
        if str(alert.get("id")) == alert_id and str(alert.get("state")) == "2":
            alert["state"] = 1
            changed = True
    if changed:
        await redis_cache.set(CACHE_ALERTS, cached_alerts)


def _is_librenms_alert_not_found(exc: LibreNMSAPIError) -> bool:
    return exc.status_code == 404 or "no alert by that id" in str(exc).casefold()


@router.get("/alerts", response_model=list[AlertSummary])
async def list_alerts(status: AlertStatus | None = None):
    """List all active alerts from device status and LibreNMS."""
    all_alerts = await get_alerts(topology_loader=get_aggregated_topology)
    if status:
        all_alerts = [a for a in all_alerts if a.status == status]
    all_alerts.sort(key=lambda a: a.timestamp, reverse=True)
    return [AlertSummary(
        id=alert.id,
        device_id=alert.device_id,
        severity=alert.severity,
        message=alert.message,
        timestamp=alert.timestamp,
        status=alert.status,
    ) for alert in all_alerts]


@router.get("/alert/{alert_id}", response_model=Alert)
async def get_alert(alert_id: str):
    """Get details of a specific alert."""
    for alert in await get_alerts(topology_loader=get_aggregated_topology):
        if alert.id == alert_id:
            return alert
    raise HTTPException(status_code=404, detail=f"Alert '{alert_id}' not found")


@router.post("/alert/{alert_id}/acknowledge", dependencies=[Depends(require_operator)])
async def acknowledge_alert(alert_id: str):
    """Acknowledge an alert."""
    if alert_id.startswith("librenms-"):
        librenms_alert_id = alert_id.removeprefix("librenms-")
        try:
            async with LibreNMSClient() as client:
                await client.acknowledge_alert(librenms_alert_id)
        except LibreNMSAPIError as exc:
            if _is_librenms_alert_not_found(exc):
                raise HTTPException(status_code=404, detail="LibreNMS alert was not found") from exc
            raise HTTPException(status_code=502, detail="LibreNMS rejected the alert acknowledgement") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="LibreNMS rejected the alert acknowledgement") from exc
        await _cache_librenms_acknowledgement(librenms_alert_id)
    else:
        await redis_cache.sadd(CACHE_ACKNOWLEDGED_ALERTS, alert_id)
    return {"status": "acknowledged", "alert_id": alert_id}


@router.post("/alert/{alert_id}/resolve", dependencies=[Depends(require_operator)])
async def resolve_alert(alert_id: str):
    """Resolve an alert (removes from acknowledged set)."""
    if alert_id.startswith("librenms-"):
        librenms_alert_id = alert_id.removeprefix("librenms-")
        try:
            async with LibreNMSClient() as client:
                await client.unmute_alert(librenms_alert_id)
        except (httpx.HTTPError, LibreNMSAPIError) as exc:
            if isinstance(exc, LibreNMSAPIError) and _is_librenms_alert_not_found(exc):
                raise HTTPException(status_code=404, detail="LibreNMS alert was not found") from exc
            raise HTTPException(status_code=502, detail="LibreNMS rejected the alert unmute request") from exc
        await _clear_librenms_acknowledgement(librenms_alert_id)
    else:
        await redis_cache.srem(CACHE_ACKNOWLEDGED_ALERTS, alert_id)
    return {"status": "resolved", "alert_id": alert_id}
