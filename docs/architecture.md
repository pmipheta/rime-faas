# Rime architecture

Rime separates the control plane from execution. A small durable controller owns all state and makes every scheduling decision; stateless workers hold warm containers and talk to the controller over HTTP. Nothing in a worker is required for another worker to recover its work.

## The 60-second version

Someone writes a function, deploys it once, and then any caller invokes it:

```mermaid
flowchart LR
    Dev["Developer<br/>handler.py or OCI image"] -->|"deploy<br/>PUT /v1/functions/{name}"| C["Rime controller<br/>FastAPI + SQLite WAL ledger"]
    Caller["Caller<br/>dashboard, CLI, HTTP, cron"] -->|"invoke<br/>POST /v1/functions/{name}/invoke"| C
    C -->|"HTTP response, result, logs"| Caller
    W["Worker<br/>warm pool + idle reaper"] -->|"lease job, heartbeat, logs, complete"| C
    C -->|"lease grant, job spec"| W
    W -->|"Docker SDK / Kubernetes API"| F["Function container<br/>handler(event, context)"]
```

1. **Deploy stores, it does not run.** `rime deploy` sends the function source (or an image reference) and settings to the controller. The controller writes an immutable version to its ledger; no container starts yet.
2. **Invoke creates a durable job.** A dashboard click, CLI command, HTTP call, or cron schedule makes the controller insert a `queued` invocation in the same ledger.
3. **A worker leases the job.** Workers poll the controller over HTTP. A lease has a token, a heartbeat, and a time budget, so only the current owner may report logs or completion.
4. **The worker runs the function.** For Python code it starts the runtime container, sends the source read-only and mounts it at `/app/function`, then POSTs `{"event": ..., "context": ...}` to the container's `/invoke`. For an OCI image it runs the image directly with the same HTTP contract.
5. **Results flow back through the controller.** The worker streams stdout/stderr and sends the result with its lease token. The controller stores them, then serves the result, logs, SSE stream, or dashboard view to the caller.
6. **Idle means zero.** After `idle_ttl_seconds` the worker removes an unused container. Stateful functions keep their `/state` volume; the next call cold-starts a container.

If a worker dies, its lease expires and the reaper requeues the same invocation for another worker while time budget remains. That makes delivery at-least-once: the invocation id is stable across retries, but side-effecting handlers should use `context.request_id` or `context.idempotency_key` to deduplicate.

The sections below expand each component and its failure rules. For a presentation script and likely interview questions, see [the interview guide](interview-guide.md).

## Component map

```text
                 admin / CLI / dashboard              public visitors
                              |                               |
                              v                               v
        +-------------------------------------------------------------+
        |  Rime controller (FastAPI, single writer)                    |
        |  REST API | auth modes | public rate limit | SSE | /metrics  |
        |  SQLite WAL ledger at /data/rime.db                          |
        +-----------------------------+-------------------------------+
                                      ^ lease, heartbeat, logs, complete
                         +------------+-------------+
                         |                          |
                  +------+------+            +------+------+
                  |  worker A   |            |  worker B   |   ...
                  |  warm pool  |            |  warm pool  |
                  |  idle reaper|            |  idle reaper|
                  +------+------+            +------+------+
                         | Docker SDK               | Kubernetes API
                 +-------+---------+       +--------+---------+
                 | Python runtime / image containers | function pods |
                 +-----------------------------------+
```

## Control plane

- `rime_faas.api:create_app` is the FastAPI factory. It serves the REST API, the static dashboard at `/ui/`, OpenAPI docs at `/docs` and Prometheus text metrics at `/metrics`. The dashboard is read-only for anonymous visitors; after admin sign-in on an admin-enabled controller it reveals an admin-only Deploy form that calls the same publish endpoint as the CLI.
- `RimeService` in `rime_faas/service.py` owns every business rule and is the only code that writes to SQLite. One serialized connection with `BEGIN IMMEDIATE` write transactions keeps invariants atomic even when requests race. WAL mode still lets a backup process read.
- The ledger stores functions, immutable versions, invocations, logs, workers, leases and cron schedules (schema version 2). Times are epoch seconds; the API converts them to ISO-8601 UTC.
- The background reaper expires leases and invocation deadlines even when no worker is polling. Lease, heartbeat and deregister requests also reap before acting. A separate scheduler loop creates invocations for due schedules.

