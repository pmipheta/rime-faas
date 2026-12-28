import hashlib
import json

import pytest

from rime_faas.errors import ConflictError, InvalidError, NotFoundError
from rime_faas.models import PublishFunctionRequest
from rime_faas.service import RimeService
from tests.conftest import build_settings

CODE_V1 = "def handler(event, context):\n    return {'v': 1}\n"
CODE_V2 = "def handler(event, context):\n    return {'v': 2}\n"
IMAGE = "ghcr.io/acme/image@sha256:" + "b" * 64


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_request(**overrides: object) -> PublishFunctionRequest:
    data: dict[str, object] = {"runtime": "python", "code": CODE_V1}
    data.update(overrides)
    return PublishFunctionRequest(**data)


async def test_publish_creates_version_one_and_hides_source(db, tmp_path):
    clock = Clock()
    service = RimeService(db, build_settings(tmp_path), clock=clock)
    result = await service.publish_function("hello", make_request())

    assert result["function"]["name"] == "hello"
    assert result["function"]["current_version"]["version"] == 1
    assert result["version"]["version"] == 1
    assert result["version"]["runtime"] == "python"
    assert result["version"]["timeout_seconds"] == 300
    assert result["version"]["idle_ttl_seconds"] == 300
    assert result["version"]["memory_mb"] == 256
    assert result["version"]["cpu"] == 0.5
    assert result["version"]["max_concurrency"] == 2
    assert result["version"]["public_invoke"] is False
    assert result["version"]["sha256"] == hashlib.sha256(CODE_V1.encode()).hexdigest()
    assert result["version"]["created_at"].endswith("Z")
    assert result["function"]["created_at"] == result["function"]["updated_at"]
    assert result["version"].get("image") is None

    serialized = json.dumps(result)
    assert CODE_V1 not in serialized
    assert "def handler" not in serialized
    assert "env" not in result["version"]

    row = await db.fetchone("SELECT * FROM function_versions WHERE function_id = 1")
    assert row is not None
    assert row["code"] == CODE_V1
    assert row["env_json"] == "{}"
    assert row["sha256"] == hashlib.sha256(CODE_V1.encode()).hexdigest()
    assert row["version"] == 1


async def test_publish_second_version_keeps_first_immutable(db, tmp_path):
    clock = Clock()
    service = RimeService(db, build_settings(tmp_path), clock=clock)
    await service.publish_function("hello", make_request(description="first"))
    first_row = await db.fetchone("SELECT * FROM function_versions WHERE version = 1")
    assert first_row is not None

    clock.now = 2000.0
    second = await service.publish_function(
        "hello",
        make_request(
            code=CODE_V2,
            description="second",
            timeout_seconds=900,
            idle_ttl_seconds=60,
            memory_mb=512,
            cpu=1.5,
            max_concurrency=4,
            public_invoke=True,
            env={"API_KEY": "secret-value"},
        ),
    )
    assert second["version"]["version"] == 2
    assert second["function"]["description"] == "second"
    assert second["function"]["current_version"]["version"] == 2

    unchanged = await db.fetchone("SELECT * FROM function_versions WHERE version = 1")
    assert unchanged == first_row

    detail = await service.get_function("hello", include_versions=True)
    assert detail is not None
    assert detail["current_version"]["version"] == 2
    assert [version["version"] for version in detail["versions"]] == [1, 2]
    assert detail["versions"][0]["timeout_seconds"] == 300
    assert detail["versions"][1]["timeout_seconds"] == 900
    assert "secret-value" not in json.dumps(detail)


async def test_public_view_exposes_image_reference_and_digest_flag(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    result = await service.publish_function(
        "pinned", make_request(runtime="image", code=None, image=IMAGE)
    )
    version = result["version"]
    assert version["runtime"] == "image"
    assert version["image"] == IMAGE
    assert version["sha256"] == hashlib.sha256(IMAGE.encode()).hexdigest()
    assert version["image_digest_pinned"] is True

    tagged = await service.publish_function(
        "tagged", make_request(runtime="image", code=None, image="ghcr.io/acme/image:latest")
    )
    assert tagged["version"]["image_digest_pinned"] is False
    assert tagged["version"]["image"] == "ghcr.io/acme/image:latest"


async def test_stateful_fields_are_persisted_and_public(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    result = await service.publish_function(
        "counter",
        make_request(stateful=True, state_domain="local", public_invoke=True, description="counts"),
    )
    version = result["version"]
    assert version["stateful"] is True
    assert version["state_domain"] == "local"
    assert version["max_concurrency"] == 1
    assert version["public_invoke"] is True
    row = await db.fetchone("SELECT * FROM function_versions WHERE function_id = 1")
    assert row is not None
    assert row["stateful"] == 1
    assert row["state_domain"] == "local"
    assert json.loads(row["env_json"]) == {}


async def test_invalid_function_name_is_rejected_without_writing(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    with pytest.raises(InvalidError) as error:
        await service.publish_function("Bad_Name", make_request())
    assert error.value.status_code == 422
    assert await db.fetchone("SELECT COUNT(*) AS n FROM functions") == {"n": 0}


async def test_get_function_unknown_returns_none(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    assert await service.get_function("missing") is None
    assert await service.list_functions() == []


async def test_list_functions_sorted_without_versions(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await service.publish_function("zeta", make_request())
    await service.publish_function("alpha", make_request())
    await service.publish_function("alpha", make_request(code=CODE_V2))
    functions = await service.list_functions()
    assert [item["name"] for item in functions] == ["alpha", "zeta"]
    alpha = functions[0]
    assert alpha["current_version"]["version"] == 2
    assert "versions" not in alpha


async def test_delete_unknown_function_raises_not_found(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    with pytest.raises(NotFoundError):
        await service.delete_function("missing")


async def test_delete_blocks_active_invocations_then_cascades(db, tmp_path):
    clock = Clock()
    service = RimeService(db, build_settings(tmp_path), clock=clock)
    published = await service.publish_function("hello", make_request())
    function = await db.fetchone("SELECT id FROM functions WHERE name = ?", ("hello",))
    version = await db.fetchone(
        "SELECT id FROM function_versions WHERE function_id = ?", (function["id"],)
    )
    await db.execute(
        "INSERT INTO invocations(id, function_id, version_id, status, payload_json, attempts, "
        "max_attempts, queued_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, 3, ?, ?, ?)",
        ("inv_active", function["id"], version["id"], "running", "{}", 1.0, 1.0, 1.0),
    )
    with pytest.raises(ConflictError) as error:
        await service.delete_function("hello")
    assert error.value.status_code == 409
    assert await db.fetchone("SELECT COUNT(*) AS n FROM functions") == {"n": 1}

    await db.execute("UPDATE invocations SET status = 'succeeded' WHERE id = ?", ("inv_active",))
    await service.delete_function("hello")
    assert published["version"]["version"] == 1
    assert await db.fetchone("SELECT COUNT(*) AS n FROM functions") == {"n": 0}
    assert await db.fetchone("SELECT COUNT(*) AS n FROM function_versions") == {"n": 0}
    assert await db.fetchone("SELECT COUNT(*) AS n FROM invocations") == {"n": 0}
