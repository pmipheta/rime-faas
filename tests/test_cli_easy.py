import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from rime_faas import __version__
from rime_faas import cli as cli_module
from rime_faas.cli import app
from rime_faas.local import LocalStack, LocalStackError
from tests.api_helpers import ADMIN_TOKEN, CODE

runner = CliRunner()
ENV = {"RIME_URL": "http://cli.test", "RIME_ADMIN_TOKEN": ADMIN_TOKEN}
ORIGINAL_READ_PROJECT_ENV = cli_module._read_project_env


def enable_real_project_env(monkeypatch):
    monkeypatch.setattr("rime_faas.cli._read_project_env", ORIGINAL_READ_PROJECT_ENV)


@pytest.fixture(autouse=True)
def _clear_rime_env(monkeypatch):
    for key in ("RIME_URL", "RIME_ADMIN_TOKEN", "RIME_PORT"):
        monkeypatch.delenv(key, raising=False)
    # Keep tests independent of an ambient .env in the developer's checkout.
    monkeypatch.setattr("rime_faas.cli._read_project_env", lambda start=None: {})
    monkeypatch.setattr("rime_faas.cli.resolve_project_root", lambda: None)


def install(monkeypatch, responder):
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responder(request)

    def make_client(url: str, token: str) -> httpx.Client:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.Client(
            transport=httpx.MockTransport(handle),
            base_url=url.rstrip("/"),
            headers=headers,
        )

    monkeypatch.setattr("rime_faas.cli._make_client", make_client)
    return requests


FUNCTIONS = [
    {
        "name": "markdown",
        "description": "",
        "current_version": {
            "version": 2,
            "runtime": "python",
            "public_invoke": True,
            "stateful": False,
        },
    },
    {
        "name": "short-links",
        "description": "",
        "current_version": {
            "version": 1,
            "runtime": "image",
            "public_invoke": False,
            "stateful": True,
        },
    },
]

SCHEDULE = {
    "id": "sch_1",
    "function": "site-health",
    "cron": "*/5 * * * *",
    "payload": {},
    "enabled": True,
    "next_run_at": "2026-12-28T10:00:00Z",
    "last_run_at": None,
    "last_invocation_id": None,
}


def make_checkout(root: Path) -> Path:
    (root / "docker").mkdir(parents=True, exist_ok=True)
    (root / "docker" / "runtime-python.Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    return root


def test_cli_uses_project_dotenv_and_compose_port_from_subdirectory(tmp_path, monkeypatch):
    enable_real_project_env(monkeypatch)
    (tmp_path / ".env").write_text(
        "RIME_ADMIN_TOKEN=dotenv-admin\nRIME_PORT=17001\n", encoding="utf-8"
    )
    nested = tmp_path / "examples" / "hello"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)

    def responder(request):
        assert request.headers["authorization"] == "Bearer dotenv-admin"
        return httpx.Response(200, json=[])

    requests = install(monkeypatch, responder)
    result = runner.invoke(app, ["functions"])
    assert result.exit_code == 0, result.output
    assert str(requests[0].url) == "http://127.0.0.1:17001/v1/functions"


def test_cli_defaults_to_16000_without_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    requests = install(monkeypatch, lambda request: httpx.Response(200, json=[]))
    result = runner.invoke(app, ["functions"])
    assert result.exit_code == 0, result.output
    assert str(requests[0].url) == "http://127.0.0.1:16000/v1/functions"


def test_cli_falls_back_to_editable_checkout_dotenv_outside_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("RIME_ADMIN_TOKEN=repo-admin\nRIME_PORT=17005\n", encoding="utf-8")
    project = tmp_path / "my-function"
    project.mkdir()
    monkeypatch.chdir(project)
    enable_real_project_env(monkeypatch)
    monkeypatch.setattr("rime_faas.cli._ancestor_env_values", lambda start=None: {})
    monkeypatch.setattr("rime_faas.cli.resolve_project_root", lambda: repo)

    requests = install(monkeypatch, lambda request: httpx.Response(200, json=[]))
    result = runner.invoke(app, ["functions"])
    assert result.exit_code == 0, result.output
    assert requests[0].headers["authorization"] == "Bearer repo-admin"
    assert str(requests[0].url) == "http://127.0.0.1:17005/v1/functions"


