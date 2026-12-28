#!/usr/bin/env python3
"""Real worker-loss chaos check for Rime.

Starts a temporary controller and two real Docker workers on the host, invokes a
slow async function, kills the worker that holds the lease, and verifies that
the other worker completes the same invocation after lease expiry.

Requirements:
  - Rime installed in the active environment (pip install -e ".[dev,k8s]")
  - Docker daemon available (DOCKER_HOST is respected)
  - A built runtime image:
    docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .

On Windows host-mode Docker use, set DOCKER_HOST to a reachable daemon endpoint
(for example a localhost TCP bridge) before running this script.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_IMAGE = os.environ.get("RIME_CODE_RUNTIME_IMAGE", "rime-runtime-python:local")
SLEEP_SECONDS = 7.0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def call(base: str, method: str, path: str, token: str, body: Any = None) -> tuple[int, Any]:
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", errors="replace")
        with suppress(Exception):
            return error.code, json.loads(raw)
        return error.code, raw


def wait_for(check, timeout: float, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError("condition was not met before timeout")


def worker_launcher() -> list[str]:
    script = shutil.which("rime-worker")
    if script:
        return [script]
    candidate = Path(sys.executable).parent / (
        "rime-worker.exe" if os.name == "nt" else "rime-worker"
    )
    if candidate.is_file():
        return [str(candidate)]
    return [sys.executable, "-m", "rime_faas.worker"]


def cleanup(worker_ids: list[str], function_name: str, db_path: Path) -> None:
    try:
        import docker
    except ImportError:
        return
    with suppress(Exception):
        client = docker.from_env()
        for container in client.containers.list(all=True):
            labels = (container.attrs.get("Config", {}) or {}).get("Labels", {}) or {}
            if (
                labels.get("rime.io/worker_id") in worker_ids
                or labels.get("rime.worker_id") in worker_ids
            ):
                with suppress(Exception):
                    container.remove(force=True)
        names = {f"rime-state-{function_name}"}
        if db_path.is_file():
            with suppress(Exception):
                database = sqlite3.connect(db_path)
                rows = database.execute(
                    "SELECT v.id, f.id, v.sha256 FROM function_versions v "
                    "JOIN functions f ON f.id = v.function_id WHERE f.name = ?",
                    (function_name,),
                ).fetchall()
                database.close()
                for version_id, function_id, sha256 in rows:
                    names.add(f"rime-code-{function_id}-{version_id}-{sha256[:12]}")
        for volume in client.volumes.list():
            if volume.name in names:
                with suppress(Exception):
                    volume.remove(force=True)
        with suppress(Exception):
            client.close()


def main() -> int:
    tempdir = Path(tempfile.mkdtemp(prefix="rime-chaos-"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    suffix = uuid.uuid4().hex[:8]
    function_name = f"chaos-{suffix}"
    worker_ids = [f"chaos-a-{suffix}", f"chaos-b-{suffix}"]
    admin_token = "chaos-admin-" + uuid.uuid4().hex
    worker_token = "chaos-worker-" + uuid.uuid4().hex
    log_paths: dict[str, Path] = {}
    processes: list[subprocess.Popen] = []
    survivors: list[subprocess.Popen] = []
    try:
        environment = os.environ.copy()
        environment.update(
            {
                "RIME_DATA_DIR": str(tempdir),
                "RIME_DB_PATH": str(tempdir / "rime.db"),
                "RIME_ADMIN_TOKEN": admin_token,
                "RIME_WORKER_TOKEN": worker_token,
                "RIME_ADMIN_DISABLED": "false",
                "RIME_PUBLIC_READ": "false",
                "RIME_LEASE_SECONDS": "4",
                "RIME_HEARTBEAT_SECONDS": "1",
                "RIME_OFFLINE_AFTER_SECONDS": "5",
                "RIME_REAPER_INTERVAL_SECONDS": "0.5",
                "RIME_MAX_ATTEMPTS": "3",
                "RIME_SYNC_WAIT_SECONDS": "0",
            }
        )
        controller_log = tempdir / "controller.log"
        log_paths["controller"] = controller_log
        controller_handle = controller_log.open("w", encoding="utf-8")
        controller = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "rime_faas.api:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
                "--no-access-log",
            ],
            cwd=str(ROOT),
            env=environment,
            stdout=controller_handle,
            stderr=subprocess.STDOUT,
        )
        processes.append(controller)
        wait_for(
            lambda: call(base, "GET", "/v1/system", admin_token)[0] == 200,
            timeout=25,
        )

        workers: dict[str, subprocess.Popen] = {}
        for worker_id in worker_ids:
            worker_environment = environment.copy()
            worker_environment.update(
                {
                    "RIME_CONTROL_URL": base,
                    "RIME_WORKER_ID": worker_id,
                    "RIME_RUNTIME": "docker",
                    "RIME_MAX_SLOTS": "1",
                    "RIME_GPU_COUNT": "0",
                    "RIME_STATE_DOMAIN": "local",
                    "RIME_HEARTBEAT_SECONDS": "0.5",
                    "RIME_POLL_INTERVAL": "0.1",
                    "RIME_LOG_POLL_INTERVAL": "0.25",
                    "RIME_IDLE_CHECK_INTERVAL": "0.5",
                    "RIME_CODE_RUNTIME_IMAGE": RUNTIME_IMAGE,
                    "RIME_LOG_LEVEL": "INFO",
                }
            )
            log_path = tempdir / f"worker-{worker_id}.log"
            log_paths[worker_id] = log_path
            handle = log_path.open("w", encoding="utf-8")
            worker_process = subprocess.Popen(
                worker_launcher(),
                cwd=str(ROOT),
                env=worker_environment,
                stdout=handle,
                stderr=subprocess.STDOUT,
            )
            workers[worker_id] = worker_process
            processes.append(worker_process)
        survivors = list(workers.values())

        def both_online() -> bool:
            status, payload = call(base, "GET", "/v1/workers", admin_token)
            if status != 200:
                return False
            online = {item["id"] for item in payload["items"] if item["online"]}
            return set(worker_ids) <= online

        try:
            wait_for(both_online, timeout=25)
        except TimeoutError:
            for worker_id, log_path in log_paths.items():
                print(f"--- {worker_id} ---")
                print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            raise

        code = (
            "import time\n\n"
            "def handler(event, context):\n"
            "    print(f\"job start attempt={context['attempt']} "
            "f\"request={context['request_id']}\", flush=True)\n"
            f"    time.sleep({SLEEP_SECONDS})\n"
            "    print('job complete', flush=True)\n"
            "    return {'attempt': context['attempt'], 'request_id': context['request_id']}\n"
        )
        status, published = call(
            base,
            "PUT",
            f"/v1/functions/{function_name}",
            admin_token,
            {
                "runtime": "python",
                "code": code,
                "timeout_seconds": 30,
                "idle_ttl_seconds": 5,
                "memory_mb": 128,
                "cpu": 0.25,
                "max_concurrency": 1,
                "description": "worker-loss chaos probe",
            },
        )
        if status != 201:
            raise RuntimeError(f"publish failed: {status} {published}")

        status, created = call(
            base,
            "POST",
            f"/v1/functions/{function_name}/invoke",
            admin_token,
            {"seconds": SLEEP_SECONDS},
        )
        if status != 202:
            raise RuntimeError(f"invoke failed: {status} {created}")
        invocation_id = created["id"]

        def find_busy_owner() -> str | None:
            status, workers_payload = call(base, "GET", "/v1/workers", admin_token)
            if status != 200:
                return None
            for worker in workers_payload["items"]:
                for instance in worker["instances"]:
                    if (
                        instance.get("invocation_id") == invocation_id
                        and instance.get("state") == "busy"
                    ):
                        return worker["id"]
            return None

        victim_id = wait_for(find_busy_owner, timeout=40, interval=0.1)
        # Give the handler time to enter its sleep so the kill happens mid-execution.
        time.sleep(1.5)
        victim = workers[victim_id]
        victim.kill()
        victim.wait(timeout=10)
        survivors.remove(victim)
        print(f"killed worker {victim_id} while invocation {invocation_id} was running")

        def terminal_detail() -> dict[str, Any] | None:
            status, detail = call(base, "GET", f"/v1/invocations/{invocation_id}", admin_token)
            if status == 200 and detail["status"] in {"succeeded", "failed", "timed_out"}:
                return detail
            return None

        try:
            detail = wait_for(terminal_detail, timeout=60, interval=0.25)
        except TimeoutError:
            _, pending = call(base, "GET", f"/v1/invocations/{invocation_id}", admin_token)
            print("INCOMPLETE", json.dumps(pending, indent=2))
            for worker_id, log_path in log_paths.items():
                print(f"--- {worker_id} ---")
                print(log_path.read_text(encoding="utf-8", errors="replace")[-3000:])
            raise

        other_worker = next(wid for wid in worker_ids if wid != victim_id)
        report = {
            "invocation_id": invocation_id,
            "function": function_name,
            "killed_worker": victim_id,
            "surviving_worker": other_worker,
            "status": detail["status"],
            "attempts": detail["attempts"],
            "cold_start": detail["cold_start"],
            "startup_ms": detail["startup_ms"],
            "run_ms": detail["run_ms"],
            "total_ms": detail["total_ms"],
            "result": detail["result"],
            "error": detail["error"],
            "log_files": {key: str(path) for key, path in log_paths.items()},
        }
        print(json.dumps(report, indent=2))
        assert detail["status"] == "succeeded", detail
        assert detail["attempts"] == 2, detail
        assert detail["result"] and detail["result"]["attempt"] == 2, detail
        assert detail["result"]["request_id"] == invocation_id
        print("CHAOS_CHECK_PASS")
        return 0
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            with suppress(Exception):
                process.wait(timeout=5)
            if process.poll() is None:
                process.kill()
        cleanup(worker_ids, function_name, tempdir / "rime.db")


if __name__ == "__main__":
    sys.exit(main())
