# Rime easy mode (DX) design

**Date:** 2026-12-28  
**Status:** approved for autonomous build by the project owner, who delegated the design decisions.  
**Scope:** developer experience only. No changes to ledger, leases, scheduling, runtime or auth semantics.

## Intent

A new user should go from a fresh clone to an invoked, durable serverless function in one short path, and an existing user should manage functions, schedules and the local stack from the CLI without hand-exporting variables. The engine is already feature-complete; the friction is in onboarding and the CLI surface.

## What is hard today

- Quickstart requires copying `.env`, generating two tokens by hand, building the runtime image, starting Compose, installing the CLI and exporting `RIME_ADMIN_TOKEN` before the first invoke.
- The CLI default URL is `http://127.0.0.1:8000`, but `docker-compose.yml` publishes port `16000`; every command needs `RIME_URL` set or it fails.
- The CLI can deploy and invoke, but cannot list/delete functions, list/create/remove schedules, or check whether the controller and token are healthy.
- `rime deploy` always requires `--code`, even when a `handler.py` is sitting in the current directory.
- A stopped controller produces a raw `httpx` traceback instead of an actionable message.

## Goals

1. `rime up` bootstraps the local stack from the repository checkout: creates or repairs `.env` with strong distinct tokens, checks Docker, builds the runtime image, runs `docker compose up -d --build`, waits for `/healthz`, and prints the dashboard URL and next commands.
2. The CLI resolves its controller URL and admin token automatically: explicit flags > environment variables > nearest project `.env` > default (`http://127.0.0.1:16000`, or `RIME_PORT`).
3. New commands: `rime down`, `rime doctor`, `rime functions`, `rime delete`, `rime schedules`, `rime schedule`, `rime unschedule`, `rime version`.
4. `rime deploy my-fn` defaults to `./handler.py` when present, and prints the invoke URL and next command.
5. Network errors become one-line messages that say how to fix them.
6. Compose honours `RIME_PORT` so local stacks can move ports without editing files.
7. README quickstart becomes: install, `rime up`, `rime deploy`, `rime invoke`.

## Non-goals

- No engine/API/ledger changes, no new runtime, no HTTP route triggers, no dependency bundling, no UI deploy form, no hosted login/accounts.
- `rime up` still requires Docker Desktop / Docker Engine with Compose v2, matching the existing local stack. A controller-only command for machines without Docker is out of scope.
- No automatic mutation of an existing valid `.env` besides replacing missing/placeholder/duplicate tokens.

## Approaches considered

1. **Shell script / Makefile wrapper** (`make up`). Fast to write, but Windows and POSIX need separate scripts and it bypasses the installed CLI. Rejected.
2. **CLI-native bootstrap and config resolution** (chosen). One cross-platform Python implementation, testable with injected Docker/probe/clock fakes, and it improves every later command, not just the first run.
3. **A separate `rime-local` supervisor process** that owns controller, worker and Docker engine without Compose. More moving parts and a second lifecycle model; rejected for v1.

## Design

### `src/rime_faas/local.py`

- `find_project_root(start)` walks upward for a directory containing both `docker-compose.yml` and `docker/runtime-python.Dockerfile`. `resolve_project_root()` tries the current directory first and then the source checkout containing the package (so an editable install works from anywhere).
- `parse_dotenv(text)` is a small parser: comments, blank lines, optional `export `, `KEY=VALUE`, matching single/double quotes. No interpolation and no new dependency.
- `ensure_env_file(root, token_factory=...)` copies `.env.example` when creating a new `.env`; missing, empty, placeholder (`replace-with...`, `changeme`, ...) or equal admin/worker tokens are replaced with `secrets.token_urlsafe(32)`. Other lines and comments are preserved. Returns whether the file was created or changed. Tokens are never printed.
- `up_local_stack(root, runner=..., probe=..., sleep=..., monotonic=..., out=..., build=True, health_timeout=60.0, health_interval=1.0, port=None)` checks `docker --version` and `docker compose version`, optionally builds `rime-runtime-python:local`, runs `docker compose up -d --build` (or `up -d` when `build=False`), then probes `GET {url}/healthz` until healthy or timeout. Errors are `LocalStackError` with the failing command and a recovery hint.
- `down_local_stack(root, runner=..., volumes=False, out=...)` runs `docker compose down` (`--volumes` wipes the ledger volume; off by default).
- The Docker runner is a callable `(args: list[str], cwd: Path) -> int`; production uses `subprocess.run` inheriting stdio so build output is visible. Tests inject a recording fake.

### CLI resolution (`cli.py`)

- Constants: `DEFAULT_PORT = 16000`, `DEFAULT_URL = http://127.0.0.1:16000`.
- `_read_project_env()` finds the nearest `.env` from the current directory upward and parses it with `parse_dotenv`.
- Typer options keep `envvar=` so OS environment wins over `.env`; the callback fills the remaining gaps from `.env` and then defaults. `RIME_ADMIN_TOKEN` comes from flag/env/.env only (never from a committed file).
- `_client(url, token)` wraps `_make_client` (kept as the monkeypatch seam for tests) and converts `httpx.RequestError` into `error: could not reach Rime at <url>... Is it running? Try 'rime up'.` with exit code 2.
- `up` and `down` accept `--dir` to point at a checkout; `up` accepts `--no-build`; `down` accepts `--volumes`.

### Commands

| Command | Behaviour |
|---|---|
| `rime up [--dir] [--no-build]` | Bootstrap local stack and print URL, dashboard, next commands. |
| `rime down [--dir] [--volumes]` | Stop the local stack (keeps data unless `--volumes`). |
| `rime doctor` | Show URL, health/version, token/admin status, online workers, function count, with hints. Fails if the controller is unreachable. |
| `rime deploy NAME [--code FILE \| --image REF]` | Python source defaults to `./handler.py` if no source flag was given; prints invoke command + URL (and public note when `--public-invoke`). |
| `rime invoke NAME ...` | Unchanged output/polling; errors now friendly. |
| `rime functions [--json]` | Table (or JSON) of deployed functions: name, version, runtime, public, stateful. |
| `rime delete NAME --yes` | Deletes a function; refuses without `--yes`. |
| `rime schedules [--json]` | Table (or JSON) of schedules: id, function, cron, enabled, next run. |
| `rime schedule FUNC --cron EXPR [--event JSON] [--disabled]` | Create a UTC cron schedule; prints id and next run. |
| `rime unschedule ID --yes` | Remove a schedule; refuses without `--yes`. |
| `rime logs`, `rime workers`, `rime version` | Existing log/worker commands plus version. |

### Compose / env

- `docker-compose.yml` publishes `127.0.0.1:${RIME_PORT:-16000}:8000`; `.env.example` documents `RIME_PORT=16000`.

## Testing

- Unit tests for dotenv parsing, root discovery, env creation/repair/preservation, command ordering, failed Docker commands, unhealthy timeout and down.
- CLI tests: default URL 16000, `.env` auto-discovery, precedence, friendly network error, default `handler.py`, deploy hints, functions/delete/schedule CRUD, doctor healthy/unhealthy, up/down through injected fakes.
- Full suite + ruff + coverage gate, plus a manual smoke against a locally started controller (no Docker needed) to prove CLI/API integration.

## Honest limits

- Docker is not installed on this machine, so `rime up`'s real container start is verified only through unit tests with injected Docker fakes; the controller/CLI path is verified live against a local uvicorn controller.