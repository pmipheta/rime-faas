from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn

import httpx
import typer

from rime_faas import __version__
from rime_faas.local import (
    DEFAULT_PORT,
    LocalStackError,
    down_local_stack,
    find_project_root,
    parse_dotenv,
    resolve_project_root,
    up_local_stack,
)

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


def _json_body(response: httpx.Response, message: str = "controller returned invalid JSON") -> Any:
    try:
        return response.json()
    except ValueError:
        _fail_message(message)


@contextmanager
def _client(url: str, token: str) -> Iterator[httpx.Client]:
    client = _make_client(url, token)
    try:
        with client:
            yield client
    except httpx.RequestError as exc:
        _fail_message(
            f"could not reach Rime at {url}: {exc}. Is the controller running? "
            "Try 'rime up' for a local stack or set RIME_URL."
        )


def _ancestor_env_values(start: Path | None = None) -> dict[str, str]:
    """Read RIME_* values from the nearest .env at or above the directory."""
    directory = (Path.cwd() if start is None else Path(start)).resolve()
    for candidate in (directory, *directory.parents):
        env_path = candidate / ".env"
        if env_path.is_file():
            try:
                return parse_dotenv(env_path.read_text(encoding="utf-8"))
            except OSError:
                return {}
    return {}


def _read_project_env(start: Path | None = None) -> dict[str, str]:
    values = _ancestor_env_values(start)
    if values:
        return values
    # Outside the checkout, an editable install can still use the checkout's .env.
    root = resolve_project_root()
    if root is not None:
        env_path = root / ".env"
        if env_path.is_file():
            try:
                return parse_dotenv(env_path.read_text(encoding="utf-8"))
            except OSError:
                return {}
    return {}


def _default_url(env_values: dict[str, str]) -> str:
    port = os.environ.get("RIME_PORT") or env_values.get("RIME_PORT") or str(DEFAULT_PORT)
    return f"http://127.0.0.1:{port}"


def _context_values(ctx: typer.Context) -> tuple[str, str]:
    if ctx.obj is None:
        return _default_url({}), ""
    return str(ctx.obj.get("url") or _default_url({})), str(ctx.obj.get("token") or "")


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
            raw = event_file.read_text(encoding="utf-8-sig")
        except OSError as exc:
            _fail_message(f"could not read event file: {exc}")
    else:
        raw = event
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        _fail_message(f"event must be valid JSON: {exc.msg}")


def _format_table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = []
    for row in [headers, *rows]:
        lines.append(
            "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)).rstrip()
        )
    return "\n".join(lines)


def _resolve_checkout(directory: Path | None) -> Path:
    root = find_project_root(directory) if directory is not None else resolve_project_root()
    if root is None:
        _fail_message(
            "could not find a rime-faas checkout (needs docker-compose.yml and "
            "docker/runtime-python.Dockerfile). Run from the checkout or pass --dir <path>."
        )
    return root


@app.callback()
def main_callback(
    ctx: typer.Context,
    url: str | None = typer.Option(
        None, "--url", envvar="RIME_URL", help="Controller URL [default: http://127.0.0.1:16000]"
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        envvar="RIME_ADMIN_TOKEN",
        help="Admin bearer token (prefer the RIME_ADMIN_TOKEN environment variable or .env)",
    ),
) -> None:
    project_env = _read_project_env()
    resolved_url = url or project_env.get("RIME_URL") or _default_url(project_env)
    resolved_token = token or project_env.get("RIME_ADMIN_TOKEN") or ""
    ctx.obj = {"url": resolved_url, "token": resolved_token}


@app.command("up")
def up_command(
    ctx: typer.Context,
    directory: Path | None = typer.Option(
        None,
        "--dir",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="rime-faas checkout directory (default: current directory or editable checkout)",
    ),
    no_build: bool = typer.Option(
        False, "--no-build", help="Skip image builds and start the existing images"
    ),
) -> None:
    """Start the local Rime stack (creates .env tokens, builds images, waits for health)."""
    root = _resolve_checkout(directory)
    try:
        stack = up_local_stack(root, build=not no_build, out=typer.echo)
    except LocalStackError as exc:
        _fail_message(str(exc))
    env_path = stack.project_root / ".env"
    typer.echo("")
    typer.echo(f"Rime is ready at {stack.url}")
    typer.echo(f"  Dashboard: {stack.url}/ui/")
    if stack.env_changed:
        typer.echo(f"  Credentials: generated in {env_path}")
    else:
        typer.echo(f"  Credentials: existing values in {env_path}")
    typer.echo(f"  Sign in with RIME_ADMIN_TOKEN from {env_path.name}")
    typer.echo("Next:")
    typer.echo("  rime deploy hello --code ./handler.py")
    typer.echo('  rime invoke hello --event \'{"name": "Ada"}\'')


