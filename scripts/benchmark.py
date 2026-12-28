#!/usr/bin/env python3
"""Benchmark Rime against a running controller.

Measures:
  - cold-start invocations after the worker has scaled to zero
  - sequential warm invocations (server total_ms and worker run_ms)
  - a burst of async invocations at the controller's concurrency limit

Usage:
    export RIME_ADMIN_TOKEN=...
    python scripts/benchmark.py --json-out docs/benchmarks.json

The function is published with a 1 second idle TTL for quick cold samples and
deleted at the end. Admin invokes bypass the public rate limit.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CODE = """def handler(event, context):
    total = sum(i * i for i in range(20000))
    return {"total": total, "request_id": context["request_id"]}
"""


def percentile(values: list[float], percent: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(percent / 100.0 * len(ordered)))
    return round(float(ordered[rank - 1]), 3)


def summarize(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "min": round(min(values), 3) if values else None,
        "max": round(max(values), 3) if values else None,
        "mean": round(statistics.fmean(values), 3) if values else None,
    }


class Client:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def call(
        self, method: str, path: str, body: Any = None, extra: dict | None = None
    ) -> tuple[int, Any]:
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        if extra:
            headers.update(extra)
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", errors="replace")
            try:
                return error.code, json.loads(raw)
            except ValueError:
                return error.code, raw


def invoke_async(client: Client, name: str, payload: dict | None = None) -> dict[str, Any]:
    status, body = client.call(
        "POST",
        f"/v1/functions/{name}/invoke",
        payload or {},
        {"X-Rime-Async": "true"},
    )
    if status != 202:
        raise RuntimeError(f"invoke failed ({status}): {body}")
    invocation_id = body["id"]
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        status, detail = client.call("GET", f"/v1/invocations/{invocation_id}")
        if status == 200 and detail["status"] in {"succeeded", "failed", "timed_out"}:
            return detail
        time.sleep(0.02)
    raise TimeoutError(f"invocation {invocation_id} did not finish")


def replicas(client: Client, name: str) -> int:
    status, overview = client.call("GET", "/v1/overview")
    if status != 200:
        raise RuntimeError(f"overview failed: {status} {overview}")
    for function in overview["functions"]:
        if function["name"] == name:
            return int(function["replicas"])
    return 0


def wait_scaled_to_zero(client: Client, name: str, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if replicas(client, name) == 0:
            return True
        time.sleep(0.2)
    return False


def _epoch(value: str | None) -> float:
    if not value:
        return 0.0
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def wait_for_idle_heartbeat(
    client: Client, name: str, finished_epoch: float, timeout: float = 45.0
) -> bool:
    """Wait for a fresh heartbeat that reports no instances for name.

    Overview alone can race with a stale worker heartbeat: it may say zero
    replicas while the in-memory container is still alive. Requiring a
    heartbeat several seconds after completion makes cold samples honest.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, workers = client.call("GET", "/v1/workers")
        status_overview, overview = client.call("GET", "/v1/overview")
        if status == 200 and status_overview == 200:
            online = [item for item in workers["items"] if item["online"]]
            latest = max((_epoch(item["last_heartbeat_at"]) for item in online), default=0.0)
            instance_present = any(
                instance.get("function") == name
                for worker in online
                for instance in worker.get("instances", [])
            )
            matches = [item for item in overview["functions"] if item["name"] == name]
            replica_count = matches[0]["replicas"] if matches else 0
            if latest > finished_epoch + 3.0 and not instance_present and replica_count == 0:
                return True
        time.sleep(0.25)
    return False


