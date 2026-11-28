"""
LibreNMS API Client

Polls device status, port statistics, and alerts from LibreNMS.
API docs: https://docs.librenms.org/API/
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from app.config import get_settings
from app.models.device_log import DeviceLogEntry


def _path_segment(value: int | str) -> str:
    return quote(str(value), safe="")


class LibreNMSAPIError(RuntimeError):
    """LibreNMS returned a response that indicates a rejected operation."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _raise_for_mutation_response(response: httpx.Response, action: str) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        message = payload.get("message") if isinstance(payload, dict) else None
        raise LibreNMSAPIError(
            str(message or f"LibreNMS rejected the {action}"),
            status_code=response.status_code,
        ) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise LibreNMSAPIError(
            f"LibreNMS returned an invalid response while trying to {action}",
            status_code=response.status_code,
        ) from exc

    if not isinstance(payload, dict) or payload.get("status") != "ok":
        message = payload.get("message") if isinstance(payload, dict) else None
        raise LibreNMSAPIError(
            str(message or f"LibreNMS rejected the {action}"),
            status_code=response.status_code,
        )


class LibreNMSDevice(BaseModel):
    """Device data from LibreNMS API"""
    device_id: int
    hostname: str
    sysName: str | None = None
    ip: str | None = None
    status: int  # 1 = up, 0 = down
    status_reason: str | None = None
    location: str | None = None
    hardware: str | None = None
    os: str | None = None
    version: str | None = None
    uptime: int | None = None
    last_polled: str | None = None


class LibreNMSPort(BaseModel):
    """Port/interface data from LibreNMS API"""
    port_id: int | None = None  # Some devices may not have port_id
    device_id: int | None = None  # Some devices may not have device_id
    ifName: str | None = None
    ifAlias: str | None = None
    ifDescr: str | None = None
    ifSpeed: int | None = None  # bits per second
    ifOperStatus: str | None = None  # up, down
    ifAdminStatus: str | None = None
    ifInOctets_rate: float | None = None
    ifOutOctets_rate: float | None = None
    ifInErrors_rate: float | None = None
    ifOutErrors_rate: float | None = None


class LibreNMSAlert(BaseModel):
    """Alert data from LibreNMS API"""
    id: int
    device_id: int
    rule_id: int
    state: int  # 0 = ok, 1 = alert, 2 = ack
    severity: str | None = None
    title: str | None = None
    timestamp: str | None = None
    hostname: str | None = None


class LibreNMSLink(BaseModel):
    """CDP/LLDP neighbor link from LibreNMS API"""
    id: int | None = None
    local_device_id: int
    local_port_id: int | None = None
    local_port: str | None = None  # Local interface name
    remote_hostname: str | None = None
    remote_port: str | None = None  # Remote interface name
    remote_device_id: int | None = None
    protocol: str | None = None  # cdp, lldp, etc.


class LibreNMSHealthSensor(BaseModel):
    """Health sensor data from LibreNMS API (processor, memory, storage)"""
    sensor_id: int
    sensor_class: str  # processor, memory, storage, temperature, etc.
    sensor_type: str | None = None
    sensor_descr: str | None = None
    sensor_current: float | None = None  # Current value (e.g., % usage)
    sensor_limit: float | None = None
    sensor_limit_low: float | None = None


class LibreNMSVlan(BaseModel):
    """VLAN data from LibreNMS API"""
    vlan_id: int
    vlan_vlan: int  # Actual VLAN number
    vlan_domain: int | None = None
    vlan_name: str | None = None
    vlan_type: str | None = None
    vlan_mtu: int | None = None
    device_id: int | None = None


class LibreNMSDeviceVlan(BaseModel):
    """Device VLAN membership from LibreNMS API"""
    device_id: int
    vlan_id: int  # Internal LibreNMS ID
    vlan_vlan: int  # Actual VLAN number
    vlan_name: str | None = None
    port_id: int | None = None
    ifName: str | None = None
    untagged: int | None = None  # 1 = untagged, 0 = tagged


