import asyncio
import json

import httpx
import pytest
from asgi_lifespan import LifespanManager

from rime_faas.api import create_app
from rime_faas.cron import next_run
from rime_faas.errors import InvalidError, NotFoundError
from rime_faas.models import PublishFunctionRequest
from rime_faas.service import RimeService, iso_utc
from tests.api_helpers import ADMIN_HEADERS, publish, running_app
from tests.conftest import build_settings

CODE = "def handler(event, context):\n    return event\n"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_service(db, tmp_path, clock: Clock) -> RimeService:
    settings = build_settings(
        tmp_path,
        RIME_LEASE_SECONDS="5",
        RIME_HEARTBEAT_SECONDS="1",
        RIME_OFFLINE_AFTER_SECONDS="3",
        RIME_MAX_ATTEMPTS="3",
    )
    return RimeService(db, settings, clock=clock)


async def publish_fn(service: RimeService, name: str = "hello") -> None:
    await service.publish_function(name, PublishFunctionRequest(runtime="python", code=CODE))


async def test_schedule_crud_preserves_next_run_and_recomputes_when_needed(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish_fn(service)
    expression = "*/5 * * * *"
    created = await service.create_schedule("hello", expression, {"n": 1})
    assert created["id"].startswith("sch_")
    assert created["function"] == "hello"
    assert created["cron"] == expression
    assert created["payload"] == {"n": 1}
    assert created["enabled"] is True
    assert created["next_run_at"] == iso_utc(next_run(expression, 1000.0))
    assert created["last_run_at"] is None
    assert created["last_invocation_id"] is None
    assert await service.list_schedules() == [created]

    clock.now = 1005.0
    replaced = await service.replace_schedule(created["id"], expression, {"n": 2})
    assert replaced["payload"] == {"n": 2}
    assert replaced["next_run_at"] == created["next_run_at"]
    assert replaced["updated_at"] == iso_utc(1005.0)

    disabled = await service.replace_schedule(created["id"], expression, {}, enabled=False)
    assert disabled["enabled"] is False
    assert disabled["next_run_at"] is None
    clock.now = 1007.0
    enabled = await service.replace_schedule(created["id"], "0 9 * * *", {"n": 3}, enabled=True)
    assert enabled["enabled"] is True
    assert enabled["next_run_at"] == iso_utc(next_run("0 9 * * *", 1007.0))
    assert await service.get_schedule(created["id"]) == enabled

    await service.delete_schedule(created["id"])
    assert await service.get_schedule(created["id"]) is None
    assert await service.list_schedules() == []
    with pytest.raises(NotFoundError):
        await service.delete_schedule(created["id"])
    with pytest.raises(NotFoundError):
        await service.replace_schedule(created["id"], expression, {})
    with pytest.raises(NotFoundError):
        await service.create_schedule("missing", expression, {})
    with pytest.raises(InvalidError):
        await service.create_schedule("hello", "not a cron", {})
    with pytest.raises(InvalidError):
        await service.create_schedule("hello", expression, {}, enabled="yes")  # type: ignore[arg-type]


async def test_due_schedule_creates_one_invocation_and_advances(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish_fn(service)
    expression = "*/5 * * * *"
    due = next_run(expression, 1000.0)
    schedule = await service.create_schedule("hello", expression, {"kind": "scheduled"})
    assert schedule["next_run_at"] == iso_utc(due)

    clock.now = due - 1.0
    assert await service.run_due_schedules() == []
    clock.now = due
    created = await service.run_due_schedules()
    assert len(created) == 1
    invocation = await service.get_invocation(created[0])
    assert invocation is not None
    assert invocation["status"] == "queued"
    assert invocation["function_name"] == "hello"
    assert invocation["version_number"] == 1
    assert invocation["attempts"] == 0
    assert invocation["payload_json"] == json.dumps({"kind": "scheduled"}, separators=(",", ":"))
    assert invocation["queued_at"] == due

    updated = await service.get_schedule(schedule["id"])
    assert updated["last_invocation_id"] == created[0]
    assert updated["last_run_at"] == iso_utc(due)
    assert updated["next_run_at"] == iso_utc(next_run(expression, due))

    clock.now = due + 1.0
    assert await service.run_due_schedules() == []
    count = await db.fetchone("SELECT COUNT(*) AS n FROM invocations")
    assert count == {"n": 1}


async def test_schedule_uses_latest_function_version(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish_fn(service)
    schedule = await service.create_schedule("hello", "*/5 * * * *", {})
    await service.publish_function(
        "hello",
        PublishFunctionRequest(
            runtime="python", code="def handler(event, context):\n    return {'v': 2}\n"
        ),
    )
    clock.now = next_run("*/5 * * * *", 1000.0)
    [invocation_id] = await service.run_due_schedules()
    invocation = await service.get_invocation(invocation_id)
    assert invocation["version_number"] == 2
    assert (await service.get_schedule(schedule["id"]))["last_invocation_id"] == invocation_id


async def test_schedule_disabled_never_runs_until_re_enabled(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish_fn(service)
    expression = "*/5 * * * *"
    disabled = await service.create_schedule("hello", expression, {}, enabled=False)
    clock.now = next_run(expression, 1000.0)
    assert await service.run_due_schedules() == []

    await service.replace_schedule(disabled["id"], expression, {}, enabled=True)
    clock.now = next_run(expression, clock.now)
    assert len(await service.run_due_schedules()) == 1


async def test_deleting_function_cascades_schedules(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish_fn(service, "hello")
    await publish_fn(service, "other")
    first = await service.create_schedule("hello", "*/5 * * * *", {})
    second = await service.create_schedule("other", "0 9 * * *", {})
    await service.delete_function("other")
    assert [item["id"] for item in await service.list_schedules()] == [first["id"]]
    assert await service.get_schedule(second["id"]) is None


async def test_schedule_run_skips_missed_intervals_and_queues_once(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish_fn(service)
    expression = "*/5 * * * *"
    due = next_run(expression, 1000.0)
    await service.create_schedule("hello", expression, {})
    clock.now = due + 4000.0
    created = await service.run_due_schedules()
    assert len(created) == 1
    row = await service.get_invocation(created[0])
    assert row["queued_at"] == due + 4000.0
    assert await service.run_due_schedules() == []
    assert await db.fetchone("SELECT COUNT(*) AS n FROM invocations") == {"n": 1}


async def test_schedule_api_auth_crud_and_validation(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true") as (client, app):
        await publish(client, "hello")
        anonymous = await client.get("/v1/schedules")
        assert anonymous.status_code == 401
        invalid_without_token = await client.post(
            "/v1/schedules", json={"function": "hello", "cron": 123, "extra": True}
        )
        assert invalid_without_token.status_code == 401
        assert invalid_without_token.json()["code"] == "unauthorized"

        created = await client.post(
            "/v1/schedules",
            json={
                "function": "hello",
                "cron": "*/5 * * * *",
                "payload": {"n": 1},
            },
            headers=ADMIN_HEADERS,
        )
        assert created.status_code == 201
        schedule = created.json()
        assert schedule["function"] == "hello"
        assert schedule["enabled"] is True
        assert schedule["next_run_at"] is not None
        assert schedule["payload"] == {"n": 1}

        listing = await client.get("/v1/schedules", headers=ADMIN_HEADERS)
        assert listing.status_code == 200
        assert [item["id"] for item in listing.json()["items"]] == [schedule["id"]]
        one = await client.get(f"/v1/schedules/{schedule['id']}", headers=ADMIN_HEADERS)
        assert one.status_code == 200
        assert one.json()["id"] == schedule["id"]

        updated = await client.put(
            f"/v1/schedules/{schedule['id']}",
            json={"cron": "0 9 * * *", "payload": {"n": 2}, "enabled": True},
            headers=ADMIN_HEADERS,
        )
        assert updated.status_code == 200
        assert updated.json()["cron"] == "0 9 * * *"
        assert updated.json()["payload"] == {"n": 2}

        invalid = await client.put(
            f"/v1/schedules/{schedule['id']}",
            json={"cron": "not a cron"},
            headers=ADMIN_HEADERS,
        )
        assert invalid.status_code == 422
        assert invalid.json()["code"] == "invalid_request"

        deleted = await client.delete(f"/v1/schedules/{schedule['id']}", headers=ADMIN_HEADERS)
        assert deleted.status_code == 204
        gone = await client.get(f"/v1/schedules/{schedule['id']}", headers=ADMIN_HEADERS)
        assert gone.status_code == 404


async def test_schedule_api_disabled_mode_before_validation(tmp_path):
    async with running_app(
        tmp_path,
        RIME_PUBLIC_READ="true",
        RIME_ADMIN_DISABLED="true",
        RIME_ADMIN_TOKEN="",
    ) as (client, app):
        response = await client.post("/v1/schedules", json={"junk": True})
        assert response.status_code == 403
        assert response.json()["code"] == "admin_disabled"
        listing = await client.get("/v1/schedules")
        assert listing.status_code == 403
        assert listing.json()["code"] == "admin_disabled"


async def test_lifespan_scheduler_loop_queues_due_schedule(tmp_path):
    settings = build_settings(
        tmp_path,
        RIME_SYNC_WAIT_SECONDS="0",
        RIME_REAPER_INTERVAL_SECONDS="0",
        RIME_SCHEDULER_INTERVAL_SECONDS="0.05",
    )
    application = create_app(settings, start_reaper=True)
    async with LifespanManager(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await publish(client, "hello")).status_code == 201
            created = await client.post(
                "/v1/schedules",
                json={"function": "hello", "cron": "* * * * *", "payload": {"n": 7}},
                headers=ADMIN_HEADERS,
            )
            assert created.status_code == 201
            schedule_id = created.json()["id"]
            await application.state.db.execute(
                "UPDATE schedules SET next_run_at = 0 WHERE id = ?", (schedule_id,)
            )
            invocation_id = None
            for _ in range(150):
                listing = await client.get(
                    "/v1/invocations", params={"function": "hello"}, headers=ADMIN_HEADERS
                )
                assert listing.status_code == 200
                items = listing.json()["items"]
                if items:
                    invocation_id = items[0]["id"]
                    break
                await asyncio.sleep(0.05)
            assert invocation_id is not None
            schedule = await client.get(f"/v1/schedules/{schedule_id}", headers=ADMIN_HEADERS)
            assert schedule.status_code == 200
            assert schedule.json()["last_invocation_id"] == invocation_id
            assert schedule.json()["next_run_at"] is not None
            detail = await client.get(f"/v1/invocations/{invocation_id}", headers=ADMIN_HEADERS)
            assert detail.status_code == 200
            assert detail.json()["status"] == "queued"
            assert detail.json()["payload"] == {"n": 7}
