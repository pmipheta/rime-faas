import json
from pathlib import Path

import httpx
from typer.testing import CliRunner

from rime_faas.cli import app
from tests.api_helpers import ADMIN_TOKEN, CODE

runner = CliRunner()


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


def test_deploy_python_reads_file_and_sends_all_options(tmp_path: Path, monkeypatch):
    code_path = tmp_path / "handler.py"
    code_path.write_text(CODE, encoding="utf-8")

    def responder(request):
        assert request.method == "PUT"
        assert request.url.path == "/v1/functions/hello"
        return httpx.Response(
            201,
            json={
                "function": {"name": "hello"},
                "version": {"version": 1, "runtime": "python"},
            },
        )

    requests = install(monkeypatch, responder)
    result = runner.invoke(
        app,
        [
            "deploy",
            "hello",
            "--code",
            str(code_path),
            "--description",
            "great function",
            "--timeout",
            "30",
            "--idle-ttl",
            "20",
            "--memory",
            "128",
            "--cpu",
            "0.25",
            "--max-concurrency",
            "3",
            "--env",
            "A=1",
            "--env",
            "B=two=words",
            "--public-invoke",
        ],
        env={"RIME_URL": "http://cli.test", "RIME_ADMIN_TOKEN": ADMIN_TOKEN},
    )
    assert result.exit_code == 0, result.output
    assert "deployed hello v1 (python)" in result.output
    assert len(requests) == 1
    request = requests[0]
    assert request.headers["authorization"] == f"Bearer {ADMIN_TOKEN}"
    assert str(request.url) == "http://cli.test/v1/functions/hello"
    body = json.loads(request.content)
    assert body["runtime"] == "python"
    assert body["code"] == CODE
    assert "image" not in body
    assert body["description"] == "great function"
    assert body["timeout_seconds"] == 30
    assert body["idle_ttl_seconds"] == 20
    assert body["memory_mb"] == 128
    assert body["cpu"] == 0.25
    assert body["max_concurrency"] == 3
    assert body["public_invoke"] is True
    assert body["env"] == {"A": "1", "B": "two=words"}
    assert body["stateful"] is False
    assert "state_domain" not in body