class LibreNMSClient:
    """
    Async client for LibreNMS API v0

    Usage:
        async with LibreNMSClient() as client:
            devices = await client.get_devices()
    """

    def __init__(self, base_url: str | None = None, api_key: str | None = None):
        settings = get_settings()
        self.base_url = (base_url or settings.librenms_url).rstrip('/')
        self.api_key = api_key or settings.librenms_api_key
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "LibreNMSClient":
        self._client = httpx.AsyncClient(
            base_url=f"{self.base_url}/api/v0",
            headers={"X-Auth-Token": self.api_key},
            timeout=30.0,
            verify=True,  # Set to False if using self-signed certs
        )
        return self

    async def __aexit__(self, *args) -> None:
        if self._client:
            await self._client.aclose()

    async def _get(self, endpoint: str, params: dict | None = None) -> dict[str, Any]:
        """Make GET request to LibreNMS API"""
        if not self._client:
            raise RuntimeError("Client not initialized. Use 'async with' context manager.")

        response = await self._client.get(endpoint, params=params)
        response.raise_for_status()
        return response.json()

    # ─────────────────────────────────────────────────────────────
    # Device endpoints
    # ─────────────────────────────────────────────────────────────

    async def get_devices(self) -> list[LibreNMSDevice]:
        """Get all devices"""
        data = await self._get("/devices")
        return [LibreNMSDevice(**d) for d in data.get("devices", [])]

    async def get_device(self, device_id: int | str) -> LibreNMSDevice | None:
        """Get single device by ID or hostname"""
        try:
            data = await self._get(f"/devices/{_path_segment(device_id)}")
            devices = data.get("devices", [])
            return LibreNMSDevice(**devices[0]) if devices else None
        except httpx.HTTPStatusError:
            return None

    async def get_device_by_hostname(self, hostname: str) -> LibreNMSDevice | None:
        """Get device by hostname"""
        return await self.get_device(hostname)

    async def get_device_logs(
        self,
        hostname: str,
        kind: Literal["eventlog", "syslog", "alertlog"],
        limit: int = 50,
        start: int = 0,
        from_: str | None = None,
        to: str | None = None,
    ) -> list[DeviceLogEntry]:
        """Read a device's event, syslog, or alert log from LibreNMS."""
        params: dict[str, int | str] = {
            "limit": limit,
            "start": start,
            "sortorder": "DESC",
        }
        if from_ is not None:
            params["from"] = from_
        if to is not None:
            params["to"] = to

        data = await self._get(
            f"/logs/{kind}/{_path_segment(hostname)}",
            params=params,
        )
        if not isinstance(data, dict) or not isinstance(data.get("logs", []), list):
            raise ValueError("LibreNMS returned an invalid log response")
        normalized: list[DeviceLogEntry] = []
        eventlog_severities = ("Unknown", "Ok", "Info", "Notice", "Warning", "Error", "Critical")
        syslog_severities = ("Emergency", "Alert", "Critical", "Error", "Warning", "Notice", "Info", "Debug")
        alert_states = ("clear", "alert", "ack", "worse", "better", "changed", "recovered")
        alert_severities = ("Ok", "Error", "Info", "Warning", "Notice", "Warning", "Ok")
        syslog_text_severities = {
            "emerg": "Emergency", "alert": "Alert", "crit": "Critical", "err": "Error",
            "warn": "Warning", "warning": "Warning", "notice": "Notice", "info": "Info", "debug": "Debug",
        }

        def numeric(value: object) -> int | None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        def alert_details_summary(details: object) -> str:
            if isinstance(details, str):
                return details.strip()
            if isinstance(details, list):
                return ""
            if not isinstance(details, dict):
                return ""
            rules = details.get("rule")
            if not isinstance(rules, list):
                rules = [rules] if rules else []
            summaries: list[str] = []
            for rule in rules:
                if isinstance(rule, str):
                    name = rule.strip()
                    count = None
                elif isinstance(rule, dict):
                    name = str(rule.get("name") or rule.get("rule_name") or "").strip()
                    entities = next(
                        (rule[key] for key in ("entities", "entity", "devices", "ports") if key in rule),
                        None,
                    )
                    count = len(entities) if isinstance(entities, (list, tuple, set)) else (1 if entities else None)
                else:
                    continue
                if name and count is not None:
                    summaries.append(f"{name} ({count} {'entity' if count == 1 else 'entities'})")
                elif name:
                    summaries.append(name)
            return ", ".join(summaries)

        for entry in data.get("logs", []):
            if not isinstance(entry, dict):
                continue

            timestamp = (
                entry.get("datetime")
                or entry.get("timestamp")
                or entry.get("time_logged")
                or ""
            )
            state = numeric(entry.get("state"))
            if kind == "eventlog":
                value = numeric(entry.get("severity"))
                severity = eventlog_severities[value] if value is not None and 0 <= value < len(eventlog_severities) else "Unknown"
            elif kind == "syslog":
                raw_level = entry.get("level")
                if raw_level in (None, ""):
                    raw_level = entry.get("priority")
                text_level = str(raw_level).strip().casefold() if raw_level is not None else ""
                value = numeric(raw_level)
                if value is not None:
                    value = value % 8
                    severity = syslog_severities[value]
                else:
                    severity = syslog_text_severities.get(text_level, "Unknown")
            else:
                severity = alert_severities[state] if state is not None and 0 <= state < len(alert_severities) else "Unknown"
            message = entry.get("message") or entry.get("msg")

            if kind == "alertlog" and not message:
                state_label = alert_states[state] if state is not None and 0 <= state < len(alert_states) else "unknown"
                rule_id = entry.get("rule_id")
                message = f"Rule {rule_id}: {state_label}" if rule_id is not None else state_label
                details = alert_details_summary(entry.get("details"))
                if details:
                    message = f"{message} - {details}"

            normalized.append(
                DeviceLogEntry(
                    timestamp=str(timestamp),
                    type=entry.get("type") or entry.get("program"),
                    severity=severity,
                    message=str(message or ""),
                )
            )

        return normalized

    # ─────────────────────────────────────────────────────────────
    # Port/Interface endpoints
    # ─────────────────────────────────────────────────────────────

    async def get_ports(self, device_id: int | str | None = None) -> list[LibreNMSPort]:
        """Get ports, optionally filtered by device"""
        # Request specific columns - LibreNMS only returns ifName by default
        columns = "port_id,device_id,ifName,ifAlias,ifDescr,ifSpeed,ifOperStatus,ifAdminStatus,ifInOctets_rate,ifOutOctets_rate,ifInErrors_rate,ifOutErrors_rate"
        params = {"columns": columns}

        if device_id:
            data = await self._get(f"/devices/{_path_segment(device_id)}/ports", params=params)
        else:
            data = await self._get("/ports", params=params)
        return [LibreNMSPort(**p) for p in data.get("ports", [])]

    async def get_port(self, port_id: int) -> LibreNMSPort | None:
        """Get single port by ID"""
        try:
            data = await self._get(f"/ports/{port_id}")
            # LibreNMS returns {"port": [{...}]} for single port lookup
            if "ports" in data:
                ports = data["ports"]
            elif "port" in data:
                port_data = data["port"]
                ports = port_data if isinstance(port_data, list) else [port_data]
            else:
                ports = []
            return LibreNMSPort(**ports[0]) if ports and ports[0] else None
        except httpx.HTTPStatusError:
            return None

    # ─────────────────────────────────────────────────────────────
    # Alert endpoints
    # ─────────────────────────────────────────────────────────────

    async def get_alerts(self, state: str | None = None) -> list[LibreNMSAlert]:
        """
        Get alerts

        Args:
            state: Filter by state - "ok", "alert", "ack", "open", or None
        """
        params = {}
        if state:
            # LibreNMS uses numeric states: 0=ok, 1=alert, 2=ack
            state_map = {"ok": 0, "alert": 1, "ack": 2, "open": "1,2"}
            if state in state_map:
                params["state"] = state_map[state]

        data = await self._alert_request("GET", "/alerts", params=params or None)
        alerts = data.get("alerts")
        if not isinstance(alerts, list) or len(alerts) > 10000:
            raise httpx.HTTPError("Invalid or oversized LibreNMS alert listing")
        # This endpoint has no documented pagination. Reject partial snapshots
        # instead of interpreting an omitted page as resolved alerts.
        try:
            count = int(data.get("count", len(alerts)))
        except (TypeError, ValueError) as exc:
            raise httpx.HTTPError("Invalid LibreNMS alert count") from exc
        if count != len(alerts):
            raise httpx.HTTPError("Incomplete LibreNMS alert listing")
        return [LibreNMSAlert(**a) for a in alerts]

    async def get_active_alerts(self) -> list[LibreNMSAlert]:
        """Get open alerts, including acknowledgements made in LibreNMS."""
        alerts = await self.get_alerts(state="open")
        return [alert for alert in alerts if alert.state in (1, 2)]

    async def _alert_request(
        self, method: str, endpoint: str, *, params: dict | None = None,
        payload: dict | None = None,
    ) -> dict[str, Any]:
        """Bound alert responses and reject API-level failures, including HTTP 200."""
        if not self._client:
            raise RuntimeError("Client not initialized. Use 'async with' context manager.")
        async with asyncio.timeout(35):
            async with self._client.stream(method, endpoint, params=params, json=payload) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(content) + len(chunk) > 2 * 1024 * 1024:
                        raise httpx.HTTPError("LibreNMS alert response exceeds size limit")
                    content.extend(chunk)
        try:
            data = json.loads(content)
        except ValueError as exc:
            raise httpx.HTTPError("Invalid LibreNMS alert response") from exc
        if not isinstance(data, dict) or data.get("status") not in (None, "ok"):
            raise httpx.HTTPError("LibreNMS rejected alert request")
        return data


    async def acknowledge_alert(
        self,
        alert_id: int | str,
        note: str | None = None,
        until_clear: bool = True,
    ) -> None:
        """Acknowledge an alert in LibreNMS."""
        if not self._client:
            raise RuntimeError("Client not initialized. Use 'async with' context manager.")

        response = await self._client.put(
            f"/alerts/{_path_segment(alert_id)}",
            json={"note": note or "", "until_clear": until_clear},
        )
        _raise_for_mutation_response(response, "alert acknowledgement")

    async def unmute_alert(self, alert_id: int | str) -> None:
        """Unmute an alert in LibreNMS."""
        if not self._client:
            raise RuntimeError("Client not initialized. Use 'async with' context manager.")

        response = await self._client.put(
            f"/alerts/unmute/{_path_segment(alert_id)}",
            json={},
        )
        _raise_for_mutation_response(response, "alert unmute request")

    # ─────────────────────────────────────────────────────────────
    # Link/Neighbor endpoints (CDP/LLDP discovery)
    # ─────────────────────────────────────────────────────────────

    async def get_links(self, device_id: int | str | None = None) -> list[LibreNMSLink]:
        """
        Get CDP/LLDP neighbor links.

        Args:
            device_id: Optional device ID to filter links for a specific device

        Returns:
            List of discovered neighbor links. Returns [] if LibreNMS reports
            no data (404), matching the behavior of get_vlans / get_device_health.
        """
        try:
            if device_id:
                data = await self._get(f"/devices/{device_id}/links")
            else:
                data = await self._get("/resources/links")
        except httpx.HTTPStatusError:
            return []
        return [LibreNMSLink(**link) for link in data.get("links", [])]

    async def get_all_links(self) -> list[LibreNMSLink]:
        """Get all CDP/LLDP links across all devices"""
        return await self.get_links()

    # ─────────────────────────────────────────────────────────────
    # Health/Sensor endpoints (CPU, memory, temperature)
    # ─────────────────────────────────────────────────────────────

    async def get_device_health(
        self, device_id: int | str, sensor_class: str | None = None
    ) -> list[LibreNMSHealthSensor]:
        """
        Get health sensors for a device.

        Args:
            device_id: Device ID or hostname
            sensor_class: Filter by class (processor, memory, storage, temperature)

        Returns:
            List of health sensors with current values
        """
        try:
            if sensor_class:
                data = await self._get(f"/devices/{device_id}/health/{sensor_class}")
            else:
                data = await self._get(f"/devices/{device_id}/health")
            return [LibreNMSHealthSensor(**s) for s in data.get("data", [])]
        except httpx.HTTPStatusError:
            return []

    async def get_device_processor(self, device_id: int | str) -> float | None:
        """Get average CPU usage for a device (returns percentage)."""
        sensors = await self.get_device_health(device_id, "processor")
        if not sensors:
            return None
        # Average all processor sensors
        values = [s.sensor_current for s in sensors if s.sensor_current is not None]
        return sum(values) / len(values) if values else None

    async def get_device_memory(self, device_id: int | str) -> float | None:
        """Get memory usage for a device (returns percentage)."""
        sensors = await self.get_device_health(device_id, "memory")
        if not sensors:
            return None
        # Usually just one memory sensor, take the first or average
        values = [s.sensor_current for s in sensors if s.sensor_current is not None]
        return values[0] if values else None

    # ─────────────────────────────────────────────────────────────
    # VLAN endpoints
    # ─────────────────────────────────────────────────────────────

    async def get_vlans(self) -> list[LibreNMSVlan]:
        """
        Get all VLANs across all devices.

        Returns:
            List of VLANs with their IDs and names
        """
        try:
            # Use /resources/vlans endpoint (not /vlans)
            data = await self._get("/resources/vlans")
            return [LibreNMSVlan(**v) for v in data.get("vlans", [])]
        except httpx.HTTPStatusError:
            return []

    async def get_device_vlans(self, device_id: int | str) -> list[LibreNMSDeviceVlan]:
        """
        Get VLANs configured on a specific device with port mappings.

        Args:
            device_id: Device ID or hostname

        Returns:
            List of VLAN memberships including which ports are in each VLAN
        """
        try:
            data = await self._get(f"/devices/{device_id}/vlans")
            return [LibreNMSDeviceVlan(**v) for v in data.get("vlans", [])]
        except httpx.HTTPStatusError:
            return []

    # ─────────────────────────────────────────────────────────────
    # Health check
    # ─────────────────────────────────────────────────────────────

    async def health_check(self) -> bool:
        """Test API connectivity"""
        try:
            await self._get("/system")
            return True
        except Exception:
            return False


