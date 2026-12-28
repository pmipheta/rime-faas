import asyncio
import json

from rime_faas.models import PublishFunctionRequest
from tests.api_helpers import (
    ADMIN_HEADERS,
    CODE,
    WORKER_HEADERS,
    publish,
    running_app,
)


def log_entry(line: str, ts: float = 1.0, stream: str = "stdout") -> dict:
    return {"ts": ts, "stream": stream, "line": line}


async def publish_direct(app, name: str, *, public: bool = False) -> None:
    await app.state.service.publish_function(
        name,
        PublishFunctionRequest(runtime="python", code=CODE, public_invoke=public),
    )


async def queue_leased(app, name: str = "hello") -> tuple[dict, dict]:
    service = app.state.service
    invocation = await service.create_invocation(name, {"n": 1})
    await service.register_worker("worker-a", name="worker-a", max_slots=4)
    jobs = await service.lease_jobs("worker-a", 1)
    assert len(jobs) == 1
    return invocation, jobs[0]


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event_name = None
        data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        assert event_name is not None and data is not None
        events.append((event_name, data))
    return events


async def test_logs_api_access_admin_enabled(tmp_path):
    async with running_app(tmp_path) as (client, app):
        await publish_direct(app, "public-fn", public=True)
        await publish_direct(app, "private-fn")
        service = app.state.service
        pub_inv, pub_job = await queue_leased(app, "public-fn")
        await service.append_logs(pub_inv["id"], pub_job["lease_token"], [log_entry("public log")])
        priv_inv, priv_job = await queue_leased(app, "private-fn")
        await service.append_logs(
            priv_inv["id"], priv_job["lease_token"], [log_entry("private log")]
        )

        public_logs = await client.get(f"/v1/invocations/{pub_inv['id']}/logs")
        assert public_logs.status_code == 200
        assert [item["line"] for item in public_logs.json()["items"]] == ["public log"]

        restricted = await client.get(f"/v1/invocations/{priv_inv['id']}/logs")
        assert restricted.status_code == 401
        assert restricted.json()["code"] == "unauthorized"
        admin_logs = await client.get(
            f"/v1/invocations/{priv_inv['id']}/logs", headers=ADMIN_HEADERS
        )
        assert admin_logs.status_code == 200
        assert [item["line"] for item in admin_logs.json()["items"]] == ["private log"]
        assert (
            await client.get("/v1/invocations/inv_missing/logs", headers=ADMIN_HEADERS)
        ).status_code == 404


async def test_logs_api_admin_disabled_restriction(tmp_path):
    async with running_app(
        tmp_path,
        RIME_PUBLIC_READ="true",
        RIME_ADMIN_DISABLED="true",
        RIME_ADMIN_TOKEN="",
    ) as (client, app):
        await publish_direct(app, "public-fn", public=True)
        await publish_direct(app, "private-fn")
        service = app.state.service
        pub_inv, pub_job = await queue_leased(app, "public-fn")
        await service.append_logs(pub_inv["id"], pub_job["lease_token"], [log_entry("ok")])
        priv_inv, priv_job = await queue_leased(app, "private-fn")
        await service.append_logs(priv_inv["id"], priv_job["lease_token"], [log_entry("secret")])
        assert (await client.get(f"/v1/invocations/{priv_inv['id']}/logs")).status_code == 403
        assert (await client.get(f"/v1/invocations/{pub_inv['id']}/logs")).status_code == 200


