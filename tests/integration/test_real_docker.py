from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager, suppress

import httpx
import pytest

import docker
from rime_faas.runtime.docker_runtime import DockerRuntime
from rime_faas.worker import Worker
from tests.api_helpers import ADMIN_HEADERS, WORKER_TOKEN, publish, running_app

RUNTIME_IMAGE = os.environ.get("RIME_TEST_RUNTIME_IMAGE", "rime-runtime-python:local")
IMAGE_FUNCTION = "rime-example-image:local"

# On Windows Docker Desktop named-pipe access can be restricted for Python
# subprocesses; a localhost TCP endpoint is used when available. CI uses the
# normal Unix socket.
if os.name == "nt" and "DOCKER_HOST" not in os.environ:
    try:
        with socket.create_connection(("127.0.0.1", 2376), timeout=0.5):
            os.environ["DOCKER_HOST"] = "tcp://127.0.0.1:2376"
    except OSError:
        pass


def docker_available() -> bool:
    try:
        client = docker.from_env()
        client.ping()
        client.close()
        return True
    except Exception:
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not docker_available(), reason="Docker daemon is not available"),
]


@pytest.fixture(scope="module")
def docker_client():
    client = docker.from_env()
    client.ping()
    yield client
    client.close()


def require_image(client, image: str, build_command: str) -> None:
    try:
        client.images.get(image)
    except docker.errors.ImageNotFound:
        pytest.skip(f"{image} is not built; run: {build_command}")


def unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def worker_containers(client, worker_id: str) -> list:
    result = []
    for container in client.containers.list(all=True):
        labels = (container.attrs.get("Config", {}) or {}).get("Labels", {}) or {}
        if labels.get("rime.worker_id") == worker_id:
            result.append(container)
    return result


def remove_volume(client, name: str) -> None:
    with suppress(docker.errors.NotFound):
        client.volumes.get(name).remove(force=True)


async def cleanup_volumes(app, client, function_names: list[str]) -> None:
    for name in function_names:
        function = await app.state.db.fetchone("SELECT id FROM functions WHERE name = ?", (name,))
        if function is not None:
            versions = await app.state.db.fetchall(
                "SELECT id, runtime, sha256 FROM function_versions WHERE function_id = ?",
                (function["id"],),
            )
            for version in versions:
                if version["runtime"] == "python":
                    volume = f"rime-code-{function['id']}-{version['id']}-{version['sha256'][:12]}"
                    remove_volume(client, volume)
        remove_volume(client, f"rime-state-{name}")


@asynccontextmanager
async def real_stack(
    tmp_path,
    docker_client,
    *,
    worker_id: str,
    state_domain: str | None = "local",
    max_slots: int = 2,
    lease_seconds: str = "90",
    app_overrides: dict[str, str] | None = None,
):
    environment = {
        "RIME_PUBLIC_READ": "true",
        "RIME_LEASE_SECONDS": lease_seconds,
        "RIME_HEARTBEAT_SECONDS": "1",
        "RIME_OFFLINE_AFTER_SECONDS": "5",
    }
    environment.update(app_overrides or {})
    async with running_app(tmp_path, **environment) as (client, app):
        runtime = DockerRuntime(runtime_image=RUNTIME_IMAGE, startup_timeout=45.0)
        control = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://controller"
        )
        invoke = httpx.AsyncClient(timeout=None)
        worker = Worker(
            worker_id=worker_id,
            worker_token=WORKER_TOKEN,
            runtime=runtime,
            runtime_name="docker",
            control_url="http://controller",
            max_slots=max_slots,
            gpu_count=0,
            state_domain=state_domain,
            heartbeat_seconds=0.5,
            poll_interval=0.05,
            log_poll_interval=0.05,
            idle_check_interval=0.2,
            control_client=control,
            invoke_client=invoke,
            labels={"test": "integration"},
        )
        stack = {
            "client": client,
            "app": app,
            "runtime": runtime,
            "worker": worker,
            "cleanup": [],
        }
        try:
            await worker.start(start_loops=False)
            yield stack
        finally:
            with suppress(Exception):
                await worker.shutdown()
            with suppress(Exception):
                await cleanup_volumes(app, docker_client, stack["cleanup"])
            with suppress(Exception):
                await control.aclose()
            with suppress(Exception):
                await invoke.aclose()


async def publish_code(client, name: str, *, code: str, **overrides: object) -> None:
    response = await publish(client, name, code=code, **overrides)
    assert response.status_code == 201, response.text


