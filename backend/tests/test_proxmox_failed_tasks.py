"""Failed-task flow using only an in-process fake Proxmox transport and Redis."""

import asyncio
import importlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import config as config_module
from app.auth import create_token
from app.main import app
from app.polling import aggregator
from app.polling.proxmox import ProxmoxClient
from app.services import alert_service

polling = importlib.import_module("app.polling.scheduler")


def task(upid="UPID:fixture:backup", *, age=60, kind="vzdump", status="backup failed"):
    end = int(time.time()) - age
    return dict(upid=upid, type=kind, status=status, starttime=end - 30, endtime=end, id="101")


@pytest.fixture
async def failed_tasks(monkeypatch, wired_redis_cache):
    state = SimpleNamespace(rows=[task()], rows_b=[], slow=False, broken=False, configured=True, requests=[])

    async def handler(request):
        state.requests.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/nodes"):
            return httpx.Response(200, json={"data": [
                {"node": "pve-a", "status": "online"},
                {"node": "pve-b", "status": "online"},
            ]})
        assert request.url.path.endswith("/tasks")
        assert request.url.params["errors"] == "1"
        assert int(request.url.params["since"]) <= int(time.time()) - 86400
        assert request.url.params["limit"] == "1000"
        if "/pve-b/" in request.url.path:
            if state.slow:
                await asyncio.sleep(1)
            if state.broken:
                return httpx.Response(500)
            return httpx.Response(200, json={"data": state.rows_b})
        return httpx.Response(200, json={"data": state.rows})

    class Client(ProxmoxClient):
        async def __aenter__(self):
            self._client = httpx.AsyncClient(
                base_url="https://pve.example.com/api2/json", transport=httpx.MockTransport(handler),
            )
            return self

    monkeypatch.setattr(polling, "ProxmoxClient", Client)
    config = SimpleNamespace(url="https://pve.example.com", token_id="fixture", token_secret="fixture", verify_ssl=True)
    settings = SimpleNamespace(get_all_proxmox_configs=lambda: [("primary", config)] if state.configured else [])
    monkeypatch.setattr(polling, "get_settings", lambda: settings)
    monkeypatch.setattr(alert_service, "get_settings", lambda: settings)
    upstream = AsyncMock()
    upstream.__aenter__.return_value = upstream
    upstream.get_active_alerts.return_value = []
    monkeypatch.setattr(polling, "LibreNMSClient", lambda: upstream)
    monkeypatch.setattr(aggregator, "get_aggregated_topology", AsyncMock(return_value=SimpleNamespace(devices={})))
    monkeypatch.setattr(polling, "_fire_and_forget_history", lambda coro, operation: coro.close())
    state.dispatch = AsyncMock()
    monkeypatch.setattr(alert_service.notification_service, "dispatch", state.dispatch)
    try:
        yield state
    finally:
        app.dependency_overrides.clear()
        await alert_service.shutdown_notification_worker()


async def test_backup_api_alert_and_notification_dedup(failed_tasks):
    await polling.poll_proxmox_tasks()
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    assert failed_tasks.dispatch.await_count == 1
    sent = failed_tasks.dispatch.call_args.kwargs
    assert sent["alert_id"] == "proxmox-task-UPID:fixture:backup"
    assert sent["severity"] == "warning"
    assert "Backup failed" in sent["message"]
    assert sent["details"] == "backup failed"

    config_module.config.auth.jwt_secret = "failed-tasks-test-secret-32-bytes"
    token = create_token({"username": "viewer", "role": "viewer"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/vms/tasks/failed", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["category"] == "backup"
        alerts = await client.get("/api/alerts", headers={"Authorization": f"Bearer {token}"})
        assert alerts.status_code == 200
        assert [a["id"] for a in alerts.json()] == [sent["alert_id"]]
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    assert failed_tasks.dispatch.await_count == 1


@pytest.mark.parametrize("failure", ["slow", "broken"])
async def test_failed_node_keeps_other_results_and_defers_transitions(failed_tasks, monkeypatch, caplog, failure):
    failed_tasks.rows_b = [task("UPID:fixture:other-node")]
    await polling.poll_proxmox_tasks()
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    before = await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS)
    failed_tasks.rows.append(task("UPID:fixture:new", kind="qmstart"))
    setattr(failed_tasks, failure, True)
    monkeypatch.setattr(polling, "_PROXMOX_NODE_FETCH_TIMEOUT", 0.02)
    await polling.poll_proxmox_tasks()
    snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert len(snapshot["tasks"]) == 3
    assert next(t for t in snapshot["tasks"] if t["upid"] == "UPID:fixture:other-node")["node"] == "pve-b"
    assert snapshot["complete"] is False
    assert "Failed fetching Proxmox tasks for node pve-b" in caplog.text
    await polling.poll_alerts()
    assert await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS) == before
    setattr(failed_tasks, failure, False)
    await polling.poll_proxmox_tasks()
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    assert failed_tasks.dispatch.await_count == 3


async def test_old_and_successful_tasks_filtered_and_age_out_recovers(failed_tasks, monkeypatch):
    failed_tasks.rows.extend([task("old", age=86401), task("ok", status="OK"), task("vm", kind="qmstart")])
    await polling.poll_proxmox_tasks()
    snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert {t["upid"] for t in snapshot["tasks"]} == {"UPID:fixture:backup", "vm"}
    assert next(t for t in snapshot["tasks"] if t["upid"] == "vm")["category"] == "task"
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 86401)
    # Age out even between the slow task polls.
    assert await alert_service._get_proxmox_task_alerts() == []
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    assert failed_tasks.dispatch.await_count == 4
    assert all(c.kwargs.get("is_recovery") for c in failed_tasks.dispatch.call_args_list[2:])


async def test_pending_notification_retried_without_duplicate_transition(failed_tasks):
    failed_tasks.dispatch.side_effect = RuntimeError("fixture send failure")
    await polling.poll_proxmox_tasks()
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    snapshot = await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS)
    assert len(snapshot["pending_notifications"]) == 1
    event_id = snapshot["pending_notifications"][0]["id"]
    failed_tasks.dispatch.side_effect = None
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    snapshot = await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS)
    assert snapshot["pending_notifications"] == []
    assert snapshot["transition_sequences"]["proxmox-task-UPID:fixture:backup"] == 1
    assert event_id.endswith(":1")
    assert failed_tasks.dispatch.await_count == 2


async def test_no_configuration_is_harmless(failed_tasks):
    failed_tasks.configured = False
    await polling.poll_proxmox_tasks()
    assert failed_tasks.requests == []
    assert await alert_service._get_proxmox_task_alerts(strict=True) == []


async def test_failed_task_route_requires_viewer(failed_tasks):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/vms/tasks/failed")
    assert response.status_code == 401