def test_deploy_image_stateful_and_global_options(tmp_path: Path, monkeypatch):
    def responder(request):
        assert request.url.path == "/v1/functions/image-fn"
        return httpx.Response(
            201,
            json={
                "function": {"name": "image-fn"},
                "version": {"version": 2, "runtime": "image"},
            },
        )

    requests = install(monkeypatch, responder)
    result = runner.invoke(
        app,
        [
            "--url",
            "http://override.test",
            "--token",
            "cli-token",
            "deploy",
            "image-fn",
            "--image",
            "ghcr.io/acme/image:latest",
            "--stateful",
            "--state-domain",
            "local",
            "--gpu",
            "1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert requests[0].headers["authorization"] == "Bearer cli-token"
    assert str(requests[0].url).startswith("http://override.test/")
    body = json.loads(requests[0].content)
    assert body["runtime"] == "image"
    assert body["image"] == "ghcr.io/acme/image:latest"
    assert "code" not in body
    assert body["stateful"] is True
    assert body["state_domain"] == "local"
    assert body["gpu"] == 1


def test_deploy_requires_exactly_one_source(tmp_path: Path, monkeypatch):
    requests = install(monkeypatch, lambda request: httpx.Response(201, json={}))
    code_path = tmp_path / "handler.py"
    code_path.write_text(CODE, encoding="utf-8")
    missing = runner.invoke(app, ["deploy", "hello"])
    both = runner.invoke(
        app,
        ["deploy", "hello", "--code", str(code_path), "--image", "ghcr.io/a/b:latest"],
    )
    assert missing.exit_code != 0
    assert both.exit_code != 0
    assert requests == []


def test_deploy_bad_env_and_server_error(tmp_path: Path, monkeypatch):
    code_path = tmp_path / "handler.py"
    code_path.write_text(CODE, encoding="utf-8")
    requests = install(monkeypatch, lambda request: httpx.Response(201, json={}))
    bad_env = runner.invoke(
        app, ["deploy", "hello", "--code", str(code_path), "--env", "NO_EQUALS"]
    )
    assert bad_env.exit_code != 0
    assert requests == []

    install(
        monkeypatch,
        lambda request: httpx.Response(422, json={"detail": "unknown function"}),
    )
    failed = runner.invoke(app, ["deploy", "hello", "--code", str(code_path)])
    assert failed.exit_code == 1
    assert "error 422" in failed.output
    assert "unknown function" in failed.output


def test_invoke_waits_for_terminal_and_prints_json(monkeypatch):
    state = {"gets": 0}

    def responder(request):
        if request.method == "POST":
            assert request.url.path == "/v1/functions/hello/invoke"
            assert request.headers.get("x-rime-async") is None
            assert request.headers.get("idempotency-key") == "key-1"
            body = json.loads(request.content)
            assert body == {"n": 1}
            return httpx.Response(
                202,
                json={"id": "inv_1", "status": "queued", "urls": {"self": "/v1/invocations/inv_1"}},
            )
        if request.method == "GET" and request.url.path == "/v1/invocations/inv_1":
            state["gets"] += 1
            if state["gets"] == 1:
                return httpx.Response(200, json={"id": "inv_1", "status": "running"})
            return httpx.Response(
                200, json={"id": "inv_1", "status": "succeeded", "result": {"ok": True}}
            )
        return httpx.Response(404, json={"detail": "unexpected"})

    requests = install(monkeypatch, responder)
    monkeypatch.setattr("rime_faas.cli.time.sleep", lambda seconds: None)
    result = runner.invoke(
        app,
        [
            "invoke",
            "hello",
            "--event",
            '{"n": 1}',
            "--idempotency-key",
            "key-1",
            "--wait",
            "2",
        ],
        env={"RIME_URL": "http://cli.test", "RIME_ADMIN_TOKEN": ADMIN_TOKEN},
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["result"] == {"ok": True}
    assert state["gets"] >= 2
    assert len(requests) >= 3


def test_invoke_async_does_not_poll_and_failed_exits_nonzero(monkeypatch):
    def responder(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "inv_2", "status": "queued"})
        return httpx.Response(200, json={"id": "inv_2", "status": "failed", "error": "boom"})

    requests = install(monkeypatch, responder)
    async_result = runner.invoke(
        app,
        ["invoke", "hello", "--event", "{}", "--async"],
        env={"RIME_URL": "http://cli.test", "RIME_ADMIN_TOKEN": ADMIN_TOKEN},
    )
    assert async_result.exit_code == 0, async_result.output
    assert json.loads(async_result.output)["status"] == "queued"
    assert len(requests) == 1
    assert requests[0].headers["x-rime-async"] == "true"

    failed = runner.invoke(
        app,
        ["invoke", "hello", "--event", "{}"],
        env={"RIME_URL": "http://cli.test", "RIME_ADMIN_TOKEN": ADMIN_TOKEN},
    )
    assert failed.exit_code == 1
    assert json.loads(failed.output)["status"] == "failed"


def test_invoke_file_and_bad_event(monkeypatch, tmp_path: Path):
    event_file = tmp_path / "event.json"
    event_file.write_text('{"from_file": true}', encoding="utf-8")

    def responder(request):
        assert request.method == "POST"
        return httpx.Response(202, json={"id": "inv_3", "status": "queued"})

    install(monkeypatch, responder)
    ok = runner.invoke(
        app,
        ["invoke", "hello", "--file", str(event_file), "--async"],
        env={"RIME_ADMIN_TOKEN": ADMIN_TOKEN},
    )
    assert ok.exit_code == 0
    bad = runner.invoke(app, ["invoke", "hello", "--event", "{bad", "--async"])
    assert bad.exit_code != 0


def test_invoke_http_error_is_reported(monkeypatch):
    install(
        monkeypatch,
        lambda request: httpx.Response(
            401, json={"detail": "unauthorized", "code": "unauthorized"}
        ),
    )
    result = runner.invoke(app, ["invoke", "hello", "--event", "{}", "--async"])
    assert result.exit_code == 1
    assert "error 401" in result.output
    assert "unauthorized" in result.output


def test_logs_prints_lines_and_workers_prints_json(monkeypatch):
    def responder(request):
        if request.url.path == "/v1/invocations/inv_1/logs":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": 1, "ts": 1.0, "stream": "stdout", "line": "hello"},
                        {"id": 2, "ts": 2.0, "stream": "stderr", "line": "oops"},
                    ]
                },
            )
        if request.url.path == "/v1/workers":
            return httpx.Response(200, json={"items": [{"id": "worker-a", "online": True}]})
        return httpx.Response(404, json={"detail": "unexpected"})

    install(monkeypatch, responder)
    logs = runner.invoke(app, ["logs", "inv_1"])
    assert logs.exit_code == 0, logs.output
    assert "[stdout] hello" in logs.output
    assert "[stderr] oops" in logs.output
    workers = runner.invoke(app, ["workers"])
    assert workers.exit_code == 0, workers.output
    assert json.loads(workers.output)["items"][0]["id"] == "worker-a"


def test_logs_follow_streams_until_terminal(monkeypatch):
    state = {"log_calls": 0}

    def responder(request):
        if request.url.path == "/v1/invocations/inv_1/logs":
            state["log_calls"] += 1
            items = [{"id": 1, "ts": 1.0, "stream": "stdout", "line": "one"}]
            if state["log_calls"] >= 2:
                items.append({"id": 2, "ts": 2.0, "stream": "stdout", "line": "two"})
            return httpx.Response(200, json={"items": items})
        if request.url.path == "/v1/invocations/inv_1":
            return httpx.Response(200, json={"id": "inv_1", "status": "succeeded"})
        return httpx.Response(404, json={"detail": "unexpected"})

    install(monkeypatch, responder)
    monkeypatch.setattr("rime_faas.cli.time.sleep", lambda seconds: None)
    result = runner.invoke(app, ["logs", "inv_1", "--follow"])
    assert result.exit_code == 0, result.output
    assert "[stdout] one" in result.output
    assert "[stdout] two" in result.output
    assert state["log_calls"] >= 2


def test_logs_error_and_workers_error(monkeypatch):
    install(
        monkeypatch,
        lambda request: httpx.Response(404, json={"detail": "not found", "code": "not_found"}),
    )
    failed = runner.invoke(app, ["logs", "inv_missing"])
    assert failed.exit_code == 1
    assert "not found" in failed.output
    workers = runner.invoke(app, ["workers"])
    assert workers.exit_code == 1
