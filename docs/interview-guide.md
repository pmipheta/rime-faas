# Rime interview guide

A short script for presenting Rime in an interview or portfolio review. Read it with [the architecture document](architecture.md), [the README quickstart](../README.md#quickstart-one-command), and the live control room.

## 60-second pitch

> Rime is a self-hosted Functions-as-a-Service engine for Python handlers and OCI images. You deploy a function once and it becomes an immutable version in a durable SQLite ledger. Callers invoke it from the dashboard, CLI, HTTP API, or a cron schedule. Pull-based workers lease jobs, run them in Docker containers or Kubernetes Pods, stream logs back, and scale to zero when idle. Async jobs survive worker loss through lease tokens and a shared timeout budget, stateful functions keep persistent `/state` volumes, and GPU requests are scheduled only onto workers with capacity. The project includes a FastAPI controller, two runtimes, CLI, responsive dashboard, Prometheus metrics, real-Docker integration tests, benchmarks, and CI/CD. The deliberate limits are a single-writer controller and trusted-operator isolation; I would move to Postgres/controller HA and stronger sandboxing before multi-tenant production.

## Architecture in one picture

```mermaid
flowchart LR
    Dev["Developer<br/>handler.py / OCI image"] -->|"deploy"| C["Controller<br/>FastAPI + SQLite WAL"]
    Caller["Caller<br/>dashboard / CLI / HTTP / cron"] -->|"invoke"| C
    C -->|"result / logs / status"| Caller
    W["Worker(s)<br/>warm pool + reaper"] -->|"lease / heartbeat / logs / complete"| C
    C -->|"job spec / lease grant"| W
    W -->|"Docker SDK or K8s API"| F["Function container<br/>handler(event, context)"]
```

**Three roles, kept separate:**

| Role | Responsibility | Why it matters |
|---|---|---|
| Controller | Only writer to the ledger; auth, validation, scheduling, cron, reaper | One place for invariants and ownership; no shared memory with workers |
| Worker | Polls, leases, runs containers/Pods, streams logs, reaps idle instances | Stateless and horizontally scalable; can run on another machine |
| Function container | Runs user code behind `POST /invoke` | Isolation boundary; never receives the worker token |

## Walk through one invocation

1. **Deploy** — `rime deploy hello --code handler.py --public-invoke` (or the dashboard's admin-only Deploy form) sends the source or image reference to `PUT /v1/functions/hello`. The controller saves a new immutable version. Nothing runs yet.
2. **Invoke** — a caller sends `POST /v1/functions/hello/invoke` with JSON, or a due cron schedule fires. The controller inserts a `queued` invocation into the ledger and records its deadline/attempt budget.
3. **Lease** — a worker with a free slot calls the controller and receives the job plus a random `lease_token` and `remaining_seconds`. The worker heartbeats independently of the handler call.
4. **Execute** — the worker starts or reuses a container for that `(function, version)` and POSTs `{"event": ..., "context": ...}` to the runtime's `/invoke`. The handler returns a JSON-serializable result.
5. **Report** — logs stream with stable append-only ids; completion includes the lease token. The controller accepts the result only if the invocation is still `running`, the token matches, and the deadline has not passed.
6. **Idle** — CPU containers return to the warm pool, then are removed after `idle_ttl_seconds` (scale to zero). GPU containers are removed after each success. If a worker dies, the lease expires and the same invocation is retried by another worker while budget remains.

## Likely interview questions

**Why a single controller with SQLite?**
It keeps queueing, leasing, retry and schedule advancement atomic in one `BEGIN IMMEDIATE` transaction, with no broker to operate. That is enough for a laptop or single VPS. The honest tradeoff is a single point of failure and no horizontal controller scaling; next step is a shared database (Postgres) and leader election.

**How do you stop two workers overwriting the same result?**
Every completion and log upload is checked against the current `lease_token`, `running` status and `deadline_at`. After expiry or a new lease the old worker gets `409 lease_lost`; the worker is expected to stop its instance. This is fencing, not exactly-once execution.

**What happens if a worker dies mid-job?**
The reaper notices the expired lease (or the deadline), requeues while attempts remain, and another worker runs the same invocation id. Delivery is at-least-once; side-effecting handlers should deduplicate with `context.request_id` or `context.idempotency_key`.

**Why durable jobs beyond 15 minutes?**
The deadline and attempt budget live in the ledger, not in an HTTP connection. A sync call waits only `RIME_SYNC_WAIT_SECONDS` and returns `202` with the id if still running; async calls return immediately and run up to 24 hours. Heartbeats keep the lease alive without extending the total timeout.

**How does scale-to-zero work?**
Each worker keeps a warm pool per version. Sequential CPU work reuses a container; when idle past `idle_ttl_seconds`, the worker stops and removes it. Zero replicas is the normal state; the next call pays a cold start, visible in `startup_ms` and `cold_start`.

**How does stateful execution work?**
The version sets `stateful=true` and a `state_domain`; the runtime mounts a named volume (Docker) or RWO PVC (Kubernetes) at `/state`. Concurrency is forced to 1, and only workers advertising the same domain can lease it. Volumes survive container removal and scale-to-zero.

**How is GPU capacity respected?**
Workers advertise `RIME_GPU_COUNT`; lease eligibility sums GPU demand of already-running jobs on that worker. Docker uses `DeviceRequests` and Kubernetes limits `nvidia.com/gpu`. No physical GPU was available during the build, so this is unit-tested, not hardware-validated.

**What about the hosted deployment and auth?**
Admin, worker and public are deliberate modes. Admin routes require a constant-time-compared bearer token. The hosted VPS is admin-enabled for the owner: the admin token is stored as a GitHub Actions secret and injected into `~/rime-faas/.env` on deploy, while anonymous visitors keep public metadata reads and rate-limited `public_invoke` functions. The browser stores an entered admin token in `sessionStorage`. Admin-disabled mode (`RIME_ADMIN_DISABLED=true`) remains supported: it shows an explicit read-only demo banner, never renders the Deploy form, and rejects admin routes.

**How do you know it works?**
347 unit tests (including lease/deadline races, GPU accounting, cron parsing, seeded daily schedule migration, Docker/Kubernetes adapters and UI structure), 4 real-Docker integration tests in CI, a real chaos check where the lease owner is killed and the other worker finishes the invocation, measured benchmarks, and a live VPS deployment with a scheduled daily site-health job.

## What to show live (2–3 minutes)

For the exact admin capability table (what the Deploy form, dashboard and CLI can do with the admin token, and what remains CLI/API-only), see [admin capabilities](admin-capabilities.md).

1. Open the hosted control room and point out the four public functions; invoke `markdown` and open the invocation drawer to show result + logs.
2. Sign in with the owner's admin token on the hosted VPS (or on the local `rime up` stack), use the **Deploy** form to publish a small Python handler with public invoke, then invoke it from the console.
3. Show `rime doctor`, `rime functions`, `rime schedules`, and the invocation ledger in the dashboard.
4. If asked about failure recovery, explain the lease/reaper path from the architecture document (and mention the chaos evidence in `docs/evidence/chaos-worker-loss.txt`).

## Code map

| File / directory | Responsibility |
|---|---|
| `src/rime_faas/api.py` | FastAPI factory, auth middleware, REST/SSE routes, dashboard mount |
| `src/rime_faas/service.py` | All ledger rules: publish, invoke, lease, heartbeat, logs, completion, schedules, metrics |
| `src/rime_faas/db.py` | Serialized SQLite WAL connection, schema and migration |
| `src/rime_faas/worker.py` | Lease loop, warm pools, heartbeat, execution, log upload, reaper, shutdown |
| `src/rime_faas/runtime/docker_runtime.py` | Docker container lifecycle, logs, networking, state volumes, GPU requests |
| `src/rime_faas/runtime/kubernetes_runtime.py` | Pod/PVC lifecycle and Kubernetes log streaming |
| `src/rime_faas/function_server.py` | HTTP wrapper inside the Python runtime image |
| `src/rime_faas/cli.py` + `local.py` | CLI commands and local `.env`/Docker Compose bootstrap |
| `src/rime_faas/seed.py` + `cron.py` | Demo functions/schedule seeding and five-field UTC cron parser |
| `src/rime_faas/ui/` | Static, no-build dashboard (light control room, invoke console, admin deploy form) |
| `tests/` | Unit tests plus real-Docker integration tests |
| `docs/` | Architecture, security, Kubernetes, benchmarks, evidence, design docs |

## Honest limits and next steps

- Single controller / SQLite: add Postgres (or another shared store) and leader election for controller HA.
- Trusted-operator isolation: the worker has Docker socket / pod-create rights; use gVisor/Kata or a dedicated isolation boundary for untrusted code.
- Python code functions are stdlib-only; custom dependencies require an OCI image. A source-to-image build with `requirements.txt` would make this feel more like a mainstream serverless platform.
- HTTP triggers are a single `POST /v1/functions/{name}/invoke` contract, not arbitrary routes or streaming responses; these are natural next features.
- No multi-tenant accounts, RBAC, quotas or billing; add them before exposing admin access as a service.
- GPU paths are tested with fakes, not physical hardware; image tags are mutable unless digest-pinned.
