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
    state = SimpleNamespace(
        rows=[task()], rows_b=[], nodes=[
            {"node": "pve-a", "status": "online"}, {"node": "pve-b", "status": "online"},
        ], rows_by_node={}, fail_pages=set(), slow=False, broken=False,
        configured=True, requests=[],
    )

    async def handler(request):
        state.requests.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/nodes"):
            return httpx.Response(200, json={"data": state.nodes})
        assert request.url.path.endswith("/tasks")
        assert request.url.params["errors"] == "1"
        assert int(request.url.params["since"]) <= int(time.time()) - 86400
        assert request.url.params["limit"] == str(polling._PROXMOX_TASK_LIMIT)
        start = int(request.url.params["start"])
        node = request.url.path.split("/")[-2]
        if (node, start) in state.fail_pages:
            return httpx.Response(500)
        if node in state.rows_by_node:
            rows = state.rows_by_node[node]
            return httpx.Response(200, json={"data": rows[start:start + int(request.url.params["limit"])]})
        if node == "pve-b":
            if state.slow:
                await asyncio.sleep(1)
            if state.broken:
                return httpx.Response(500)
            return httpx.Response(200, json={"data": state.rows_b[start:start + int(request.url.params["limit"])]})
        return httpx.Response(200, json={
            "data": state.rows[start:start + int(request.url.params["limit"])]
        })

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
    state.upstream = upstream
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
async def test_failed_node_keeps_other_results_and_processes_known_transitions(
    failed_tasks, monkeypatch, caplog, failure,
):
    failed_tasks.rows_b = [task("UPID:fixture:other-node")]
    await polling.poll_proxmox_tasks()
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    before = await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS)
    failed_tasks.rows.insert(0, task("UPID:fixture:new", kind="qmstart"))
    setattr(failed_tasks, failure, True)
    monkeypatch.setattr(polling, "_PROXMOX_NODE_FETCH_TIMEOUT", 0.02)
    await polling.poll_proxmox_tasks()
    snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert len(snapshot["tasks"]) == 3
    assert next(t for t in snapshot["tasks"] if t["upid"] == "UPID:fixture:other-node")["node"] == "pve-b"
    assert snapshot["complete"] is False
    assert "Failed fetching Proxmox tasks for node pve-b" in caplog.text
    await polling.poll_alerts()
    partial = await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS)
    assert partial != before
    assert "proxmox-task-UPID:fixture:new" in partial["open_alerts"]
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


async def test_failed_tasks_fetches_multiple_pages(failed_tasks, monkeypatch):
    monkeypatch.setattr(polling, "_PROXMOX_TASK_LIMIT", 2)
    failed_tasks.rows = [task(f"task-{index}") for index in range(5)]

    await polling.poll_proxmox_tasks()

    snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    starts = [int(request.url.params["start"]) for request in failed_tasks.requests
              if "/pve-a/tasks" in request.url.path]
    assert starts == [0, 2, 4]
    assert {item["upid"] for item in snapshot["tasks"]} == {f"task-{index}" for index in range(5)}
    assert snapshot["complete"] is True
    assert snapshot["continuations"] == {}


async def test_failed_tasks_page_cap_continues_on_next_poll(failed_tasks, monkeypatch, caplog):
    monkeypatch.setattr(polling, "_PROXMOX_TASK_LIMIT", 2)
    monkeypatch.setattr(polling, "_PROXMOX_TASK_MAX_PAGES", 2)
    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    failed_tasks.rows = [task(f"task-{index}") for index in range(5)]

    await polling.poll_proxmox_tasks()
    first = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert {item["upid"] for item in first["tasks"]} == {"task-0", "task-1", "task-2", "task-3"}
    assert first["complete"] is False
    continuation = first["continuations"]["primary:pve-a"]
    assert continuation["boundary_upid"] == "task-3"
    assert continuation["boundary_starttime"] == next(
        row["starttime"] for row in first["tasks"] if row["upid"] == "task-3"
    )
    assert "Truncated Proxmox task history for node pve-a after 2 pages (4 tasks fetched)" in caplog.text

    monkeypatch.setattr(polling, "_PROXMOX_TASK_MAX_PAGES", 10)
    failed_tasks.requests.clear()
    await polling.poll_proxmox_tasks()
    second = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    starts = [int(request.url.params["start"]) for request in failed_tasks.requests
              if "/pve-a/tasks" in request.url.path]
    assert starts == [0, 2, 4]
    assert {item["upid"] for item in second["tasks"]} == {f"task-{index}" for index in range(5)}
    assert second["complete"] is True
    assert second["continuations"] == {}


