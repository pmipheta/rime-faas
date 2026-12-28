import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rime_faas.function_server import create_app, load_handler


def client_for(handler) -> TestClient:
    return TestClient(create_app(load_handler=lambda: handler))


def test_healthz_is_ok() -> None:
    def handler(event, context):
        return {"ok": True}

    with client_for(handler) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


def test_sync_handler_receives_event_and_context() -> None:
    seen = {}

    def handler(event, context):
        seen["event"] = event
        seen["context"] = context
        return {"echo": event, "request_id": context["request_id"]}

    with client_for(handler) as client:
        response = client.post(
            "/invoke",
            json={"event": {"name": "Rime"}, "context": {"request_id": "inv_123"}},
        )
    assert response.status_code == 200
    assert response.json() == {"result": {"echo": {"name": "Rime"}, "request_id": "inv_123"}}
    assert seen["event"] == {"name": "Rime"}
    assert seen["context"] == {"request_id": "inv_123"}


def test_async_handler_is_awaited() -> None:
    async def handler(event, context):
        return {"async": True, "value": event["value"] + 1}

    with client_for(handler) as client:
        response = client.post("/invoke", json={"event": {"value": 41}, "context": {}})
    assert response.status_code == 200
    assert response.json()["result"] == {"async": True, "value": 42}


def test_handler_exception_returns_500_with_traceback(capsys) -> None:
    def handler(event, context):
        raise ValueError("boom from handler")

    with client_for(handler) as client:
        response = client.post("/invoke", json={"event": {}, "context": {}})
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["type"] == "ValueError"
    assert body["error"]["message"] == "boom from handler"
    assert "ValueError: boom from handler" in body["error"]["traceback"]
    captured = capsys.readouterr()
    assert "boom from handler" in captured.err


def test_async_handler_exception_returns_500() -> None:
    async def handler(event, context):
        raise RuntimeError("async boom")

    with client_for(handler) as client:
        response = client.post("/invoke", json={"event": {}, "context": {}})
    assert response.status_code == 500
    assert response.json()["error"]["type"] == "RuntimeError"
    assert "async boom" in response.json()["error"]["message"]


def test_non_json_result_returns_structured_error() -> None:
    def handler(event, context):
        return object()

    with client_for(handler) as client:
        response = client.post("/invoke", json={"event": {}, "context": {}})
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["type"]
    assert body["error"]["message"]


def test_non_finite_float_result_is_not_emitted() -> None:
    def handler(event, context):
        return {"bad": float("nan")}

    with client_for(handler) as client:
        response = client.post("/invoke", json={"event": {}, "context": {}})
    assert response.status_code == 500
    assert "error" in response.json()


def test_handler_defaults_for_missing_fields() -> None:
    def handler(event, context):
        return {"event": event, "context": context}

    with client_for(handler) as client:
        response = client.post("/invoke", json={"event": [1, 2]})
    assert response.status_code == 200
    assert response.json()["result"] == {"event": [1, 2], "context": {}}


def test_invalid_invoke_request_returns_422() -> None:
    def handler(event, context):
        return {}

    with client_for(handler) as client:
        response = client.post("/invoke", json={"event": {}, "context": "not-an-object"})
    assert response.status_code == 422


def test_load_handler_from_file_and_default_dir(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "handler.py").write_text(
        "def handler(event, context):\n    return {'from_file': True}\n", encoding="utf-8"
    )
    handler = load_handler(tmp_path / "handler.py")
    assert handler({"x": 1}, {}) == {"from_file": True}

    monkeypatch.setenv("RIME_FUNCTION_DIR", str(tmp_path))
    with TestClient(create_app()) as client:
        response = client.post("/invoke", json={"event": {}, "context": {}})
    assert response.status_code == 200
    assert response.json() == {"result": {"from_file": True}}


def test_load_handler_rejects_missing_file_and_missing_callable(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_handler(tmp_path / "missing.py")
    path = tmp_path / "handler.py"
    path.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="handler"):
        load_handler(path)
    path.write_text("handler = 42\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="handler"):
        load_handler(path)


def test_startup_fails_when_handler_raises_during_import(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "handler.py").write_text("raise RuntimeError('bad import')\n", encoding="utf-8")
    monkeypatch.setenv("RIME_FUNCTION_DIR", str(tmp_path))
    with pytest.raises(RuntimeError, match="bad import"):
        with TestClient(create_app()):
            pass


def test_loaded_module_is_isolated_and_cleaned(tmp_path: Path) -> None:
    path = tmp_path / "handler.py"
    path.write_text("def handler(event, context):\n    return 1\n", encoding="utf-8")
    handler = load_handler(path)
    assert handler({}, {}) == 1
    assert Path(handler.__code__.co_filename) == path
    assert "rime_faas_user_handler_" in handler.__module__
    assert handler.__module__ in sys.modules