async def queue_invocation(client, name: str, payload: dict | None = None) -> str:
    response = await client.post(
        f"/v1/functions/{name}/invoke",
        json=payload or {},
        headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


async def lease_once(worker: Worker, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tasks = await worker.lease_and_spawn()
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout)
            return
        await asyncio.sleep(0.05)
    raise AssertionError("worker did not lease the queued invocation")


async def get_detail(client, invocation_id: str) -> dict:
    response = await client.get(f"/v1/invocations/{invocation_id}", headers=ADMIN_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


async def get_logs(client, invocation_id: str) -> list[dict]:
    response = await client.get(f"/v1/invocations/{invocation_id}/logs", headers=ADMIN_HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def wait_until(predicate, timeout: float = 10.0, interval: float = 0.1) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition was not reached before timeout")


HELLO_CODE = """def handler(event, context):
    name = event.get("name", "world")
    print("hello " + name)
    return {"message": "Hello, " + name, "request_id": context["request_id"]}
"""

COUNTER_CODE = """from pathlib import Path

STATE_FILE = Path("/state/counter.txt")


def handler(event, context):
    try:
        current = int(STATE_FILE.read_text(encoding="utf-8").strip() or "0")
    except (FileNotFoundError, ValueError):
        current = 0
    current += 1
    STATE_FILE.write_text(str(current), encoding="utf-8")
    print("counter " + str(current))
    return {"count": current, "request_id": context["request_id"]}
"""

FAILING_CODE = """def handler(event, context):
    print("about to fail")
    raise ValueError("boom in a real container")
"""


async def test_real_python_cold_warm_logs_and_scale_to_zero(tmp_path, docker_client):
    require_image(
        docker_client,
        RUNTIME_IMAGE,
        "docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .",
    )
    suffix = uuid.uuid4().hex[:8]
    name = f"e2e-hello-{suffix}"
    worker_id = f"e2e-worker-{suffix}"
    async with real_stack(tmp_path, docker_client, worker_id=worker_id) as stack:
        stack["cleanup"].append(name)
        client = stack["client"]
        worker = stack["worker"]
        await publish_code(
            client,
            name,
            code=HELLO_CODE,
            timeout_seconds=20,
            idle_ttl_seconds=2,
            memory_mb=128,
            cpu=0.25,
            max_concurrency=2,
            description="real Docker hello",
        )

        cold_id = await queue_invocation(client, name, {"name": "cold"})
        await lease_once(worker)
        cold = await get_detail(client, cold_id)
        assert cold["status"] == "succeeded", cold
        assert cold["cold_start"] is True
        assert cold["attempts"] == 1
        assert cold["result"] == {
            "message": "Hello, cold",
            "request_id": cold_id,
        }
        assert cold["startup_ms"] > 0
        assert cold["run_ms"] > 0
        cold_logs = await get_logs(client, cold_id)
        assert [entry["line"] for entry in cold_logs if entry["stream"] == "stdout"] == [
            "hello cold"
        ]
        assert len(worker_containers(docker_client, worker_id)) == 1

        warm_id = await queue_invocation(client, name, {"name": "warm"})
        await lease_once(worker)
        warm = await get_detail(client, warm_id)
        assert warm["status"] == "succeeded", warm
        assert warm["cold_start"] is False
        assert warm["startup_ms"] == 0.0
        assert warm["result"] == {
            "message": "Hello, warm",
            "request_id": warm_id,
        }
        warm_logs = await get_logs(client, warm_id)
        assert [entry["line"] for entry in warm_logs if entry["stream"] == "stdout"] == [
            "hello warm"
        ]
        assert all("hello cold" not in entry["line"] for entry in warm_logs)
        assert len(worker_containers(docker_client, worker_id)) == 1

        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        owner = next(item for item in workers if item["id"] == worker_id)
        assert owner["online"] is True
        assert len(owner["instances"]) == 1
        assert owner["instances"][0]["function"] == name
        assert owner["instances"][0]["state"] == "idle"

        # idle_ttl_seconds is 2; wait until reaping removes the container.
        deadline = time.monotonic() + 10
        reaped = 0
        while time.monotonic() < deadline:
            reaped += await worker.reap_idle_once()
            if reaped:
                break
            await asyncio.sleep(0.2)
        assert reaped >= 1
        await wait_until(lambda: not worker_containers(docker_client, worker_id), timeout=10)

        await worker.heartbeat_once()
        overview = (await client.get("/v1/overview", headers=ADMIN_HEADERS)).json()
        function = next(item for item in overview["functions"] if item["name"] == name)
        assert function["replicas"] == 0
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        owner = next(item for item in workers if item["id"] == worker_id)
        assert owner["instances"] == []


async def test_real_stateful_counter_survives_scale_to_zero(tmp_path, docker_client):
    require_image(
        docker_client,
        RUNTIME_IMAGE,
        "docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .",
    )
    suffix = uuid.uuid4().hex[:8]
    name = f"e2e-counter-{suffix}"
    domain = f"e2e-domain-{suffix}"
    worker_id = f"e2e-worker-{suffix}"
    async with real_stack(
        tmp_path, docker_client, worker_id=worker_id, state_domain=domain
    ) as stack:
        stack["cleanup"].append(name)
        client = stack["client"]
        worker = stack["worker"]
        await publish_code(
            client,
            name,
            code=COUNTER_CODE,
            timeout_seconds=20,
            idle_ttl_seconds=1.2,
            memory_mb=128,
            cpu=0.25,
            stateful=True,
            state_domain=domain,
        )

        first_id = await queue_invocation(client, name)
        await lease_once(worker)
        first = await get_detail(client, first_id)
        assert first["status"] == "succeeded", first
        assert first["cold_start"] is True
        assert first["result"] == {"count": 1, "request_id": first_id}
        assert first["startup_ms"] > 0
        container_ids = {item.id for item in worker_containers(docker_client, worker_id)}
        assert len(container_ids) == 1

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and worker_containers(docker_client, worker_id):
            await worker.reap_idle_once()
            await asyncio.sleep(0.2)
        await wait_until(lambda: not worker_containers(docker_client, worker_id), timeout=10)
        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert next(item for item in workers if item["id"] == worker_id)["instances"] == []

        second_id = await queue_invocation(client, name)
        await lease_once(worker)
        second = await get_detail(client, second_id)
        assert second["status"] == "succeeded", second
        assert second["cold_start"] is True
        assert second["startup_ms"] > 0
        assert second["result"] == {"count": 2, "request_id": second_id}
        new_container_ids = {item.id for item in worker_containers(docker_client, worker_id)}
        assert new_container_ids and new_container_ids.isdisjoint(container_ids)
        assert second_id not in first_id
        assert len(second_id) == 28


async def test_real_image_function_contract(tmp_path, docker_client):
    require_image(
        docker_client,
        IMAGE_FUNCTION,
        "docker build -t rime-example-image:local examples/image-function",
    )
    suffix = uuid.uuid4().hex[:8]
    name = f"e2e-image-{suffix}"
    worker_id = f"e2e-worker-{suffix}"
    async with real_stack(tmp_path, docker_client, worker_id=worker_id) as stack:
        stack["cleanup"].append(name)
        client = stack["client"]
        worker = stack["worker"]
        response = await client.put(
            f"/v1/functions/{name}",
            json={
                "runtime": "image",
                "image": IMAGE_FUNCTION,
                "description": "real image function",
                "timeout_seconds": 20,
                "idle_ttl_seconds": 2,
                "memory_mb": 128,
                "cpu": 0.25,
                "public_invoke": False,
            },
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 201, response.text
        invocation_id = await queue_invocation(client, name, {"name": "container"})
        await lease_once(worker)
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "succeeded", detail
        assert detail["cold_start"] is True
        assert detail["result"]["message"] == "Hello, container, from an OCI image."
        assert detail["result"]["source"] == "container image"
        assert detail["result"]["request_id"] == invocation_id
        logs = await get_logs(client, invocation_id)
        assert any("example image function called for container" in entry["line"] for entry in logs)
        assert len(worker_containers(docker_client, worker_id)) == 1


async def test_real_handler_error_is_reported_and_container_removed(tmp_path, docker_client):
    require_image(
        docker_client,
        RUNTIME_IMAGE,
        "docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .",
    )
    suffix = uuid.uuid4().hex[:8]
    name = f"e2e-error-{suffix}"
    worker_id = f"e2e-worker-{suffix}"
    async with real_stack(tmp_path, docker_client, worker_id=worker_id) as stack:
        stack["cleanup"].append(name)
        client = stack["client"]
        worker = stack["worker"]
        await publish_code(client, name, code=FAILING_CODE, timeout_seconds=20, idle_ttl_seconds=5)

        invocation_id = await queue_invocation(client, name)
        await lease_once(worker)
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "failed"
        assert detail["result"] is None
        assert "ValueError: boom in a real container" in detail["error"]
        logs = await get_logs(client, invocation_id)
        combined = "\n".join(entry["line"] for entry in logs)
        assert "about to fail" in combined
        assert "ValueError" in combined
        await wait_until(lambda: not worker_containers(docker_client, worker_id), timeout=10)
