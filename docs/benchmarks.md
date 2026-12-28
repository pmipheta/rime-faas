# Benchmarks

These are real measurements from the repository, not targets. The raw output lives in [benchmarks.json](benchmarks.json) and [evidence/benchmarks.txt](evidence/benchmarks.txt).

## Setup

- Rime 0.1.0 at commit `6d7cda7` (the polling/auth-order fix merged as `dafd68d`)
- Local stack: `docker compose up` with one worker (4 slots) and the Python runtime image
- Host: Windows 11 (10.0.26300), 16 logical CPUs, Python 3.13.14 benchmark client, Docker Desktop Linux containers
- Function: Python handler summing 20,000 squares, 128 MB, 0.5 CPU, timeout 30 s, `idle_ttl_seconds=1.0`, `max_concurrency=4`, no state
- Command: `python scripts/benchmark.py --json-out docs/benchmarks.json`

## Results

### Cold starts (5 samples, each after real scale-to-zero)

| Metric | p50 | p95 | Min | Max |
|---|---:|---:|---:|---:|
| End-to-end invocation `total_ms` | 1,955 ms | 2,286 ms | 1,758 ms | 2,286 ms |
| Worker-measured container `startup_ms` | 1,895 ms | 2,244 ms | 1,720 ms | 2,244 ms |
| Handler `run_ms` | 6.6 ms | 9.4 ms | 5.5 ms | 9.4 ms |

All five samples had `cold_start=true`. The benchmark waits for a fresh heartbeat after the idle TTL reports zero instances before taking the next cold sample; checking only overview can race a stale heartbeat.

### Warm invocations (30 sequential samples)

| Metric | p50 | p95 |
|---|---:|---:|
| Server `total_ms` | 192.7 ms | 207.4 ms |
| Handler `run_ms` | 5.3 ms | 6.7 ms |
| Client round trip | 211.7 ms | 236.8 ms |

All 30 used the same warm container (`cold_start=false`). `total_ms` includes worker pickup, logs upload/completion, and the controller's 50 ms sync polling cadence; `run_ms` is the handler HTTP call inside the worker. The engine polls for work every `0.2` s by default, which dominates the warm server number on this local setup.

### Burst at the concurrency limit (40 asynchronous invocations, `max_concurrency=4`)

- **40 / 40 succeeded**, 0 failed, 0 outstanding
- Wall time: **3.03 s** → **13.2 requests/second**
- 3 extra cold starts occurred to reach 4 replicas; 37 requests used warm containers
- End-to-end `total_ms` p50 2,083 ms / p95 2,478 ms (queueing behind the 4-concurrency limit); handler `run_ms` p50 7.8 ms / p95 20.9 ms

The burst starts with one warm container and scales to the configured limit. The relatively low throughput reflects the CPU-light test handler, Docker Desktop scheduling, 200 ms worker polling, and the deliberately conservative concurrency limit; it is not a claim about maximum engine throughput.

## Worker-loss recovery

[tests/integration](../tests/integration/test_real_docker.py) covers lease, ownership, fencing and retry behavior in the test suite. [scripts/chaos_worker_loss.py](../scripts/chaos_worker_loss.py) additionally starts a controller and **two real worker processes**, kills the one holding a slow invocation, and verifies the other completes the same invocation after lease expiry:

- Killed worker: `chaos-a-e82b2158` while invocation `inv_c3fe858a14f872412678cac0` was running
- Result: same invocation, **attempts = 2**, status succeeded, result `{"attempt": 2, "request_id": ...}`
- Worker-reported cold start 3,931 ms + run 7,005 ms; total 20,701 ms including lease expiry and recovery
- Raw run: [evidence/chaos-worker-loss.txt](evidence/chaos-worker-loss.txt)

## Kubernetes

The local Docker Desktop Kubernetes v1.36 cluster was tested manually with the checked-in manifests: function Pods cold and warm started, the then-seeded stateful function persisted across PVC-backed invocations (count 1 → 2), and all function Pods/replicas were removed after the 20 s idle TTL. The demo catalog now uses `short-links` for stateful persistence. See [kubernetes.md](kubernetes.md) for commands and details. No GPU hardware was available, so no GPU performance is claimed.

## Reproduce

```bash
# Local stack
docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .
docker compose up -d --build
export RIME_ADMIN_TOKEN="$(grep '^RIME_ADMIN_TOKEN=' .env | cut -d= -f2-)"   # or set it in your shell
python scripts/benchmark.py --json-out docs/benchmarks.json

# Real worker-loss chaos check (needs Docker daemon access; set DOCKER_HOST if needed)
python scripts/chaos_worker_loss.py
```

For CI, the integration tests build their own runtime and example images. On Windows host-mode Docker, set `DOCKER_HOST` to a Docker daemon endpoint your Python process can reach.