async def test_internal_logs_and_completion_routes(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true") as (client, app):
        await publish(client, "hello")
        invoked = await client.post(
            "/v1/functions/hello/invoke",
            json={"x": 1},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        invocation_id = invoked.json()["id"]
        registered = await client.post(
            "/v1/internal/workers/register",
            json={"worker_id": "worker-a", "state_domain": "local"},
            headers=WORKER_HEADERS,
        )
        assert registered.status_code == 200
        leased = await client.post(
            "/v1/internal/jobs/lease",
            json={"worker_id": "worker-a", "max_jobs": 1},
            headers=WORKER_HEADERS,
        )
        job = leased.json()["jobs"][0]
        token = job["lease_token"]

        entries = [log_entry("one", 1.0), log_entry("two", 2.0, "stderr")]
        for headers in ({}, ADMIN_HEADERS):
            response = await client.post(
                f"/v1/internal/invocations/{invocation_id}/logs",
                json={"lease_token": token, "entries": entries},
                headers=headers,
            )
            assert response.status_code == 401
        wrong = await client.post(
            f"/v1/internal/invocations/{invocation_id}/logs",
            json={"lease_token": "wrong", "entries": entries},
            headers=WORKER_HEADERS,
        )
        assert wrong.status_code == 409
        assert wrong.json()["code"] == "lease_lost"
        appended = await client.post(
            f"/v1/internal/invocations/{invocation_id}/logs",
            json={"lease_token": token, "entries": entries},
            headers=WORKER_HEADERS,
        )
        assert appended.status_code == 200
        assert appended.json() == {"lines": 2}

        wrong_completion = await client.post(
            f"/v1/internal/invocations/{invocation_id}/complete",
            json={"lease_token": "wrong", "status": "succeeded", "result": {"ok": True}},
            headers=WORKER_HEADERS,
        )
        assert wrong_completion.status_code == 409
        assert wrong_completion.json()["code"] == "lease_lost"
        completion = await client.post(
            f"/v1/internal/invocations/{invocation_id}/complete",
            json={
                "lease_token": token,
                "status": "succeeded",
                "result": {"ok": True},
                "cold_start": True,
                "startup_ms": 15.0,
                "run_ms": 25.0,
            },
            headers=WORKER_HEADERS,
        )
        assert completion.status_code == 200
        assert completion.json() == {"id": invocation_id, "status": "succeeded"}

        detail = await client.get(f"/v1/invocations/{invocation_id}", headers=ADMIN_HEADERS)
        assert detail.status_code == 200
        body = detail.json()
        assert body["status"] == "succeeded"
        assert body["result"] == {"ok": True}
        assert body["cold_start"] is True
        assert body["queue_ms"] >= 0.0
        assert body["startup_ms"] == 15.0
        assert body["run_ms"] == 25.0
        assert body["attempts"] == 1
        assert body["payload"] == {"x": 1}
        logs = await client.get(f"/v1/invocations/{invocation_id}/logs", headers=ADMIN_HEADERS)
        assert [item["stream"] for item in logs.json()["items"]] == ["stdout", "stderr"]

        assert (
            await client.post(
                f"/v1/internal/invocations/{invocation_id}/complete",
                json={"lease_token": token, "status": "succeeded", "result": {"x": 2}},
                headers=WORKER_HEADERS,
            )
        ).status_code == 409
        assert (
            await client.post(
                f"/v1/internal/invocations/{invocation_id}/logs",
                json={"lease_token": token, "entries": entries},
                headers=WORKER_HEADERS,
            )
        ).status_code == 409


async def test_sync_invoke_waits_for_terminal_result(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true", RIME_SYNC_WAIT_SECONDS="2") as (
        client,
        app,
    ):
        await publish(client, "hello", public_invoke=True)
        service = app.state.service

        async def complete_soon() -> None:
            queued = None
            for _ in range(300):
                rows = await service.list_invocations(function="hello", status="queued")
                if rows:
                    queued = rows[0]
                    break
                await asyncio.sleep(0.01)
            if queued is None:
                return
            await service.register_worker("sync-worker", name="sync-worker", max_slots=1)
            jobs = await service.lease_jobs("sync-worker", 1)
            assert len(jobs) == 1
            await asyncio.sleep(0.05)
            await service.complete_invocation(
                queued["id"],
                jobs[0]["lease_token"],
                status="succeeded",
                result={"ok": True},
                cold_start=True,
                startup_ms=10.0,
                run_ms=20.0,
            )

        task = asyncio.create_task(complete_soon())
        try:
            response = await client.post("/v1/functions/hello/invoke", json={"x": 1})
        finally:
            await task
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "succeeded"
        assert body["result"] == {"ok": True}
        assert body["cold_start"] is True
        assert body["startup_ms"] == 10.0
        assert body["attempts"] == 1


async def test_sse_stream_for_finished_invocation(tmp_path):
    async with running_app(tmp_path) as (client, app):
        await publish_direct(app, "private-fn")
        service = app.state.service
        invocation, job = await queue_leased(app, "private-fn")
        await service.append_logs(
            invocation["id"],
            job["lease_token"],
            [log_entry("hello", 1.0), log_entry("world", 2.0, "stderr")],
        )
        await service.complete_invocation(
            invocation["id"],
            job["lease_token"],
            status="succeeded",
            result={"ok": True},
            cold_start=True,
            startup_ms=5.0,
            run_ms=7.0,
        )
        unauth = await client.get(f"/v1/invocations/{invocation['id']}/stream")
        assert unauth.status_code == 401
        response = await client.get(
            f"/v1/invocations/{invocation['id']}/stream", headers=ADMIN_HEADERS
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = parse_sse(response.text)
        assert events[0][0] == "status"
        assert events[0][1]["status"] == "succeeded"
        log_events = [data for name, data in events if name == "log"]
        assert [event["line"] for event in log_events] == ["hello", "world"]
        assert events[-1][0] == "done"
        assert events[-1][1]["id"] == invocation["id"]
        assert "payload" not in events[0][1]


async def test_overview_workers_and_metrics_endpoints(tmp_path):
    async with running_app(tmp_path) as (client, app):
        await publish(client, "hello")
        invoked = await client.post(
            "/v1/functions/hello/invoke",
            json={},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        invocation_id = invoked.json()["id"]
        await client.post(
            "/v1/internal/workers/register",
            json={
                "worker_id": "worker-a",
                "name": "worker-a",
                "runtime": "docker",
                "version": "0.1.0",
                "max_slots": 4,
                "gpu_count": 0,
                "state_domain": "local",
            },
            headers=WORKER_HEADERS,
        )
        lease = await client.post(
            "/v1/internal/jobs/lease",
            json={"worker_id": "worker-a", "max_jobs": 1},
            headers=WORKER_HEADERS,
        )
        assert lease.json()["jobs"][0]["invocation_id"] == invocation_id
        await client.post(
            "/v1/internal/workers/worker-a/heartbeat",
            json={"instances": [{"function": "hello", "version": 1, "state": "busy"}]},
            headers=WORKER_HEADERS,
        )
        for path in ("/v1/overview", "/v1/workers", "/metrics"):
            assert (await client.get(path)).status_code == 401

        workers = await client.get("/v1/workers", headers=ADMIN_HEADERS)
        assert workers.status_code == 200
        items = workers.json()["items"]
        assert [worker["id"] for worker in items] == ["worker-a"]
        assert items[0]["online"] is True
        assert items[0]["instances"] == [{"function": "hello", "version": 1, "state": "busy"}]

        overview = await client.get("/v1/overview", headers=ADMIN_HEADERS)
        assert overview.status_code == 200
        data = overview.json()
        assert [fn["name"] for fn in data["functions"]] == ["hello"]
        assert data["functions"][0]["replicas"] == 1
        assert data["functions"][0]["running"] == 1
        assert data["functions"][0]["queued"] == 0
        assert data["stats"]["functions"] == 1
        assert data["stats"]["running"] == 1
        assert data["stats"]["warm_replicas"] == 1
        assert data["stats"]["online_workers"] == 1
        assert data["invocations"][0]["id"] == invocation_id
        for key in ("payload", "result", "error"):
            assert key not in data["invocations"][0]
        assert data["generated_at"].endswith("Z")

        metrics = await client.get("/metrics", headers=ADMIN_HEADERS)
        assert metrics.status_code == 200
        assert metrics.headers["content-type"].startswith("text/plain")
        text = metrics.text
        for line in (
            'rime_info{version="0.1.0"} 1',
            "rime_functions 1",
            "rime_workers_online 1",
            'rime_warm_instances{function="hello"} 1',
            'rime_queue_depth{function="hello"} 0',
            'rime_running_invocations{function="hello"} 1',
            'rime_invocation_status_total{function="hello",status="running"} 1',
            'rime_warm_starts_total{function="hello"} 0',
        ):
            assert line in text


async def test_public_read_allows_overview_and_metrics(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true") as (client, app):
        await publish(client, "hello")
        assert (await client.get("/v1/overview")).status_code == 200
        assert (await client.get("/v1/workers")).status_code == 200
        metrics = await client.get("/metrics")
        assert metrics.status_code == 200
        assert "rime_functions 1" in metrics.text
