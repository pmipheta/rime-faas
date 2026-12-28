# Rime — a distributed scale-to-zero FaaS engine

**Date:** 2026-12-28
**Status:** approved for autonomous build by the project owner, who explicitly delegated all design decisions.
**Owner:** Princesapat Miphetattamongkhon
**Repository:** `pmipheta/rime-faas`

## Intent

Build a portfolio-grade, self-hosted Functions-as-a-Service engine that is genuinely usable and technically deep. It should be easy to explain in an interview and hard to dismiss as a tutorial: real containers, real distributed workers, durable job state, scale-to-zero, stateful volumes, GPU-aware scheduling, and two orchestration backends (Docker and Kubernetes). It must also be safe to demo publicly: the public showcase is read-only, with admin writes disabled, and can invoke only explicitly public, pre-registered demo functions.

The name **Rime** is frost that forms when cold air meets a surface — a small nod to cold starts that appear only when needed and disappear when idle.

## Goals

1. Publish Python handler functions (`handler(event, context)`) or OCI images that implement a small HTTP contract.
2. Keep immutable function versions with configurable timeout (up to 24 hours), memory, CPU, concurrency, idle TTL, GPU count, and stateful mode.
3. Run a single durable controller with any number of stateless workers that lease work over HTTP. Workers can run on more than one machine and do not share memory with the controller.
4. Support synchronous invokes (short wait with `202` continuation) and durable asynchronous invokes that can outlive a request, a worker, or a controller restart.
5. Recover work with leases, heartbeats, fencing tokens, bounded attempts, and at-least-once execution.
6. Keep at least one warm container per worker/function/version when busy, reuse it for sequential invokes, and remove it after the idle TTL reaches zero. Stateful functions keep their `/state` volume across container removal.
7. Route GPU-requiring work only to workers with advertised GPU capacity; implement GPU requests in both runtimes where supported.
8. Provide a polished static dashboard, CLI, OpenAPI docs, Prometheus-format metrics, CI/CD, Docker Compose, Kubernetes manifests, documentation, benchmarks, and a public read-only demo.
9. Produce verified resume bullets with measured numbers and a follow-on networking project proposal.

## Non-goals for v1

- Hard multi-tenant isolation. Docker/Kubernetes containers are the isolation boundary; gVisor/Kata/Firecracker are out of scope and must be named as the next security step.
- Billing, quotas per tenant, organizations, RBAC beyond admin/worker/read roles.
- A distributed controller or controller HA. The controller is a deliberate single writer. Workers are distributed, the controller is not.
- Postgres or an external message broker. The SQLite ledger is durable locally; a multi-host controller needs a later storage abstraction.
- Source-to-image builds, arbitrary Python packages in code functions (use an image function), streaming function responses, secrets management, or HTTP route triggers. Cron triggers and the seeded site-health monitor were added by the scheduler addendum below.
- Real GPU verification. No NVIDIA GPU is available in the build environment; request construction and scheduling will be tested with fakes, and this must be stated honestly in docs and resume material.

## Constraints

- Python 3.11+ locally and Python 3.12 in containers; FastAPI + uvicorn; SQLite (WAL) through `aiosqlite`; HTTP calls through `httpx`; containers through the Docker SDK; Kubernetes through the official Python client as an optional extra.
- Static HTML/CSS/JavaScript dashboard, no Node build step.
- Docker Desktop (Linux containers) and Docker Desktop Kubernetes v1.36 are available locally. VPS has about 4.5 GB free RAM and 64 GB free disk.
- Public VPS demo: `RIME_ADMIN_DISABLED=true`, `RIME_PUBLIC_READ=true`, only seeded public functions invoke. Never publish admin credentials or tokens in Git.
- No source file may contain the long password/token used on the VPS; local secrets stay in ignored `.env` or `.tools` files.
- Avoid the word "phase" in user-facing repository content, following an earlier preference.

## Approaches considered

