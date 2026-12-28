import json

from rime_faas.models import PublishFunctionRequest
from tests.api_helpers import (
    ADMIN_HEADERS,
    CODE,
    WORKER_HEADERS,
    publish,
    running_app,
)

TERMINAL = {"succeeded", "failed", "timed_out"}


async def test_health_system_and_auth_shapes(tmp_path):
    async with running_app(tmp_path) as (client, app):
        response = await client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

        system = (await client.get("/v1/system")).json()
        assert system["name"] == "Rime"
        assert system["version"]
        assert system["admin_enabled"] is True
        assert system["public_read"] is False
        assert system["max_timeout_seconds"] == 86400.0

        auth = (await client.get("/v1/auth")).json()
        assert auth == {"admin": False, "admin_enabled": True, "public_read": False, "read": False}
        auth = (await client.get("/v1/auth", headers=ADMIN_HEADERS)).json()
        assert auth == {"admin": True, "admin_enabled": True, "public_read": False, "read": True}
        auth = (await client.get("/v1/auth", headers={"Authorization": "Bearer wrong"})).json()
        assert auth["admin"] is False
        assert auth["read"] is False


async def test_public_read_controls_metadata_reads(tmp_path):
    async with running_app(tmp_path / "private") as (client, app):
        response = await client.get("/v1/functions")
        assert response.status_code == 401
        assert response.json()["code"] == "unauthorized"
        assert response.headers["www-authenticate"].lower().startswith("bearer")
        response = await client.get("/v1/functions", headers={"Authorization": "Bearer wrong"})
        assert response.status_code == 401
        assert await publish(client) is not None
        response = await client.get("/v1/functions", headers=ADMIN_HEADERS)
        assert response.status_code == 200
        assert [item["name"] for item in response.json()] == ["hello"]

    async with running_app(tmp_path / "public", RIME_PUBLIC_READ="true") as (client, app):
        assert (await client.get("/v1/functions")).status_code == 200


async def test_admin_disabled_mode_and_sensitive_invocation_boundary(tmp_path):
    async with running_app(
        tmp_path / "demo",
        RIME_PUBLIC_READ="true",
        RIME_ADMIN_DISABLED="true",
        RIME_ADMIN_TOKEN="",
    ) as (client, app):
        auth = (await client.get("/v1/auth", headers=ADMIN_HEADERS)).json()
        assert auth == {"admin": False, "admin_enabled": False, "public_read": True, "read": True}
        assert (await client.get("/v1/functions")).status_code == 200
        denied = await client.put("/v1/functions/new", json={"runtime": "python", "code": CODE})
        assert denied.status_code == 403
        assert denied.json()["code"] in {"admin_disabled", "unauthorized"}
        assert (await client.get("/v1/functions/new")).status_code == 404

        service = app.state.service
        await service.publish_function(
            "private-fn",
            PublishFunctionRequest(runtime="python", code=CODE, public_invoke=False),
        )
        await service.publish_function(
            "public-fn",
            PublishFunctionRequest(runtime="python", code=CODE, public_invoke=True),
        )
        private = await service.create_invocation("private-fn", {"secret": "x"})
        public = await service.create_invocation("public-fn", {"hello": "world"})

        hidden = await client.get(f"/v1/invocations/{private['id']}")
        assert hidden.status_code == 403
        assert hidden.json()["code"] == "details_restricted"
        shown = await client.get(f"/v1/invocations/{public['id']}")
        assert shown.status_code == 200
        assert shown.json()["payload"] == {"hello": "world"}

    async with running_app(
        tmp_path / "closed",
        RIME_PUBLIC_READ="false",
        RIME_ADMIN_DISABLED="true",
        RIME_ADMIN_TOKEN="",
    ) as (client, app):
        response = await client.get("/v1/functions")
        assert response.status_code == 403
        assert response.json()["code"] == "read_access_disabled"


async def test_publish_roundtrip_and_versions_via_api(tmp_path):
    async with running_app(tmp_path) as (client, app):
        first = await publish(client, "hello")
        assert first.status_code == 201
        body = first.json()
        assert body["version"]["version"] == 1
        assert body["function"]["current_version"]["version"] == 1
        assert "code" not in json.dumps(body)
        assert "env" not in body["version"]

        second = await publish(
            client,
            "hello",
            code=CODE + "\n",
            description="second",
            timeout_seconds=900,
            public_invoke=True,
        )
        assert second.status_code == 201
        assert second.json()["version"]["version"] == 2
        detail = await client.get("/v1/functions/hello", headers=ADMIN_HEADERS)
        assert detail.status_code == 200
        assert [version["version"] for version in detail.json()["versions"]] == [1, 2]
        assert detail.json()["current_version"]["timeout_seconds"] == 900
        assert (await client.get("/v1/functions/missing", headers=ADMIN_HEADERS)).status_code == 404


