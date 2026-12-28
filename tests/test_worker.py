import asyncio
import time
from contextlib import asynccontextmanager, suppress

import httpx

from rime_faas.worker import Worker
from tests.api_helpers import ADMIN_HEADERS, WORKER_TOKEN, publish, running_app
from tests.fake_runtime import FakeRuntime, add_log, make_invoke_client

TERMINAL = {"succeeded", "failed", "timed_out"}


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@asynccontextmanager
async def worker_env(tmp_path, responder, *, clock=None, worker_overrides=None, **app_overrides):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true", **app_overrides) as (client, app):
        runtime = FakeRuntime(responder)
        control = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://controller"
        )
        invoke = make_invoke_client(runtime)
        kwargs = {
            "worker_id": "worker-a",
            "worker_token": WORKER_TOKEN,
            "runtime": runtime,
            "runtime_name": "docker",
            "control_url": "http://controller",
            "max_slots": 2,
            "gpu_count": 0,
            "state_domain": "local",
            "heartbeat_seconds": 0.05,
            "poll_interval": 0.02,
            "log_poll_interval": 0.01,
            "idle_check_interval": 0.02,
            "control_client": control,
            "invoke_client": invoke,
            "clock": clock or time.time,
            "labels": {"test": "true"},
        }
        kwargs.update(worker_overrides or {})
        worker = Worker(**kwargs)
        try:
            yield client, app, runtime, worker
        finally:
            with suppress(Exception):
                await worker.shutdown()
            await control.aclose()
            await invoke.aclose()


async def invoke_async(client, name: str, payload=None, key: str | None = None) -> str:
    headers = {**ADMIN_HEADERS, "X-Rime-Async": "true"}
    if key:
        headers["Idempotency-Key"] = key
    response = await client.post(
        f"/v1/functions/{name}/invoke", json=payload or {}, headers=headers
    )
    assert response.status_code == 202
    return response.json()["id"]