1. **Wrap OpenFaaS or Knative.** Mature, but the work becomes configuration and a skin; it needs a cluster to show anything and demonstrates none of the distributed-systems depth this project is meant to prove. Rejected.
2. **Docker-only worker pool with a Redis queue.** Simpler and fast to build, but a second datastore for jobs/results/logs complicates durability reasoning, and the project loses the Kubernetes story the owner asked for. Rejected.
3. **Kubernetes-only controller/operator.** A strong systems project, but it is not lightweight or runnable from a laptop without a cluster, and every invocation test depends on cluster latency. Rejected as the only backend.
4. **Single durable controller + lease-based workers + SQLite ledger + pluggable Docker/Kubernetes runtime backends.** Chosen. It is runnable with one Docker daemon, gives genuine distributed-worker semantics, exercises Kubernetes properly through a second runtime, and keeps durability logic in one well-tested place. The cost is a controller that is a single writer and a queue serialized by one process; both are explicit v1 limits.

## Architecture

````text
                    admin / CLI                 visitors
                         |                         |
                         v                         v
  +-------------------------------------------------------------+
  |  Rime controller (FastAPI, single writer)                   |
  |  REST API, auth, rate limits, SSE, static dashboard, /metrics|
  |  SQLite WAL ledger: functions, versions, invocations, logs, |
  |  workers, lease state, idempotency keys                      |
  +----------------------+--------------------------------------+
                         ^  lease / heartbeat / logs / complete (HTTP)
            +------------+-------------+
            |                          |
      +-----+------+             +-----+------+
      | worker A   |             | worker B   |     ...more workers, any host
      | warm pool  |             | warm pool  |
      | idle reaper|             | idle reaper|
      +-----+------+             +-----+------+
            | Docker SDK               | Kubernetes API
      +-----+------+             +-----+------+
      | func containers: Python or image, /state volume          |
      +----------------------------------------------------------+
````

The controller is the only writer to the ledger. Workers have no shared memory or filesystem with it. They authenticate with a worker token, register labels (runtime, GPU count, capacity), poll for eligible jobs, report liveness every few seconds, stream log suffixes, and report exactly one terminal result per lease.

### Components

- `rime_faas.config.Settings`: environment-driven settings, validated at startup. Two tokens (admin and worker) must be non-empty unless admin is disabled and must differ.
- `rime_faas.models`: Pydantic request/response models and pure validation of functions, versions, and invocations.
- `rime_faas.db.Database`: one `aiosqlite` connection protected by an asyncio lock, explicit `BEGIN IMMEDIATE` write transactions, `PRAGMA foreign_keys=ON`, WAL, `user_version` schema migration.
- `rime_faas.service.RimeService`: all business rules: publish, lookup, invoke, idempotency, lease/reap, heartbeat/deregister, logs, completion, overview, metrics, and schedule CRUD/due execution. The HTTP layer never writes SQL.
- `rime_faas.cron`: five-field UTC cron parser and next-run calculation shared by the schedule API, scheduler loop and cron-next demo.
- `rime_faas.auth`: constant-time bearer-token checks and an in-memory sliding-window rate limiter for public invokes.
- `rime_faas.api`: FastAPI app factory, dependencies, routes, SSE, static UI mounting, lifespan reaper and scheduler tasks, admin schedule routes.
- `rime_faas.worker.Worker`: the worker loop and state machine; runtime-agnostic.
- `rime_faas.runtime.base`: runtime protocol and log/data types.
- `rime_faas.runtime.docker_runtime`: container spec builder and Docker lifecycle/logs.
- `rime_faas.runtime.kubernetes_runtime`: Pod/ConfigMap/PVC lifecycle and logs (optional `k8s` extra).
- `rime_faas.function_server`: the tiny HTTP server used by the Python runtime image.
- `rime_faas.cli`: `rime` command with deploy, invoke, logs, and workers.
- `rime_faas.demo_seed`: idempotent seeding of the public demo functions.

### Function and version model

A function has a unique slug name (`^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$`), description, timestamps, and versions. Publishing always creates a new immutable version; the current version pointer moves. Deploying does not mutate old versions. Invocations retain the version they were created against.

Version fields:

