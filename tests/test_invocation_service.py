import asyncio

import pytest

from rime_faas.errors import InvalidError, NotFoundError, PayloadTooLargeError
from rime_faas.models import PublishFunctionRequest
from rime_faas.service import RimeService
from tests.conftest import build_settings

CODE = "def handler(event, context):\n    return event\n"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


async def publish(service: RimeService, name: str = "hello") -> None:
    await service.publish_function(name, PublishFunctionRequest(runtime="python", code=CODE))


async def test_create_invocation_queues_durable_row(db, tmp_path):
    clock = Clock()
    service = RimeService(db, build_settings(tmp_path), clock=clock)
    await publish(service)

    row = await service.create_invocation("hello", {"x": 1})

    assert row["id"].startswith("inv_")
    assert len(row["id"]) == 28
    assert row["status"] == "queued"
    assert row["function_name"] == "hello"
    assert row["version_number"] == 1
    assert row["payload_json"] == '{"x":1}'
    assert row["result_json"] is None
    assert row["error"] is None
    assert row["attempts"] == 0
    assert row["max_attempts"] == 3
    assert row["worker_id"] is None
    assert row["lease_token"] is None
    assert row["lease_expires_at"] is None
    assert row["deadline_at"] is None
    assert row["queued_at"] == 1000.0
    assert row["started_at"] is None
    assert row["finished_at"] is None
    assert row["cold_start"] is None
    assert row["startup_ms"] is None
    assert row["run_ms"] is None
    assert row["queue_ms"] is None
    assert row["idempotency_key"] is None
    assert row["created_at"] == 1000.0
    assert row["updated_at"] == 1000.0

    stored = await db.fetchone("SELECT * FROM invocations WHERE id = ?", (row["id"],))
    assert stored is not None
    assert stored["payload_json"] == '{"x":1}'


async def test_rows_are_inserted_with_per_invocation_uuid(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await publish(service)
    rows = [await service.create_invocation("hello", {}) for _ in range(10)]
    ids = {row["id"] for row in rows}
    assert len(ids) == 10
    assert all(len(invocation_id) == 28 for invocation_id in ids)
    assert await db.fetchone("SELECT COUNT(*) AS n FROM invocations") == {"n": 10}


async def test_idempotency_returns_existing_invocation(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await publish(service)
    first = await service.create_invocation("hello", {"n": 1}, idempotency_key="request-123")
    second = await service.create_invocation("hello", {"n": 2}, idempotency_key="request-123")
    assert first["id"] == second["id"]
    assert first["idempotency_key"] == "request-123"
    assert second["payload_json"] == '{"n":1}'
    assert await db.fetchone("SELECT COUNT(*) AS n FROM invocations") == {"n": 1}


async def test_same_idempotency_key_for_different_functions_is_independent(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await publish(service, "hello")
    await publish(service, "world")
    first = await service.create_invocation("hello", {}, idempotency_key="shared")
    second = await service.create_invocation("world", {}, idempotency_key="shared")
    assert first["id"] != second["id"]


async def test_concurrent_idempotent_creates_yield_one_execution(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await publish(service)
    results = await asyncio.gather(
        *(
            service.create_invocation("hello", {"i": i}, idempotency_key="same-key")
            for i in range(12)
        )
    )
    assert len({row["id"] for row in results}) == 1
    assert await db.fetchone("SELECT COUNT(*) AS n FROM invocations") == {"n": 1}


async def test_unknown_function_raises_not_found(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    with pytest.raises(NotFoundError):
        await service.create_invocation("missing", {})


async def test_invalid_function_name_raises_invalid(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    with pytest.raises(InvalidError):
        await service.create_invocation("Bad_Name", {})


async def test_payload_size_limit(db, tmp_path):
    settings = build_settings(tmp_path, RIME_MAX_PAYLOAD_BYTES="32")
    service = RimeService(db, settings)
    await publish(service)
    with pytest.raises(PayloadTooLargeError) as error:
        await service.create_invocation("hello", {"data": "x" * 50})
    assert error.value.status_code == 413
    assert error.value.code == "payload_too_large"
    assert await db.fetchone("SELECT COUNT(*) AS n FROM invocations") == {"n": 0}


async def test_payload_size_is_utf8_byte_length(db, tmp_path):
    settings = build_settings(tmp_path, RIME_MAX_PAYLOAD_BYTES="10")
    service = RimeService(db, settings)
    await publish(service)
    with pytest.raises(PayloadTooLargeError):
        await service.create_invocation("hello", {"text": "éé"})


async def test_non_serializable_payload_is_rejected(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await publish(service)
    with pytest.raises(InvalidError):
        await service.create_invocation("hello", {"bad": {1, 2}})


@pytest.mark.parametrize("key", ["", "x" * 256, "bad\nkey", "bad\x00key"])
async def test_bad_idempotency_keys(db, tmp_path, key):
    service = RimeService(db, build_settings(tmp_path))
    await publish(service)
    if key == "":
        row = await service.create_invocation("hello", {}, idempotency_key=key)
        assert row["idempotency_key"] is None
    else:
        with pytest.raises(InvalidError):
            await service.create_invocation("hello", {}, idempotency_key=key)


async def test_list_invocations_filters_orders_and_paginates(db, tmp_path):
    clock = Clock()
    service = RimeService(db, build_settings(tmp_path), clock=clock)
    await publish(service, "hello")
    await publish(service, "world")
    clock.now = 1.0
    first = await service.create_invocation("hello", {"n": 1})
    clock.now = 2.0
    second = await service.create_invocation("world", {"n": 2})
    clock.now = 3.0
    third = await service.create_invocation("hello", {"n": 3})
    clock.now = 4.0
    fourth = await service.create_invocation("hello", {"n": 4})

    async with db.transaction() as tx:
        await tx.execute(
            "UPDATE invocations SET status = 'succeeded' WHERE id = ?", (second["id"],)
        )
        await tx.execute("UPDATE invocations SET status = 'failed' WHERE id = ?", (third["id"],))

    recent = await service.list_invocations(limit=2)
    assert [row["id"] for row in recent] == [fourth["id"], third["id"]]
    page_two = await service.list_invocations(limit=2, offset=2)
    assert [row["id"] for row in page_two] == [second["id"], first["id"]]

    hello_only = await service.list_invocations(function="hello")
    assert [row["id"] for row in hello_only] == [fourth["id"], third["id"], first["id"]]
    succeeded = await service.list_invocations(status="succeeded")
    assert [row["id"] for row in succeeded] == [second["id"]]
    failed = await service.list_invocations(function="hello", status="failed")
    assert [row["id"] for row in failed] == [third["id"]]
    world = await service.list_invocations(function="world", limit=1)
    assert [row["id"] for row in world] == [second["id"]]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 201},
        {"offset": -1},
        {"status": "bogus"},
        {"function": "Bad_Name"},
    ],
)
async def test_list_invocations_validates_arguments(db, tmp_path, kwargs):
    service = RimeService(db, build_settings(tmp_path))
    with pytest.raises(InvalidError):
        await service.list_invocations(**kwargs)


async def test_get_invocation_returns_joined_fields_and_unknown_is_none(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await publish(service)
    created = await service.create_invocation("hello", {"x": 1})
    row = await service.get_invocation(created["id"])
    assert row is not None
    assert row["function_name"] == "hello"
    assert row["version_number"] == 1
    assert row["runtime"] == "python"
    assert row["public_invoke"] == 0
    assert await service.get_invocation("inv_missing") is None