@app.command("down")
def down_command(
    ctx: typer.Context,
    directory: Path | None = typer.Option(
        None,
        "--dir",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="rime-faas checkout directory (default: current directory or editable checkout)",
    ),
    volumes: bool = typer.Option(
        False, "--volumes", help="Also delete the data volume (functions, schedules, history)"
    ),
) -> None:
    """Stop the local Rime Docker Compose stack."""
    root = _resolve_checkout(directory)
    try:
        down_local_stack(root, volumes=volumes, out=typer.echo)
    except LocalStackError as exc:
        _fail_message(str(exc))
    typer.echo(
        "Rime local stack stopped." + (" Data volume removed." if volumes else " Data volume kept.")
    )


@app.command("doctor")
def doctor_command(ctx: typer.Context) -> None:
    """Check the controller URL, token, workers and function count."""
    url, token = _context_values(ctx)
    with _client(url, token) as client:
        health = client.get("/healthz")
        if health.status_code >= 400:
            _fail(health)
        system_response = client.get("/v1/system")
        system = _json_body(system_response) if system_response.status_code < 400 else {}
        auth_response = client.get("/v1/auth")
        auth = _json_body(auth_response) if auth_response.status_code < 400 else {}
        workers_response = client.get("/v1/workers")
        workers: list[Any] | None = None
        if workers_response.status_code == 200:
            workers_body = _json_body(workers_response)
            if isinstance(workers_body, dict) and isinstance(workers_body.get("items"), list):
                workers = workers_body["items"]
        functions_response = client.get("/v1/functions")
        functions: list[Any] | None = None
        if functions_response.status_code == 200:
            functions_body = _json_body(functions_response)
            if isinstance(functions_body, list):
                functions = functions_body
    admin = bool(auth.get("admin")) if isinstance(auth, dict) else False
    version = system.get("version", "?") if isinstance(system, dict) else "?"
    typer.echo(f"controller  {url}")
    typer.echo(f"health      ok (Rime {version})")
    if admin:
        typer.echo("token       admin access")
    elif token:
        typer.echo("token       rejected (check RIME_ADMIN_TOKEN or run 'rime up')")
    else:
        typer.echo("token       no admin token set (public functions only)")
    online = 0
    if workers is not None:
        online = sum(1 for worker in workers if isinstance(worker, dict) and worker.get("online"))
        typer.echo(f"workers     {online} online / {len(workers)} registered")
    elif workers_response.status_code in (401, 403):
        typer.echo("workers     hidden (public_read is disabled)")
    else:
        typer.echo("workers     unavailable")
    if functions is not None:
        typer.echo(f"functions   {len(functions)} deployed")
    elif functions_response.status_code in (401, 403):
        typer.echo("functions   hidden (public_read is disabled)")
    else:
        typer.echo("functions   unavailable")
    if token and not admin:
        typer.echo(
            "hint: the admin token was rejected. Run 'rime up' or set RIME_ADMIN_TOKEN "
            "to the token in .env."
        )
    if workers is not None and online == 0:
        typer.echo("hint: no worker is online. Run 'rime up' or 'docker compose up -d worker'.")
    if functions == []:
        typer.echo("hint: no functions deployed yet. Try: rime deploy hello --code ./handler.py")


@app.command("version")
def version_command() -> None:
    """Print the Rime CLI version."""
    typer.echo(f"rime {__version__}")


