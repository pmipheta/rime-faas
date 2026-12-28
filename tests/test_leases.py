import hashlib
import json

import pytest

from rime_faas.errors import InvalidError, NotFoundError
from rime_faas.models import PublishFunctionRequest
from rime_faas.service import RimeService
from tests.conftest import build_settings

CODE = "def handler(event, context):\n    return event\n"
IMAGE = "ghcr.io/acme/fn@sha256:" + "c" * 64


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_service(db, tmp_path, clock: Clock, **overrides: str) -> RimeService:
    env = {
        "RIME_LEASE_SECONDS": "5",
        "RIME_HEARTBEAT_SECONDS": "1",
        "RIME_OFFLINE_AFTER_SECONDS": "3",
        "RIME_MAX_ATTEMPTS": "3",
        "RIME_DEMO_STATE_DOMAIN": "local",
    }
    env.update(overrides)
    return RimeService(db, build_settings(tmp_path, **env), clock=clock)


async def publish(service: RimeService, name: str = "hello", **overrides: object) -> None:
    runtime = overrides.pop("runtime", "python")
    data: dict[str, object] = {"runtime": runtime}
    if runtime == "python":
        data["code"] = overrides.pop("code", CODE)
    else:
        data["image"] = overrides.pop("image", IMAGE)
        data["code"] = None
    data.update(overrides)
    await service.publish_function(name, PublishFunctionRequest(**data))


async def register(
    service: RimeService,
    worker_id: str,
    *,
    gpu_count: int = 0,
    max_slots: int = 4,
    state_domain: str | None = "local",
) -> dict:
    return await service.register_worker(
        worker_id,
        name=worker_id,
        runtime="docker",
        version="0.1.0",
        max_slots=max_slots,
        gpu_count=gpu_count,
        labels={"zone": "test"},
        state_domain=state_domain,
    )