async def test_publish_validation_and_auth(tmp_path):
    async with running_app(tmp_path) as (client, app):
        for body in [
            {"runtime": "python"},
            {"runtime": "python", "code": "x = 1\n"},
            {"runtime": "python", "code": CODE, "extra": 1},
            {"runtime": "image", "image": "bad image"},
        ]:
            response = await client.put("/v1/functions/hello", json=body, headers=ADMIN_HEADERS)
            assert response.status_code == 422
        assert (
            await client.put("/v1/functions/hello", json={"runtime": "python", "code": CODE})
        ).status_code == 401
        response = await client.put(
            "/v1/functions/Bad_Name",
            json={"runtime": "python", "code": CODE},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 422
        assert response.json()["code"] == "invalid_request"
        assert (
            await client.put(
                "/v1/functions/hello",
                json={"runtime": "python", "code": CODE},
                headers=WORKER_HEADERS,
            )
        ).status_code == 401


async def test_invoke_async_and_response_redaction(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true") as (client, app):
        await publish(client, "hello")
        response = await client.post(
            "/v1/functions/hello/invoke",
            json={"x": 1},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        assert response.status_code == 202
        created = response.json()
        invocation_id = created["id"]
        assert invocation_id.startswith("inv_")
        assert created["function"] == "hello"
        assert created["version"] == 1
        assert created["status"] == "queued"
        assert created["payload"] == {"x": 1}
        assert created["result"] is None
        assert created["error"] is None
        assert created["urls"]["self"] == f"/v1/invocations/{invocation_id}"
        assert created["public_invoke"] is False

        listing = await client.get("/v1/invocations")
        assert listing.status_code == 200
        items = listing.json()["items"]
        assert [item["id"] for item in items] == [invocation_id]
        summary = items[0]
        assert "payload" not in summary
        assert "result" not in summary
        assert "error" not in summary
        assert summary["status"] == "queued"

        detail = await client.get(f"/v1/invocations/{invocation_id}", headers=ADMIN_HEADERS)
        assert detail.status_code == 200
        assert detail.json()["payload"] == {"x": 1}

        assert (await client.get(f"/v1/invocations/{invocation_id}")).status_code == 401
        assert (
            await client.get(f"/v1/invocations/{invocation_id}", headers=WORKER_HEADERS)
        ).status_code == 401
        assert (await client.get("/v1/invocations/inv_missing")).status_code == 404


async def test_sync_invoke_returns_202_while_queued(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true") as (client, app):
        await publish(client, "hello", public_invoke=True)
        response = await client.post("/v1/functions/hello/invoke", json={})
        assert response.status_code == 202
        assert response.json()["status"] == "queued"


async def test_public_invoke_rate_limit_and_admin_bypass(tmp_path):
    async with running_app(
        tmp_path,
        RIME_PUBLIC_READ="true",
        RIME_PUBLIC_INVOKE_PER_MINUTE="2",
        RIME_PUBLIC_INVOKE_WINDOW_SECONDS="60",
    ) as (client, app):
        await publish(client, "hello", public_invoke=True)
        await publish(client, "private")
        for _ in range(2):
            response = await client.post(
                "/v1/functions/hello/invoke", json={}, headers={"X-Rime-Async": "true"}
            )
            assert response.status_code == 202
        limited = await client.post(
            "/v1/functions/hello/invoke", json={}, headers={"X-Rime-Async": "true"}
        )
        assert limited.status_code == 429
        assert limited.json()["code"] == "rate_limited"
        assert int(limited.headers["retry-after"]) >= 1

        allowed = await client.post(
            "/v1/functions/hello/invoke",
            json={},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        assert allowed.status_code == 202
        denied = await client.post(
            "/v1/functions/private/invoke", json={}, headers={"X-Rime-Async": "true"}
        )
        assert denied.status_code == 401
        assert (await client.get("/v1/functions")).status_code == 200


async def test_invoke_unknown_function_and_body_errors(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true", RIME_MAX_PAYLOAD_BYTES="96") as (
        client,
        app,
    ):
        await publish(client, "hello", public_invoke=True)
        missing = await client.post(
            "/v1/functions/missing/invoke", json={}, headers={"X-Rime-Async": "true"}
        )
        assert missing.status_code == 404

        invalid = await client.post(
            "/v1/functions/hello/invoke",
            content=b"{not-json",
            headers={"X-Rime-Async": "true"},
        )
        assert invalid.status_code == 400
        assert invalid.json()["code"] == "invalid_json"

        oversized = await client.post(
            "/v1/functions/hello/invoke",
            content=json.dumps({"text": "x" * 200}).encode(),
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        assert oversized.status_code == 413
        assert oversized.json()["code"] == "payload_too_large"

        empty = await client.post(
            "/v1/functions/hello/invoke",
            content=b"",
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        assert empty.status_code == 202
        assert empty.json()["payload"] == {}
        listing = await client.get("/v1/invocations", headers=ADMIN_HEADERS)
        assert len(listing.json()["items"]) == 1


async def test_invoke_rejects_oversized_content_length_without_reading_body(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true", RIME_MAX_PAYLOAD_BYTES="20") as (
        client,
        app,
    ):
        await publish(client, "hello", public_invoke=True)
        pulled = 0

        async def chunks():
            nonlocal pulled
            for _ in range(8):
                pulled += 1
                yield b"x" * 16

        response = await client.post(
            "/v1/functions/hello/invoke",
            content=chunks(),
            headers={
                "Content-Type": "application/json",
                "Content-Length": "128",
                "X-Rime-Async": "true",
            },
        )
        assert response.status_code == 413
        assert response.json()["code"] == "payload_too_large"
        assert pulled == 0


async def test_invoke_stops_reading_chunked_body_once_it_exceeds_limit(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true", RIME_MAX_PAYLOAD_BYTES="20") as (
        client,
        app,
    ):
        await publish(client, "hello", public_invoke=True)
        pulled = 0

        async def chunks():
            nonlocal pulled
            for _ in range(100):
                pulled += 1
                yield b"x" * 8

        response = await client.post(
            "/v1/functions/hello/invoke",
            content=chunks(),
            headers={"Content-Type": "application/json", "X-Rime-Async": "true"},
        )
        assert response.status_code == 413
        assert response.json()["code"] == "payload_too_large"
        assert pulled <= 3


async def test_invoke_idempotency_replay_via_headers(tmp_path):
    async with running_app(tmp_path, RIME_PUBLIC_READ="true") as (client, app):
        await publish(client, "hello")
        headers = {**ADMIN_HEADERS, "X-Rime-Async": "true", "Idempotency-Key": "same-key"}
        first = await client.post("/v1/functions/hello/invoke", json={"n": 1}, headers=headers)
        second = await client.post("/v1/functions/hello/invoke", json={"n": 2}, headers=headers)
        assert first.status_code == second.status_code == 202
        assert first.json()["id"] == second.json()["id"]
        assert second.json()["payload"] == {"n": 1}
        different = await client.post(
            "/v1/functions/hello/invoke",
            json={"n": 3},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true", "Idempotency-Key": "other-key"},
        )
        assert different.json()["id"] != first.json()["id"]
        long_key = await client.post(
            "/v1/functions/hello/invoke",
            json={},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true", "Idempotency-Key": "x" * 256},
        )
        assert long_key.status_code == 422
        assert long_key.json()["code"] == "invalid_request"
        listing = await client.get("/v1/invocations", headers=ADMIN_HEADERS)
        assert len(listing.json()["items"]) == 2


async def test_delete_function_and_active_conflict(tmp_path):
    async with running_app(tmp_path) as (client, app):
        await publish(client, "hello")
        deleted = await client.delete("/v1/functions/hello", headers=ADMIN_HEADERS)
        assert deleted.status_code == 204
        assert (await client.get("/v1/functions/hello", headers=ADMIN_HEADERS)).status_code == 404
        assert (
            await client.delete("/v1/functions/missing", headers=ADMIN_HEADERS)
        ).status_code == 404

        await publish(client, "hello")
        await client.post(
            "/v1/functions/hello/invoke",
            json={},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        conflict = await client.delete("/v1/functions/hello", headers=ADMIN_HEADERS)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "conflict"
        assert (await client.delete("/v1/functions/hello")).status_code == 401


async def test_internal_worker_lease_heartbeat_deregister_flow(tmp_path):
    async with running_app(tmp_path) as (client, app):
        await publish(client, "hello", max_concurrency=1)
        invoked = await client.post(
            "/v1/functions/hello/invoke",
            json={"n": 1},
            headers={**ADMIN_HEADERS, "X-Rime-Async": "true"},
        )
        invocation_id = invoked.json()["id"]

        for headers in ({}, ADMIN_HEADERS, {"Authorization": "Bearer wrong"}):
            response = await client.post(
                "/v1/internal/workers/register",
                json={"worker_id": "worker-a"},
                headers=headers,
            )
            assert response.status_code == 401

        registered = await client.post(
            "/v1/internal/workers/register",
            json={
                "worker_id": "worker-a",
                "name": "worker-a",
                "runtime": "docker",
                "version": "test",
                "max_slots": 4,
                "gpu_count": 0,
                "labels": {"zone": "test"},
                "state_domain": "local",
            },
            headers=WORKER_HEADERS,
        )
        assert registered.status_code == 200
        assert registered.json()["worker_id"] == "worker-a"

        leased = await client.post(
            "/v1/internal/jobs/lease",
            json={"worker_id": "worker-a", "max_jobs": 4},
            headers=WORKER_HEADERS,
        )
        assert leased.status_code == 200
        jobs = leased.json()["jobs"]
        assert len(jobs) == 1
        job = jobs[0]
        assert job["invocation_id"] == invocation_id
        assert job["attempt"] == 1
        assert job["function"]["name"] == "hello"
        assert job["function"]["code"] == CODE
        assert "lease_token" in job
        assert (
            await client.post(
                "/v1/internal/jobs/lease",
                json={"worker_id": "worker-a", "max_jobs": 4},
                headers=WORKER_HEADERS,
            )
        ).json()["jobs"] == []

        heartbeat = await client.post(
            "/v1/internal/workers/worker-a/heartbeat",
            json={
                "instances": [
                    {
                        "function": "hello",
                        "version": 1,
                        "state": "busy",
                        "invocation_id": invocation_id,
                    }
                ]
            },
            headers=WORKER_HEADERS,
        )
        assert heartbeat.status_code == 200
        assert heartbeat.json()["owned_invocations"] == [invocation_id]

        deregistered = await client.post(
            "/v1/internal/workers/worker-a/deregister", headers=WORKER_HEADERS
        )
        assert deregistered.status_code == 200
        assert deregistered.json() == {"requeued": 1}

        await client.post(
            "/v1/internal/workers/register",
            json={"worker_id": "worker-b", "state_domain": "local"},
            headers=WORKER_HEADERS,
        )
        retried = await client.post(
            "/v1/internal/jobs/lease",
            json={"worker_id": "worker-b", "max_jobs": 1},
            headers=WORKER_HEADERS,
        )
        retry_jobs = retried.json()["jobs"]
        assert len(retry_jobs) == 1
        assert retry_jobs[0]["invocation_id"] == invocation_id
        assert retry_jobs[0]["attempt"] == 2


async def test_privileged_routes_authenticate_before_body_validation(tmp_path):
    async with running_app(tmp_path / "enabled") as (client, app):
        bad_body = {"runtime": "python", "code": "x = 1\n"}
        unauthorized = await client.put("/v1/functions/new", json=bad_body)
        assert unauthorized.status_code == 401
        assert unauthorized.json()["code"] == "unauthorized"
        wrong = await client.put("/v1/functions/new", json=bad_body, headers=WORKER_HEADERS)
        assert wrong.status_code == 401
        assert (await client.delete("/v1/functions/new")).status_code == 401
        internal_bad = await client.post("/v1/internal/workers/register", json={"unexpected": True})
        assert internal_bad.status_code == 401
        internal_wrong = await client.post(
            "/v1/internal/workers/register",
            json={"unexpected": True},
            headers=ADMIN_HEADERS,
        )
        assert internal_wrong.status_code == 401
        malformed_internal = await client.post(
            "/v1/internal/jobs/lease",
            content=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        assert malformed_internal.status_code == 401

    async with running_app(
        tmp_path / "disabled",
        RIME_ADMIN_DISABLED="true",
        RIME_ADMIN_TOKEN="",
        RIME_PUBLIC_READ="true",
    ) as (client, app):
        denied = await client.put(
            "/v1/functions/new", json={"runtime": "python", "code": "x = 1\n"}
        )
        assert denied.status_code == 403
        assert denied.json()["code"] == "admin_disabled"
        assert (await client.delete("/v1/functions/new")).status_code == 403
