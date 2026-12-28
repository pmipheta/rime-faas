from rime_faas.models import validate_python_source
from rime_faas.seed import (
    DEMO_COUNTER_CODE,
    DEMO_HELLO_CODE,
    DEMO_SLOW_CODE,
    seed_demo_functions,
)
from rime_faas.service import RimeService
from tests.api_helpers import running_app
from tests.conftest import build_settings


async def test_demo_functions_create_three_public_versions(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    changed = await seed_demo_functions(service, "local")
    assert changed == ["hello", "counter", "slow-job"]
    detail = {name: await service.get_function(name) for name in changed}
    for entry in detail.values():
        assert entry is not None
        assert entry["current_version"]["public_invoke"] is True
        assert entry["current_version"]["runtime"] == "python"
        assert entry["current_version"]["memory_mb"] == 128
        assert entry["current_version"]["idle_ttl_seconds"] == 20
        assert entry["current_version"]["version"] == 1
        assert entry["description"]
    counter = detail["counter"]["current_version"]
    assert counter["stateful"] is True
    assert counter["state_domain"] == "local"
    assert counter["max_concurrency"] == 1
    assert detail["slow-job"]["current_version"]["timeout_seconds"] == 30
    assert detail["hello"]["current_version"]["timeout_seconds"] == 10
    assert detail["hello"]["current_version"]["max_concurrency"] == 2


async def test_demo_sources_are_valid_handlers():
    for code in (DEMO_HELLO_CODE, DEMO_COUNTER_CODE, DEMO_SLOW_CODE):
        validate_python_source(code)
        assert "def handler(event, context)" in code


async def test_demo_seed_is_idempotent(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await seed_demo_functions(service, "local")
    assert await seed_demo_functions(service, "local") == []
    assert await db.fetchone("SELECT COUNT(*) AS n FROM functions") == {"n": 3}
    assert await db.fetchone("SELECT COUNT(*) AS n FROM function_versions") == {"n": 3}


async def test_demo_seed_updates_only_counter_when_state_domain_changes(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await seed_demo_functions(service, "local")
    changed = await seed_demo_functions(service, "vps")
    assert changed == ["counter"]
    counter = await service.get_function("counter")
    assert counter["current_version"]["version"] == 2
    assert counter["current_version"]["state_domain"] == "vps"
    hello = await service.get_function("hello")
    assert hello["current_version"]["version"] == 1


async def test_controller_lifespan_seeds_before_serving(tmp_path):
    async with running_app(
        tmp_path,
        RIME_SEED_DEMO="true",
        RIME_DEMO_STATE_DOMAIN="local",
        RIME_PUBLIC_READ="true",
        RIME_ADMIN_DISABLED="true",
        RIME_ADMIN_TOKEN="",
    ) as (client, app):
        response = await client.get("/v1/functions")
        assert response.status_code == 200
        names = [item["name"] for item in response.json()]
        assert names == ["counter", "hello", "slow-job"]
        counter = next(item for item in response.json() if item["name"] == "counter")
        assert counter["current_version"]["stateful"] is True
        assert counter["current_version"]["state_domain"] == "local"
        assert (
            await client.put(
                "/v1/functions/hello",
                json={
                    "runtime": "python",
                    "code": DEMO_HELLO_CODE,
                },
            )
        ).status_code == 403


async def test_seeding_an_admin_enabled_app(tmp_path):
    async with running_app(
        tmp_path,
        RIME_SEED_DEMO="true",
        RIME_DEMO_STATE_DOMAIN="vps",
    ) as (client, app):
        names = [item["name"] for item in (await app.state.service.list_functions())]
        assert names == ["counter", "hello", "slow-job"]
        counter = await app.state.service.get_function("counter")
        assert counter["current_version"]["state_domain"] == "vps"