- runtime `python` or `image`; exactly one of `code` (≤ 256 KiB, must parse and define top-level `handler`) or `image` (≤ 512 chars, no whitespace).
- `description`, `timeout_seconds` (0 < t ≤ 86400), `idle_ttl_seconds` (0 < t ≤ 86400), `memory_mb` (32–8192), `cpu` (0.05–8 cores), `max_concurrency` (1–100; defaults to 1 for stateful functions and 2 otherwise; stateful requires 1), `gpu` (0–8), `stateful` (bool), `public_invoke` (bool), `env` (limited string map, never returned by read APIs; passed only in worker leases).
- `sha256` of the source bytes for code; a stable source hash for images. Source/env are never exposed on public reads.

### Invocation contract

**Python handler:**

```python
def handler(event, context):
    return {"ok": True}
```

`context` contains `request_id`, `function`, `version`, and `attempt`. Async handlers are supported. The handler source is mounted read-only at `/app/function/handler.py`; `/state` is the persistent volume if enabled; `/tmp` is writable tmpfs. Code functions use only the base runtime image (standard library plus FastAPI/uvicorn needed by the wrapper). Extra Python dependencies belong in an image function.

**Image contract:** the container must listen on port 8080, expose `GET /healthz` returning 200, and accept `POST /invoke` with JSON `{"event": ..., "context": {...}}`. A 2xx response with JSON `{"result": ...}` is success. Any other response or a non-2xx response is failure; the response body is captured in the error. `POST /invoke` must finish within the invocation timeout.

The Python runtime exposes the same contract; its wrapper calls the handler and returns `{"result": ...}` or HTTP 500 with a JSON error containing type, message, and traceback. Handler stdout/stderr is captured as container logs.

### Invocation lifecycle and durability

States: `queued` → `running` → `succeeded` | `failed` | `timed_out`. `queued` → `failed` if attempts are exhausted without a worker holding a lease; terminal states never change. A lease-expiry requeue is `running` → `queued` with the same invocation ID.

1. `POST /v1/functions/{name}/invoke` validates JSON payload (≤ 1 MB serialized) and optional `Idempotency-Key`, then inserts a `queued` invocation. A repeat idempotency key for the same function returns the existing invocation without re-executing it; payload mismatch is not checked in v1.
2. Sync mode (`X-Rime-Async: false`, the default) polls until terminal or until `RIME_SYNC_WAIT_SECONDS` (default 20). Terminal → `200` with status/result/error/metrics; still queued/running → `202` with the invocation ID. Async (`X-Rime-Async: true`) immediately returns `202`. Async is the path for long-running work; the invocation continues independent of the HTTP connection.
3. A worker requests a lease (`POST /v1/internal/jobs/lease`) with its ID, free slots, and GPU count. In one write transaction the controller reaps deadlines/stale leases, selects queued jobs eligible for that worker (version GPU requirement ≤ worker GPU count and total GPU requests of already-running jobs on that worker + new request ≤ worker GPU count, function running count < max_concurrency), increments attempts, sets a random fencing `lease_token` and lease expiry, and fixes the invocation deadline (now + timeout) on first start. Ordering is `queued_at` FIFO. Every lease returns `remaining_seconds` computed from the fixed deadline.
4. The worker starts or reuses a warm container, invokes it over HTTP with `remaining_seconds` (not a fresh timeout), and heartbeats. Heartbeats first reap expired leases and deadlines, then extend only still-running leases currently owned by that worker, capped at `deadline_at`. They return the owned invocation IDs so the worker can cancel tasks whose lease was lost; an expired lease can never be resurrected by a heartbeat.
5. Logs are uploaded as appended lines with the lease token and stable autoincrement ids. At the end the worker polls once more and appends only the missing suffix; it never replaces or clears the invocation's logs. A failed log read propagates from the runtime adapter and preserves already-uploaded logs. Logs are capped at 2000 lines / 256 KiB with a truncation marker.
6. Completion is accepted only from the current `(worker_id, lease_token)` while the invocation is `running` and its deadline has not passed. A stale worker gets `409`; it must stop the container and not retry the completion. A completion or log call after the deadline commits the `timed_out` state first and then gets `409 lease_lost`. Lease tokens and deadlines are both fencing mechanisms.
7. Expired leases are requeued by a controller background reaper and before each lease request. Requeue clears owner/token; if the deadline has passed the invocation becomes `timed_out`; if attempts reach the configured maximum (3) with no successful lease it becomes `failed`. A running invocation whose deadline passes becomes `timed_out` even if its lease is still valid; lease, heartbeat, log and completion paths all enforce this. A timed-out or failed handler result from the owning worker is terminal immediately and never retried automatically.
8. Delivery is at-least-once across worker loss: a job may be attempted again, so handlers with side effects must use the idempotency key / own deduplication. Within a single healthy lease, completion happens once.