def test_env_and_flags_override_dotenv(tmp_path, monkeypatch):
    enable_real_project_env(monkeypatch)
    (tmp_path / ".env").write_text(
        "RIME_ADMIN_TOKEN=dotenv-token\nRIME_URL=http://dotenv.test\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    seen = []

    def responder(request):
        seen.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json=[])

    install(monkeypatch, responder)
    env_result = runner.invoke(
        app,
        ["functions"],
        env={"RIME_ADMIN_TOKEN": "env-token", "RIME_URL": "http://env.test"},
    )
    assert env_result.exit_code == 0, env_result.output
    flag_result = runner.invoke(
        app,
        ["--url", "http://flag.test", "--token", "flag-token", "functions"],
        env={"RIME_ADMIN_TOKEN": "env-token", "RIME_URL": "http://env.test"},
    )
    assert flag_result.exit_code == 0, flag_result.output
    assert seen == [
        ("http://env.test/v1/functions", "Bearer env-token"),
        ("http://flag.test/v1/functions", "Bearer flag-token"),
    ]


def test_connection_error_is_actionable_not_a_traceback(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def handle(request):
        raise httpx.ConnectError("connection refused", request=request)

    def make_client(url, token):
        return httpx.Client(transport=httpx.MockTransport(handle), base_url=url)

    monkeypatch.setattr("rime_faas.cli._make_client", make_client)
    result = runner.invoke(app, ["functions"], env={"RIME_URL": "http://127.0.0.1:16999"})
    assert result.exit_code == 2, result.output
    assert "could not reach Rime at http://127.0.0.1:16999" in result.output
    assert "rime up" in result.output
    assert "Traceback" not in result.output


def test_deploy_defaults_to_handler_py_and_prints_next_steps(tmp_path, monkeypatch):
    (tmp_path / "handler.py").write_text(CODE, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    def responder(request):
        assert request.method == "PUT"
        assert json.loads(request.content)["code"] == CODE
        return httpx.Response(
            201,
            json={"function": {"name": "hello"}, "version": {"version": 1, "runtime": "python"}},
        )

    requests = install(monkeypatch, responder)
    result = runner.invoke(app, ["deploy", "hello"], env=ENV)
    assert result.exit_code == 0, result.output
    assert "deployed hello v1 (python)" in result.output
    assert "rime invoke hello" in result.output
    assert "http://cli.test/v1/functions/hello/invoke" in result.output
    assert len(requests) == 1


def test_deploy_python_strips_utf8_bom_from_handler_file(tmp_path, monkeypatch):
    (tmp_path / "handler.py").write_text("\ufeff" + CODE, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    seen = {}

    def responder(request):
        seen["code"] = json.loads(request.content)["code"]
        return httpx.Response(
            201,
            json={"function": {"name": "hello"}, "version": {"version": 1, "runtime": "python"}},
        )

    install(monkeypatch, responder)
    result = runner.invoke(app, ["deploy", "hello"], env=ENV)
    assert result.exit_code == 0, result.output
    assert seen["code"] == CODE


def test_deploy_public_prints_public_invoke_note(tmp_path, monkeypatch):
    (tmp_path / "handler.py").write_text(CODE, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    install(
        monkeypatch,
        lambda request: httpx.Response(
            201,
            json={"function": {"name": "hello"}, "version": {"version": 1, "runtime": "python"}},
        ),
    )
    result = runner.invoke(app, ["deploy", "hello", "--public-invoke"], env=ENV)
    assert result.exit_code == 0, result.output
    assert "public" in result.output.lower()
    assert "no token" in result.output.lower()


def test_deploy_without_source_explains_handler_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    requests = install(monkeypatch, lambda request: httpx.Response(201, json={}))
    result = runner.invoke(app, ["deploy", "hello"], env=ENV)
    assert result.exit_code != 0, result.output
    assert "handler.py" in result.output
    assert "--code" in result.output
    assert "--image" in result.output
    assert requests == []


def test_functions_table_and_json(monkeypatch):
    install(monkeypatch, lambda request: httpx.Response(200, json=FUNCTIONS))
    table = runner.invoke(app, ["functions"], env=ENV)
    assert table.exit_code == 0, table.output
    for expected in ("NAME", "VERSION", "RUNTIME", "PUBLIC", "STATEFUL", "markdown", "python"):
        assert expected in table.output
    assert "yes" in table.output and "no" in table.output
    as_json = runner.invoke(app, ["functions", "--json"], env=ENV)
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.output) == FUNCTIONS


def test_functions_empty_message(monkeypatch):
    install(monkeypatch, lambda request: httpx.Response(200, json=[]))
    result = runner.invoke(app, ["functions"], env=ENV)
    assert result.exit_code == 0, result.output
    assert "No functions deployed yet" in result.output
    assert "rime deploy" in result.output


def test_delete_requires_yes_and_deletes(monkeypatch):
    def responder(request):
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "unexpected"})

    requests = install(monkeypatch, responder)
    refused = runner.invoke(app, ["delete", "hello"], env=ENV)
    assert refused.exit_code != 0, refused.output
    assert "--yes" in refused.output
    assert requests == []
    ok = runner.invoke(app, ["delete", "hello", "--yes"], env=ENV)
    assert ok.exit_code == 0, ok.output
    assert requests[-1].method == "DELETE"
    assert requests[-1].url.path == "/v1/functions/hello"
    assert "deleted hello" in ok.output


def test_schedules_list_table_and_json(monkeypatch):
    install(monkeypatch, lambda request: httpx.Response(200, json={"items": [SCHEDULE]}))
    table = runner.invoke(app, ["schedules"], env=ENV)
    assert table.exit_code == 0, table.output
    for expected in ("sch_1", "site-health", "*/5 * * * *", "yes"):
        assert expected in table.output
    as_json = runner.invoke(app, ["schedules", "--json"], env=ENV)
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.output) == {"items": [SCHEDULE]}