async def test_incomplete_task_snapshot_does_not_block_other_alert_transitions(
    failed_tasks, monkeypatch,
):
    monkeypatch.setattr(polling, "_PROXMOX_TASK_LIMIT", 1)
    monkeypatch.setattr(polling, "_PROXMOX_TASK_MAX_PAGES", 1)
    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    failed_tasks.rows = [task("task-0"), task("task-1")]
    failed_tasks.upstream.get_active_alerts.return_value = [SimpleNamespace(
        id=42, device_id=7, hostname="fixture-device", state=1,
        severity="critical", title="Fixture alert", timestamp=None,
    )]

    await polling.poll_proxmox_tasks()
    snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert snapshot["complete"] is False

    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()

    assert failed_tasks.dispatch.await_count == 2
    assert {call.kwargs["alert_id"] for call in failed_tasks.dispatch.call_args_list} == {
        "librenms-42", "proxmox-task-task-0",
    }


async def test_new_tasks_are_found_when_latest_page_shifts(failed_tasks, monkeypatch):
    monkeypatch.setattr(polling, "_PROXMOX_TASK_LIMIT", 2)
    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    failed_tasks.rows = [task(f"known-{index}") for index in range(4)]
    await polling.poll_proxmox_tasks()

    failed_tasks.requests.clear()
    failed_tasks.rows.insert(0, task("new-after-first-poll"))
    await polling.poll_proxmox_tasks()

    snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    starts = [int(request.url.params["start"]) for request in failed_tasks.requests
              if request.url.path.endswith("/tasks")]
    assert starts[0] == 0
    assert "new-after-first-poll" in {row["upid"] for row in snapshot["tasks"]}


async def test_round_robin_reaches_eleventh_node(failed_tasks, monkeypatch):
    monkeypatch.setattr(polling, "_PROXMOX_TASK_LIMIT", 1)
    monkeypatch.setattr(polling, "_PROXMOX_TASK_MAX_PAGES", 10)
    failed_tasks.nodes = [{"node": f"pve-{index}", "status": "online"} for index in range(11)]
    failed_tasks.rows_by_node = {
        f"pve-{index}": [task(f"task-{index}-0"), task(f"task-{index}-1")]
        for index in range(11)
    }

    await polling.poll_proxmox_tasks()
    first_poll_nodes = [request.url.path.split("/")[-2] for request in failed_tasks.requests
                        if request.url.path.endswith("/tasks")]
    assert "pve-10" not in first_poll_nodes

    failed_tasks.requests.clear()
    await polling.poll_proxmox_tasks()
    second_poll_nodes = [request.url.path.split("/")[-2] for request in failed_tasks.requests
                         if request.url.path.endswith("/tasks")]
    assert second_poll_nodes[0] == "pve-10"


async def test_page_two_timeout_keeps_page_one_and_resumes(failed_tasks, monkeypatch):
    monkeypatch.setattr(polling, "_PROXMOX_TASK_LIMIT", 1)
    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    failed_tasks.rows = [task(f"timeout-task-{index}") for index in range(3)]
    failed_tasks.fail_pages.add(("pve-a", 1))

    await polling.poll_proxmox_tasks()
    first = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert {row["upid"] for row in first["tasks"]} == {"timeout-task-0"}
    assert first["complete"] is False
    assert first["continuations"]["primary:pve-a"]["boundary_upid"] == "timeout-task-0"

    failed_tasks.fail_pages.clear()
    failed_tasks.requests.clear()
    await polling.poll_proxmox_tasks()
    second = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    starts = [int(request.url.params["start"]) for request in failed_tasks.requests
              if request.url.path.endswith("/tasks")]
    assert starts[0] == 0
    assert {row["upid"] for row in second["tasks"]} == {
        "timeout-task-0", "timeout-task-1", "timeout-task-2",
    }