Deadline starts when the first worker leases the invocation, not while queued. Graceful worker shutdown stops containers, cancels tasks, and deregisters; deregistration requeues that worker's running invocations immediately. An ungraceful death is recovered after lease expiry.

### Warm pools and scale-to-zero

Each worker owns in-memory executors keyed by `(function_id, version_id)`; a worker runs one in-flight invocation per container. Concurrent leased jobs for the same function start additional containers on the same worker until function `max_concurrency` or worker slots (default 4) is reached. Idle containers are stopped and removed after the version's `idle_ttl_seconds`; workers report their instance list in heartbeats so the controller/UI can show replicas. Zero replicas is the normal idle state. GPU-requesting invocations are the exception: their instance is removed after a successful run rather than kept warm, and failed/timed-out instances are removed as usual.

Docker volumes and Kubernetes PVCs for stateful functions persist after container removal. Stateful functions have max_concurrency=1 so there is one active writer. And mount details: Docker named volume `rime-state-<function>` at `/state`; Kubernetes PVC `rime-state-<function>` at `/state` (RWO; multi-node behavior depends on the storage class).

Warm containers are reused only for compatible function/version/image/config, enforced by using the version ID in the executor key. A container that times out, crashes, or loses its lease is removed rather than reused. If a runtime stop/delete fails, the worker keeps the reference in a pending-cleanup list and retries it from its reaper loop instead of silently leaking the container or Pod.

### Runtime backends

Both implement: start/ensure an instance from a lease spec, base URL, stop/remove, read logs since an invocation start, worker-scoped orphan cleanup, and report instance state.

**Docker (`RIME_RUNTIME=docker`):**

- code functions are bind-mounted from a worker-local per-version source directory into the runtime image (default `RIME_CODE_RUNTIME_IMAGE`); image functions are pulled if absent and run directly.
- mode A (worker on the same host as Docker): publish container port 8080 on `127.0.0.1:<free port>` and call it from the host.
- mode B (worker inside Compose): join `RIME_DOCKER_NETWORK=rime-sandbox`, attach function containers to that network, and call the container IP on port 8080. No function port is published.
- code runtime container: non-root UID 10001, read-only rootfs, tmpfs `/tmp`, cap-drop ALL, no-new-privileges, pids limit, memory/CPU limits; function containers are on the sandbox network and therefore have egress in v1, which is documented rather than claimed to be blocked. Image functions get memory/CPU/pids limits and no-new-privileges; writable rootfs is allowed because arbitrary images often need it.
- GPU requests use Docker `DeviceRequests` with driver `nvidia` and count N; workers advertise `RIME_GPU_COUNT`.
- labels `rime.managed=true`, `rime.function`, `rime.version`, `rime.worker_id` allow target lookup and startup cleanup of that worker's leftovers.

**Kubernetes (`RIME_RUNTIME=kubernetes`, `k8s` extra):**

- each warm instance is a standalone Pod in `RIME_K8S_NAMESPACE` (default `rime`), labelled managed/function/version/worker, `restartPolicy: Never`, container port 8080, resources, env, and optional PVC. Code source is stored in a ConfigMap mounted at `/app/function`; code functions set non-root/read-only/cap-drop security context. Image functions keep a writable rootfs with no privilege escalation.
- the worker creates missing ConfigMaps/PVCs, waits for Pod Ready or failure, calls the Pod IP on port 8080, reads logs via the Kubernetes API, and deletes the Pod when idle or failed.
- GPU requests set `limits["nvidia.com/gpu"] = str(n)`; the cluster must have a GPU device plugin (not available in this build environment).
- RBAC is namespace-scoped: pods, configmaps, persistentvolumeclaims, pods/log; the worker service account only needs these.
- a worker's own stale pods are removed at startup. Pods left by a permanently dead worker are not automatically garbage-collected in v1 (documented limitation; a future controller janitor would clean them).