async def get_detail(client, invocation_id: str) -> dict:
    response = await client.get(f"/v1/invocations/{invocation_id}", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    return response.json()


async def get_logs(client, invocation_id: str) -> list[dict]:
    response = await client.get(f"/v1/invocations/{invocation_id}/logs", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    return response.json()["items"]


async def test_worker_cold_then_warm_reuse_and_request_contract(tmp_path):
    captured = []

    async def responder(runtime, instance_id, body, request):
        payload = body["event"]
        add_log(runtime, instance_id, f"log-{payload['n']}")
        captured.append({"request": request, "body": body, "instance_id": instance_id})
        return httpx.Response(200, json={"result": {"n": payload["n"], "ok": True}})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello")
        await worker.start(start_loops=False)
        first_id = await invoke_async(client, "hello", {"n": 1}, key="idem-1")
        tasks = await worker.lease_and_spawn()
        assert len(tasks) == 1
        await asyncio.gather(*tasks)
        first = await get_detail(client, first_id)
        assert first["status"] == "succeeded"
        assert first["result"] == {"n": 1, "ok": True}
        assert first["cold_start"] is True
        assert first["attempts"] == 1
        assert first["startup_ms"] >= 0
        assert first["run_ms"] >= 0
        assert [entry["line"] for entry in await get_logs(client, first_id)] == ["log-1"]

        request_body = captured[0]["body"]
        assert request_body["event"] == {"n": 1}
        assert request_body["context"]["request_id"] == first_id
        assert request_body["context"]["idempotency_key"] == "idem-1"
        assert request_body["context"]["function"] == "hello"
        assert request_body["context"]["version"] == 1
        assert request_body["context"]["attempt"] == 1
        assert "authorization" not in captured[0]["request"].headers
        assert all("authorization" not in key.lower() for key in captured[0]["request"].headers)

        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert [item["id"] for item in workers] == ["worker-a"]
        assert len(workers[0]["instances"]) == 1
        assert workers[0]["instances"][0]["state"] == "idle"
        assert workers[0]["instances"][0]["function"] == "hello"
        assert workers[0]["instances"][0]["version"] == 1
        assert workers[0]["online"] is True
        assert workers[0]["state_domain"] == "local"
        assert workers[0]["labels"] == {"test": "true"}

        second_id = await invoke_async(client, "hello", {"n": 2})
        second_tasks = await worker.lease_and_spawn()
        assert len(second_tasks) == 1
        await asyncio.gather(*second_tasks)
        second = await get_detail(client, second_id)
        assert second["status"] == "succeeded"
        assert second["result"] == {"n": 2, "ok": True}
        assert second["cold_start"] is False
        assert second["startup_ms"] == 0.0
        assert second["attempts"] == 1
        assert [entry["line"] for entry in await get_logs(client, second_id)] == ["log-2"]
        assert len(runtime.create_calls) == 1
        assert captured[1]["instance_id"] == captured[0]["instance_id"]
        await worker.heartbeat_once()
        assert [entry["line"] for entry in await get_logs(client, first_id)] == ["log-1"]


async def test_worker_handler_error_marks_failed_and_removes_container(tmp_path):
    async def responder(runtime, instance_id, body, request):
        add_log(runtime, instance_id, "before error", "stderr")
        return httpx.Response(
            500,
            json={
                "error": {
                    "type": "ValueError",
                    "message": "boom",
                    "traceback": "Traceback... ValueError: boom",
                }
            },
        )

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello")
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        tasks = await worker.lease_and_spawn()
        await asyncio.gather(*tasks)
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "failed"
        assert detail["result"] is None
        assert "ValueError" in detail["error"]
        assert "boom" in detail["error"]
        assert runtime.stop_calls == ["inst-1"]
        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert workers[0]["instances"] == []


async def test_worker_contract_error_marks_failed_and_removes_container(tmp_path):
    async def responder(runtime, instance_id, body, request):
        return httpx.Response(200, json={"not_a_result": True})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello")
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        await asyncio.gather(*(await worker.lease_and_spawn()))
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "failed"
        assert "result" in detail["error"]
        assert runtime.stop_calls == ["inst-1"]


async def test_worker_timeout_marks_timed_out_and_removes_container(tmp_path):
    started = asyncio.Event()

    async def responder(runtime, instance_id, body, request):
        started.set()
        await asyncio.sleep(5)
        return httpx.Response(200, json={"result": {"too_late": True}})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello", timeout_seconds=0.15)
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        task_list = await worker.lease_and_spawn()
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(asyncio.gather(*task_list), timeout=3)
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "timed_out"
        assert "timed out" in detail["error"].lower()
        assert runtime.stop_calls == ["inst-1"]
        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert workers[0]["instances"] == []


async def test_worker_timeout_uses_remaining_budget_from_lease(tmp_path):
    started = asyncio.Event()

    async def responder(runtime, instance_id, body, request):
        started.set()
        await asyncio.sleep(5)
        return httpx.Response(200, json={"result": {"too_late": True}})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello", timeout_seconds=30)
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        leased = await app.state.service.lease_jobs("worker-a", 1)
        assert len(leased) == 1
        leased[0]["remaining_seconds"] = 0.15
        task = asyncio.create_task(worker._execute_job(leased[0]))
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.wait_for(task, timeout=3)
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "timed_out"
        assert "timed out" in detail["error"].lower()
        assert runtime.stop_calls == ["inst-1"]


async def test_worker_discards_gpu_instance_after_success(tmp_path):
    async def responder(runtime, instance_id, body, request):
        return httpx.Response(200, json={"result": {"instance": instance_id}})

    async with worker_env(tmp_path, responder, worker_overrides={"gpu_count": 1}) as (
        client,
        app,
        runtime,
        worker,
    ):
        await publish(client, "hello", gpu=1, timeout_seconds=30)
        await worker.start(start_loops=False)
        first_id = await invoke_async(client, "hello")
        await asyncio.gather(*(await worker.lease_and_spawn()))
        first = await get_detail(client, first_id)
        assert first["status"] == "succeeded"
        assert first["cold_start"] is True
        assert runtime.stop_calls == ["inst-1"]
        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert workers[0]["instances"] == []

        second_id = await invoke_async(client, "hello")
        await asyncio.gather(*(await worker.lease_and_spawn()))
        second = await get_detail(client, second_id)
        assert second["status"] == "succeeded"
        assert second["cold_start"] is True
        assert len(runtime.create_calls) == 2
        assert runtime.stop_calls == ["inst-1", "inst-2"]


async def test_worker_retries_failed_container_cleanup(tmp_path):
    clock = FakeClock(1000.0)

    async def responder(runtime, instance_id, body, request):
        return httpx.Response(200, json={"result": {"ok": True}})

    async with worker_env(tmp_path, responder, clock=clock) as (client, app, runtime, worker):
        await publish(client, "hello", idle_ttl_seconds=5, timeout_seconds=30)
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        await asyncio.gather(*(await worker.lease_and_spawn()))
        assert (await get_detail(client, invocation_id))["status"] == "succeeded"

        runtime.fail_stop_once = 1
        clock.now = 1005.0
        assert await worker.reap_idle_once() == 1
        assert runtime.stopped == set()
        assert await worker.retry_cleanup_once() == 1
        assert runtime.stopped == {"inst-1"}
        assert await worker.retry_cleanup_once() == 0


async def test_worker_keeps_logs_when_final_log_snapshot_is_empty(tmp_path):
    async def responder(runtime, instance_id, body, request):
        add_log(runtime, instance_id, "handler log")
        deadline = time.monotonic() + 2
        while not runtime.log_snapshot_served and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"result": {"ok": True}})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        runtime.log_snapshot_once = True
        await publish(client, "hello", timeout_seconds=30)
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        await asyncio.gather(*(await worker.lease_and_spawn()))
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "succeeded"
        assert [entry["line"] for entry in await get_logs(client, invocation_id)] == ["handler log"]