@app.command("deploy")
def deploy_command(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Function name"),
    code: Path | None = typer.Option(
        None,
        "--code",
        "-c",
        exists=True,
        dir_okay=False,
        readable=True,
        help="Python handler file [default: ./handler.py]",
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
    if code is None and image is None:
        default_code = Path("handler.py")
        if default_code.is_file():
            code = default_code
        else:
            _fail_message(
                "pass --code handler.py or --image <reference> "
                "(no ./handler.py found in the current directory)"
            )
    if code is not None and image is not None:
        _fail_message("pass exactly one of --code or --image")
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
            # utf-8-sig accepts plain UTF-8 and strips a BOM written by Windows editors.
            payload["code"] = code.read_text(encoding="utf-8-sig")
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
    with _client(url, token) as client:
        response = client.put(f"/v1/functions/{name}", json=payload)
        if response.status_code >= 400:
            _fail(response)
        try:
            result = response.json()
            version = result["version"]["version"]
            runtime = result["version"]["runtime"]
        except (ValueError, KeyError, TypeError):
            typer.echo(f"deployed {name}")
        else:
            typer.echo(f"deployed {name} v{version} ({runtime})")
    invoke_url = f"{url.rstrip('/')}/v1/functions/{name}/invoke"
    typer.echo(f"  invoke:  rime invoke {name}")
    typer.echo(f"  url:     POST {invoke_url}")
    if public_invoke:
        typer.echo("  public:  no token required (anonymous calls are rate-limited)")
    else:
        typer.echo(
            "  access:  admin token required; add --public-invoke to allow anonymous HTTP calls"
        )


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
    with _client(url, token) as client:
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
    with _client(url, token) as client:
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


@app.command("functions")
def functions_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the raw JSON response"),
) -> None:
    """List deployed functions."""
    url, token = _context_values(ctx)
    with _client(url, token) as client:
        response = client.get("/v1/functions")
        if response.status_code >= 400:
            _fail(response)
        body = _json_body(response)
    if as_json:
        typer.echo(json.dumps(body, indent=2, ensure_ascii=False))
        return
    items: list[Any] = []
    if isinstance(body, list):
        items = body
    elif isinstance(body, dict) and isinstance(body.get("items"), list):
        items = body["items"]
    if not items:
        typer.echo(
            "No functions deployed yet. Deploy one with: rime deploy hello --code ./handler.py"
        )
        return
    rows: list[list[str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        version = item.get("current_version")
        if not isinstance(version, dict):
            version = {}
        rows.append(
            [
                str(item.get("name", "")),
                str(version.get("version", "?")),
                str(version.get("runtime", "")),
                "yes" if version.get("public_invoke") else "no",
                "yes" if version.get("stateful") else "no",
            ]
        )
    typer.echo(_format_table(["NAME", "VERSION", "RUNTIME", "PUBLIC", "STATEFUL"], rows))


@app.command("delete")
def delete_command(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Function name"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm deletion"),
) -> None:
    """Delete a function and all of its versions."""
    if not yes:
        _fail_message(f"refusing to delete {name!r} without --yes")
    url, token = _context_values(ctx)
    with _client(url, token) as client:
        response = client.delete(f"/v1/functions/{name}")
        if response.status_code >= 400:
            _fail(response)
    typer.echo(f"deleted {name}")


@app.command("schedules")
def schedules_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the raw JSON response"),
) -> None:
    """List cron schedules."""
    url, token = _context_values(ctx)
    with _client(url, token) as client:
        response = client.get("/v1/schedules")
        if response.status_code >= 400:
            _fail(response)
        body = _json_body(response)
    if as_json:
        typer.echo(json.dumps(body, indent=2, ensure_ascii=False))
        return
    items = body.get("items", []) if isinstance(body, dict) else []
    if not isinstance(items, list) or not items:
        typer.echo("No schedules yet. Add one with: rime schedule <function> --cron '*/5 * * * *'")
        return
    rows: list[list[str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rows.append(
            [
                str(item.get("id", "")),
                str(item.get("function", "")),
                str(item.get("cron", "")),
                "yes" if item.get("enabled") else "no",
                str(item.get("next_run_at") or "-"),
            ]
        )
    typer.echo(_format_table(["ID", "FUNCTION", "CRON", "ENABLED", "NEXT RUN (UTC)"], rows))


@app.command("schedule")
def schedule_command(
    ctx: typer.Context,
    function: str = typer.Argument(..., help="Function to run"),
    cron: str = typer.Option(
        ..., "--cron", help='Five-field UTC cron expression, e.g. "*/5 * * * *"'
    ),
    event: str = typer.Option("{}", "--event", "-e", help="JSON payload to send on each run"),
    event_file: Path | None = typer.Option(
        None, "--file", exists=True, dir_okay=False, readable=True, help="JSON payload file"
    ),
    disabled: bool = typer.Option(False, "--disabled", help="Create the schedule paused"),
) -> None:
    """Run a function on a cron schedule (UTC)."""
    payload_value = _parse_event(event, event_file)
    url, token = _context_values(ctx)
    with _client(url, token) as client:
        response = client.post(
            "/v1/schedules",
            json={
                "function": function,
                "cron": cron,
                "payload": payload_value,
                "enabled": not disabled,
            },
        )
        if response.status_code >= 400:
            _fail(response)
        body = _json_body(response)
    schedule_id = body.get("id", "?") if isinstance(body, dict) else "?"
    next_run = body.get("next_run_at") if isinstance(body, dict) else None
    suffix = f"; next run {next_run} UTC" if next_run else "; paused"
    typer.echo(f"scheduled {function} ({schedule_id}) {cron}{suffix}")


@app.command("unschedule")
def unschedule_command(
    ctx: typer.Context,
    schedule_id: str = typer.Argument(..., help="Schedule ID (sch_...)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm removal"),
) -> None:
    """Remove a cron schedule."""
    if not yes:
        _fail_message(f"refusing to remove schedule {schedule_id!r} without --yes")
    url, token = _context_values(ctx)
    with _client(url, token) as client:
        response = client.delete(f"/v1/schedules/{schedule_id}")
        if response.status_code >= 400:
            _fail(response)
    typer.echo(f"removed schedule {schedule_id}")


@app.command("workers")
def workers_command(ctx: typer.Context) -> None:
    """List registered workers."""
    url, token = _context_values(ctx)
    with _client(url, token) as client:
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