### Controller API and authorization

Public/read routes (all GET/HEAD; controlled by `RIME_PUBLIC_READ`, default `false`, VPS demo `true`; otherwise admin token required):

- `GET /v1/system` — name, version, admin enabled, public read, limits; always public.
- `GET /v1/auth` — `{admin, admin_enabled, public_read}` for the presented token; always returns 200.
- `GET /v1/functions`, `GET /v1/functions/{name}` — current config and version metadata, never code/env.
- `GET /v1/invocations?function=&status=&limit=&offset=`, `GET /v1/invocations/{id}`, `GET /v1/invocations/{id}/logs`, `GET /v1/invocations/{id}/stream` (SSE status/log events until terminal).
- `GET /v1/workers`, `GET /v1/overview` (dashboard aggregate), `GET /metrics` (Prometheus text).
- Static UI at `/ui/`; `/` redirects there; `/docs` and `/openapi.json` remain available.

Admin routes require `Authorization: Bearer <RIME_ADMIN_TOKEN>` and return `403` when `RIME_ADMIN_DISABLED=true`:

- `PUT /v1/functions/{name}` — publish a new version (JSON body; 201).
- `DELETE /v1/functions/{name}` — remove current/versions metadata (v1 refuses if any invocation is queued/running); state volumes/source artifacts may remain.
- any-mode invoke; all admin actions are bearer-token based so the browser shows inline login errors and never triggers a native Basic Auth prompt.

Invoke route: `POST /v1/functions/{name}/invoke`. Admin token allows any function. Without a token, only functions whose current version has `public_invoke=true` may be invoked, and anonymous invokes are rate-limited per client IP (default 20/minute, configurable) with 429 + Retry-After. Admin invokes are not rate-limited. `X-Rime-Async: true` selects durable async mode. If `RIME_ADMIN_DISABLED=true`, admin access is always rejected, even with a valid token; `/v1/system` and `/v1/auth` report that.

Internal routes (`Authorization: Bearer <RIME_WORKER_TOKEN>`, never exposed in the UI) live under `/v1/internal/`: register, heartbeat, deregister, lease, invocation logs, invocation complete. Admin tokens are not accepted there and worker tokens are not accepted on admin routes.

Tokens must not appear in URLs, logs, static assets, HTML, or Git. Admin token comparison uses `hmac.compare_digest`. VPS public demo uses a generated high-entropy worker token that stays only in the VPS `.env` (mode 600); the admin token is disabled.

### Persistence schema

- `functions(id, name UNIQUE, description, created_at, updated_at)`
- `function_versions(id, function_id, version, runtime, code, image, sha256, timeout_seconds, idle_ttl_seconds, memory_mb, cpu, max_concurrency, gpu, stateful, public_invoke, env_json, description, created_at, UNIQUE(function_id, version))`
- `invocations(id TEXT PK, function_id, version_id, status, payload_json, result_json, error, attempts, max_attempts, worker_id, lease_token, lease_expires_at, deadline_at, queued_at, started_at, finished_at, cold_start, queue_ms, startup_ms, run_ms, idempotency_key, created_at, updated_at)` plus unique partial index on `(function_id, idempotency_key)` and indexes on `(status, queued_at)` and `(function_id, queued_at)`. `deadline_at` is set on first lease. Times are epoch seconds (floats) for simple ordering; API converts to ISO-8601 UTC.
- `invocation_logs(id INTEGER PK, invocation_id, ts, stream, line)` with cascade delete.
- `workers(id TEXT PK, name, runtime, version, max_slots, gpu_count, labels_json, instances_json, registered_at, last_heartbeat_at)`
- `schedules(id TEXT PK, function_id FK cascade, cron, payload_json, enabled, next_run_at, last_run_at, last_invocation_id, created_at, updated_at)` with indexes on `(enabled, next_run_at)` and `function_id` (schema version 2).

The schema version is stored in `PRAGMA user_version`; migration code upgrades v1 databases to v2 and raises a clear error for a newer unknown version.

### Dashboard and observability

