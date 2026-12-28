import re
from unittest.mock import patch

import pytest

from rime_faas.models import PublishFunctionRequest, validate_python_source
from rime_faas.seed import (
    DEMO_CRON_CODE,
    DEMO_MARKDOWN_CODE,
    DEMO_SHORT_LINKS_CODE,
    DEMO_SITE_HEALTH_CODE,
    DEMO_SITE_HEALTH_CRON,
    LEGACY_DEMO_CODES,
    seed_demo_functions,
    seed_demo_schedules,
)
from rime_faas.service import RimeService
from tests.api_helpers import running_app
from tests.conftest import build_settings

SAMPLE_MARKDOWN = (
    "# Hello\n\n"
    "- **Bold** and `code`\n"
    "- [Site](https://example.com)\n\n"
    "```\n<script>x</script>\n```\n\n"
    "> quoted\n\n"
    "[bad](javascript:alert(1)) <script>alert(2)</script>"
)


def _run_demo(code: str, event: object, context: dict | None = None) -> object:
    namespace: dict[str, object] = {}
    exec(compile(code, "<demo>", "exec"), namespace)
    handler = namespace["handler"]
    return handler(event, context or {"request_id": "req_test"})


async def test_demo_functions_create_four_public_versions(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    changed = await seed_demo_functions(service, "local")
    assert changed == ["cron-next", "markdown", "short-links", "site-health"]
    detail = {name: await service.get_function(name) for name in changed}
    for entry in detail.values():
        assert entry is not None
        assert entry["current_version"]["public_invoke"] is True
        assert entry["current_version"]["runtime"] == "python"
        assert entry["current_version"]["memory_mb"] == 128
        assert entry["current_version"]["idle_ttl_seconds"] == 20
        assert entry["current_version"]["version"] == 1
        assert entry["description"]
    links = detail["short-links"]["current_version"]
    assert links["stateful"] is True
    assert links["state_domain"] == "local"
    assert links["max_concurrency"] == 1
    for name in ("cron-next", "markdown"):
        assert detail[name]["current_version"]["timeout_seconds"] == 10
        assert detail[name]["current_version"]["max_concurrency"] == 2
    health = detail["site-health"]["current_version"]
    assert health["timeout_seconds"] == 30
    assert health["max_concurrency"] == 2


async def test_demo_sources_are_valid_handlers():
    for code in (
        DEMO_CRON_CODE,
        DEMO_MARKDOWN_CODE,
        DEMO_SHORT_LINKS_CODE,
        DEMO_SITE_HEALTH_CODE,
    ):
        validate_python_source(code)
        assert "def handler(event, context)" in code


async def test_demo_seed_is_idempotent(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await seed_demo_functions(service, "local")
    assert await seed_demo_functions(service, "local") == []
    assert await db.fetchone("SELECT COUNT(*) AS n FROM functions") == {"n": 4}
    assert await db.fetchone("SELECT COUNT(*) AS n FROM function_versions") == {"n": 4}


async def test_demo_seed_updates_only_links_when_state_domain_changes(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await seed_demo_functions(service, "local")
    changed = await seed_demo_functions(service, "vps")
    assert changed == ["short-links"]
    links = await service.get_function("short-links")
    assert links["current_version"]["version"] == 2
    assert links["current_version"]["state_domain"] == "vps"
    cron = await service.get_function("cron-next")
    assert cron["current_version"]["version"] == 1


async def test_seed_retires_only_unmodified_placeholder_demos(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await service.publish_function(
        "hello",
        PublishFunctionRequest(runtime="python", code=LEGACY_DEMO_CODES["hello"]),
    )
    await service.publish_function(
        "slow-job",
        PublishFunctionRequest(runtime="python", code=LEGACY_DEMO_CODES["slow-job"]),
    )
    custom_code = "def handler(event, context):\n    return {'custom': True}\n"
    await service.publish_function(
        "counter", PublishFunctionRequest(runtime="python", code=custom_code)
    )

    assert await seed_demo_functions(service, "local") == [
        "cron-next",
        "markdown",
        "short-links",
        "site-health",
    ]
    assert await service.get_function("hello") is None
    assert await service.get_function("slow-job") is None
    custom = await service.get_function("counter")
    assert custom is not None
    assert custom["current_version"]["version"] == 1
    names = {item["name"] for item in await service.list_functions()}
    assert names == {"counter", "cron-next", "markdown", "short-links", "site-health"}


async def test_demo_seed_ensures_site_health_schedule(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await seed_demo_functions(service, "local")
    assert await seed_demo_schedules(service) == ["site-health"]
    schedules = await service.list_schedules()
    assert len(schedules) == 1
    assert schedules[0]["function"] == "site-health"
    assert schedules[0]["cron"] == DEMO_SITE_HEALTH_CRON
    assert schedules[0]["payload"] == {}
    assert schedules[0]["enabled"] is True
    assert schedules[0]["next_run_at"] is not None
    assert await seed_demo_schedules(service) == []
    assert len(await service.list_schedules()) == 1


async def test_demo_seed_updates_existing_site_health_schedule_to_daily_cron(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await seed_demo_functions(service, "local")
    schedule = await service.create_schedule("site-health", "*/5 * * * *", {})
    await service.replace_schedule(schedule["id"], "*/5 * * * *", {}, enabled=False)

    assert DEMO_SITE_HEALTH_CRON == "0 0 * * *"
    assert await seed_demo_schedules(service) == ["site-health"]

    schedules = await service.list_schedules()
    assert len(schedules) == 1
    assert schedules[0]["cron"] == "0 0 * * *"
    assert schedules[0]["enabled"] is False
    assert schedules[0]["payload"] == {}
    assert await seed_demo_schedules(service) == []


async def test_demo_seed_leaves_custom_site_health_schedules_alone(db, tmp_path):
    service = RimeService(db, build_settings(tmp_path))
    await seed_demo_functions(service, "local")
    await service.create_schedule("site-health", "0 9 * * *", {"custom": True})

    assert await seed_demo_schedules(service) == []

    schedules = await service.list_schedules()
    assert len(schedules) == 1
    assert schedules[0]["cron"] == "0 9 * * *"
    assert schedules[0]["payload"] == {"custom": True}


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
        assert names == ["cron-next", "markdown", "short-links", "site-health"]
        links = next(item for item in response.json() if item["name"] == "short-links")
        assert links["current_version"]["stateful"] is True
        assert links["current_version"]["state_domain"] == "local"
        schedules = await app.state.service.list_schedules()
        assert [item["function"] for item in schedules] == ["site-health"]
        assert (
            await client.put(
                "/v1/functions/cron-next",
                json={
                    "runtime": "python",
                    "code": DEMO_CRON_CODE,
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
        assert names == ["cron-next", "markdown", "short-links", "site-health"]
        links = await app.state.service.get_function("short-links")
        assert links["current_version"]["state_domain"] == "vps"


def test_cron_demo_parses_ranges_names_and_macros():
    result = _run_demo(
        DEMO_CRON_CODE,
        {"expression": "0 9 * * MON-FRI", "count": 3, "from": "2026-01-01T00:00:00Z"},
    )
    assert result["normalized"] == "0 9 * * 1,2,3,4,5"
    assert [run["utc"] for run in result["runs"]] == [
        "2026-01-01T09:00:00Z",
        "2026-01-02T09:00:00Z",
        "2026-01-05T09:00:00Z",
    ]
    assert [run["weekday"] for run in result["runs"]] == ["Thu", "Fri", "Mon"]

    macro = _run_demo(
        DEMO_CRON_CODE,
        {"expression": "@daily", "count": 2, "from": "2026-01-01T12:34:00Z"},
    )
    assert macro["normalized"] == "0 0 * * *"
    assert [run["utc"] for run in macro["runs"]] == [
        "2026-01-02T00:00:00Z",
        "2026-01-03T00:00:00Z",
    ]


def test_cron_demo_uses_or_for_restricted_days_and_validates_inputs():
    result = _run_demo(
        DEMO_CRON_CODE,
        {"expression": "0 0 13 * FRI", "count": 2, "from": "2026-01-01T00:00:00Z"},
    )
    assert [run["utc"] for run in result["runs"]] == [
        "2026-01-02T00:00:00Z",
        "2026-01-09T00:00:00Z",
    ]

    for event in (
        {},
        {"expression": "* * * *"},
        {"expression": "61 * * * *"},
        {"expression": "*/0 * * * *"},
        {"expression": "0 0 * * *", "count": 0},
        {"expression": "0 0 30 2 *"},
    ):
        with pytest.raises(ValueError):
            _run_demo(DEMO_CRON_CODE, event)


def test_markdown_demo_renders_blocks_inline_and_escapes_html():
    result = _run_demo(DEMO_MARKDOWN_CODE, {"text": SAMPLE_MARKDOWN})
    rendered = result["html"]
    assert "<h1>Hello</h1>" in rendered
    assert (
        "<ul><li><strong>Bold</strong> and <code>code</code></li>"
        '<li><a href="https://example.com" target="_blank" '
        'rel="noopener noreferrer">Site</a></li></ul>'
    ) in rendered
    assert "<pre><code>&lt;script&gt;x&lt;/script&gt;</code></pre>" in rendered
    assert "<blockquote><p>quoted</p></blockquote>" in rendered
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in rendered
    assert "<script>" not in rendered
    assert '<a href="javascript:' not in rendered
    assert result["stats"]["characters"] == len(SAMPLE_MARKDOWN)
    assert result["request_id"] == "req_test"

    with pytest.raises(ValueError):
        _run_demo(DEMO_MARKDOWN_CODE, {})
    with pytest.raises(ValueError):
        _run_demo(DEMO_MARKDOWN_CODE, {"text": "x" * 200001})


def test_short_links_demo_persists_creates_resolves_and_lists(tmp_path, monkeypatch):
    monkeypatch.setenv("RIME_SHORT_LINKS_FILE", str(tmp_path / "links.json"))
    created = _run_demo(
        DEMO_SHORT_LINKS_CODE,
        {"action": "create", "url": "https://example.com/docs", "alias": "docs"},
    )
    assert created == {
        "action": "create",
        "code": "docs",
        "url": "https://example.com/docs",
        "created": True,
        "links": 1,
        "request_id": "req_test",
    }
    again = _run_demo(
        DEMO_SHORT_LINKS_CODE,
        {"action": "create", "url": "https://example.com/docs", "alias": "docs"},
    )
    assert again["created"] is False
    assert again["links"] == 1

    generated = _run_demo(DEMO_SHORT_LINKS_CODE, {"url": "https://example.org/an-auto-code"})
    assert generated["action"] == "create"
    assert generated["created"] is True
    assert generated["links"] == 2
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{2,23}", generated["code"])

    resolved = _run_demo(DEMO_SHORT_LINKS_CODE, {"action": "resolve", "code": "docs"})
    assert resolved["found"] is True
    assert resolved["url"] == "https://example.com/docs"
    missing = _run_demo(DEMO_SHORT_LINKS_CODE, {"action": "resolve", "code": "missing"})
    assert missing == {
        "action": "resolve",
        "code": "missing",
        "url": None,
        "found": False,
        "request_id": "req_test",
    }

    listed = _run_demo(DEMO_SHORT_LINKS_CODE, {"action": "list", "limit": 10})
    assert listed["total"] == 2
    assert {item["code"] for item in listed["links"]} == {"docs", generated["code"]}
    assert (tmp_path / "links.json").is_file()

    # A fresh handler execution still sees the durable file contents.
    reopened = _run_demo(DEMO_SHORT_LINKS_CODE, {"action": "resolve", "code": "docs"})
    assert reopened["url"] == "https://example.com/docs"

    for event in (
        {"action": "create", "url": "ftp://example.com"},
        {"action": "create", "url": "not-a-url"},
        {"action": "create", "url": "https://other.example", "alias": "docs"},
        {"action": "resolve", "code": "x"},
        {"action": "list", "limit": 0},
    ):
        with pytest.raises(ValueError):
            _run_demo(DEMO_SHORT_LINKS_CODE, event)


class _FakeCertSocket:
    def getpeercert(self):
        return {"notAfter": "Jan  1 00:00:00 2030 GMT"}


class _FakeHealthResponse:
    status = 200

    def read(self, size):
        return b"ok"


class _FakeHTTPSConnection:
    fail_host = None

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.sock = _FakeCertSocket()

    def connect(self):
        if self.host == self.fail_host:
            raise OSError("unreachable")

    def request(self, *args, **kwargs):
        return None

    def getresponse(self):
        return _FakeHealthResponse()

    def close(self):
        return None


def test_site_health_demo_checks_targets_and_isolates_failures():
    _FakeHTTPSConnection.fail_host = "infra.srv1971066.hstgr.cloud"
    with patch("http.client.HTTPSConnection", _FakeHTTPSConnection):
        result = _run_demo(DEMO_SITE_HEALTH_CODE, {})

    assert result["all_ok"] is False
    assert result["healthy"] == 2
    assert result["total"] == 3
    by_url = {item["url"]: item for item in result["targets"]}
    healthy = by_url["https://rime.srv1971066.hstgr.cloud/"]
    assert healthy["ok"] is True
    assert healthy["status"] == 200
    assert healthy["tls_days_left"] is not None
    failed = by_url["https://infra.srv1971066.hstgr.cloud/"]
    assert failed["ok"] is False
    assert "unreachable" in failed["error"]