## Function versions

Publishing always creates a new immutable version. Old invocations retain the version that accepted them.

Each version holds its runtime (`python` or `image`), source/image reference, source fingerprint, timeout, idle TTL, memory, CPU, concurrency limit, GPU request, optional state domain, public-invoke flag and environment variables. Public reads expose configuration, not source code or environment.

- Code functions are a single `handler.py` of at most 256 KiB. It must parse and define a top-level `handler(event, context)`. The base runtime supplies the standard library and the HTTP wrapper.
- Image functions are OCI images that implement the HTTP contract below. Image tags can move; use `name@sha256:...` references when reproducibility matters.
- The public function object includes a `sha256` fingerprint and an `image_digest_pinned` flag. For Python, the fingerprint covers source bytes; for images it covers the reference string, not the pulled image content.

## Invocation lifecycle

`queued` → `running` → `succeeded` | `failed` | `timed_out`, with `running` → `queued` when a lease expires before the attempt budget is exhausted.

1. The API validates the event (at most 1 MB compact JSON), checks authorization and public rate limits, then inserts a `queued` invocation. An `Idempotency-Key` is unique per function; a replay returns the original invocation and payload.
2. A worker requests a lease with its free-slot count. In one transaction the controller reaps expired leases and deadlines, selects queued jobs eligible for that worker, checks global per-function concurrency and total GPU demand already reserved on that worker, increments the attempt, assigns a random `lease_token`, sets the deadline on first start and commits. Each job carries `remaining_seconds`, never a fresh timeout.
3. The worker acquires or starts a compatible warm instance for `(function_id, version_id)` and posts `{"event": ..., "context": ...}` to its HTTP endpoint, timing the attempt against `remaining_seconds`. It heartbeats independently of that HTTP call, so long jobs keep their lease while they still have budget.
4. Logs are uploaded as they appear with append-only calls and stable autoincrement ids. Before completion the worker reads once more and appends only the missing suffix; it never replaces existing rows.
5. Completion must carry the current worker's `lease_token`. The controller accepts it only while the invocation is `running`, the token matches, and the deadline has not passed. A stale or late worker gets `409 lease_lost`; if the deadline passed, the timeout is committed first and the instance is stopped.
6. On success a CPU instance returns to the warm pool; a GPU-requesting instance is removed. On failure, timeout, lease loss or worker shutdown the instance is removed too.

### Synchronous and asynchronous calls

- Default sync invoke waits up to `RIME_SYNC_WAIT_SECONDS` (20 by default). Terminal → HTTP 200 with result/error; still queued or running → HTTP 202 with the invocation id. This makes the HTTP timeout separate from job lifetime.
- `X-Rime-Async: true` returns 202 immediately. The job lives in the ledger, survives client disconnects, and can run for its configured timeout (up to 86,400 seconds).
- `context.request_id` is the stable invocation id across retries. `context.idempotency_key` is the client's header or null. Handlers with side effects should deduplicate using one of them.

### Leases and fencing

- The first attempt sets `deadline_at = now + timeout_seconds` and `lease_expires_at = now + RIME_LEASE_SECONDS`. Retries keep the original `deadline_at`; the lease response includes `remaining_seconds`, and the worker times that attempt against only the remaining budget.
- Heartbeats reap deadlines and expired leases first, then extend only still-running invocations owned by that worker. `lease_expires_at` is capped at `deadline_at`. A heartbeat cannot resurrect expired work or extend the total timeout.
- A running invocation past `deadline_at` becomes `timed_out` even if its lease token is otherwise valid. Lease, heartbeat, log and completion paths all enforce this; a late completion or log call gets `409 lease_lost` after the timeout is committed.
- An expired lease is requeued while attempts remain and budget is left; if the invocation deadline has passed it becomes `timed_out`; after `RIME_MAX_ATTEMPTS` (3 by default) without a successful owner it becomes `failed`.
- Worker deregistration requeues its running invitations immediately. An ungraceful worker death is recovered by the reaper.
- Delivery is at-least-once. A worker can have started a request and then lost its lease; the second worker runs the same invocation. Tokens fence stale completions, not duplicate side effects.