- A single-page, light-first dashboard with an icy, editorial control-room aesthetic: brand mark, mode chip (Admin / Public read-only / Read-only demo), stat row (functions, queue depth, warm replicas, cold starts, success rate, p95 duration), function cards with schedule badges, replicas and Invoke buttons, an invocation composer, an auto-refreshing invocation table with live status, and a detail drawer with timeline, metadata, result, and streamed logs. Workers panel shows online workers, slots, GPU count, and warm instances per function.
- Admin sign-in modal enters a token into `sessionStorage` only; wrong token shows an inline error; sign-out clears it. When admin is disabled the button is hidden and a clear read-only-demo notice appears. When `public_read=false`, the UI asks for a token before showing data.
- All backend-supplied strings are rendered with `textContent`/DOM APIs, never `innerHTML`. Dialog semantics, focus return, keyboard Escape, labels, visible focus, reduced-motion support, responsive layout; no external font/CDN requests.
- `/metrics` exports counters/gauges for invocations by function/status, queue depth, running, cold/warm starts, worker counts, warm instances, duration sums/counts. `/v1/overview` is the dashboard's single polling endpoint.
- Structured events are not a separate store; invocation logs and ledger fields are the source for debugging. Controller stdout logs request warnings/errors without tokens.

### Deployment

- **Local:** `docker compose up --build` starts controller (`127.0.0.1:16000` → 8000), one worker with the Docker socket, and builds the runtime image. With `RIME_SEED_DEMO=true` the controller seeds the useful demo functions and the site-health schedule during startup. Admin enabled; public read on; tokens from ignored `.env`.
- **VPS:** new hostname `rime.srv1971066.hstgr.cloud` (wildcard DNS already resolves), Traefik labels and Let's Encrypt, Compose stack in `/home/deployer/rime-faas`, GHCR images by commit SHA, persistent controller volume. `RIME_ADMIN_DISABLED=true`, `RIME_PUBLIC_READ=true`, public invoke rate-limited; the deployed demo now seeds the four useful public functions (`cron-next`, `markdown`, `short-links`, `site-health`) and one site-health schedule. Controller is bound to localhost and Traefik. Worker joins an internal controller network and a `rime-sandbox` network for function containers; function ports are not published. A dedicated self-hosted GitHub runner `vps-rime-deploy` handles deployment after CI success. The VPS `.env` backup stays in `/home/deployer/atlas-backups/` or another private backup directory; no precious data is stored in the demo volumes beyond the counter.
- **Kubernetes:** `deploy/k8s` kustomize base (namespace, service accounts/RBAC, controller Deployment + Service + PVC, worker Deployment, runtime image reference) and a local overlay with local image tags. Images are pulled to Docker Desktop and verified in-cluster.

### Testing and done criteria

- TDD for every module: each test is seen failing for the intended reason before the code exists.
- Unit tests for validation, auth, database transactions, publishing, idempotency, lease eligibility (aggregate GPU, concurrency), fencing, expiry/requeue/max attempts, heartbeat/deadline enforcement, deregister, append-only logs/caps, streaming payload limits, cleanup retries, API auth modes, SSE shape, rate limiting, metrics, worker logic with a fake runtime, Docker spec builder (hardening, GPU, mounts), Kubernetes Pod/ConfigMap/PVC construction with a fake API, Python function server (sync/async/error), CLI.
- Integration tests against real Docker: publish a Python function, invoke sync/async, verify cold/warm, logs, scale-to-zero removal, state persistence across container removal, timeout failure, concurrency, and at least one two-worker distribution case.
- Real Docker Desktop Kubernetes check: apply manifests, seed function, invoke through in-cluster worker, observe warm pod, deletion after idle TTL, logs.
- CI (GitHub Actions): lint/format, tests with coverage gate, Docker image builds (controller, worker, runtime) and GHCR pushes on main, self-hosted VPS deploy + smoke test, security scan (pip-audit or Trivy) if quick.
- Live verification with browser automation on desktop and 390px mobile, plus API boundary checks (anonymous public reads, admin-disabled writes 403, public function invoke 202, logs visible, rate limit 429).
- README includes screenshots, architecture, quickstart, CLI/API examples, measured benchmark numbers with hardware/concurrency, explicit limitations and security model.

### Risks and mitigations

