from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, NoReturn

import httpx
import typer

TERMINAL_STATUSES = {"succeeded", "failed", "timed_out"}

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Rime CLI: deploy and invoke serverless functions.",
)


def _make_client(url: str, token: str) -> httpx.Client:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.Client(base_url=url.rstrip("/"), headers=headers, timeout=60.0)


def _fail(response: httpx.Response) -> NoReturn:
    detail: Any
    try:
        body = response.json()
    except ValueError:
        detail = response.text[:1000]
    else:
        if isinstance(body, dict):
            detail = body.get("detail", body.get("code", body))
        else:
            detail = body
    if isinstance(detail, (dict, list)):
        detail = json.dumps(detail, ensure_ascii=False)
    typer.echo(f"error {response.status_code}: {detail}", err=True)
    raise typer.Exit(1)


def _fail_message(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(2)


def _context_values(ctx: typer.Context) -> tuple[str, str]:
    if ctx.obj is None:
        return "http://127.0.0.1:8000", ""
    return str(ctx.obj.get("url") or "http://127.0.0.1:8000"), str(ctx.obj.get("token") or "")


def _parse_env(values: list[str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in values or []:
        if "=" not in item:
            _fail_message(f"--env must be KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        if not key:
            _fail_message(f"--env key must not be empty in {item!r}")
        result[key] = value
    return result


def _parse_event(event: str, event_file: Path | None) -> Any:
    if event_file is not None:
        try:
            raw = event_file.read_text(encoding="utf-8")
        except OSError as exc:
            _fail_message(f"could not read event file: {exc}")
    else:
        raw = event
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        _fail_message(f"event must be valid JSON: {exc.msg}")


@app.callback()
def main_callback(
    ctx: typer.Context,
    url: str | None = typer.Option(
        None, "--url", envvar="RIME_URL", help="Controller URL [default: http://127.0.0.1:8000]"
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        envvar="RIME_ADMIN_TOKEN",
        help="Admin bearer token (prefer the RIME_ADMIN_TOKEN environment variable)",
    ),
) -> None:
    ctx.obj = {"url": url or "http://127.0.0.1:8000", "token": token or ""}


@app.command("deploy")
def deploy_command(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Function name"),
    code: Path | None = typer.Option(
        None, "--code", "-c", exists=True, dir_okay=False, readable=True, help="Python handler file"
    ),
    image: str | None = typer.Option(None, "--image", help="OCI image reference"),
    description: str = typer.Option("", "--description"),
    timeout: float = typer.Option(300.0, "--timeout", help="Invocation timeout in seconds"),
    idle_ttl: float = typer.Option(300.0, "--idle-ttl", help="Idle seconds before scale-to-zero"),
    memory: int = typer.Option(256, "--memory", help="Memory limit in MB"),
    cpu: float = typer.Option(0.5, "--cpu", help="CPU limit in cores"),
    max_concurrency: int | None = typer.Option(None, "--max-concurrency"),
    gpu: int = typer.Option(0, "--gpu", help="GPUs required"),
    stateful: bool = typer.Option(False, "--stateful"),
    state_domain: str | None = typer.Option(None, "--state-domain"),
    public_invoke: bool = typer.Option(False, "--public-invoke"),
    env: list[str] | None = typer.Option(None, "--env", help="KEY=VALUE; repeatable"),
) -> None:
    """Publish a new immutable version of a function."""
    if (code is None) == (image is None):
        raise typer.BadParameter("pass exactly one of --code or --image")
    payload: dict[str, Any] = {
        "description": description,
        "timeout_seconds": timeout,
        "idle_ttl_seconds": idle_ttl,
        "memory_mb": memory,
        "cpu": cpu,
        "gpu": gpu,
        "stateful": stateful,
        "public_invoke": public_invoke,
        "env": _parse_env(env),
    }
    if code is not None:
        try:
            payload["code"] = code.read_text(encoding="utf-8")
        except OSError as exc:
            _fail_message(f"could not read code file: {exc}")
        payload["runtime"] = "python"
    else:
        payload["runtime"] = "image"
        payload["image"] = image
    if max_concurrency is not None:
        payload["max_concurrency"] = max_concurrency
    if state_domain is not None:
        payload["state_domain"] = state_domain

    url, token = _context_values(ctx)
    with _make_client(url, token) as client:
        response = client.put(f"/v1/functions/{name}", json=payload)
        if response.status_code >= 400:
            _fail(response)
        try:
            result = response.json()
            version = result["version"]["version"]
            runtime = result["version"]["runtime"]
        except (ValueError, KeyError, TypeError):
            typer.echo(f"deployed {name}")
            return
        typer.echo(f"deployed {name} v{version} ({runtime})")


@app.command("invoke")
def invoke_command(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Function name"),
    event: str = typer.Option("{}", "--event", "-e", help="JSON event payload"),
    event_file: Path | None = typer.Option(
        None, "--file", exists=True, dir_okay=False, readable=True, help="JSON event file"
    ),
    async_mode: bool = typer.Option(
        False, "--async", help="Return immediately with an invocation id"
    ),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
    wait: float = typer.Option(30.0, "--wait", help="Seconds to wait for a synchronous result"),
) -> None:
    """Invoke a function synchronously or asynchronously."""
    payload = _parse_event(event, event_file)
    headers: dict[str, str] = {}
    if async_mode:
        headers["X-Rime-Async"] = "true"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    url, token = _context_values(ctx)
    with _make_client(url, token) as client:
        response = client.post(f"/v1/functions/{name}/invoke", json=payload, headers=headers)
        if response.status_code >= 400:
            _fail(response)
        try:
            body: dict[str, Any] = response.json()
        except ValueError:
            _fail_message("controller returned invalid JSON")
        if body.get("status") in TERMINAL_STATUSES or async_mode:
            typer.echo(json.dumps(body, indent=2, ensure_ascii=False))
            if body.get("status") in {"failed", "timed_out"}:
                raise typer.Exit(1)
            return
        invocation_id = body.get("id")
        deadline = time.monotonic() + max(wait, 0.0)
        while body.get("status") not in TERMINAL_STATUSES and isinstance(invocation_id, str):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
            poll = client.get(f"/v1/invocations/{invocation_id}")
            if poll.status_code >= 400:
                _fail(poll)
            try:
                body = poll.json()
            except ValueError:
                _fail_message("controller returned invalid JSON")
        typer.echo(json.dumps(body, indent=2, ensure_ascii=False))
        if body.get("status") in {"failed", "timed_out"}:
            raise typer.Exit(1)


@app.command("logs")
def logs_command(
    ctx: typer.Context,
    invocation_id: str = typer.Argument(..., help="Invocation ID"),
    follow: bool = typer.Option(False, "--follow", "-f", help="Keep streaming until terminal"),
    interval: float = typer.Option(0.5, "--interval", help="Follow polling interval in seconds"),
) -> None:
    """Print invocation logs."""
    url, token = _context_values(ctx)
    logs_path = f"/v1/invocations/{invocation_id}/logs"
    detail_path = f"/v1/invocations/{invocation_id}"
    seen: set[int] = set()
    with _make_client(url, token) as client:
        while True:
            response = client.get(logs_path)
            if response.status_code >= 400:
                _fail(response)
            try:
                items = response.json().get("items", [])
            except (ValueError, AttributeError):
                _fail_message("controller returned invalid JSON")
            for item in items:
                entry_id = item.get("id")
                if entry_id in seen:
                    continue
                seen.add(entry_id)
                typer.echo(f"[{item.get('stream', 'stdout')}] {item.get('line', '')}")
            if not follow:
                return
            detail = client.get(detail_path)
            if detail.status_code >= 400:
                _fail(detail)
            try:
                status = detail.json().get("status")
            except (ValueError, AttributeError):
                _fail_message("controller returned invalid JSON")
            if status in TERMINAL_STATUSES:
                final = client.get(logs_path)
                if final.status_code >= 400:
                    _fail(final)
                for item in final.json().get("items", []):
                    entry_id = item.get("id")
                    if entry_id in seen:
                        continue
                    seen.add(entry_id)
                    typer.echo(f"[{item.get('stream', 'stdout')}] {item.get('line', '')}")
                return
            time.sleep(interval)


@app.command("workers")
def workers_command(ctx: typer.Context) -> None:
    """List registered workers."""
    url, token = _context_values(ctx)
    with _make_client(url, token) as client:
        response = client.get("/v1/workers")
        if response.status_code >= 400:
            _fail(response)
        try:
            typer.echo(json.dumps(response.json(), indent=2, ensure_ascii=False))
        except ValueError:
            _fail_message("controller returned invalid JSON")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
