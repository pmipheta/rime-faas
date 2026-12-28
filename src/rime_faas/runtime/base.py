from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


class RuntimeStartError(RuntimeError):
    """The runtime could not start a function instance."""


@dataclass(slots=True)
class FunctionSpec:
    function_id: int
    function_name: str
    version_id: int
    version: int
    runtime: str
    code: str | None = None
    image: str | None = None
    sha256: str = ""
    timeout_seconds: float = 300.0
    idle_ttl_seconds: float = 300.0
    memory_mb: int = 256
    cpu: float = 0.5
    gpu: int = 0
    stateful: bool = False
    state_domain: str | None = None
    env: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_lease(cls, job: dict[str, Any]) -> FunctionSpec:
        function = job["function"]
        return cls(
            function_id=int(function["id"]),
            function_name=str(function["name"]),
            version_id=int(function["version_id"]),
            version=int(function["version"]),
            runtime=str(function["runtime"]),
            code=function.get("code"),
            image=function.get("image"),
            sha256=str(function.get("sha256", "")),
            timeout_seconds=float(function["timeout_seconds"]),
            idle_ttl_seconds=float(function["idle_ttl_seconds"]),
            memory_mb=int(function["memory_mb"]),
            cpu=float(function["cpu"]),
            gpu=int(function.get("gpu", 0)),
            stateful=bool(function.get("stateful", False)),
            state_domain=function.get("state_domain"),
            env=dict(function.get("env") or {}),
        )


@dataclass(slots=True)
class LogEntry:
    ts: float
    stream: str
    line: str

    def as_dict(self) -> dict[str, Any]:
        return {"ts": self.ts, "stream": self.stream, "line": self.line}


class RuntimeInstance(Protocol):
    instance_id: str
    external_id: str
    base_url: str

    async def stop(self) -> None: ...

    async def logs_since(self, since: float) -> list[LogEntry]: ...


class RuntimeBackend(Protocol):
    name: str

    async def create_instance(self, spec: FunctionSpec, worker_id: str) -> RuntimeInstance: ...

    async def cleanup_worker(self, worker_id: str) -> None: ...

    async def close(self) -> None: ...