async def test_worker_idle_ttl_scales_to_zero_and_updates_heartbeat(tmp_path):
    clock = FakeClock(1000.0)

    async def responder(runtime, instance_id, body, request):
        add_log(runtime, instance_id, "hi")
        return httpx.Response(200, json={"result": {"ok": True}})

    async with worker_env(tmp_path, responder, clock=clock) as (client, app, runtime, worker):
        await publish(client, "hello", idle_ttl_seconds=5, timeout_seconds=30)
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        await asyncio.gather(*(await worker.lease_and_spawn()))
        assert (await get_detail(client, invocation_id))["status"] == "succeeded"
        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert len(workers[0]["instances"]) == 1
        overview = (await client.get("/v1/overview")).json()
        assert overview["functions"][0]["replicas"] == 1

        clock.now = 1004.9
        assert await worker.reap_idle_once() == 0
        clock.now = 1005.0
        assert await worker.reap_idle_once() == 1
        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert workers[0]["instances"] == []
        overview = (await client.get("/v1/overview")).json()
        assert overview["functions"][0]["replicas"] == 0
        assert runtime.stop_calls == ["inst-1"]
        assert runtime.stopped == {"inst-1"}


async def test_worker_runs_two_concurrent_jobs_in_two_containers(tmp_path):
    release = asyncio.Event()
    two_started = asyncio.Event()
    in_flight = 0

    async def responder(runtime, instance_id, body, request):
        nonlocal in_flight
        in_flight += 1
        if in_flight >= 2:
            two_started.set()
        await release.wait()
        return httpx.Response(200, json={"result": {"instance": instance_id}})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello", max_concurrency=2)
        await worker.start(start_loops=False)
        first = await invoke_async(client, "hello", {"n": 1})
        second = await invoke_async(client, "hello", {"n": 2})
        tasks = await worker.lease_and_spawn()
        assert len(tasks) == 2
        await asyncio.wait_for(two_started.wait(), timeout=2)
        assert len(runtime.create_calls) == 2
        release.set()
        await asyncio.gather(*tasks)
        assert (await get_detail(client, first))["status"] == "succeeded"
        assert (await get_detail(client, second))["status"] == "succeeded"
        await worker.heartbeat_once()
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert len(workers[0]["instances"]) == 2
        assert {instance["state"] for instance in workers[0]["instances"]} == {"idle"}