# ─────────────────────────────────────────────────────────────────
# Convenience functions for one-off calls
# ─────────────────────────────────────────────────────────────────

async def fetch_all_devices() -> list[LibreNMSDevice]:
    """Fetch all devices from LibreNMS"""
    async with LibreNMSClient() as client:
        return await client.get_devices()


async def fetch_device_ports(device_id: int | str) -> list[LibreNMSPort]:
    """Fetch all ports for a device"""
    async with LibreNMSClient() as client:
        return await client.get_ports(device_id)


async def fetch_active_alerts() -> list[LibreNMSAlert]:
    """Fetch active alerts from LibreNMS"""
    async with LibreNMSClient() as client:
        return await client.get_active_alerts()


async def fetch_all_links() -> list[LibreNMSLink]:
    """Fetch all CDP/LLDP links from LibreNMS"""
    async with LibreNMSClient() as client:
        return await client.get_all_links()


async def fetch_all_vlans() -> list[LibreNMSVlan]:
    """Fetch all VLANs from LibreNMS"""
    async with LibreNMSClient() as client:
        return await client.get_vlans()


async def fetch_device_vlans(device_id: int | str) -> list[LibreNMSDeviceVlan]:
    """Fetch VLANs for a specific device from LibreNMS"""
    async with LibreNMSClient() as client:
        return await client.get_device_vlans(device_id)