- **SQLite single writer** → explicit limit, async lock + short transactions, WAL; storage abstraction is the next step for multi-host controller.
- **Docker socket is root-equivalent** → admin-only registration, trust boundary documented, public demo admin disabled and only trusted functions seeded; stronger sandboxing is future work.
- **Long-running jobs and DNS/HTTP proxies** → jobs live in the ledger; sync calls return 202 quickly; workers heartbeat independently of the function HTTP request.
- **GPU unavailable** → spec/lease tests; docs clearly say hardware validation was not possible.
- **Lost logs during worker death** → logs captured up to the last uploaded suffix; the final flush appends only the missing suffix and never clears stored rows; runtime log-read failures preserve earlier logs; acceptance criteria acknowledge a lost tail on crash.
- **VPS memory** → worker slots capped at 3, demo functions 128 MB, only one worker replica.
- **Resume claims only measured results** → resume bullets use numbers generated by benchmark scripts in the repo; no invented performance or reliability figures.

## What the builder must decide locally

Small implementation choices not worth escalation are the builder's call: exact CSS treatment within the stated visual direction, container image/addon versions, helper function names, test fixture layout, and whether to include optional scripts beyond the acceptance criteria. Anything that changes the public API, security boundary, durability semantics, or scope above requires updating this document first.

## Definition of done

- Public `pmipheta/rime-faas` repository with clean main and passing CI; feature work reviewed through a pull request.
- One-page quickstart works from a clean checkout on Docker Desktop using Compose.
- Python and image functions both execute in real containers; cold/warm/scale-to-zero and state persistence are verified.
- Durable long job survives worker loss in a controlled test and completes on another worker with the same invocation ID.
- Kubernetes backend runs at least one real function in Docker Desktop Kubernetes, as evidenced by docs/commands output.
- Public demo at `https://rime.srv1971066.hstgr.cloud/` is up and read-only, with admin writes disabled and public invocation working; rate limit and mobile view verified.
- README, architecture, security/deployment notes, benchmark results, screenshots, resume bullets, and network-project proposal delivered.

## Design review rulings (2026-12-28)

An independent builder check identified five ambiguities. They are resolved here and bind the implementation.

1. **Stateful storage locality.** Stateful versions now require a `state_domain` slug (1–64 characters, lowercase letters/digits/hyphen/underscore) and `max_concurrency=1`; non-stateful versions must not set `state_domain`. Workers register a `state_domain` from `RIME_STATE_DOMAIN` (default unset). Leasing a stateful invocation requires `version.state_domain == worker.state_domain`. Workers that share the same persistent storage on the same Docker host (or a shared Kubernetes storage class) set the same domain. This makes locality explicit instead of silently losing state on another host; domainless workers never run stateful functions. Demo seeding uses `RIME_DEMO_STATE_DOMAIN` (default `local`).
2. **Seeding stays inside the single writer.** There is no separate seed process writing the database. `Settings.seed_demo` / `Settings.demo_state_domain` cause the controller's lifespan to call `service.seed_demo_functions()` before serving requests, publishing or updating only when source/config differs. This is trusted startup behavior and is not subject to admin-disabled API checks. Idempotent restarts do not create duplicate versions.
3. **Sensitive invocation data boundary.** Read access to lists, overview, function/worker metadata, and metrics is controlled by `public_read` or an admin token. Invocation **summaries** never include payload, result, error text, or logs. Full invocation detail, logs, and SSE are allowed only for an admin token, or — without authentication — when the invocation's version had `public_invoke=true` at invocation time (so the demo can show results/logs). Other invocation details return `403` for public viewers when admin is disabled, and require the admin token otherwise. Anonymous public invocation still works, and its HTTP response carries the result to the caller.
4. **Stable idempotency and retry identity.** `context.request_id` is the invocation ID (`inv_...`) and stays identical across automatic retries. `context.idempotency_key` carries the client's `Idempotency-Key` (or `null`); the same key on a client retry returns the same invocation. Handlers should dedupe side effects on either, depending on whether they want per-invocation or per-client-request identity.
5. **Image immutability.** Source hashes for image versions are fingerprints of the reference text, not a resolved content digest. A version referencing an image by tag remains deployable but its pulled content can change if the tag moves or differs per worker. Digest-pinned references (`name@sha256:...`) are the supported way to make an image version content-immutable. Runtime backends pull only when an image is absent locally. This limitation is documented; the UI marks digest-pinned images versus mutable tags.