def git_commit() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT), text=True, timeout=5
        ).strip()
    except Exception:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("RIME_URL", "http://127.0.0.1:16000"))
    parser.add_argument("--token", default=os.environ.get("RIME_ADMIN_TOKEN", ""))
    parser.add_argument("--cold-runs", type=int, default=5)
    parser.add_argument("--warm-runs", type=int, default=30)
    parser.add_argument("--burst-size", type=int, default=40)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()
    if not args.token:
        parser.error("Set RIME_ADMIN_TOKEN or pass --token")
    client = Client(args.url, args.token)
    status, system = client.call("GET", "/v1/system")
    if status != 200:
        raise SystemExit(f"controller unavailable: {status} {system}")

    name = f"rime-bench-{uuid.uuid4().hex[:8]}"
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "url": args.url,
        "git_commit": git_commit(),
        "engine_version": system.get("version"),
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
        },
        "function": {
            "name": name,
            "timeout_seconds": 30,
            "idle_ttl_seconds": 1.0,
            "max_concurrency": 4,
        },
        "params": {
            "cold_runs": args.cold_runs,
            "warm_runs": args.warm_runs,
            "burst_size": args.burst_size,
        },
    }
    try:
        status, published = client.call(
            "PUT",
            f"/v1/functions/{name}",
            {
                "runtime": "python",
                "code": CODE,
                "description": "Rime benchmark probe",
                "timeout_seconds": 30,
                "idle_ttl_seconds": 1.0,
                "memory_mb": 128,
                "cpu": 0.5,
                "max_concurrency": 4,
            },
        )
        if status != 201:
            raise RuntimeError(f"publish failed: {status} {published}")

        cold_details = []
        cold_scaled = 0
        previous_finished: float | None = None
        for index in range(args.cold_runs):
            if previous_finished is not None:
                if not wait_for_idle_heartbeat(client, name, previous_finished):
                    raise RuntimeError(
                        "worker did not report scale-to-zero before the next cold run"
                    )
                cold_scaled += 1
            detail = invoke_async(client, name, {"kind": "cold", "index": index})
            if detail["status"] != "succeeded":
                raise RuntimeError(f"cold run failed: {detail}")
            cold_details.append(detail)
            previous_finished = _epoch(detail["finished_at"])
        report["cold"] = {
            "scaled_to_zero_before_runs": cold_scaled,
            "all_cold_start": all(item["cold_start"] is True for item in cold_details),
            "total_ms": summarize([item["total_ms"] for item in cold_details]),
            "startup_ms": summarize(
                [item["startup_ms"] for item in cold_details if item["startup_ms"] is not None]
            ),
            "run_ms": summarize(
                [item["run_ms"] for item in cold_details if item["run_ms"] is not None]
            ),
        }

        # One invocation to get a warm container; then measure sequential warm calls.
        invoke_async(client, name, {"kind": "warm-up"})
        warm_details = []
        client_times = []
        for index in range(args.warm_runs):
            started = time.perf_counter()
            detail = invoke_async(client, name, {"kind": "warm", "index": index})
            client_times.append((time.perf_counter() - started) * 1000.0)
            if detail["status"] != "succeeded":
                raise RuntimeError(f"warm run failed: {detail}")
            warm_details.append(detail)
        report["warm"] = {
            "all_warm": all(item["cold_start"] is False for item in warm_details),
            "warm_count": sum(1 for item in warm_details if item["cold_start"] is False),
            "total_ms": summarize([item["total_ms"] for item in warm_details]),
            "run_ms": summarize(
                [item["run_ms"] for item in warm_details if item["run_ms"] is not None]
            ),
            "client_round_trip_ms": summarize(client_times),
        }

        # Burst: all async requests are submitted first, then completed together.
        started = time.monotonic()
        burst_ids = []
        for index in range(args.burst_size):
            status, body = client.call(
                "POST",
                f"/v1/functions/{name}/invoke",
                {"kind": "burst", "index": index},
                {"X-Rime-Async": "true"},
            )
            if status != 202:
                raise RuntimeError(f"burst submit failed ({status}): {body}")
            burst_ids.append(body["id"])
        outstanding = set(burst_ids)
        results: dict[str, dict] = {}
        deadline = time.monotonic() + 90
        while outstanding and time.monotonic() < deadline:
            for invocation_id in list(outstanding):
                status, detail = client.call("GET", f"/v1/invocations/{invocation_id}")
                if status == 200 and detail["status"] in {"succeeded", "failed", "timed_out"}:
                    results[invocation_id] = detail
                    outstanding.remove(invocation_id)
            if outstanding:
                time.sleep(0.05)
        wall = time.monotonic() - started
        status_counts: dict[str, int] = {}
        for detail in results.values():
            status_counts[detail["status"]] = status_counts.get(detail["status"], 0) + 1
        report["burst"] = {
            "requests": args.burst_size,
            "completed": len(results),
            "outstanding": len(outstanding),
            "statuses": status_counts,
            "wall_seconds": round(wall, 3),
            "requests_per_second": round(len(results) / wall, 3) if wall > 0 else None,
            "cold_starts": sum(1 for item in results.values() if item["cold_start"] is True),
            "warm_starts": sum(1 for item in results.values() if item["cold_start"] is False),
            "total_ms": summarize(
                [item["total_ms"] for item in results.values() if item["total_ms"] is not None]
            ),
            "run_ms": summarize(
                [item["run_ms"] for item in results.values() if item["run_ms"] is not None]
            ),
        }
        if outstanding:
            raise RuntimeError(f"burst left {len(outstanding)} invocations outstanding")
        if len(results) != args.burst_size or any(
            detail["status"] != "succeeded" for detail in results.values()
        ):
            raise RuntimeError("burst had failures")

        print(json.dumps(report, indent=2))
        if args.json_out:
            path = Path(args.json_out)
            if not path.is_absolute():
                path = ROOT / path
            path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(f"json written to {path}")
        return 0
    finally:
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                status, rows = client.call("GET", f"/v1/invocations?function={name}&limit=200")
                active = (
                    [
                        item
                        for item in rows.get("items", [])
                        if item["status"] in {"queued", "running"}
                    ]
                    if status == 200
                    else []
                )
                if not active:
                    break
                time.sleep(0.25)
            client.call("DELETE", f"/v1/functions/{name}")
            wait_scaled_to_zero(client, name, timeout=10)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