def test_schedules_empty_message(monkeypatch):
    install(monkeypatch, lambda request: httpx.Response(200, json={"items": []}))
    result = runner.invoke(app, ["schedules"], env=ENV)
    assert result.exit_code == 0, result.output
    assert "No schedules" in result.output
    assert "rime schedule" in result.output


def test_schedule_create_enabled_disabled_and_bad_event(monkeypatch):
    seen = []

    def responder(request):
        if request.method == "POST" and request.url.path == "/v1/schedules":
            seen.append(json.loads(request.content))
            return httpx.Response(201, json=SCHEDULE)
        return httpx.Response(404, json={"detail": "unexpected"})

    install(monkeypatch, responder)
    ok = runner.invoke(
        app,
        ["schedule", "site-health", "--cron", "*/5 * * * *", "--event", '{"target":"rime"}'],
        env=ENV,
    )
    assert ok.exit_code == 0, ok.output
    disabled = runner.invoke(
        app, ["schedule", "site-health", "--cron", "*/5 * * * *", "--disabled"], env=ENV
    )
    assert disabled.exit_code == 0, disabled.output
    assert seen == [
        {
            "function": "site-health",
            "cron": "*/5 * * * *",
            "payload": {"target": "rime"},
            "enabled": True,
        },
        {
            "function": "site-health",
            "cron": "*/5 * * * *",
            "payload": {},
            "enabled": False,
        },
    ]
    assert "sch_1" in ok.output
    bad = runner.invoke(
        app, ["schedule", "site-health", "--cron", "*/5 * * * *", "--event", "{bad"], env=ENV
    )
    assert bad.exit_code != 0, bad.output
    assert len(seen) == 2


def test_schedule_accepts_payload_file(tmp_path, monkeypatch):
    payload_file = tmp_path / "event.json"
    payload_file.write_text('\ufeff{"text": "hi"}', encoding="utf-8")
    seen = []

    def responder(request):
        seen.append(json.loads(request.content))
        return httpx.Response(201, json=SCHEDULE)

    install(monkeypatch, responder)
    result = runner.invoke(
        app,
        ["schedule", "markdown", "--cron", "0 9 * * *", "--file", str(payload_file)],
        env=ENV,
    )
    assert result.exit_code == 0, result.output
    assert seen == [
        {
            "function": "markdown",
            "cron": "0 9 * * *",
            "payload": {"text": "hi"},
            "enabled": True,
        }
    ]


def test_unschedule_requires_yes_and_deletes(monkeypatch):
    requests = install(monkeypatch, lambda request: httpx.Response(204))
    refused = runner.invoke(app, ["unschedule", "sch_1"], env=ENV)
    assert refused.exit_code != 0, refused.output
    assert "--yes" in refused.output
    assert requests == []
    ok = runner.invoke(app, ["unschedule", "sch_1", "--yes"], env=ENV)
    assert ok.exit_code == 0, ok.output
    assert requests[-1].method == "DELETE"
    assert requests[-1].url.path == "/v1/schedules/sch_1"