async def test_missing_node_keeps_tasks_during_grace_and_expires_afterward(failed_tasks):
    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    failed_tasks.rows = [task("missing-node-task")]
    await polling.poll_proxmox_tasks()
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    before = await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS)

    failed_tasks.nodes = [{"node": "pve-b", "status": "online"}]
    for miss_count in range(1, 4):
        await polling.poll_proxmox_tasks()
        snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
        assert snapshot["complete"] is False
        assert "missing-node-task" in {row["upid"] for row in snapshot["tasks"]}
        assert snapshot["missing_nodes"]["primary:pve-a"] == miss_count
        await polling.poll_alerts()
        assert await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS) == before

    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    await polling.poll_proxmox_tasks()
    returned = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert "primary:pve-a" not in returned["missing_nodes"]
    await polling.poll_alerts()
    assert await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS) == before

    failed_tasks.nodes = [{"node": "pve-b", "status": "online"}]
    for _ in range(3):
        await polling.poll_proxmox_tasks()
    await polling.poll_proxmox_tasks()
    expired = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    assert "missing-node-task" not in {row["upid"] for row in expired["tasks"]}
    assert "primary:pve-a" not in expired["missing_nodes"]
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    assert failed_tasks.dispatch.await_count == 2


@pytest.mark.parametrize("configured_duration", [None, 6 * 60 * 60])
async def test_long_backup_started_before_cutoff_is_collected(failed_tasks, monkeypatch, configured_duration):
    if configured_duration is None:
        monkeypatch.delenv("WATCHTOWER_PROXMOX_MAX_TASK_DURATION_SECONDS", raising=False)
        start_age = 30 * 60 * 60
    else:
        monkeypatch.setenv("WATCHTOWER_PROXMOX_MAX_TASK_DURATION_SECONDS", str(configured_duration))
        start_age = 26 * 60 * 60
    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    old_start = int(time.time()) - start_age
    long_backup = task("long-backup", age=60)
    long_backup["starttime"] = old_start
    failed_tasks.rows = [long_backup]

    await polling.poll_proxmox_tasks()

    snapshot = await polling.redis_cache.get_json(polling.CACHE_PROXMOX_FAILED_TASKS)
    request = next(request for request in failed_tasks.requests if request.url.path.endswith("/tasks"))
    assert int(request.url.params["since"]) <= old_start
    assert int(time.time()) - polling.PROXMOX_TASK_WINDOW - int(request.url.params["since"]) >= (
        configured_duration if configured_duration is not None else polling.PROXMOX_TASK_WINDOW
    )
    assert {row["upid"] for row in snapshot["tasks"]} == {"long-backup"}


async def test_task_alerts_are_summarized_but_api_keeps_all_tasks(failed_tasks, monkeypatch):
    monkeypatch.delenv("WATCHTOWER_PROXMOX_MAX_TASK_ALERTS", raising=False)
    monkeypatch.setenv("WATCHTOWER_NOTIFICATION_PENDING_MAXSIZE", "30")
    failed_tasks.nodes = [{"node": "pve-a", "status": "online"}]
    failed_tasks.rows = [task(f"many-task-{index}", age=30 + index) for index in range(25)]
    failed_tasks.upstream.get_active_alerts.return_value = [SimpleNamespace(
        id=42, device_id=7, hostname="fixture-device", state=1,
        severity="critical", title="Fixture alert", timestamp=None,
    )]
    await polling.poll_proxmox_tasks()

    alerts = await alert_service._get_proxmox_task_alerts(strict=True)
    summary = next(alert for alert in alerts if alert.id == "proxmox-task-overflow")
    assert len(alerts) == 21
    assert "5 more failed tasks in the last 24h" in summary.message

    config_module.config.auth.jwt_secret = "failed-tasks-test-secret-32-bytes"
    token = create_token({"username": "viewer", "role": "viewer"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/vms/tasks/failed", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert len(response.json()) == 25

    failed_tasks.dispatch.side_effect = RuntimeError("fixture send failure")
    await polling.poll_alerts()
    await alert_service.shutdown_notification_worker()
    notification_snapshot = await polling.redis_cache.get_json(alert_service.CACHE_NOTIFICATION_ALERTS)
    assert len(notification_snapshot["open_alerts"]) == 22
    assert len(notification_snapshot["pending_notifications"]) <= 30
    assert any(event["alert_id"] == "librenms-42"
               for event in notification_snapshot["pending_notifications"])
    assert "librenms-42" in notification_snapshot["open_alerts"]
    assert "proxmox-task-overflow" in notification_snapshot["open_alerts"]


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
