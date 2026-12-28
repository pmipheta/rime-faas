import math

import pytest

from rime_faas.errors import InvalidError, LeaseLostError, NotFoundError
from rime_faas.models import PublishFunctionRequest
from rime_faas.service import RimeService
from tests.conftest import build_settings

CODE = "def handler(event, context):\n    return {'ok': True}\n"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_service(db, tmp_path, clock, **overrides):
    env = {
        "RIME_LEASE_SECONDS": "5",
        "RIME_HEARTBEAT_SECONDS": "1",
        "RIME_OFFLINE_AFTER_SECONDS": "15",
        "RIME_MAX_ATTEMPTS": "3",
    }
    env.update(overrides)
    return RimeService(db, build_settings(tmp_path, **env), clock=clock)


async def setup_leased(db, tmp_path, clock, *, name="hello", function_overrides=None, **overrides):
    service = make_service(db, tmp_path, clock, **overrides)
    function = {"runtime": "python", "code": CODE}
    function.update(function_overrides or {})
    await service.publish_function(name, PublishFunctionRequest(**function))
    await service.register_worker(
        "worker-a",
        name="worker-a",
        max_slots=4,
        gpu_count=0,
        state_domain=None,
    )
    invocation = await service.create_invocation(name, {"n": 1})
    jobs = await service.lease_jobs("worker-a", 1)
    assert len(jobs) == 1
    return service, invocation, jobs[0]


def entry(ts: float, line: str, stream: str = "stdout") -> dict:
    return {"ts": ts, "stream": stream, "line": line}


