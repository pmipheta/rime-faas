# Rime

[![CI/CD](https://github.com/pmipheta/rime-faas/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pmipheta/rime-faas/actions/workflows/ci.yml)
&nbsp;·&nbsp; **Python 3.12** &nbsp;·&nbsp; **FastAPI** &nbsp;·&nbsp; **Docker + Kubernetes** &nbsp;·&nbsp; **MIT**

**Serverless, without the 15-minute leash.** Rime is a distributed, self-hosted FaaS engine for Python handlers and OCI images. It runs functions on demand or on cron schedules, scales containers to zero when idle, keeps durable invocation state through worker deaths, mounts persistent state volumes, and schedules GPU work only onto GPU-capable workers.

### [Open the live control room →](https://rime.srv1971066.hstgr.cloud/ui)

The hosted deployment at `rime.srv1971066.hstgr.cloud` keeps **public read and anonymous invoke for the four seeded public functions** (`cron-next`, `markdown`, `short-links`, `site-health`), and is also **admin-enabled for the project owner**: signing in with the admin token reveals the **admin-only Deploy form** (paste a Python `handler.py` or point at an OCI image, optionally make it public, and publish a new immutable version from the browser). The token is injected into the VPS `.env` from the `RIME_ADMIN_TOKEN` GitHub Actions secret; it is never stored in this repository. Visitors without a token still see public read-only mode. The full capability table is in [docs/admin-capabilities.md](docs/admin-capabilities.md).

Admin-disabled deployments (for example with `RIME_ADMIN_DISABLED=true`) remain supported: they show a read-only demo banner, hide the sign-in control, never render the Deploy form, and reject admin routes. The seeded `site-health` function runs once daily at 00:00 UTC (07:00 Asia/Bangkok) from a durable cron schedule.

![Rime control room](docs/images/control-room.png)

| Live invocation logs | Invocation ledger |
|---|---|
| ![Live invocation logs](docs/images/live-logs.png) | ![Invocation ledger](docs/images/invocation-ledger.png) |
| **Mobile layout** | **Read-only demo banner** |
| ![Rime on mobile](docs/images/control-room-mobile.png) | ![Read-only demo banner](docs/images/control-room-demo-banner.png) |
| **Admin deploy form** | |
| ![Admin deploy form](docs/images/control-room-deploy.png) | |

## What it does

- **Python handlers or OCI images.** Submit a single `handler.py` or reference an image that implements a tiny HTTP contract.
- **Immutable function versions.** Every deploy creates a new version; invocations keep the version that ran them.
- **Durable long-running jobs.** Asynchronous invocations survive a client disconnect and can run far beyond a 15-minute limit; timeouts are configurable up to 24 hours and are one total budget across retries.
- **Scheduled functions.** Durable cron schedules fire functions without an HTTP caller. Schedules are admin-managed, validated before saving, advanced atomically with the invocation they create, and persist across restarts.
- **Scale-to-zero warm pools.** Workers reuse containers for sequential CPU work and reap them after `idle_ttl_seconds`; zero replicas is the normal idle state.
- **Lease-fenced distributed workers.** Pull-model workers claim jobs with tokens, heartbeat independently, and cannot overwrite a result after losing a lease. Deadlines are enforced across retries, heartbeats and late log/completion calls, so expired work cannot be extended back to life. Lost work is retried while budget remains.
- **Persistent state.** Optional `/state` volumes hold data across container removal; functions declare a storage domain so work only goes to workers with the matching volume.
- **GPU-aware scheduling.** GPU capacity is summed across concurrent invocations on a worker and gates both lease eligibility and runtime device/resource requests. GPU-requesting instances are removed after each run rather than held warm.
- **Live logs and result history.** Each invocation streams stdout/stderr and keeps payload, result/error, timing, retries and cold/warm status.
- **Two real runtimes.** Docker for a laptop or single VPS; Kubernetes for in-cluster function Pods. Same control plane, workers and API.
- **Operable by default.** Prometheus metrics, OpenAPI docs, a CLI, health checks, a responsive control-room dashboard and deliberate auth modes.

## Architecture at a glance

```mermaid
flowchart LR
    U["Dashboard / CLI / HTTP callers / cron"] -->|"deploy · invoke"| C["Rime controller<br/>FastAPI · SQLite WAL ledger"]
    C -->|"result · logs · status"| U
    W1["Worker A<br/>warm pool + idle reaper"] -->|"lease · heartbeat · logs · complete"| C
    C -->|"lease grant · job spec"| W1
    W2["Worker B / another machine"] -->|"same HTTP protocol"| C
    W1 -->|"Docker SDK"| F1["Python runtime / OCI containers"]
    W2 -->|"Kubernetes API"| F2["Function Pods + PVCs"]
    C --> UI["Dashboard /ui/ · API docs /docs"]
    C --> M["Prometheus /metrics"]
```

The controller is the only writer to the ledger. Workers pull work over HTTP, have no shared memory with it, and can run on more than one machine. Function containers never see the worker token. Start with the [60-second architecture walkthrough](docs/architecture.md#the-60-second-version), the [full architecture document](docs/architecture.md), and the [interview guide](docs/interview-guide.md); the original [design specification](docs/superpowers/specs/2026-12-28-rime-faas-design.md) is under docs/superpowers.

## Quickstart (one command)

Prerequisites: Docker Desktop / Docker Engine with Compose v2 (Linux containers) and Python 3.11+.

```bash
git clone https://github.com/pmipheta/rime-faas.git
cd rime-faas

python -m venv .venv
source .venv/bin/activate             # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"               # or "pip install -e ." for the CLI alone

rime up
```

`rime up` handles the whole first run: it creates `.env` from [.env.example](.env.example) and fills in strong, different admin/worker tokens if they are missing, placeholders, or identical (an existing valid `.env` is left untouched); checks Docker and Compose v2; builds the Python function runtime image; runs `docker compose up -d --build`; and waits for `/healthz` to answer.

Open **http://127.0.0.1:16000/ui/** and sign in with `RIME_ADMIN_TOKEN` from `.env`. The CLI reads that `.env` automatically, so there is no `export` step. The controller owns the only writer connection and seeds `cron-next`, `markdown`, `short-links`, and `site-health` on startup; the dashboard fills in a matching example payload when you select a function.

Deploy and invoke your first function:

```bash
rime deploy hello --code examples/hello/handler.py --public-invoke
rime invoke hello --file examples/hello/event.json
rime logs <invocation-id> --follow
```

`--file` works in every shell. Inline JSON such as `rime invoke hello --event '{"name":"Ada"}'` works in bash/zsh and PowerShell 7.3+; Windows PowerShell 5.1 strips the inner quotes from native commands, so use `--file` there. Handler and event files may be UTF-8 with or without a BOM (plain UTF-8 is stored).

`rime deploy` prints the function's next command and HTTP URL. With `--public-invoke`, anyone can call it without a token:

```bash
curl -X POST http://127.0.0.1:16000/v1/functions/hello/invoke \
  -H 'Content-Type: application/json' -d '{"name":"Ada"}'
```

For your own function, put `handler.py` in a directory and run `rime deploy <name>` there — `--code` defaults to `./handler.py`. Use `rime up --no-build` to restart without rebuilding, and `rime down` to stop the stack (`rime down --volumes` also deletes functions, schedules and history). Run `rime doctor` to check the controller URL, health, token, workers and function count.

Prefer the browser? On an admin-enabled controller, sign in with the admin token, open **Deploy**, paste a `handler.py` or an OCI image reference, optionally tick **Public invoke**, and deploy. The new function appears under **Functions** and can be run from the **Invoke** console. Advanced fields cover timeout, idle TTL, memory, CPU and stateful mode; GPU, environment variables and custom concurrency remain CLI/API options.

### The seeded functions

The seeded functions are useful utilities, not hello-world placeholders:

- `cron-next` — pass `{"expression":"0 9 * * MON-FRI","count":3}` to get the next runs in UTC. It supports lists, ranges, steps, month/weekday names and `@daily`/`@hourly` macros.
- `markdown` — pass `{"text":"# Hello\n\n**Rime** works."}` to get safe rendered HTML plus character and word counts.
- `short-links` — pass `{"action":"create","url":"https://example.com","alias":"docs"}`, `{"action":"resolve","code":"docs"}` or `{"action":"list"}`. Mappings persist in a real `/state` volume, so wait for `idle_ttl_seconds` (20 s on the demo functions), let the container vanish, and resolve the same code again.
- `site-health` — checks uptime, latency, and TLS certificate days remaining for my public project sites (`rime`, `infra`, `shorten`). The demo seeder ensures a `0 0 * * *` schedule for it (daily at 00:00 UTC / 07:00 Asia/Bangkok), so it runs without a caller.

If the previous placeholder demo functions still exist with their original seed source (`hello`, `counter`, `slow-job`), the seeder retires them on startup. Custom functions with those names are left alone.

The scheduler was originally verified on the live deployment with a five-minute cadence: its first automatic run after deployment was queued at 09:40:02 UTC on 2026-12-28 and the next followed at 09:45:02 UTC, both with all three targets healthy. The seeded schedule is now daily at 00:00 UTC; the historical proof, including a zero-invocation baseline, is in [scheduled-site-health.txt](docs/evidence/scheduled-site-health.txt).

![Automatic site-health run in the invocation ledger](docs/images/site-health-run.png)

### CLI reference

Run `rime --help` or `rime <command> --help` for every flag. The controller URL and admin token come from `--url`/`--token`, then `RIME_URL`/`RIME_ADMIN_TOKEN`, then the nearest `.env`, then the default `http://127.0.0.1:16000` (or `RIME_PORT`). With an editable install, the checkout's `.env` is used as a fallback from other directories.

| Command | What it does |
|---|---|
| `rime up [--no-build]` | Bootstrap and start the local Docker stack, then wait for health. |
| `rime down [--volumes]` | Stop the local stack; `--volumes` also wipes its data volume. |
| `rime doctor` | Show controller URL, health/version, token status, online workers and function count, with hints. |
| `rime deploy NAME [--code FILE \| --image REF]` | Publish a new immutable version. `--code` defaults to `./handler.py`. |
| `rime invoke NAME --event JSON` | Invoke sync (waits for the result) or `--async` for a durable invocation id. |
| `rime logs INVOCATION_ID [--follow]` | Print or follow invocation logs. |
| `rime functions [--json]` | List deployed functions. |
| `rime delete NAME --yes` | Delete a function. |
| `rime schedules [--json]` | List cron schedules and next run times. |
| `rime schedule FUNC --cron "0 0 * * *" [--event JSON \| --file FILE] [--disabled]` | Create a UTC cron schedule. |
| `rime unschedule SCHEDULE_ID --yes` | Remove a schedule. |
| `rime workers` | List registered workers. |
| `rime version` | Print the CLI version. |

Examples:

```bash
rime invoke cron-next --event '{"expression":"0 9 * * MON-FRI","count":3}'
rime invoke markdown --event '{"text":"# Hello\n\n**Rime** works."}'
rime invoke short-links --event '{"action":"create","url":"https://example.com","alias":"docs"}'
rime deploy my-handler --code ./handler.py --timeout 60 --idle-ttl 30 --public-invoke
rime schedule site-health --cron "0 0 * * *"
rime schedules
```

### Manual Docker Compose setup

If you prefer to drive Docker yourself, copy `.env.example` to `.env`, replace both placeholder tokens, build the runtime image and start Compose:

```bash
cp .env.example .env
# edit RIME_ADMIN_TOKEN and RIME_WORKER_TOKEN in .env
docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .
docker compose up -d --build
docker compose ps
```

The controller is published on `127.0.0.1:${RIME_PORT:-16000}` (default `16000`; set `RIME_PORT` in `.env` to move it). `docker compose logs -f worker` shows the worker's registration line; controller access logs are disabled to keep idle polling quiet.

### Hosted VPS deployment

The hosted stack uses [docker-compose.prod.yml](docker-compose.prod.yml). GitHub Actions builds and pushes the images to GHCR, then a self-hosted runner on the VPS deploys `main`. It is **admin-enabled for the project owner** while keeping public metadata reads and anonymous invocation of public functions:

- `RIME_ADMIN_TOKEN` is a GitHub Actions repository secret. The deploy workflow writes it into `~/rime-faas/.env` (mode 600) on the VPS; it is never committed. To rotate it, update the repository secret and re-run the deploy workflow.
- `RIME_ADMIN_DISABLED=false` in the production Compose file. Anonymous visitors see public read-only mode; signing in with the admin token reveals Deploy, private invokes, payloads/logs and schedule management. See [docs/admin-capabilities.md](docs/admin-capabilities.md) for exactly what admin unlocks and what remains CLI/API-only (delete, schedules, GPU/env vars, custom concurrency).
- The seeded `site-health` schedule is daily at `0 0 * * *` UTC. On startup the seeder migrates the older `*/5 * * * *` seeded schedule in place while preserving whether it was enabled; custom schedules with their own payload are left alone.
- Stateful functions deployed to the VPS must use `--state-domain vps` (the Compose worker advertises `vps`). OCI image functions must be pullable from a registry by the VPS worker (a local-only image tag from your laptop will not exist there).
- Remote CLI:

```powershell
$env:RIME_URL = "https://rime.srv1971066.hstgr.cloud"
$env:RIME_ADMIN_TOKEN = "<the repository RIME_ADMIN_TOKEN secret>"
rime doctor
rime deploy hello --code examples/hello/handler.py --public-invoke
```

### Call the API directly

```bash
curl -X PUT http://127.0.0.1:16000/v1/functions/echo \
  -H "Authorization: Bearer $RIME_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"runtime":"python","code":"def handler(event, context):\n    return {\"echo\": event}\n"}'

curl -X POST http://127.0.0.1:16000/v1/functions/echo/invoke \
  -H "Authorization: Bearer $RIME_ADMIN_TOKEN" \
  -H 'X-Rime-Async: true' \
  -H 'Content-Type: application/json' \
  -d '{"name":"Ada"}'

curl -H "Authorization: Bearer $RIME_ADMIN_TOKEN" \
  http://127.0.0.1:16000/v1/invocations/<invocation-id>
curl -N -H "Authorization: Bearer $RIME_ADMIN_TOKEN" \
  http://127.0.0.1:16000/v1/invocations/<invocation-id>/stream
```

### Schedule a function

Schedules use standard five-field cron expressions in UTC. The admin API validates the expression and payload before saving, and computes the next run. A due schedule creates a normal queued invocation in the same ledger, so it is lease-fenced, retried and logged like any other job. Missed intervals are skipped rather than replayed in a burst.

```bash
# Run site-health once a day at 00:00 UTC
curl -X POST http://127.0.0.1:16000/v1/schedules \
  -H "Authorization: Bearer $RIME_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"function":"site-health","cron":"0 0 * * *","payload":{}}'

# List, replace or remove schedules
curl -H "Authorization: Bearer $RIME_ADMIN_TOKEN" http://127.0.0.1:16000/v1/schedules
curl -X PUT http://127.0.0.1:16000/v1/schedules/<schedule-id> \
  -H "Authorization: Bearer $RIME_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"cron":"0 9 * * MON-FRI","payload":{},"enabled":true}'
curl -X DELETE -H "Authorization: Bearer $RIME_ADMIN_TOKEN" \
  http://127.0.0.1:16000/v1/schedules/<schedule-id>
```

Or from the CLI:

```bash
rime schedule site-health --cron "0 0 * * *"
rime schedule markdown --cron "0 9 * * MON-FRI" --event '{"text":"Good morning"}'
rime schedule markdown --cron "0 9 * * MON-FRI" --file event.json   # Windows PowerShell 5.1-safe
rime schedules
rime unschedule <schedule-id> --yes
```

Schedules are admin-only; the hosted VPS exposes the seeded schedule through the invocations it creates and requires the owner's admin token for changes. Admin-disabled deployments reject schedule routes with `403`. Set `RIME_SCHEDULER_INTERVAL_SECONDS=0` to disable the scheduler loop (default 5 seconds).

Sync invokes wait up to `RIME_SYNC_WAIT_SECONDS` and then return HTTP 202 with the invocation id; async invokes return 202 immediately. Both are durable. OpenAPI docs are at `/docs` on the controller. Full API details and auth modes: [docs/architecture.md](docs/architecture.md#data-visibility-and-auth).

## The contract

**Python function** (`handler.py`, up to 256 KiB, stdlib plus the runtime image; put custom dependencies in an image function):

```python
def handler(event, context):
    print("hello from a real container")
    return {"echo": event, "request_id": context["request_id"]}
```

The worker sends `{"event": ..., "context": {...}}` to the container's `POST /invoke` and expects `{"result": ...}`. Context contains `request_id` (stable across retries), `function`, `version`, `attempt` and `idempotency_key`. Async handlers are supported.

**OCI image function** examples live in [examples/image-function](examples/image-function): listen on port 8080, expose `GET /healthz`, and implement `POST /invoke` returning `{"result": ...}`. The example is a tiny stdlib HTTP server and a one-command container build.

## Kubernetes

```bash
kubectl create namespace rime --dry-run=client -o yaml | kubectl apply -f -
kubectl -n rime create secret generic rime-secrets \
  --from-literal=RIME_ADMIN_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=RIME_WORKER_TOKEN="$(openssl rand -hex 32)"

# Option A: images from GHCR
kubectl apply -k deploy/k8s/base
# Option B: images built locally on Docker Desktop
kubectl apply -k deploy/k8s/local

kubectl -n rime port-forward svc/rime-controller 8000:8000
# http://127.0.0.1:8000/ui/
```

The worker creates function Pods and optional stateful PVCs in the `rime` namespace; its Role is namespace-scoped and function Pods do not get a service account token. Stateful function Pods use RWO PVCs and one active invocation. See [docs/kubernetes.md](docs/kubernetes.md) for the local overlay, storage, GPU and cleanup details.

## Reliability semantics and honest limits

- **Delivery is at-least-once** when a lease expires. Retried attempts reuse the invocation id; side-effecting handlers should dedupe with `context.request_id` or `context.idempotency_key`.
- **Lease tokens and deadlines both fence stale workers.** The timeout is one wall-clock budget: retries receive only the remaining seconds, overdue runs time out even while a lease is still valid, and late log/completion calls mark the invocation `timed_out` and return `409 lease_lost`. Heartbeats never extend an expired lease or pass `deadline_at`.
- **Warm reuse is per worker for CPU versions.** A cold start after scale-to-zero is visible as `cold_start=true` and measured in `startup_ms`. GPU-requesting versions lose their instance after every invocation so device capacity is not held idle; they cold start on the next run.
- **Logs are append-only and capped** at 2,000 lines / 256 KiB per invocation with a truncation line. The final flush appends only missing lines, never replaces stored rows, so live SSE/CLI readers keep stable ids. Failed log reads preserve already uploaded logs; if a worker dies before its final upload, the last tail can be missing.
- **Failed instance cleanup is retried in-process.** Worker stop failures for containers and Pods remain queued for the reaper loop. If a worker process disappears permanently, stale instances from its old id still need the next worker-start cleanup or manual removal.
- **Single controller.** SQLite WAL is durable for this deployment; controller HA is not implemented. Workers scale horizontally.
- **Not a hostile multi-tenant sandbox.** The Docker socket / pod-create permission is powerful; treat publishers as trusted. The hosted VPS is admin-enabled for the owner, so keep the admin token secret; for an untrusted public showcase use `RIME_ADMIN_DISABLED=true` and serve only audited demo functions. See [docs/security.md](docs/security.md).
- **Images tags are mutable.** Use digest references for reproducibility; UI marks tag-pinned vs digest-pinned images.
- **No GPU hardware was available during development.** GPU scheduling/request paths are tested, GPU performance is not claimed. The public deployment runs CPU-only.
- **Kubernetes specifics:** controller is one replica with a `Recreate` strategy; stateful functions are RWO/single-instance; a worker restart can leave pods from the old worker id for manual cleanup.

More detail: [architecture](docs/architecture.md), [security](docs/security.md), [Kubernetes](docs/kubernetes.md), [benchmarks](docs/benchmarks.md).

## Measured, not guessed

On the local Windows 11 / Docker Desktop (WSL2) test machine, with one worker, 4 slots, and a CPU-light Python handler:

| Result | Measurement |
|---|---|
| Cold start (5 runs, all genuinely cold) | end-to-end p50 **1.96 s**, p95 **2.29 s**; startup p50 **1.90 s** |
| Warm invocation (30 runs, all warm) | server total p50 **193 ms**, p95 **207 ms**; handler itself p50 **5.3 ms** |
| Burst of 40 async invokes at `max_concurrency=4` | **40/40 succeeded**, 3.03 s wall → **13.2 req/s**; 3 extra cold starts |
| Worker killed mid-job | same invocation completed by the other worker, **attempt 2**, total 20.7 s from submit to success |

Warm total includes the worker's 200 ms poll interval, logs and completion; `run_ms` isolates handler execution. Full methodology, environment and raw JSON: [docs/benchmarks.md](docs/benchmarks.md) and [docs/benchmarks.json](docs/benchmarks.json). Recovery evidence: [docs/evidence/chaos-worker-loss.txt](docs/evidence/chaos-worker-loss.txt).

## Testing

```bash
pip install -e ".[dev]"
ruff check src tests
ruff format --check src tests
pytest -m "not integration" --cov=rime_faas --cov-fail-under=80

# real containers (Docker daemon required)
docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .
docker build -t rime-example-image:local examples/image-function
pytest -m integration -v
```

- **347 unit tests** cover validation, ledger transactions, publishing, idempotency, lease/deadline enforcement across retries and heartbeats, GPU capacity accounting, streaming payload limits, append-only logs, cleanup retries, cron parsing, schedule CRUD/due execution and API auth, logs/completion/SSE, metrics, Docker and Kubernetes runtime adapters, worker warm pools/timeouts/cancellation, CLI plus easy-mode onboarding (`rime up`/`down` with injected Docker fakes, `.env` resolution and repair, `doctor`, functions and schedules), the admin-only browser deploy form and read-only demo banner, useful demo handlers (cron, Markdown, link registry, site health) including in-place migration of the seeded daily schedule, legacy demo retirement and the operations-overview UI structure.
- **4 real-Docker integration tests** start actual function containers and verify cold → warm reuse, per-invocation logs, idle removal, stateful volumes across container replacement, OCI image functions, handler failures and cleanup.
- **Real chaos check** starts a controller and two real Docker workers, kills the lease owner mid-invocation and asserts the same invocation succeeds on attempt 2.
- **Real Kubernetes check** on Docker Desktop v1.36: Pod cold/warm execution, PVC-backed stateful persistence (count 1 → 2 with the then-seeded placeholder), logs and idle scale-to-zero.
- CI runs the unit + coverage gate, the real-Docker tests, builds/pushes three GHCR images, then deploys to the VPS on main with HTTP and HTTPS smoke tests.
- Browser checks cover public, admin, read-only-demo and locked modes, wrong/correct admin sign-in, the read-only demo banner, deploying a Python function through the admin Deploy form, live invoke + SSE logs, restricted details and views from 390 px to 1440 px without document-level horizontal overflow. UI assets and fonts are local; no CDN requests.

Current CI status: [![CI/CD](https://github.com/pmipheta/rime-faas/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pmipheta/rime-faas/actions/workflows/ci.yml).

## Project layout

```text
src/rime_faas/
  api.py            FastAPI controller, auth, SSE, static dashboard mount
  service.py        all ledger/business rules: versions, invocations, leases, logs, metrics
  db.py             serialized SQLite WAL ledger + schema
  cron.py           five-field cron parser and next-run calculation for schedules
  worker.py         lease loop, warm pools, execution, log upload, shutdown
  runtime/          function spec/log types, Docker and Kubernetes backends
  function_server.py  tiny HTTP wrapper used by the Python runtime image
  cli.py            Typer CLI: up/down, doctor, deploy, invoke, logs, functions, schedules, workers
  local.py          local Docker Compose bootstrap, .env generation, image build and health wait
  seed.py           controller-owned demo functions and schedule seeding
  ui/               static dashboard + self-hosted fonts
runtime/ .. docker/ .. deploy/k8s/{base,local} .. docker-compose*.yml
examples/ .. scripts/{benchmark,chaos_worker_loss}.py .. tests/{unit,integration}
docs/              architecture, admin capabilities, interview guide, security, Kubernetes, benchmarks, evidence, design docs
```

[examples/hello](examples/hello/handler.py) is the one-command Python quickstart handler; [examples/image-function](examples/image-function) shows the OCI contract. The full design and build plans are under [docs/superpowers](docs/superpowers), including the [easy-mode design](docs/superpowers/specs/2026-12-28-rime-easy-mode-design.md).

## License

MIT. Dashboard fonts (IBM Plex Sans, JetBrains Mono) are bundled under the SIL Open Font License; license texts are in [ui/fonts](src/rime_faas/ui/fonts).