def test_doctor_reports_health_token_workers_and_functions(monkeypatch):
    def responder(request):
        path = request.url.path
        if path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/v1/system":
            return httpx.Response(
                200,
                json={
                    "name": "Rime",
                    "version": "0.1.0",
                    "admin_enabled": True,
                    "public_read": True,
                },
            )
        if path == "/v1/auth":
            return httpx.Response(200, json={"admin": True, "admin_enabled": True})
        if path == "/v1/workers":
            return httpx.Response(
                200, json={"items": [{"id": "w1", "online": True}, {"id": "w2", "online": False}]}
            )
        if path == "/v1/functions":
            return httpx.Response(200, json=FUNCTIONS)
        return httpx.Response(404, json={"detail": "unexpected"})

    install(monkeypatch, responder)
    result = runner.invoke(app, ["doctor"], env=ENV)
    assert result.exit_code == 0, result.output
    assert "Rime 0.1.0" in result.output
    assert "admin access" in result.output
    assert "1 online / 2 registered" in result.output
    assert "2 deployed" in result.output


def test_doctor_without_token_and_without_online_workers(monkeypatch):
    def responder(request):
        path = request.url.path
        if path == "/healthz":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/v1/system":
            return httpx.Response(200, json={"name": "Rime", "version": "0.1.0"})
        if path == "/v1/auth":
            return httpx.Response(200, json={"admin": False, "admin_enabled": True})
        if path == "/v1/workers":
            return httpx.Response(200, json={"items": [{"id": "w1", "online": False}]})
        if path == "/v1/functions":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"detail": "unexpected"})

    install(monkeypatch, responder)
    result = runner.invoke(app, ["doctor"], env={"RIME_URL": "http://cli.test"})
    assert result.exit_code == 0, result.output
    assert "no admin token" in result.output.lower()
    assert "0 online / 1 registered" in result.output
    assert "no worker is online" in result.output.lower()


def test_version_command():
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0, result.output
    assert __version__ in result.output


def test_up_command_bootstraps_and_prints_guidance(tmp_path, monkeypatch):
    root = make_checkout(tmp_path)
    calls = []

    def fake_up(project_root, **kwargs):
        calls.append((project_root, kwargs))
        return LocalStack(
            project_root=project_root,
            url="http://127.0.0.1:16000",
            port=16000,
            env_changed=True,
        )

    monkeypatch.setattr("rime_faas.cli.up_local_stack", fake_up)
    result = runner.invoke(app, ["up", "--dir", str(root), "--no-build"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0][0] == root.resolve()
    assert calls[0][1]["build"] is False
    assert "http://127.0.0.1:16000" in result.output
    assert "/ui/" in result.output
    assert "rime deploy hello" in result.output
    assert "rime invoke hello" in result.output
    assert "generated" in result.output


def test_up_command_reports_stack_error(tmp_path, monkeypatch):
    root = make_checkout(tmp_path)

    def fake_up(project_root, **kwargs):
        raise LocalStackError("Docker is not available. Start Docker Desktop and try again.")

    monkeypatch.setattr("rime_faas.cli.up_local_stack", fake_up)
    result = runner.invoke(app, ["up", "--dir", str(root)])
    assert result.exit_code == 2, result.output
    assert "Docker is not available" in result.output


def test_up_outside_checkout_explains_dir_option(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("rime_faas.cli.resolve_project_root", lambda: None)
    result = runner.invoke(app, ["up"])
    assert result.exit_code == 2, result.output
    assert "--dir" in result.output
    assert "checkout" in result.output.lower()


def test_down_command_stops_with_volumes(tmp_path, monkeypatch):
    root = make_checkout(tmp_path)
    calls = []

    def fake_down(project_root, **kwargs):
        calls.append((project_root, kwargs))

    monkeypatch.setattr("rime_faas.cli.down_local_stack", fake_down)
    result = runner.invoke(app, ["down", "--dir", str(root), "--volumes"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0][0] == root.resolve()
    assert calls[0][1]["volumes"] is True
    assert "stopped" in result.output.lower()