async def test_register_worker_and_reregister_updates_fields(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    first = await register(service, "worker-a", gpu_count=0, max_slots=4, state_domain="local")
    assert first["id"] == "worker-a"
    assert first["registered_at"] == 1000.0
    assert first["last_heartbeat_at"] == 1000.0
    assert json.loads(first["labels_json"]) == {"zone": "test"}
    assert first["gpu_count"] == 0
    assert first["max_slots"] == 4
    assert first["state_domain"] == "local"

    clock.now = 1005.0
    second = await service.register_worker(
        "worker-a",
        name="renamed",
        runtime="kubernetes",
        version="0.2.0",
        max_slots=2,
        gpu_count=1,
        labels={"zone": "other"},
        state_domain=None,
    )
    assert second["name"] == "renamed"
    assert second["runtime"] == "kubernetes"
    assert second["version"] == "0.2.0"
    assert second["max_slots"] == 2
    assert second["gpu_count"] == 1
    assert second["state_domain"] is None
    assert second["registered_at"] == 1000.0
    assert second["last_heartbeat_at"] == 1005.0
    assert json.loads(second["labels_json"]) == {"zone": "other"}


@pytest.mark.parametrize(
    "worker_id,kwargs",
    [
        ("", {}),
        ("has space", {}),
        ("slash/id", {}),
        ("-leading", {}),
        ("x" * 129, {}),
        ("ok", {"runtime": "nomad"}),
        ("ok", {"max_slots": 0}),
        ("ok", {"max_slots": 257}),
        ("ok", {"gpu_count": -1}),
        ("ok", {"gpu_count": 65}),
        ("ok", {"state_domain": "Bad Domain"}),
        ("ok", {"labels": {"key": 1}}),
        ("ok", {"labels": {str(i): "x" for i in range(300)}}),
    ],
)
async def test_worker_registration_validation(db, tmp_path, worker_id, kwargs):
    service = make_service(db, tmp_path, Clock())
    call = {
        "name": worker_id or "x",
        "runtime": "docker",
        "version": "0.1.0",
        "max_slots": 4,
        "gpu_count": 0,
        "labels": {},
        "state_domain": None,
    }
    call.update(kwargs)
    with pytest.raises(InvalidError):
        await service.register_worker(worker_id, **call)
    assert await db.fetchone("SELECT COUNT(*) AS n FROM workers") == {"n": 0}


async def test_lease_response_contract_and_db_state(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(
        service,
        "hello",
        timeout_seconds=30,
        idle_ttl_seconds=20,
        memory_mb=128,
        cpu=0.25,
        max_concurrency=1,
        env={"API_KEY": "value"},
        description="echoes",
    )
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {"greeting": "hi"}, idempotency_key="idem-1")

    jobs = await service.lease_jobs("worker-a", 4)
    assert len(jobs) == 1
    job = jobs[0]
    assert job["invocation_id"] == created["id"]
    assert isinstance(job["lease_token"], str)
    assert len(job["lease_token"]) >= 24
    assert job["attempt"] == 1
    assert job["payload"] == {"greeting": "hi"}
    assert job["deadline_at"] == 1030.0
    assert job["queued_at"] == 1000.0
    assert job["idempotency_key"] == "idem-1"

    function = job["function"]
    assert function["id"] == 1
    assert function["name"] == "hello"
    assert function["version_id"] == 1
    assert function["version"] == 1
    assert function["runtime"] == "python"
    assert function["code"] == CODE
    assert function["image"] is None
    assert function["sha256"] == hashlib.sha256(CODE.encode()).hexdigest()
    assert function["timeout_seconds"] == 30
    assert function["idle_ttl_seconds"] == 20
    assert function["memory_mb"] == 128
    assert function["cpu"] == 0.25
    assert function["max_concurrency"] == 1
    assert function["gpu"] == 0
    assert function["stateful"] is False
    assert function["state_domain"] is None
    assert function["env"] == {"API_KEY": "value"}
    assert function["description"] == "echoes"

    row = await service.get_invocation(created["id"])
    assert row is not None
    assert row["status"] == "running"
    assert row["worker_id"] == "worker-a"
    assert row["lease_token"] == job["lease_token"]
    assert row["attempts"] == 1
    assert row["lease_expires_at"] == 1005.0
    assert row["deadline_at"] == 1030.0
    assert row["started_at"] == 1000.0
    assert row["finished_at"] is None
    assert row["cold_start"] is None
    assert await service.lease_jobs("worker-a", 4) == []


async def test_image_job_exposes_image_and_no_code(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "image-fn", runtime="image", image=IMAGE)
    await register(service, "worker-a")
    await service.create_invocation("image-fn", {})
    job = (await service.lease_jobs("worker-a", 1))[0]
    function = job["function"]
    assert function["runtime"] == "image"
    assert function["image"] == IMAGE
    assert function["code"] is None


async def test_lease_requires_registered_worker_and_valid_max_jobs(db, tmp_path):
    service = make_service(db, tmp_path, Clock())
    await publish(service)
    await service.create_invocation("hello", {})
    with pytest.raises(NotFoundError):
        await service.lease_jobs("missing", 1)
    await register(service, "worker-a")
    for bad in (0, -1, 65):
        with pytest.raises(InvalidError):
            await service.lease_jobs("worker-a", bad)
    assert await db.fetchone("SELECT status FROM invocations") == {"status": "queued"}


async def test_gpu_jobs_only_route_to_gpu_workers_without_blocking_cpu_jobs(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "cpu-fn")
    await publish(service, "gpu-fn", gpu=1)
    await service.create_invocation("gpu-fn", {})
    await service.create_invocation("cpu-fn", {})
    await register(service, "cpu-worker", gpu_count=0)

    cpu_jobs = await service.lease_jobs("cpu-worker", 5)
    assert [job["function"]["name"] for job in cpu_jobs] == ["cpu-fn"]
    gpu_rows = await service.list_invocations(function="gpu-fn")
    assert gpu_rows[0]["status"] == "queued"

    await register(service, "gpu-worker", gpu_count=1)
    gpu_jobs = await service.lease_jobs("gpu-worker", 5)
    assert [job["function"]["name"] for job in gpu_jobs] == ["gpu-fn"]
    assert gpu_jobs[0]["function"]["gpu"] == 1


async def test_stateful_jobs_require_matching_state_domain(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "counter", stateful=True, state_domain="local")
    await service.create_invocation("counter", {})

    await register(service, "domainless", state_domain=None)
    await register(service, "other-domain", state_domain="other")
    assert await service.lease_jobs("domainless", 5) == []
    assert await service.lease_jobs("other-domain", 5) == []

    await register(service, "local-domain", state_domain="local")
    jobs = await service.lease_jobs("local-domain", 5)
    assert [(job["function"]["name"], job["function"]["stateful"]) for job in jobs] == [
        ("counter", True)
    ]
    counter = jobs[0]
    assert counter["function"]["state_domain"] == "local"
    assert counter["function"]["max_concurrency"] == 1

    await publish(service, "plain")
    await service.create_invocation("plain", {})
    plain_jobs = await service.lease_jobs("domainless", 5)
    assert [(job["function"]["name"], job["function"]["stateful"]) for job in plain_jobs] == [
        ("plain", False)
    ]


async def test_lease_respects_concurrency_batch_limit_and_fifo(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello", max_concurrency=2)
    created = []
    for index in range(3):
        clock.now = 1000.0 + index
        created.append(await service.create_invocation("hello", {"i": index}))
    await register(service, "worker-a")

    first_batch = await service.lease_jobs("worker-a", 5)
    assert [job["invocation_id"] for job in first_batch] == [
        created[0]["id"],
        created[1]["id"],
    ]
    assert len({job["lease_token"] for job in first_batch}) == 2
    await register(service, "worker-b")
    assert await service.lease_jobs("worker-b", 1) == []
    assert await db.fetchone(
        "SELECT status FROM invocations WHERE id = ?", (created[2]["id"],)
    ) == {"status": "queued"}

    async with db.transaction() as tx:
        await tx.execute(
            "UPDATE invocations SET status = 'succeeded' WHERE id = ?", (created[0]["id"],)
        )
    second_batch = await service.lease_jobs("worker-a", 5)
    assert [job["invocation_id"] for job in second_batch] == [created[2]["id"]]
    assert second_batch[0]["attempt"] == 1


async def test_second_worker_cannot_lease_running_job_under_global_concurrency(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello", max_concurrency=1)
    await register(service, "worker-a")
    await register(service, "worker-b")
    created = await service.create_invocation("hello", {})
    first = await service.lease_jobs("worker-a", 1)
    assert [job["invocation_id"] for job in first] == [created["id"]]
    assert await service.lease_jobs("worker-b", 1) == []


async def test_lease_auto_reaps_expired_lease_and_reissues_with_new_token(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello", timeout_seconds=30, max_concurrency=1)
    await register(service, "worker-a")
    await register(service, "worker-b")
    created = await service.create_invocation("hello", {})
    first = (await service.lease_jobs("worker-a", 1))[0]
    assert first["attempt"] == 1

    clock.now = 1005.1
    second_batch = await service.lease_jobs("worker-b", 1)
    assert len(second_batch) == 1
    second = second_batch[0]
    assert second["invocation_id"] == created["id"]
    assert second["lease_token"] != first["lease_token"]
    assert second["attempt"] == 2
    assert second["deadline_at"] == first["deadline_at"] == 1030.0
    row = await service.get_invocation(created["id"])
    assert row["worker_id"] == "worker-b"
    assert row["started_at"] == 1000.0
    assert row["attempts"] == 2

    log_rows = await db.fetchall(
        "SELECT stream, line FROM invocation_logs WHERE invocation_id = ? ORDER BY id",
        (created["id"],),
    )
    assert any(entry["stream"] == "system" and "requeued" in entry["line"] for entry in log_rows)


async def test_reap_expired_lease_requeues_and_preserves_deadline_started(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello", timeout_seconds=30, max_concurrency=1)
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    first = (await service.lease_jobs("worker-a", 1))[0]

    clock.now = 1005.1
    assert await service.reap_expired_leases() == 1
    row = await service.get_invocation(created["id"])
    assert row["status"] == "queued"
    assert row["worker_id"] is None
    assert row["lease_token"] is None
    assert row["lease_expires_at"] is None
    assert row["attempts"] == 1
    assert row["deadline_at"] == 1030.0
    assert row["started_at"] == 1000.0
    assert row["finished_at"] is None
    assert await service.reap_expired_leases() == 0

    clock.now = 1005.2
    second = (await service.lease_jobs("worker-a", 1))[0]
    assert second["invocation_id"] == created["id"]
    assert second["attempt"] == 2
    assert second["lease_token"] != first["lease_token"]
    assert second["deadline_at"] == 1030.0
    row_again = await service.get_invocation(created["id"])
    assert row_again["started_at"] == 1000.0


async def test_reap_fails_after_max_attempts(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock, RIME_MAX_ATTEMPTS="2")
    await publish(service, "hello", timeout_seconds=30, max_concurrency=1)
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    await service.lease_jobs("worker-a", 1)
    clock.now = 1005.1
    assert await service.reap_expired_leases() == 1
    assert (await service.get_invocation(created["id"]))["status"] == "queued"

    clock.now = 1005.2
    second = (await service.lease_jobs("worker-a", 1))[0]
    assert second["attempt"] == 2
    clock.now = 1010.3
    assert await service.reap_expired_leases() == 1
    row = await service.get_invocation(created["id"])
    assert row["status"] == "failed"
    assert row["finished_at"] == 1010.3
    assert row["worker_id"] is None
    assert row["lease_token"] is None
    assert "maximum attempts" in row["error"]
    assert await service.lease_jobs("worker-a", 1) == []
    logs = await db.fetchall(
        "SELECT line FROM invocation_logs WHERE invocation_id = ? AND stream = 'system'",
        (created["id"],),
    )
    assert any("maximum attempts" in entry["line"] for entry in logs)


async def test_reap_times_out_when_deadline_passed(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock, RIME_MAX_ATTEMPTS="5")
    await publish(service, "hello", timeout_seconds=3, max_concurrency=1)
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    await service.lease_jobs("worker-a", 1)

    clock.now = 1005.1
    assert await service.reap_expired_leases() == 1
    row = await service.get_invocation(created["id"])
    assert row["status"] == "timed_out"
    assert row["finished_at"] == 1005.1
    assert row["worker_id"] is None
    assert row["lease_token"] is None
    assert "timed out" in row["error"]
    assert await service.lease_jobs("worker-a", 1) == []


async def test_queued_invocation_past_deadline_times_out_without_leasing(db, tmp_path):
    clock = Clock()
    service = make_service(
        db,
        tmp_path,
        clock,
        RIME_LEASE_SECONDS="2",
        RIME_HEARTBEAT_SECONDS="1",
        RIME_OFFLINE_AFTER_SECONDS="2",
        RIME_MAX_ATTEMPTS="5",
    )
    await publish(service, "hello", timeout_seconds=3, max_concurrency=1)
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    await service.lease_jobs("worker-a", 1)

    clock.now = 1002.1
    assert await service.reap_expired_leases() == 1
    row = await service.get_invocation(created["id"])
    assert row["status"] == "queued"
    assert row["deadline_at"] == 1003.0

    clock.now = 1003.05
    assert await service.reap_expired_leases() == 1
    row = await service.get_invocation(created["id"])
    assert row["status"] == "timed_out"
    assert row["finished_at"] == 1003.05
    assert await service.lease_jobs("worker-a", 1) == []


async def test_heartbeat_extends_only_owned_leases_and_updates_worker(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello")
    await publish(service, "world")
    await register(service, "worker-a")
    await register(service, "worker-b")
    first = await service.create_invocation("hello", {})
    second = await service.create_invocation("world", {})
    job_a = (await service.lease_jobs("worker-a", 1))[0]
    job_b = (await service.lease_jobs("worker-b", 1))[0]
    assert {job_a["invocation_id"], job_b["invocation_id"]} == {first["id"], second["id"]}

    clock.now = 1004.0
    instances = [
        {
            "function": "test",
            "version": 1,
            "state": "busy",
            "invocation_id": job_a["invocation_id"],
        }
    ]
    result = await service.heartbeat_worker("worker-a", instances)
    assert result["owned_invocations"] == [job_a["invocation_id"]]

    row_a = await service.get_invocation(job_a["invocation_id"])
    row_b = await service.get_invocation(job_b["invocation_id"])
    assert row_a["lease_expires_at"] == 1009.0
    assert row_b["lease_expires_at"] == 1005.0
    worker = await db.fetchone("SELECT * FROM workers WHERE id = ?", ("worker-a",))
    assert worker["last_heartbeat_at"] == 1004.0
    assert json.loads(worker["instances_json"]) == instances


async def test_heartbeat_reaps_expired_lease_instead_of_extending_it(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello", timeout_seconds=30)
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    first = (await service.lease_jobs("worker-a", 1))[0]
    assert first["remaining_seconds"] == pytest.approx(30.0)

    clock.now = 1005.1
    result = await service.heartbeat_worker("worker-a", [])
    assert result["owned_invocations"] == []
    row = await service.get_invocation(created["id"])
    assert row["status"] == "queued"
    assert row["attempts"] == 1
    assert row["worker_id"] is None
    assert row["lease_token"] is None
    assert row["lease_expires_at"] is None

    second = (await service.lease_jobs("worker-a", 1))[0]
    assert second["attempt"] == 2
    assert second["deadline_at"] == 1030.0
    assert second["remaining_seconds"] == pytest.approx(24.9)


async def test_heartbeat_marks_overdue_invocation_timed_out_even_with_valid_lease(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello", timeout_seconds=3)
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    await service.lease_jobs("worker-a", 1)

    clock.now = 1003.1
    result = await service.heartbeat_worker("worker-a", [])
    assert result["owned_invocations"] == []
    row = await service.get_invocation(created["id"])
    assert row["status"] == "timed_out"
    assert row["finished_at"] == 1003.1
    assert "timed out" in row["error"]
    assert row["worker_id"] is None
    assert row["lease_token"] is None


async def test_lease_after_retry_reports_shrinking_remaining_budget(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock, RIME_MAX_ATTEMPTS="5")
    await publish(service, "hello", timeout_seconds=30)
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    first = (await service.lease_jobs("worker-a", 1))[0]
    assert first["invocation_id"] == created["id"]
    assert first["remaining_seconds"] == pytest.approx(30.0)

    clock.now = 1005.1
    assert await service.reap_expired_leases() == 1
    second = (await service.lease_jobs("worker-a", 1))[0]
    assert second["attempt"] == 2
    assert second["deadline_at"] == 1030.0
    assert second["remaining_seconds"] == pytest.approx(24.9)


async def test_gpu_capacity_is_reserved_across_running_invocations(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "gpu-a", gpu=1)
    await publish(service, "gpu-b", gpu=1)
    await publish(service, "cpu", gpu=0)
    await register(service, "gpu-worker", gpu_count=1, max_slots=4)
    await register(service, "cpu-worker", gpu_count=0, max_slots=4)
    await service.create_invocation("gpu-a", {})
    await service.create_invocation("gpu-b", {})
    await service.create_invocation("cpu", {})

    jobs = await service.lease_jobs("gpu-worker", 4)
    names = [job["function"]["name"] for job in jobs]
    assert len([name for name in names if name in {"gpu-a", "gpu-b"}]) == 1
    assert "cpu" in names
    assert await service.lease_jobs("gpu-worker", 4) == []
    assert await service.lease_jobs("cpu-worker", 4) == []

    gpu_job = next(job for job in jobs if job["function"]["gpu"] == 1)
    expected_next = {"gpu-a", "gpu-b"} - {gpu_job["function"]["name"]}
    await service.complete_invocation(
        gpu_job["invocation_id"], gpu_job["lease_token"], status="succeeded", result={}
    )
    more = await service.lease_jobs("gpu-worker", 4)
    assert [job["function"]["name"] for job in more] == list(expected_next)


async def test_heartbeat_unknown_worker_and_invalid_instances(db, tmp_path):
    service = make_service(db, tmp_path, Clock())
    with pytest.raises(NotFoundError):
        await service.heartbeat_worker("missing", [])
    await register(service, "worker-a")
    for instances in (None, "not-a-list", {}, [1]):
        with pytest.raises(InvalidError):
            await service.heartbeat_worker("worker-a", instances)


async def test_deregister_requeues_running_jobs_and_removes_worker(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock)
    await publish(service, "hello", max_concurrency=1)
    await register(service, "worker-a")
    await register(service, "worker-b")
    created = await service.create_invocation("hello", {})
    await service.lease_jobs("worker-a", 1)

    result = await service.deregister_worker("worker-a")
    assert result == {"requeued": 1}
    row = await service.get_invocation(created["id"])
    assert row["status"] == "queued"
    assert row["worker_id"] is None
    assert row["attempts"] == 1
    assert row["finished_at"] is None
    assert await db.fetchone("SELECT COUNT(*) AS n FROM workers WHERE id = 'worker-a'") == {"n": 0}
    with pytest.raises(NotFoundError):
        await service.heartbeat_worker("worker-a", [])
    clock.now = 1001.0
    second = (await service.lease_jobs("worker-b", 1))[0]
    assert second["invocation_id"] == created["id"]
    assert second["attempt"] == 2
    logs = await db.fetchall(
        "SELECT line FROM invocation_logs WHERE invocation_id = ? AND stream = 'system'",
        (created["id"],),
    )
    assert any("deregistered" in entry["line"] for entry in logs)


async def test_deregister_fails_when_attempts_exhausted(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock, RIME_MAX_ATTEMPTS="1")
    await publish(service, "hello")
    await register(service, "worker-a")
    created = await service.create_invocation("hello", {})
    await service.lease_jobs("worker-a", 1)
    assert await service.deregister_worker("worker-a") == {"requeued": 0}
    row = await service.get_invocation(created["id"])
    assert row["status"] == "failed"
    assert row["finished_at"] == 1000.0
    assert "maximum attempts" in row["error"]
    assert row["worker_id"] is None


async def test_deregister_unknown_worker_is_idempotent(db, tmp_path):
    service = make_service(db, tmp_path, Clock())
    assert await service.deregister_worker("missing") == {"requeued": 0}