## Scheduled functions

Schedules are durable rows in the `schedules` table, managed only through the admin endpoints `GET/POST /v1/schedules` and `GET/PUT/DELETE /v1/schedules/{id}`. Each row references a function and stores a five-field UTC cron expression, a JSON payload validated like an invoke event, `enabled`, `next_run_at`, `last_run_at` and `last_invocation_id`. The parser normalizes lists, ranges, steps, names and macros, and rejects invalid or impossible expressions.

The app lifespan starts a scheduler loop (default every 5 seconds; `RIME_SCHEDULER_INTERVAL_SECONDS=0` disables it). Each pass runs `RimeService.run_due_schedules` in one `BEGIN IMMEDIATE` transaction: it selects up to 100 enabled schedules whose `next_run_at <= now`, creates a queued invocation using the function's latest version, then advances `next_run_at` from the current time. The check and advance are atomic, so a due slot creates one invocation. Intervals missed while the controller was down are skipped rather than replayed in a burst, and each due schedule creates at most one invocation per pass.

Scheduler-created work bypasses the public rate limiter, then follows the normal lease, retry, timeout and logging path. Deleting a function cascades its schedules. Replacing a schedule keeps a pending `next_run_at` when the cron expression is unchanged and the schedule stays enabled; disabling clears `next_run_at`. Cron is always UTC; there is no catch-up, backfill, jitter or alert delivery.

The demo seeder ensures `site-health` has a `0 0 * * *` schedule (daily at 00:00 UTC). On startup it migrates an existing seeded schedule with an empty payload to that cron while preserving its enabled state, and leaves custom schedules alone. The function checks three fixed HTTPS hosts for status, latency and TLS certificate days remaining, isolating failures per host. Historical live proof from the earlier five-minute cadence, including a zero-invocation baseline, is in [scheduled-site-health.txt](evidence/scheduled-site-health.txt).

## Warm pools, scale-to-zero and logs

- A worker can lease up to its free slot count (default 4). Each container serves one in-flight request at a time.
- Sequential work for the same version reuses an idle container (`cold_start=false`, `startup_ms=0`). Concurrent work starts extra containers until the function's `max_concurrency` or the worker's slots are exhausted.
- The worker idles out containers after the version's `idle_ttl_seconds`. A normal idle state is zero replicas. Workers include their current instances in every heartbeat so the controller and dashboard can show warm replicas.
- Container stdout/stderr are captured per container. The worker polls logs from the container's start timestamp and appends new lines live; before completion it reads once more and appends only the missing suffix. Rows are never deleted or replaced, so autoincrement ids stay stable for SSE/CLI readers.
- Logs are capped at 2,000 lines and 256 KiB; a system line marks truncation. A failed log read leaves already uploaded logs intact and still lets the invocation complete; if a worker dies before its final upload, the last tail can be lost.

## Stateful functions

Set `stateful=true` and a `state_domain`. This mounts persistent storage at `/state`:

- Docker: named volume `rime-state-<function>`.
- Kubernetes: a ReadWriteOnce PVC `rime-state-<function>`.

Stateful versions are forced to `max_concurrency=1`. A function can only lease to a worker advertising the same `state_domain`, so a volume is not silently switched to a different host. Operators sharing storage across workers (for example one Docker host or an RWX Kubernetes class) configure the same domain; workers without a matching domain never receive the job. Storage itself survives container/pod removal and scale-to-zero.

## GPU-aware scheduling

Set `gpu=N` on a version and `RIME_GPU_COUNT` on workers. A job only leases to a worker with enough advertised capacity. Runtime requests:

- Docker: `DeviceRequests` for the NVIDIA driver and count N.
- Kubernetes: limits `nvidia.com/gpu: "N"`; a separate GPU device plugin is required on the cluster.

Lease eligibility sums GPU requests across all already-running invocations assigned to that worker, so two one-GPU jobs cannot both run on a one-GPU worker. A successful GPU-requesting invocation is discarded instead of returned to the warm pool, so the device is not held by an idle instance. CPU versions still get warm reuse.