async def test_complete_success_stores_result_metrics_and_clears_lease(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(db, tmp_path, clock)
    clock.now = 1002.0
    row = await service.complete_invocation(
        invocation["id"],
        job["lease_token"],
        status="succeeded",
        result={"ok": True, "n": 1},
        cold_start=True,
        startup_ms=120.5,
        run_ms=45.25,
    )
    assert row["status"] == "succeeded"
    assert row["result_json"] == '{"ok":true,"n":1}'
    assert row["error"] is None
    assert row["finished_at"] == 1002.0
    assert row["cold_start"] == 1
    assert row["startup_ms"] == 120.5
    assert row["run_ms"] == 45.25
    assert row["queue_ms"] == 0.0
    assert row["lease_token"] is None
    assert row["lease_expires_at"] is None
    assert row["worker_id"] == "worker-a"
    assert row["attempts"] == 1
    assert row["updated_at"] == 1002.0


async def test_completion_failure_timeout_and_validation(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(db, tmp_path, clock)
    failed = await service.complete_invocation(
        invocation["id"],
        job["lease_token"],
        status="failed",
        error="handler exploded",
        result={"ignored": True},
        cold_start=False,
        startup_ms=0,
        run_ms=10,
    )
    assert failed["status"] == "failed"
    assert failed["error"] == "handler exploded"
    assert failed["result_json"] is None
    assert failed["cold_start"] == 0

    service2, invocation2, job2 = await setup_leased(db, tmp_path / "second", clock, name="hello")
    timed = await service2.complete_invocation(
        invocation2["id"],
        job2["lease_token"],
        status="timed_out",
        error="timeout after 30s",
        cold_start=True,
        run_ms=30000,
    )
    assert timed["status"] == "timed_out"
    assert timed["error"] == "timeout after 30s"

    service3, invocation3, job3 = await setup_leased(db, tmp_path / "third", clock, name="hello")
    token = job3["lease_token"]
    with pytest.raises(InvalidError):
        await service3.complete_invocation(invocation3["id"], token, status="failed", error="")
    with pytest.raises(InvalidError):
        await service3.complete_invocation(
            invocation3["id"], token, status="succeeded", error="not allowed"
        )
    with pytest.raises(InvalidError):
        await service3.complete_invocation(invocation3["id"], token, status="queued")
    with pytest.raises(InvalidError):
        await service3.complete_invocation(
            invocation3["id"], token, status="succeeded", startup_ms=-1
        )
    with pytest.raises(InvalidError):
        await service3.complete_invocation(
            invocation3["id"], token, status="succeeded", run_ms=math.nan
        )
    still_running = await service3.get_invocation(invocation3["id"])
    assert still_running["status"] == "running"


async def test_completion_fencing_unknown_and_double_complete(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(db, tmp_path, clock)
    with pytest.raises(NotFoundError):
        await service.complete_invocation(
            "inv_missing", job["lease_token"], status="succeeded", result=None
        )
    with pytest.raises(LeaseLostError) as error:
        await service.complete_invocation(
            invocation["id"], "wrong-token", status="succeeded", result={"x": 1}
        )
    assert error.value.status_code == 409
    assert error.value.code == "lease_lost"
    row = await service.get_invocation(invocation["id"])
    assert row["status"] == "running"
    assert row["result_json"] is None

    await service.complete_invocation(
        invocation["id"], job["lease_token"], status="succeeded", result={"x": 1}
    )
    with pytest.raises(LeaseLostError):
        await service.complete_invocation(
            invocation["id"], job["lease_token"], status="succeeded", result={"x": 2}
        )
    row = await service.get_invocation(invocation["id"])
    assert row["status"] == "succeeded"
    assert row["result_json"] == '{"x":1}'


async def test_completion_rejects_non_json_result_and_late_completion(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(db, tmp_path, clock)
    with pytest.raises(InvalidError):
        await service.complete_invocation(
            invocation["id"], job["lease_token"], status="succeeded", result={"bad": {1, 2}}
        )
    still_running = await service.get_invocation(invocation["id"])
    assert still_running["status"] == "running"

    clock.now = 1005.1
    assert await service.reap_expired_leases() == 1
    clock.now = 1005.2
    second = (await service.lease_jobs("worker-a", 1))[0]
    with pytest.raises(LeaseLostError):
        await service.complete_invocation(
            invocation["id"], job["lease_token"], status="succeeded", result={}
        )
    with pytest.raises(LeaseLostError):
        await service.append_logs(invocation["id"], job["lease_token"], [entry(1005.3, "late")])
    done = await service.complete_invocation(
        invocation["id"], second["lease_token"], status="succeeded", result={"ok": True}
    )
    assert done["attempts"] == 2


async def test_completion_after_deadline_marks_timed_out_even_with_valid_lease(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(
        db, tmp_path, clock, function_overrides={"timeout_seconds": 2}
    )
    assert job["remaining_seconds"] == pytest.approx(2.0)

    clock.now = 1002.1
    with pytest.raises(LeaseLostError) as error:
        await service.complete_invocation(
            invocation["id"], job["lease_token"], status="succeeded", result={"late": True}
        )
    assert error.value.status_code == 409
    assert error.value.code == "lease_lost"
    row = await service.get_invocation(invocation["id"])
    assert row["status"] == "timed_out"
    assert row["finished_at"] == 1002.1
    assert row["error"] == "invocation timed out"
    assert row["result_json"] is None
    assert row["worker_id"] is None
    assert row["lease_token"] is None
    assert row["lease_expires_at"] is None


async def test_logs_after_deadline_mark_timed_out_and_are_rejected(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(
        db, tmp_path, clock, function_overrides={"timeout_seconds": 2}
    )
    token = job["lease_token"]
    assert (
        await service.append_logs(invocation["id"], token, [entry(1001.0, "before deadline")]) == 1
    )

    clock.now = 1002.1
    with pytest.raises(LeaseLostError):
        await service.append_logs(invocation["id"], token, [entry(1002.0, "too late")])
    row = await service.get_invocation(invocation["id"])
    assert row["status"] == "timed_out"
    assert row["finished_at"] == 1002.1
    logs = await service.get_logs(invocation["id"])
    assert [item["line"] for item in logs if item["stream"] == "stdout"] == ["before deadline"]
    assert logs[-1]["stream"] == "system"
    assert "timed out" in logs[-1]["line"]


async def test_logs_append_read_ownership_and_invalid_entries(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(db, tmp_path, clock)
    token = job["lease_token"]
    assert await service.get_logs(invocation["id"]) == []

    n = await service.append_logs(
        invocation["id"],
        token,
        [entry(1001.0, "hello"), entry(1001.1, "oops", "stderr")],
    )
    assert n == 2
    logs = await service.get_logs(invocation["id"])
    assert [(item["stream"], item["line"]) for item in logs] == [
        ("stdout", "hello"),
        ("stderr", "oops"),
    ]
    assert [item["id"] for item in logs] == sorted(item["id"] for item in logs)
    first_id = logs[0]["id"]
    later = await service.get_logs(invocation["id"], after_id=first_id)
    assert [item["line"] for item in later] == ["oops"]

    with pytest.raises(NotFoundError):
        await service.get_logs("inv_missing")
    with pytest.raises(NotFoundError):
        await service.append_logs("inv_missing", token, [entry(1.0, "x")])
    with pytest.raises(LeaseLostError):
        await service.append_logs(invocation["id"], "wrong", [entry(1.0, "x")])
    for bad in (
        None,
        "not-a-list",
        [{"ts": 1.0, "stream": "stdout"}],
        [{"ts": "bad", "stream": "stdout", "line": "x"}],
        [{"ts": 1.0, "stream": "other", "line": "x"}],
        [{"ts": 1.0, "stream": "stdout", "line": 3}],
        [{"ts": math.nan, "stream": "stdout", "line": "x"}],
    ):
        with pytest.raises(InvalidError):
            await service.append_logs(invocation["id"], token, bad)


async def test_logs_replace_and_line_cap(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(
        db, tmp_path, clock, RIME_MAX_LOG_LINES="3", RIME_MAX_LOG_BYTES="1000"
    )
    token = job["lease_token"]
    await service.append_logs(invocation["id"], token, [entry(1.0, "old-one")])
    assert [item["line"] for item in await service.get_logs(invocation["id"])] == ["old-one"]

    inserted = await service.append_logs(
        invocation["id"],
        token,
        [entry(float(i), f"line-{i}", "stderr" if i % 2 else "stdout") for i in range(5)],
        replace=True,
    )
    logs = await service.get_logs(invocation["id"])
    assert inserted == 3
    assert [item["line"] for item in logs] == ["line-0", "line-1", "line-2", "[logs truncated]"]
    assert logs[-1]["stream"] == "system"
    assert "old-one" not in [item["line"] for item in logs]

    await service.append_logs(invocation["id"], token, [entry(9.0, "line-6")])
    logs_again = await service.get_logs(invocation["id"])
    assert logs_again == logs

    await service.append_logs(invocation["id"], token, [entry(10.0, "fresh")], replace=True)
    fresh = await service.get_logs(invocation["id"])
    assert [item["line"] for item in fresh] == ["fresh"]
    assert all(item["stream"] != "system" for item in fresh)


async def test_logs_byte_cap(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(
        db, tmp_path, clock, RIME_MAX_LOG_LINES="100", RIME_MAX_LOG_BYTES="30"
    )
    token = job["lease_token"]
    inserted = await service.append_logs(
        invocation["id"], token, [entry(1.0, "a" * 20), entry(2.0, "b" * 20)]
    )
    assert inserted == 1
    logs = await service.get_logs(invocation["id"])
    assert [item["line"] for item in logs] == ["a" * 20, "[logs truncated]"]
    assert logs[-1]["stream"] == "system"
    await service.append_logs(invocation["id"], token, [entry(3.0, "c")])
    logs_again = await service.get_logs(invocation["id"])
    assert logs_again == logs


async def test_logs_rejected_after_completion_and_system_logs_survive(db, tmp_path):
    clock = Clock()
    service, invocation, job = await setup_leased(db, tmp_path, clock)
    token = job["lease_token"]
    await service.append_logs(invocation["id"], token, [entry(1.0, "before done")])
    await service.complete_invocation(
        invocation["id"], token, status="succeeded", result={"ok": True}
    )
    with pytest.raises(LeaseLostError):
        await service.append_logs(invocation["id"], token, [entry(2.0, "too late")])
    assert [item["line"] for item in await service.get_logs(invocation["id"])] == ["before done"]


async def test_get_workers_online_instances_and_labels(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock, RIME_OFFLINE_AFTER_SECONDS="5")
    await service.register_worker(
        "worker-a",
        name="alpha",
        runtime="docker",
        version="0.1.0",
        max_slots=4,
        gpu_count=1,
        labels={"zone": "local"},
        state_domain="local",
    )
    await service.register_worker("worker-b", name="beta", gpu_count=0)
    clock.now = 1002.0
    instances = [
        {
            "function": "hello",
            "version": 1,
            "state": "idle",
            "instance_id": "abc",
            "last_used_at": 1002.0,
        }
    ]
    await service.heartbeat_worker("worker-a", instances)
    clock.now = 1006.0
    workers = await service.get_workers()
    by_id = {worker["id"]: worker for worker in workers}
    assert by_id["worker-a"]["online"] is True
    assert by_id["worker-b"]["online"] is False
    assert by_id["worker-a"]["instances"] == instances
    assert by_id["worker-a"]["labels"] == {"zone": "local"}
    assert by_id["worker-a"]["state_domain"] == "local"
    assert by_id["worker-a"]["gpu_count"] == 1
    assert by_id["worker-a"]["last_heartbeat_at"].endswith("Z")
    assert by_id["worker-b"]["last_heartbeat_at"] == "1970-01-01T00:16:40.000Z"


def logs_from(raw: str) -> dict[str, str]:
    result = {}
    for line in raw.splitlines():
        if line.startswith("#"):
            continue
        if not line.strip():
            continue
        name, value = line.rsplit(" ", 1)
        result[name] = value
    return result


async def test_overview_stats_functions_and_workers(db, tmp_path):
    clock = Clock(1000.0)
    service = make_service(db, tmp_path, clock)
    await service.publish_function("hello", PublishFunctionRequest(runtime="python", code=CODE))
    await service.publish_function("world", PublishFunctionRequest(runtime="python", code=CODE))
    await service.register_worker("worker-a", name="worker-a", max_slots=4)
    service_clock = clock
    inv1 = await service.create_invocation("hello", {})
    clock.now = 1000.0
    job1 = (await service.lease_jobs("worker-a", 1))[0]
    clock.now = 1001.0
    await service.complete_invocation(
        inv1["id"],
        job1["lease_token"],
        status="succeeded",
        result={"ok": 1},
        cold_start=True,
        startup_ms=50.0,
        run_ms=20.0,
    )

    clock.now = 1002.0
    inv2 = await service.create_invocation("hello", {})
    job2 = (await service.lease_jobs("worker-a", 1))[0]
    clock.now = 1002.5
    await service.complete_invocation(
        inv2["id"],
        job2["lease_token"],
        status="failed",
        error="nope",
        cold_start=False,
        startup_ms=0.0,
        run_ms=10.0,
    )

    inv3 = await service.create_invocation("world", {})
    clock.now = 1004.0
    job3 = (await service.lease_jobs("worker-a", 1))[0]
    inv4 = await service.create_invocation("world", {})
    clock.now = 1005.0
    await service.heartbeat_worker(
        "worker-a",
        [
            {"function": "hello", "version": 1, "state": "idle", "instance_id": "h1"},
            {"function": "world", "version": 1, "state": "busy", "instance_id": "w1"},
        ],
    )
    overview = await service.get_overview(now=1005.0)
    function_map = {item["name"]: item for item in overview["functions"]}
    assert function_map["hello"]["replicas"] == 1
    assert function_map["hello"]["queued"] == 0
    assert function_map["hello"]["running"] == 0
    assert function_map["world"]["replicas"] == 1
    assert function_map["world"]["queued"] == 1
    assert function_map["world"]["running"] == 1

    stats = overview["stats"]
    assert stats["functions"] == 2
    assert stats["queued"] == 1
    assert stats["running"] == 1
    assert stats["succeeded"] == 1
    assert stats["failed"] == 1
    assert stats["timed_out"] == 0
    assert stats["total_invocations"] == 4
    assert stats["success_rate"] == 0.5
    assert stats["cold_starts"] == 1
    assert stats["warm_starts"] == 1
    assert stats["p50_ms"] == 500.0
    assert stats["p95_ms"] == 1000.0
    assert stats["warm_replicas"] == 2
    assert stats["online_workers"] == 1
    assert stats["total_workers"] == 1
    assert [row["id"] for row in overview["invocations"]] == [
        inv4["id"],
        inv3["id"],
        inv2["id"],
        inv1["id"],
    ]
    assert overview["workers"][0]["id"] == "worker-a"
    assert service_clock.now == 1005.0
    assert job3["attempt"] == 1


async def test_overview_handles_no_data(db, tmp_path):
    service = make_service(db, tmp_path, Clock())
    overview = await service.get_overview()
    assert overview["functions"] == []
    assert overview["workers"] == []
    assert overview["invocations"] == []
    stats = overview["stats"]
    assert stats["functions"] == 0
    assert stats["total_invocations"] == 0
    assert stats["success_rate"] == 0.0
    assert stats["p50_ms"] is None
    assert stats["p95_ms"] is None
    assert stats["warm_replicas"] == 0
    assert stats["online_workers"] == 0


async def test_metrics_text_series(db, tmp_path):
    clock = Clock(1000.0)
    service = make_service(db, tmp_path, clock)
    await service.publish_function("hello", PublishFunctionRequest(runtime="python", code=CODE))
    await service.register_worker("worker-a", name="worker-a")
    invocation = await service.create_invocation("hello", {})
    job = (await service.lease_jobs("worker-a", 1))[0]
    clock.now = 1001.0
    await service.complete_invocation(
        invocation["id"],
        job["lease_token"],
        status="succeeded",
        result={"ok": True},
        cold_start=True,
        startup_ms=1.0,
        run_ms=2.0,
    )
    await service.heartbeat_worker(
        "worker-a", [{"function": "hello", "version": 1, "state": "idle"}]
    )
    text = await service.metrics_text(now=1001.0)
    series = logs_from(text)
    assert 'rime_info{version="0.1.0"}' in series
    assert series["rime_functions"] == "1"
    assert series["rime_workers_online"] == "1"
    assert series["rime_workers_total"] == "1"
    assert series['rime_warm_instances{function="hello"}'] == "1"
    assert series['rime_queue_depth{function="hello"}'] == "0"
    assert series['rime_running_invocations{function="hello"}'] == "0"
    assert series['rime_invocation_status_total{function="hello",status="succeeded"}'] == "1"
    assert series['rime_cold_starts_total{function="hello"}'] == "1"
    assert series['rime_warm_starts_total{function="hello"}'] == "0"
    assert series['rime_invocation_duration_seconds_count{function="hello"}'] == "1"
    assert float(series['rime_invocation_duration_seconds_sum{function="hello"}']) == pytest.approx(
        1.0
    )
    assert series['rime_invocation_status_total{function="hello",status="queued"}'] == "0"
    assert text.endswith("\n")