async def test_worker_cancels_task_when_lease_is_lost(tmp_path):
    started = asyncio.Event()

    async def responder(runtime, instance_id, body, request):
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, json={"result": {"early": False}})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello", timeout_seconds=30)
        await worker.start(start_loops=False)
        invocation_id = await invoke_async(client, "hello")
        tasks = await worker.lease_and_spawn()
        assert len(tasks) == 1
        task = tasks[0]
        await asyncio.wait_for(started.wait(), timeout=2)
        future = time.time() + app.state.settings.lease_seconds + 1.0
        assert await app.state.service.reap_expired_leases(now=future) == 1
        heartbeat_result = await worker.heartbeat_once()
        assert heartbeat_result["owned_invocations"] == []
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2)
        assert runtime.stop_calls == ["inst-1"]
        detail = await get_detail(client, invocation_id)
        assert detail["status"] == "queued"
        assert detail["attempts"] == 1


async def test_worker_shutdown_deregisters_stops_containers_and_closes_runtime(tmp_path):
    async def responder(runtime, instance_id, body, request):
        return httpx.Response(200, json={"result": {"ok": True}})

    async with worker_env(tmp_path, responder) as (client, app, runtime, worker):
        await publish(client, "hello")
        invocation_id = await invoke_async(client, "hello")
        await worker.start(start_loops=False)
        await asyncio.gather(*(await worker.lease_and_spawn()))
        assert (await get_detail(client, invocation_id))["status"] == "succeeded"
        await worker.heartbeat_once()
        assert len((await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]) == 1
        await worker.shutdown()
        assert runtime.stop_calls == ["inst-1"]
        assert runtime.closed is True
        workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
        assert workers == []


async def test_worker_background_loops_complete_and_scale_to_zero(tmp_path):
    clock = FakeClock(1000.0)

    async def responder(runtime, instance_id, body, request):
        add_log(runtime, instance_id, "background")
        return httpx.Response(200, json={"result": {"ok": True}})

    async with worker_env(tmp_path, responder, clock=clock) as (client, app, runtime, worker):
        await publish(client, "hello", idle_ttl_seconds=1, timeout_seconds=5)
        await worker.start()
        try:
            invocation_id = await invoke_async(client, "hello")
            deadline = time.monotonic() + 3
            detail = await get_detail(client, invocation_id)
            while detail["status"] not in TERMINAL and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
                detail = await get_detail(client, invocation_id)
            assert detail["status"] == "succeeded"
            assert detail["cold_start"] is True
            workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
            assert len(workers) == 1
            # A heartbeat may still carry the snapshot from before this short
            # invocation allocated its instance. Wait for a post-success
            # heartbeat instead of assuming one already landed.
            instances = workers[0]["instances"]
            deadline = time.monotonic() + 3
            while not instances and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
                workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
                instances = workers[0]["instances"] if workers else []
            assert len(instances) == 1

            clock.now = 1002.0
            deadline = time.monotonic() + 3
            while instances and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
                workers = (await client.get("/v1/workers", headers=ADMIN_HEADERS)).json()["items"]
                instances = workers[0]["instances"] if workers else []
            assert instances == []
            assert runtime.stop_calls == ["inst-1"]
        finally:
            await worker.shutdown()
