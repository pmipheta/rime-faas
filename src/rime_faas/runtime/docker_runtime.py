from __future__ import annotations

import asyncio
import io
import math
import re
import socket
import tarfile
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from typing import Any

import httpx
from docker.errors import ImageNotFound, NotFound
from docker.types import DeviceRequest

import docker
from rime_faas.runtime.base import FunctionSpec, LogEntry, RuntimeStartError

_LOG_PREFIX = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\s?(.*)$"
)


def code_volume_name(spec: FunctionSpec) -> str:
    return f"rime-code-{spec.function_id}-{spec.version_id}-{spec.sha256[:12]}"


def state_volume_name(spec: FunctionSpec) -> str:
    return f"rime-state-{spec.function_name}"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_container_run_kwargs(
    spec: FunctionSpec,
    worker_id: str,
    *,
    runtime_image: str,
    host_port: int | None = None,
    network: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    if spec.runtime == "python":
        if not runtime_image:
            raise ValueError("a runtime image is required for python functions")
        if not spec.code:
            raise ValueError("python functions require code")
        image = runtime_image
    elif spec.runtime == "image":
        if not spec.image:
            raise ValueError("image functions require an image reference")
        image = spec.image
    else:
        raise ValueError(f"unsupported runtime {spec.runtime!r}")
    if network is None and host_port is None:
        raise ValueError("either network or host_port is required")
    if network is not None and host_port is not None:
        raise ValueError("pass either network or host_port, not both")

    labels = {
        "rime.managed": "true",
        "rime.function": spec.function_name,
        "rime.function_id": str(spec.function_id),
        "rime.version_id": str(spec.version_id),
        "rime.version": str(spec.version),
        "rime.worker_id": worker_id,
        "rime.stateful": "true" if spec.stateful else "false",
    }
    environment = dict(spec.env)
    volumes: dict[str, dict[str, str]] = {}
    if spec.runtime == "python":
        environment["RIME_FUNCTION_DIR"] = "/app/function"
        volumes[code_volume_name(spec)] = {"bind": "/app/function", "mode": "ro"}
    if spec.stateful:
        volumes[state_volume_name(spec)] = {"bind": "/state", "mode": "rw"}

    kwargs: dict[str, Any] = {
        "image": image,
        "name": name or f"rime-{spec.function_name}-{uuid.uuid4().hex[:10]}",
        "detach": True,
        "labels": labels,
        "environment": environment,
        "mem_limit": f"{spec.memory_mb}m",
        "nano_cpus": int(round(spec.cpu * 1_000_000_000)),
        "pids_limit": 128,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
    }
    if volumes:
        kwargs["volumes"] = volumes
    if spec.runtime == "python":
        kwargs.update(
            {
                "read_only": True,
                "user": "10001:10001",
                "working_dir": "/app",
                "tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
            }
        )
    else:
        kwargs["read_only"] = False
    if network is not None:
        kwargs["network"] = network
    else:
        kwargs["ports"] = {"8080/tcp": ("127.0.0.1", host_port)}
    if spec.gpu > 0:
        kwargs["device_requests"] = [DeviceRequest(count=spec.gpu, capabilities=[["gpu"]])]
    return kwargs


def demultiplex_docker_logs(data: bytes) -> list[tuple[str, bytes]]:
    frames: list[tuple[str, bytes]] = []
    offset = 0
    length = len(data)
    while offset + 8 <= length:
        stream_type = data[offset]
        if stream_type not in (0, 1, 2) or data[offset + 1 : offset + 4] != b"\x00\x00\x00":
            break
        size = int.from_bytes(data[offset + 4 : offset + 8], "big")
        start = offset + 8
        end = start + size
        if end > length:
            break
        stream = {1: "stdout", 2: "stderr"}.get(stream_type)
        if stream is not None:
            frames.append((stream, data[start:end]))
        offset = end
    if not frames and data:
        return [("stdout", data)]
    return frames


def _parse_timestamp(text: str) -> float:
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    iso = re.sub(r"(\.\d{6})\d+", r"\1", iso)
    return datetime.fromisoformat(iso).timestamp()


def parse_docker_log_data(data: bytes, since: float) -> list[LogEntry]:
    entries: list[LogEntry] = []
    last_by_stream: dict[str, LogEntry] = {}
    for stream, payload in demultiplex_docker_logs(data):
        text = payload.decode("utf-8", errors="replace")
        for raw_line in text.splitlines():
            match = _LOG_PREFIX.match(raw_line)
            if match is not None:
                entry = LogEntry(
                    ts=_parse_timestamp(match.group(1)),
                    stream=stream,
                    line=match.group(2).rstrip("\r"),
                )
                entries.append(entry)
                last_by_stream[stream] = entry
            else:
                previous = last_by_stream.get(stream)
                clean_line = raw_line.rstrip("\r")
                if previous is not None:
                    previous.line = (
                        previous.line + "\n" + clean_line if previous.line else clean_line
                    )
                else:
                    entry = LogEntry(ts=since, stream=stream, line=clean_line)
                    entries.append(entry)
                    last_by_stream[stream] = entry
    entries.sort(key=lambda entry: entry.ts)
    return [entry for entry in entries if entry.ts >= since - 0.001]


class DockerRuntimeInstance:
    def __init__(
        self, runtime: DockerRuntime, container_id: str, container_name: str, base_url: str
    ) -> None:
        self.runtime = runtime
        self.instance_id = container_id
        self.external_id = container_id
        self.container_name = container_name
        self.base_url = base_url

    async def stop(self) -> None:
        await asyncio.to_thread(self.runtime._remove_container_by_id, self.instance_id)

    async def logs_since(self, since: float) -> list[LogEntry]:
        return await asyncio.to_thread(self.runtime._read_logs_sync, self.instance_id, since)


class DockerRuntime:
    name = "docker"

    def __init__(
        self,
        *,
        runtime_image: str,
        network: str | None = None,
        client: Any | None = None,
        startup_timeout: float = 30.0,
        poll_interval: float = 0.1,
        health_checker: Callable[[str], Awaitable[bool] | bool] | None = None,
    ) -> None:
        self.runtime_image = runtime_image
        self.network = network
        self._owns_client = client is None
        self.client = docker.from_env() if client is None else client
        self.startup_timeout = startup_timeout
        self.poll_interval = poll_interval
        self._health_checker = health_checker
        self._prepared_code: set[str] = set()
        self._http_client: httpx.AsyncClient | None = None

    async def _health(self, base_url: str) -> bool:
        try:
            if self._health_checker is not None:
                result = self._health_checker(base_url)
                if asyncio.iscoroutine(result):
                    result = await result
                return bool(result)
            if self._http_client is None:
                self._http_client = httpx.AsyncClient(timeout=1.0)
            response = await self._http_client.get(base_url + "/healthz")
            return response.status_code == 200
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    def _ensure_image_sync(self, image: str) -> None:
        try:
            self.client.images.get(image)
        except ImageNotFound:
            try:
                self.client.images.pull(image)
            except Exception as exc:
                raise RuntimeStartError(f"could not pull image {image!r}: {exc}") from exc

    def _handler_tar(self, code: str) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            data = code.encode("utf-8")
            info = tarfile.TarInfo("handler.py")
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def _prepare_code_volume_sync(self, spec: FunctionSpec) -> None:
        volume = code_volume_name(spec)
        if volume in self._prepared_code:
            return
        if not spec.code:
            raise RuntimeStartError("python functions require code")
        helper = None
        try:
            helper = self.client.containers.create(
                image=self.runtime_image,
                name=f"rime-loader-{uuid.uuid4().hex[:10]}",
                command=["/bin/sh", "-c", "sleep 60"],
                volumes={volume: {"bind": "/app/function", "mode": "rw"}},
                labels={"rime.managed": "true", "rime.role": "code-loader"},
            )
            helper.start()
            helper.put_archive("/app/function", self._handler_tar(spec.code))
        except Exception as exc:
            if helper is not None:
                with suppress(Exception):
                    helper.remove(force=True)
            raise RuntimeStartError(f"could not prepare function code volume: {exc}") from exc
        else:
            with suppress(Exception):
                helper.remove(force=True)
            self._prepared_code.add(volume)

    def _resolve_base_url(self, container: Any, network: str | None, host_port: int | None) -> str:
        attrs = getattr(container, "attrs", {}) or {}
        network_settings = attrs.get("NetworkSettings", {}) or {}
        if network is not None:
            networks = network_settings.get("Networks", {}) or {}
            info = networks.get(network) or {}
            address = info.get("IPAddress") or ""
            if not address:
                raise RuntimeStartError(
                    f"container {container.id} has no IP address on network {network!r}"
                )
            return f"http://{address}:8080"
        ports = network_settings.get("Ports", {}) or {}
        bindings = ports.get("8080/tcp") or []
        if bindings and bindings[0].get("HostPort"):
            return f"http://127.0.0.1:{bindings[0]['HostPort']}"
        if host_port is not None:
            return f"http://127.0.0.1:{host_port}"
        raise RuntimeStartError(f"container {container.id} has no published port 8080")

    def _log_tail(self, container_id: str, limit: int = 8) -> str:
        try:
            entries = self._read_logs_sync(container_id, 0.0)
        except Exception:
            return "(no logs available)"
        lines = [f"[{entry.stream}] {entry.line}" for entry in entries[-limit:]]
        return " | ".join(lines) if lines else "(no logs available)"

    def _read_logs_sync(self, container_id: str, since: float) -> list[LogEntry]:
        since_param = None if since <= 0 else int(math.floor(since))
        try:
            data = self.client.api.logs(
                container_id,
                stdout=True,
                stderr=True,
                stream=False,
                timestamps=True,
                tail="all",
                since=since_param,
            )
        except NotFound:
            return []
        except Exception:
            return []
        if data is None:
            return []
        if isinstance(data, str):
            data = data.encode("utf-8")
        return parse_docker_log_data(data, since)

    async def _wait_until_ready(self, container: Any, base_url: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.startup_timeout
        while True:
            try:
                await asyncio.to_thread(container.reload)
            except Exception as exc:
                raise RuntimeStartError(f"could not inspect function container: {exc}") from exc
            if container.status in {"exited", "dead"}:
                tail = self._log_tail(container.id)
                raise RuntimeStartError(
                    f"function container exited before becoming ready ({container.status}): {tail}"
                )
            if await self._health(base_url):
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                tail = self._log_tail(container.id)
                raise RuntimeStartError(
                    f"function did not become ready within {self.startup_timeout:.1f}s: {tail}"
                )
            await asyncio.sleep(min(self.poll_interval, remaining))

    def _remove_container_by_id(self, container_id: str) -> None:
        try:
            container = self.client.containers.get(container_id)
            container.remove(force=True)
        except NotFound:
            return
        except Exception:
            return

    async def create_instance(self, spec: FunctionSpec, worker_id: str) -> DockerRuntimeInstance:
        target_image = self.runtime_image if spec.runtime == "python" else spec.image
        container = None
        try:
            if target_image:
                await asyncio.to_thread(self._ensure_image_sync, target_image)
            if spec.runtime == "python":
                await asyncio.to_thread(self._prepare_code_volume_sync, spec)
            host_port = None if self.network is not None else _find_free_port()
            kwargs = build_container_run_kwargs(
                spec,
                worker_id,
                runtime_image=self.runtime_image,
                host_port=host_port,
                network=self.network,
            )
            container = await asyncio.to_thread(self.client.containers.run, **kwargs)
            # containers.run returns the object created before networking metadata is
            # refreshed; reload so NetworkSettings shows the assigned IP/port.
            await asyncio.to_thread(container.reload)
            base_url = self._resolve_base_url(container, self.network, host_port)
            await self._wait_until_ready(container, base_url)
        except asyncio.CancelledError:
            if container is not None:
                with suppress(Exception):
                    await asyncio.to_thread(self._remove_container_by_id, container.id)
            raise
        except RuntimeStartError:
            if container is not None:
                with suppress(Exception):
                    await asyncio.to_thread(self._remove_container_by_id, container.id)
            raise
        except Exception as exc:
            if container is not None:
                with suppress(Exception):
                    await asyncio.to_thread(self._remove_container_by_id, container.id)
            raise RuntimeStartError(f"failed to start function container: {exc}") from exc
        return DockerRuntimeInstance(
            self,
            container.id,
            getattr(container, "name", ""),
            base_url,
        )

    async def cleanup_worker(self, worker_id: str) -> None:
        def cleanup() -> None:
            containers = self.client.containers.list(
                all=True,
                filters={"label": ["rime.managed=true", f"rime.worker_id={worker_id}"]},
            )
            for container in containers:
                with suppress(Exception):
                    container.remove(force=True)

        await asyncio.to_thread(cleanup)

    async def close(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
        if self._owns_client:
            with suppress(Exception):
                self.client.close()