No NVIDIA GPU was available in the build environment, so GPU request construction and lease eligibility are automated-tested but **not hardware-validated**.

## Runtime contracts

### Python runtime

```python
def handler(event, context):
    return {"ok": True}
```

Async handlers are awaited. The function server exposes `GET /healthz` and `POST /invoke`, receives `{"event": ..., "context": {...}}` and returns `{"result": ...}`. Handler exceptions return HTTP 500 with `{"error": {"type", "message", "traceback"}}` and are printed to stderr (captured as logs).

Code functions are mounted read-only at `/app/function`. The base runtime image is `python:3.12-slim` with FastAPI/uvicorn and a non-root user (UID 10001). Custom Python dependencies belong in an image function.

### Image runtime contract

An image function must listen on port 8080 and implement:

- `GET /healthz` → HTTP 200 when ready.
- `POST /invoke` with JSON `{"event": ..., "context": ...}` → 2xx JSON `{"result": ...}`. Other statuses or shapes are reported as a failed invocation, with response details in the error.

The worker uses that health endpoint for readiness in both runtimes. Container images are trusted only as much as the admin who published them.

## Workers

Workers are stateless processes/containers that can be scaled horizontally. Configuration comes from environment variables:

- `RIME_CONTROL_URL`, `RIME_WORKER_TOKEN`, `RIME_WORKER_ID` (defaults to a sanitized hostname)
- `RIME_RUNTIME` = `docker` or `kubernetes`
- `RIME_MAX_SLOTS`, `RIME_GPU_COUNT`, `RIME_STATE_DOMAIN`
- `RIME_CODE_RUNTIME_IMAGE`, plus runtime-specific settings

Each worker registers labels/capabilities, heartbeats, polls with a constant short interval, leases work, and reports completion. Its reaper loop stops idle instances and retries any container/Pod stop that failed instead of dropping the reference. Startup removes pods/containers left by its own previous worker id. A worker that dies mid-job is handled by lease expiry; stale instances from a permanently gone worker id need that startup cleanup or manual removal.

## Data visibility and auth

| Actor | Credential | Can read metadata | Can see invocation payload/result/logs | Can publish/delete | Can invoke |
|---|---|---|---|---|---|
| Admin | Bearer admin token; unavailable if `RIME_ADMIN_DISABLED=true` | Yes | Yes (any function) | Yes | Any function |
| Public viewer | None when `RIME_PUBLIC_READ=true` | Yes | Only for versions with `public_invoke=true` | No | Only public functions, rate-limited |
| Worker | Bearer worker token | Internal endpoints only | Internal lease/log endpoints only | No | Internal only |

Function source and environment are never returned by public read APIs. Invocation lists never include payload, result, error text or logs; those live in detail endpoints. Admin tokens and worker tokens are compared in constant time and never logged. The browser keeps an entered admin token only in `sessionStorage`.

## Known limits

- Controller is a single writer and single point of failure; SQLite is local state. Horizontal scaling applies to workers, not the controller. A shared database would be the next step for controller HA.
- Container isolation is not a hard multi-tenant boundary. The worker needs a Docker socket or Kubernetes pod-create rights. The hosted VPS is admin-enabled for the owner (the admin token is injected from a GitHub Actions secret), so that token must be treated as host-level power; admin-disabled mode (`RIME_ADMIN_DISABLED=true`) remains available for untrusted public showcases.
- Kubernetes stateful functions use RWO PVCs; multi-node use requires a storage class/domain that makes the volume accessible or all relevant workers on one node.
- Stateful functions run with one active invocation. They are not a distributed database.
- Image tags are mutable. Pin digests for stable content.
- Logs can lose their final tail if a worker is killed between upload and completion.
- Worker startup cleanup only knows its own worker id. Pods/containers left by a permanently retired worker need a janitor or manual cleanup.
- Schedules are only as available as the single controller. There is no catch-up after downtime, no timezone selection and no notification channel; monitor results stay in the invocation ledger.
- GPU hardware was not available for validation. See the design doc for full scope and non-goals.

More detail: [design specification](superpowers/specs/2026-12-28-rime-faas-design.md), [implementation plan](superpowers/plans/2026-12-28-rime-faas.md), [security](security.md), [benchmarks](benchmarks.md).