Deployment access was also confirmed: GitHub/GHCR write access, VPS SSH, wildcard DNS for `rime.srv1971066.hstgr.cloud`, and the ability to register a repo-scoped self-hosted runner are available; therefore the live CI/CD deployment remains in scope.

## Final review hardening (2026-12-28)

An independent review of the complete implementation found one critical and five important reliability gaps. They are fixed with regression tests; this addendum supersedes earlier wording in this spec and the historical task sketches in the plan.

1. **Deadlines are hard across retries.** The timeout is one total budget per invocation. Each retry receives only `remaining_seconds`; running invocations past `deadline_at` become `timed_out` even while a lease is valid; heartbeats reap first and cap lease extension at the deadline; late log/completion calls commit the timeout and return `409 lease_lost`.
2. **Log reads and finalization cannot erase logs.** Docker and Kubernetes runtime adapters propagate log-read errors instead of turning them into empty results. The worker uploads only the missing suffix (append-only, no replace), so failed or empty final reads preserve existing rows and live SSE/CLI ids remain stable.
3. **Failed cleanup is retried.** Runtime stop/delete errors propagate to the worker; the worker retains references in a pending list and retries from its reaper loop. Docker container removal no longer swallows non-404 failures.
4. **GPU capacity is aggregated.** Leasing sums GPU requests of running invocations on a worker, so concurrent jobs cannot oversubscribe it. GPU-requesting instances are removed after each successful run instead of being kept warm.
5. **Public invoke bodies are bounded while streaming.** The API prechecks `Content-Length` and reads `request.stream()` incrementally, stopping at `max_payload_bytes` instead of buffering an unbounded body first.

Minor follow-ups not required for merge: the Kubernetes worker runtime is not yet non-root/read-only-rootfs, and idle polling is a constant cadence without long-poll/jitter.

## Scheduled functions addendum (2026-12-28)

This addendum supersedes the non-goal wording and the v1-only schema list above. Cron triggers, the durable schedule store and the seeded site-health monitor are now in scope and implemented.

1. **Durable schedules.** Schema version 2 adds `schedules`. A schedule belongs to a function (cascade delete), stores a normalized five-field cron expression, a JSON payload validated by the invoke payload rules, an enabled flag, the next and last run times, and the last invocation id. The cron parser supports lists, ranges, steps, names and macros and rejects invalid or impossible schedules.
2. **Admin API only.** `GET/POST /v1/schedules` and `GET/PUT/DELETE /v1/schedules/{id}` require an admin token. `RIME_ADMIN_DISABLED=true` rejects them with `403 admin_disabled` before validation; a missing/wrong token gets `401 unauthorized`. Public reads do not expose schedules. Replace preserves a pending next run when the cron is unchanged and the schedule stays enabled; disabling clears it.
3. **Atomic trigger.** A scheduler task started by the app lifespan polls every `RIME_SCHEDULER_INTERVAL_SECONDS` (default 5 s, 0 disables). Each pass selects up to 100 due enabled schedules and, in one write transaction, queues an invocation at the function's latest version and advances `next_run_at` from now. Missed intervals are skipped, not replayed in a burst. Scheduler invocations then use the normal lease/retry/timeout/log path and bypass only the public caller rate limiter.
4. **Real seeded job.** `site-health` is a public demo function scheduled `*/5 * * * *`. It requests three fixed HTTPS portfolio hosts, records status, latency, TLS certificate days remaining and per-host errors, and reports healthy/all_ok counts. The schedule is created idempotently by `seed_demo_schedules` during controller startup under `RIME_SEED_DEMO=true`. Results are visible only in the public invocation ledger; there is no email/webhook alerting.
5. **Tests.** Unit coverage was expanded for parsing, schedule CRUD, due execution, latest-version selection, no catch-up, cascade deletion, API auth/validation, schema v1→v2 migration, seed idempotency and site-health behavior. The live demo remains admin-disabled, read-only for public viewers, with only the seeded four functions public.

