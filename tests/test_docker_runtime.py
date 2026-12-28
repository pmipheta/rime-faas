import asyncio
from datetime import UTC, datetime

import pytest

from rime_faas.runtime.base import FunctionSpec, LogEntry, RuntimeStartError
from rime_faas.runtime.docker_runtime import (
    DockerRuntime,
    build_container_run_kwargs,
    code_volume_name,
    demultiplex_docker_logs,
    parse_docker_log_data,
    state_volume_name,
)

CODE = "def handler(event, context):\n    return {'ok': True}\n"
SHA = "a" * 64
IMAGE = "ghcr.io/acme/fn@sha256:" + "b" * 64


def make_spec(**overrides: object) -> FunctionSpec:
    data: dict[str, object] = {
        "function_id": 7,
        "function_name": "echo",
        "version_id": 11,
        "version": 3,
        "runtime": "python",
        "code": CODE,
        "image": None,
        "sha256": SHA,
        "timeout_seconds": 30.0,
        "idle_ttl_seconds": 60.0,
        "memory_mb": 128,
        "cpu": 0.25,
        "gpu": 0,
        "stateful": False,
        "state_domain": None,
        "env": {"API_KEY": "value"},
    }
    data.update(overrides)
    return FunctionSpec(**data)


def mux_frame(stream_type: int, payload: bytes) -> bytes:
    return bytes([stream_type, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload


def timestamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def test_build_python_container_kwargs_hardening_and_mounts() -> None:
    spec = make_spec()
    kwargs = build_container_run_kwargs(
        spec,
        "worker-a",
        runtime_image="rime/runtime-python:local",
        host_port=18080,
    )
    assert kwargs["image"] == "rime/runtime-python:local"
    assert kwargs["name"].startswith("rime-echo-")
    assert kwargs["labels"]["rime.managed"] == "true"
    assert kwargs["labels"]["rime.function"] == "echo"
    assert kwargs["labels"]["rime.version_id"] == "11"
    assert kwargs["labels"]["rime.worker_id"] == "worker-a"
    assert kwargs["labels"]["rime.stateful"] == "false"
    assert kwargs["ports"] == {"8080/tcp": ("127.0.0.1", 18080)}
    assert "network" not in kwargs
    assert kwargs["volumes"] == {code_volume_name(spec): {"bind": "/app/function", "mode": "ro"}}
    assert kwargs["environment"] == {"API_KEY": "value", "RIME_FUNCTION_DIR": "/app/function"}
    assert kwargs["mem_limit"] == "128m"
    assert kwargs["nano_cpus"] == 250_000_000
    assert kwargs["pids_limit"] == 128
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["read_only"] is True
    assert kwargs["user"] == "10001:10001"
    assert kwargs["working_dir"] == "/app"
    assert kwargs["tmpfs"]["/tmp"].startswith("rw,noexec,nosuid")
    assert "device_requests" not in kwargs


def test_build_stateful_python_adds_state_volume_and_code_volume_name() -> None:
    spec = make_spec(stateful=True, state_domain="local")
    kwargs = build_container_run_kwargs(
        spec,
        "worker-a",
        runtime_image="rime/runtime-python:local",
        host_port=1234,
    )
    assert kwargs["volumes"][state_volume_name(spec)] == {"bind": "/state", "mode": "rw"}
    assert kwargs["labels"]["rime.stateful"] == "true"
    assert code_volume_name(spec) == f"rime-code-7-11-{SHA[:12]}"
    assert state_volume_name(spec) == "rime-state-echo"


def test_build_image_container_network_mode_and_gpu_request() -> None:
    spec = make_spec(
        runtime="image",
        code=None,
        image=IMAGE,
        memory_mb=512,
        cpu=2.0,
        gpu=1,
        stateful=True,
        state_domain="local",
    )
    kwargs = build_container_run_kwargs(
        spec,
        "worker-gpu",
        runtime_image="rime/runtime-python:local",
        network="rime-sandbox",
    )
    assert kwargs["image"] == IMAGE
    assert kwargs["network"] == "rime-sandbox"
    assert "ports" not in kwargs
    assert kwargs.get("read_only") is False
    assert "user" not in kwargs
    assert kwargs["volumes"] == {state_volume_name(spec): {"bind": "/state", "mode": "rw"}}
    assert kwargs["mem_limit"] == "512m"
    assert kwargs["nano_cpus"] == 2_000_000_000
    request = kwargs["device_requests"][0]
    assert request["Count"] == 1
    assert request["Capabilities"] == [["gpu"]]
    assert kwargs["labels"]["rime.worker_id"] == "worker-gpu"
    assert kwargs["labels"]["rime.function"] == "echo"


def test_builder_requires_host_port_or_network() -> None:
    with pytest.raises(ValueError):
        build_container_run_kwargs(
            make_spec(), "worker-a", runtime_image="rime/runtime-python:local"
        )
    with pytest.raises(ValueError):
        build_container_run_kwargs(
            make_spec(runtime="image", code=None, image=IMAGE),
            "worker-a",
            runtime_image="x",
        )


def test_demultiplex_and_parse_logs_with_streams_and_continuations() -> None:
    t1 = 1_767_225_601.0
    t2 = t1 + 0.5
    stdout = (
        timestamp(t1).encode()
        + b" hello\n"
        + b"world without timestamp\n"
        + timestamp(t2).encode()
        + b" second\n"
    )
    stderr = timestamp(t1 + 0.25).encode() + b" oops\n"
    data = mux_frame(1, stdout) + mux_frame(2, stderr)
    frames = demultiplex_docker_logs(data)
    assert [stream for stream, _ in frames] == ["stdout", "stderr"]
    entries = parse_docker_log_data(data, since=t1 - 1.0)
    assert [(entry.stream, entry.line) for entry in entries] == [
        ("stdout", "hello\nworld without timestamp"),
        ("stderr", "oops"),
        ("stdout", "second"),
    ]
    assert entries[0].ts == pytest.approx(t1, abs=1e-3)
    assert entries[1].ts == pytest.approx(t1 + 0.25, abs=1e-3)


def test_parse_logs_filters_before_since_and_handles_raw_fallback() -> None:
    t1 = 1_767_225_601.0
    t2 = t1 + 2.0
    data = mux_frame(1, timestamp(t1).encode() + b" old\n") + mux_frame(
        1, timestamp(t2).encode() + b" new\n"
    )
    entries = parse_docker_log_data(data, since=t2 - 0.1)
    assert [(entry.stream, entry.line) for entry in entries] == [("stdout", "new")]

    raw = b"plain log without docker header\n"
    assert demultiplex_docker_logs(raw) == [("stdout", raw)]
    raw_entries = parse_docker_log_data(raw, since=0.0)
    assert [(entry.stream, entry.line) for entry in raw_entries] == [
        ("stdout", "plain log without docker header")
    ]


def test_log_entry_as_dict() -> None:
    entry = LogEntry(ts=1.5, stream="stderr", line="oops")
    assert entry.as_dict() == {"ts": 1.5, "stream": "stderr", "line": "oops"}


class FakeHelper:
    def __init__(self, containers, kwargs):
        self.containers = containers
        self.id = "helper-id"
        self.name = "rime-code-loader"
        self.kwargs = kwargs
        self.started = False
        self.archives = []
        self.removed = []

    def start(self):
        self.started = True

    def put_archive(self, path, data):
        self.archives.append((path, data))
        return True

    def remove(self, force=False):
        self.removed.append(force)
        self.containers.helpers_removed.append(self.id)


class FakeContainer:
    def __init__(self, id="cid1", name="rime-echo-abc", kwargs=None):
        self.id = id
        self.name = name
        self.kwargs = kwargs or {}
        self.status = "running"
        self.attrs = {
            "NetworkSettings": {
                "Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "23456"}]},
                "Networks": {"rime-sandbox": {"IPAddress": "172.20.0.5"}},
            }
        }
        self.removed = []

    def reload(self):
        return None

    def remove(self, force=False):
        self.removed.append(force)


class FakeContainers:
    def __init__(self):
        self.run_kwargs = []
        self.create_kwargs = []
        self.helpers_removed = []
        self.containers = {}
        self.helpers = []
        self.listed_filters = []
        self.list_result = []

    def run(self, **kwargs):
        self.run_kwargs.append(kwargs)
        container = FakeContainer(id=f"cid{len(self.run_kwargs)}", kwargs=kwargs)
        self.containers[container.id] = container
        return container

    def create(self, **kwargs):
        self.create_kwargs.append(kwargs)
        helper = FakeHelper(self, kwargs)
        self.helpers.append(helper)
        return helper

    def get(self, container_id):
        return self.containers[container_id]

    def list(self, all=False, filters=None):
        self.listed_filters.append((all, filters))
        return list(self.list_result)


class FakeImages:
    def __init__(self):
        self.get_calls = []
        self.pull_calls = []

    def get(self, image):
        self.get_calls.append(image)
        return object()

    def pull(self, image):
        self.pull_calls.append(image)
        return object()


class FakeAPI:
    def __init__(self, data=b""):
        self.data = data
        self.calls = []

    def logs(self, container, **kwargs):
        self.calls.append((container, kwargs))
        return self.data


class FakeDockerClient:
    def __init__(self, log_data=b""):
        self.containers = FakeContainers()
        self.images = FakeImages()
        self.api = FakeAPI(log_data)
        self.closed = False

    def close(self):
        self.closed = True


async def test_runtime_create_instance_uses_helper_volume_health_and_stop() -> None:
    client = FakeDockerClient()
    runtime = DockerRuntime(
        runtime_image="rime/runtime-python:local",
        client=client,
        startup_timeout=0.5,
        poll_interval=0.01,
        health_checker=lambda url: _true(url),
    )
    spec = make_spec()
    instance = await runtime.create_instance(spec, "worker-a")
    assert instance.instance_id == "cid1"
    assert instance.external_id == "cid1"
    assert instance.base_url == "http://127.0.0.1:23456"
    assert len(client.containers.run_kwargs) == 1
    kwargs = client.containers.run_kwargs[0]
    assert kwargs["ports"] == {"8080/tcp": ("127.0.0.1", kwargs["ports"]["8080/tcp"][1])}
    assert kwargs["ports"]["8080/tcp"][0] == "127.0.0.1"
    assert 1024 <= int(kwargs["ports"]["8080/tcp"][1]) <= 65535
    assert client.containers.create_kwargs
    helper = client.containers.helpers[0]
    assert helper.started is True
    assert helper.removed == [True]
    assert len(helper.archives) == 1
    path, archive = helper.archives[0]
    assert path == "/app/function"
    assert b"handler.py" in archive
    assert b"def handler" in archive
    assert client.images.get_calls == ["rime/runtime-python:local"]
    await instance.stop()
    assert client.containers.containers["cid1"].removed == [True]
    await runtime.close()


async def test_runtime_prepares_code_volume_once_and_logs_and_cleanup() -> None:
    t = 1_767_225_601.0
    payload = mux_frame(1, timestamp(t).encode() + b" live\n")
    client = FakeDockerClient(log_data=payload)
    runtime = DockerRuntime(
        runtime_image="rime/runtime-python:local",
        client=client,
        startup_timeout=0.5,
        poll_interval=0.01,
        health_checker=lambda url: _true(url),
    )
    spec = make_spec()
    first = await runtime.create_instance(spec, "worker-a")
    second = await runtime.create_instance(spec, "worker-a")
    assert first.instance_id != second.instance_id
    assert len(client.containers.create_kwargs) == 1
    entries = await first.logs_since(t - 1.0)
    assert [(entry.stream, entry.line) for entry in entries] == [("stdout", "live")]
    assert client.api.calls[0][1]["timestamps"] is True

    await second.stop()
    victim = FakeContainer(id="orphan", name="rime-old")
    client.containers.list_result = [victim]
    await runtime.cleanup_worker("worker-a")
    assert victim.removed == [True]
    assert client.containers.listed_filters == [
        (True, {"label": ["rime.managed=true", "rime.worker_id=worker-a"]})
    ]
    await runtime.close()


async def _true(url: str) -> bool:
    return True


async def test_runtime_network_mode_uses_container_ip_and_gpu_passes_device_requests() -> None:
    client = FakeDockerClient()
    runtime = DockerRuntime(
        runtime_image="rime/runtime-python:local",
        client=client,
        network="rime-sandbox",
        startup_timeout=0.5,
        poll_interval=0.01,
        health_checker=lambda url: _true(url),
    )
    spec = make_spec(
        runtime="image",
        code=None,
        image=IMAGE,
        gpu=1,
        stateful=True,
        state_domain="local",
    )
    instance = await runtime.create_instance(spec, "worker-a")
    assert instance.base_url == "http://172.20.0.5:8080"
    kwargs = client.containers.run_kwargs[0]
    assert kwargs["network"] == "rime-sandbox"
    assert "ports" not in kwargs
    assert kwargs["device_requests"][0]["Count"] == 1
    await runtime.close()


async def test_runtime_startup_failure_removes_container_and_helper() -> None:
    client = FakeDockerClient()
    runtime = DockerRuntime(
        runtime_image="rime/runtime-python:local",
        client=client,
        startup_timeout=0.06,
        poll_interval=0.01,
        health_checker=lambda url: _false(url),
    )
    with pytest.raises(RuntimeStartError):
        await runtime.create_instance(make_spec(), "worker-a")
    assert client.containers.containers["cid1"].removed == [True]
    assert client.containers.helpers[0].removed == [True]
    await runtime.close()


async def _false(url: str) -> bool:
    return False


async def test_runtime_removes_container_when_cancelled_during_startup() -> None:
    client = FakeDockerClient()

    async def slow_health(url: str) -> bool:
        await asyncio.sleep(1)
        return True

    runtime = DockerRuntime(
        runtime_image="rime/runtime-python:local",
        client=client,
        startup_timeout=5,
        poll_interval=0.01,
        health_checker=slow_health,
    )
    task = asyncio.create_task(runtime.create_instance(make_spec(), "worker-a"))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.containers.containers["cid1"].removed == [True]
    await runtime.close()


async def test_runtime_propagates_log_read_errors() -> None:
    client = FakeDockerClient()
    runtime = DockerRuntime(
        runtime_image="rime/runtime-python:local",
        client=client,
        startup_timeout=0.5,
        poll_interval=0.01,
        health_checker=lambda url: _true(url),
    )
    instance = await runtime.create_instance(make_spec(), "worker-a")

    def unavailable(*args, **kwargs):
        raise RuntimeError("logs unavailable")

    client.api.logs = unavailable
    with pytest.raises(RuntimeError, match="logs unavailable"):
        await instance.logs_since(0.0)
    await instance.stop()
    await runtime.close()


async def test_runtime_stop_propagates_container_removal_errors() -> None:
    client = FakeDockerClient()
    runtime = DockerRuntime(
        runtime_image="rime/runtime-python:local",
        client=client,
        startup_timeout=0.5,
        poll_interval=0.01,
        health_checker=lambda url: _true(url),
    )
    instance = await runtime.create_instance(make_spec(), "worker-a")

    def busy(force=False):
        raise RuntimeError("docker daemon temporarily unavailable")

    client.containers.containers["cid1"].remove = busy
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        await instance.stop()
    await runtime.close()
