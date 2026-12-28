import time
from collections import defaultdict

import httpx

from rime_faas.runtime.base import LogEntry


class FakeInstance:
    def __init__(self, runtime, instance_id: str) -> None:
        self.runtime = runtime
        self.instance_id = instance_id
        self.external_id = instance_id
        self.base_url = f"http://runtime-{instance_id}.test"
        self.stop_calls = 0

    async def stop(self) -> None:
        self.stop_calls += 1
        if self.runtime.fail_stop_once > 0:
            self.runtime.fail_stop_once -= 1
            raise RuntimeError("simulated stop failure")
        self.runtime.stop_calls.append(self.instance_id)
        self.runtime.stopped.add(self.instance_id)

    async def logs_since(self, since: float) -> list[LogEntry]:
        entries = [
            entry for entry in self.runtime.logs.get(self.instance_id, []) if entry.ts >= since
        ]
        if self.runtime.log_snapshot_once:
            if self.runtime.log_snapshot_served:
                return []
            if entries:
                self.runtime.log_snapshot_served = True
        return entries


class FakeRuntime:
    name = "fake"

    def __init__(self, responder) -> None:
        self.responder = responder
        self.create_calls: list[tuple[object, str]] = []
        self.cleanup_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.stopped: set[str] = set()
        self.instances: dict[str, FakeInstance] = {}
        self.logs: dict[str, list[LogEntry]] = defaultdict(list)
        self.closed = False
        self.counter = 0
        self.fail_stop_once = 0
        self.log_snapshot_once = False
        self.log_snapshot_served = False

    async def create_instance(self, spec, worker_id: str) -> FakeInstance:
        self.counter += 1
        instance_id = f"inst-{self.counter}"
        instance = FakeInstance(self, instance_id)
        self.instances[instance_id] = instance
        self.create_calls.append((spec, worker_id))
        return instance

    async def cleanup_worker(self, worker_id: str) -> None:
        self.cleanup_calls.append(worker_id)

    async def close(self) -> None:
        self.closed = True


def make_invoke_client(runtime: FakeRuntime) -> httpx.AsyncClient:
    async def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        assert host.startswith("runtime-") and host.endswith(".test"), host
        instance_id = host[len("runtime-") : -len(".test")]
        body = __import__("json").loads(request.content)
        return await runtime.responder(runtime, instance_id, body, request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def add_log(runtime: FakeRuntime, instance_id: str, line: str, stream: str = "stdout") -> None:
    runtime.logs[instance_id].append(LogEntry(ts=time.time(), stream=stream, line=line))
