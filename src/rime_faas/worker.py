from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import signal
import socket
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import httpx

from rime_faas import __version__
from rime_faas.config import ConfigurationError
from rime_faas.runtime.base import FunctionSpec, RuntimeBackend, RuntimeInstance

LOG = logging.getLogger("rime_faas.worker")
_WORKER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class WorkerError(Exception):
    pass


class WorkerControlError(WorkerError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class FunctionCallError(WorkerError):
    pass


@dataclass(slots=True)
class WarmInstance:
    key: tuple[int, int]
    spec: FunctionSpec
    runtime_instance: RuntimeInstance
    created_at: float
    last_used_at: float
    busy: bool = False
    invocation_id: str | None = None


def _default_worker_id() -> str:
    raw = socket.gethostname().lower()
    cleaned = re.sub(r"[^a-z0-9._:-]+", "-", raw).strip("-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"worker-{cleaned or uuid.uuid4().hex[:8]}"
    cleaned = cleaned[:128]
    if not _WORKER_ID_PATTERN.fullmatch(cleaned):
        cleaned = "worker-" + re.sub(r"[^A-Za-z0-9._:-]+", "-", cleaned)[:120].lstrip("-.")
    return cleaned or f"worker-{uuid.uuid4().hex[:8]}"


def _validated_worker_id(worker_id: str | None) -> str:
    if worker_id is None:
        return _default_worker_id()
    if not _WORKER_ID_PATTERN.fullmatch(worker_id):
        raise ValueError("worker_id must match ^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    return worker_id


class Worker:
    def __init__(
        self,
        *,
        worker_token: str,
        runtime: RuntimeBackend,
        control_url: str | None = None,
        worker_id: str | None = None,
        worker_name: str | None = None,
        version: str = __version__,
        runtime_name: str | None = None,
        max_slots: int = 4,
        gpu_count: int = 0,
        state_domain: str | None = None,
        labels: dict[str, str] | None = None,
        heartbeat_seconds: float = 3.0,
        poll_interval: float = 0.2,
        log_poll_interval: float = 0.5,
        idle_check_interval: float = 1.0,
        control_client: httpx.AsyncClient | None = None,
        invoke_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
        control_retry_seconds: float = 1.0,
        completion_retries: int = 3,
    ) -> None:
        if not worker_token:
            raise ValueError("worker_token is required")
        self.worker_id = _validated_worker_id(worker_id)
        self.worker_name = worker_name or self.worker_id
        self.worker_token = worker_token
        self.runtime = runtime
        self.runtime_name = runtime_name or getattr(runtime, "name", "docker")
        if self.runtime_name not in {"docker", "kubernetes"}:
            raise ValueError("runtime_name must be 'docker' or 'kubernetes'")
        if (
            not isinstance(max_slots, int)
            or isinstance(max_slots, bool)
            or not 1 <= max_slots <= 256
        ):
            raise ValueError("max_slots must be between 1 and 256")
        if (
            not isinstance(gpu_count, int)
            or isinstance(gpu_count, bool)
            or not 0 <= gpu_count <= 64
        ):
            raise ValueError("gpu_count must be between 0 and 64")
        if heartbeat_seconds <= 0:
            raise ValueError("heartbeat_seconds must be positive")
        if poll_interval <= 0 or log_poll_interval <= 0 or idle_check_interval <= 0:
            raise ValueError("worker loop intervals must be positive")
        self.version = version
        self.max_slots = max_slots
        self.gpu_count = gpu_count
        self.state_domain = state_domain
        self.labels = dict(labels or {})
        self.heartbeat_seconds = heartbeat_seconds
        self.poll_interval = poll_interval
        self.log_poll_interval = log_poll_interval
        self.idle_check_interval = idle_check_interval
        self._clock = clock
        self._control_retry_seconds = control_retry_seconds
        self._completion_retries = max(1, completion_retries)
        self._owns_control = control_client is None
        if control_client is None:
            if not control_url:
                raise ValueError("control_url is required when control_client is not supplied")
            self._control = httpx.AsyncClient(
                base_url=control_url.rstrip("/"),
                headers={"Authorization": f"Bearer {worker_token}"},
                timeout=30.0,
            )
        else:
            self._control = control_client
            self._control.headers["Authorization"] = f"Bearer {worker_token}"
        self._owns_invoke = invoke_client is None
        self._invoke = invoke_client or httpx.AsyncClient(timeout=None)
        self._instances: list[WarmInstance] = []
        self._cleanup_pending: list[RuntimeInstance] = []
        self._pool_lock = asyncio.Lock()
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._finishing: set[str] = set()
        self._background: list[asyncio.Task[Any]] = []
        self._stop_event = asyncio.Event()
        self._started = False
        self._shutdown = False
        self._registered = False

    def _registration_payload(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "name": self.worker_name,
            "runtime": self.runtime_name,
            "version": self.version,
            "max_slots": self.max_slots,
            "gpu_count": self.gpu_count,
            "labels": self.labels,
            "state_domain": self.state_domain,
        }

    async def _control_json(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> Any:
        try:
            response = await self._control.request(method, path, json=payload)
        except httpx.HTTPError as exc:
            raise WorkerControlError(f"control plane request failed: {exc}") from exc
        if response.status_code >= 400:
            detail = response.text[:500]
            raise WorkerControlError(
                f"control plane returned HTTP {response.status_code}: {detail}",
                status_code=response.status_code,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise WorkerControlError("control plane returned invalid JSON") from exc

    async def register(self) -> None:
        await self._control_json(
            "POST", "/v1/internal/workers/register", self._registration_payload()
        )
        self._registered = True

    async def _snapshot_instances(self) -> list[dict[str, Any]]:
        async with self._pool_lock:
            return [
                {
                    "function": entry.spec.function_name,
                    "function_id": entry.spec.function_id,
                    "version": entry.spec.version,
                    "version_id": entry.spec.version_id,
                    "instance_id": entry.runtime_instance.instance_id,
                    "state": "busy" if entry.busy else "idle",
                    "invocation_id": entry.invocation_id,
                    "created_at": entry.created_at,
                    "last_used_at": entry.last_used_at,
                }
                for entry in self._instances
            ]

    async def heartbeat_once(self) -> dict[str, Any]:
        tasks_before = set(self._tasks)
        snapshot = await self._snapshot_instances()
        try:
            response = await self._control.post(
                f"/v1/internal/workers/{self.worker_id}/heartbeat",
                json={"instances": snapshot},
            )
        except httpx.HTTPError as exc:
            raise WorkerControlError(f"heartbeat failed: {exc}") from exc
        if response.status_code >= 400:
            raise WorkerControlError(
                f"heartbeat returned HTTP {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise WorkerControlError("heartbeat returned invalid JSON") from exc
        owned = data.get("owned_invocations")
        if not isinstance(owned, list):
            raise WorkerControlError("heartbeat response is missing owned_invocations")
        owned_ids = {str(invocation_id) for invocation_id in owned}
        for invocation_id, task in list(self._tasks.items()):
            # A job leased while this heartbeat request was in flight cannot be
            # in the controller response; only judge tasks that existed before it.
            if invocation_id not in tasks_before or task.done() or invocation_id in self._finishing:
                continue
            if invocation_id not in owned_ids:
                LOG.warning("lease lost for %s; cancelling local task", invocation_id)
                task.cancel()
        return {"owned_invocations": sorted(owned_ids)}

    async def start(self, *, start_loops: bool = True) -> None:
        if self._started:
            return
        await self.register()
        try:
            await self.runtime.cleanup_worker(self.worker_id)
        except Exception:
            LOG.warning("worker startup cleanup failed", exc_info=True)
        LOG.info(
            "worker %s registered with runtime=%s slots=%s gpu=%s state_domain=%s",
            self.worker_id,
            self.runtime_name,
            self.max_slots,
            self.gpu_count,
            self.state_domain,
        )
        self._started = True
        if start_loops:
            self._stop_event.clear()
            self._background = [
                asyncio.create_task(self._heartbeat_loop(), name="rime-heartbeat"),
                asyncio.create_task(self._poll_loop(), name="rime-poll"),
                asyncio.create_task(self._reaper_loop(), name="rime-idle-reaper"),
            ]

    async def _sleep_or_stop(self, seconds: float) -> None:
        if self._stop_event.is_set():
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.heartbeat_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("heartbeat failed: %s", exc)
                if isinstance(exc, WorkerControlError) and exc.status_code == 404:
                    with suppress(Exception):
                        await self.register()
            await self._sleep_or_stop(self.heartbeat_seconds)

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if len(self._tasks) < self.max_slots:
                    spawned = await self.lease_and_spawn()
                    if spawned:
                        await asyncio.sleep(0)
                        continue
                    # Keep idle scheduling latency bounded by poll_interval. The
                    # controller disables access logs for these internal calls.
                    await self._sleep_or_stop(self.poll_interval)
                else:
                    await self._sleep_or_stop(min(self.poll_interval, 0.1))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("lease polling failed: %s", exc)
                if isinstance(exc, WorkerControlError) and exc.status_code == 404:
                    with suppress(Exception):
                        await self.register()
                await self._sleep_or_stop(self._control_retry_seconds)

    async def _reaper_loop(self) -> None:
        while not self._stop_event.is_set():
            await self._sleep_or_stop(self.idle_check_interval)
            if self._stop_event.is_set():
                return
            try:
                await self.reap_idle_once()
                await self.retry_cleanup_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.exception("idle reaper failed")

    async def lease_and_spawn(self, max_jobs: int | None = None) -> list[asyncio.Task[Any]]:
        free = self.max_slots - len(self._tasks)
        if max_jobs is not None:
            free = min(free, max_jobs)
        if free <= 0:
            return []
        data = await self._control_json(
            "POST",
            "/v1/internal/jobs/lease",
            {"worker_id": self.worker_id, "max_jobs": free},
        )
        jobs = data.get("jobs")
        if not isinstance(jobs, list):
            raise WorkerControlError("lease response is missing jobs")
        tasks: list[asyncio.Task[Any]] = []
        for job in jobs:
            invocation_id = job.get("invocation_id") if isinstance(job, dict) else None
            if not isinstance(invocation_id, str):
                raise WorkerControlError("leased job is missing invocation_id")
            if invocation_id in self._tasks:
                continue
            task = asyncio.create_task(
                self._execute_job(job), name=f"rime-invocation-{invocation_id}"
            )
            self._tasks[invocation_id] = task
            task.add_done_callback(lambda finished, i=invocation_id: self._task_done(i, finished))
            tasks.append(task)
        return tasks

    def _task_done(self, invocation_id: str, task: asyncio.Task[Any]) -> None:
        if self._tasks.get(invocation_id) is task:
            self._tasks.pop(invocation_id, None)
        if task.cancelled():
            return
        exception = task.exception()
        if exception is not None:
            LOG.error("invocation task %s crashed: %s", invocation_id, exception)

    async def _acquire_instance(
        self, spec: FunctionSpec, invocation_id: str
    ) -> tuple[WarmInstance, bool]:
        key = (spec.function_id, spec.version_id)
        async with self._pool_lock:
            for entry in self._instances:
                if entry.key == key and not entry.busy:
                    entry.busy = True
                    entry.invocation_id = invocation_id
                    entry.last_used_at = self._clock()
                    return entry, False
        runtime_instance = await self.runtime.create_instance(spec, self.worker_id)
        now = self._clock()
        entry = WarmInstance(
            key=key,
            spec=spec,
            runtime_instance=runtime_instance,
            created_at=now,
            last_used_at=now,
            busy=True,
            invocation_id=invocation_id,
        )
        async with self._pool_lock:
            self._instances.append(entry)
        return entry, True

    async def _release_instance(self, entry: WarmInstance) -> None:
        async with self._pool_lock:
            entry.busy = False
            entry.invocation_id = None
            entry.last_used_at = self._clock()

    async def _discard_instance(self, entry: WarmInstance) -> None:
        async with self._pool_lock:
            if entry in self._instances:
                self._instances.remove(entry)
        await self._stop_instance(entry.runtime_instance, "discarded instance")

    def _queue_cleanup(self, runtime_instance: RuntimeInstance) -> None:
        if not any(
            item.instance_id == runtime_instance.instance_id for item in self._cleanup_pending
        ):
            self._cleanup_pending.append(runtime_instance)

    async def _stop_instance(self, runtime_instance: RuntimeInstance, reason: str) -> bool:
        try:
            await runtime_instance.stop()
        except asyncio.CancelledError:
            self._queue_cleanup(runtime_instance)
            raise
        except Exception as exc:
            LOG.warning(
                "failed to stop %s %s: %s; cleanup will be retried",
                reason,
                runtime_instance.instance_id,
                exc,
            )
            self._queue_cleanup(runtime_instance)
            return False
        return True

    async def retry_cleanup_once(self) -> int:
        pending = list(self._cleanup_pending)
        self._cleanup_pending.clear()
        cleaned = 0
        for runtime_instance in pending:
            try:
                await runtime_instance.stop()
            except asyncio.CancelledError:
                self._queue_cleanup(runtime_instance)
                raise
            except Exception as exc:
                LOG.warning("cleanup retry failed for %s: %s", runtime_instance.instance_id, exc)
                self._queue_cleanup(runtime_instance)
            else:
                cleaned += 1
        return cleaned

    async def reap_idle_once(self) -> int:
        now = self._clock()
        to_stop: list[WarmInstance] = []
        async with self._pool_lock:
            for entry in list(self._instances):
                if not entry.busy and now - entry.last_used_at >= entry.spec.idle_ttl_seconds:
                    self._instances.remove(entry)
                    to_stop.append(entry)
        for entry in to_stop:
            await self._stop_instance(entry.runtime_instance, "idle instance")
        return len(to_stop)

    @staticmethod
    async def _stop_log_task(task: asyncio.Task[Any] | None) -> None:
        if task is None:
            return
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _post_logs(
        self,
        invocation_id: str,
        lease_token: str,
        entries: list[dict[str, Any]],
        *,
        replace: bool,
    ) -> None:
        try:
            response = await self._control.post(
                f"/v1/internal/invocations/{invocation_id}/logs",
                json={"lease_token": lease_token, "entries": entries, "replace": replace},
            )
        except httpx.HTTPError as exc:
            raise WorkerControlError(f"log upload failed: {exc}") from exc
        if response.status_code == 200:
            return
        raise WorkerControlError(
            f"log upload returned HTTP {response.status_code}: {response.text[:300]}",
            status_code=response.status_code,
        )

    async def _stream_logs(
        self,
        instance: WarmInstance,
        invocation_id: str,
        lease_token: str,
        since: float,
        progress: dict[str, int],
    ) -> None:
        while True:
            try:
                entries = await instance.runtime_instance.logs_since(since)
                sent = progress["sent"]
                if len(entries) > sent:
                    fresh = [entry.as_dict() for entry in entries[sent:]]
                    await self._post_logs(invocation_id, lease_token, fresh, replace=False)
                    progress["sent"] = len(entries)
            except asyncio.CancelledError:
                raise
            except WorkerControlError as exc:
                LOG.debug("live log upload stopped for %s: %s", invocation_id, exc)
                return
            except Exception as exc:
                LOG.warning("live log upload error for %s: %s", invocation_id, exc)
                return
            await asyncio.sleep(self.log_poll_interval)

    async def _upload_missing_logs(
        self,
        instance: WarmInstance,
        invocation_id: str,
        lease_token: str,
        since: float,
        progress: dict[str, int],
    ) -> None:
        entries = await instance.runtime_instance.logs_since(since)
        sent = progress["sent"]
        if len(entries) <= sent:
            return
        fresh = [entry.as_dict() for entry in entries[sent:]]
        await self._post_logs(invocation_id, lease_token, fresh, replace=False)
        progress["sent"] = len(entries)

    @staticmethod
    def _response_error(response: httpx.Response) -> str:
        try:
            data = response.json()
        except ValueError:
            return f"function returned HTTP {response.status_code}: {response.text[:4000]}"
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            error = data["error"]
            message = f"{error.get('type', 'FunctionError')}: {error.get('message', '')}"
            traceback_text = error.get("traceback")
            if isinstance(traceback_text, str) and traceback_text:
                message += f"\n{traceback_text}"
            return message[:16000]
        return f"function returned HTTP {response.status_code}: {response.text[:4000]}"

    async def _call_function(
        self, instance: WarmInstance, payload: Any, context: dict[str, Any]
    ) -> Any:
        try:
            response = await self._invoke.post(
                f"{instance.runtime_instance.base_url}/invoke",
                json={"event": payload, "context": context},
                timeout=None,
            )
        except httpx.HTTPError as exc:
            raise FunctionCallError(
                f"function request failed: {type(exc).__name__}: {exc}"
            ) from exc
        if not 200 <= response.status_code < 300:
            raise FunctionCallError(self._response_error(response))
        try:
            data = response.json()
        except ValueError as exc:
            raise FunctionCallError("function returned invalid JSON") from exc
        if not isinstance(data, dict) or "result" not in data:
            raise FunctionCallError("function response is missing the 'result' field")
        return data["result"]

    async def _complete_invocation(
        self,
        invocation_id: str,
        lease_token: str,
        *,
        status: str,
        result: Any = None,
        error: str | None = None,
        cold_start: bool | None = None,
        startup_ms: float | None = None,
        run_ms: float | None = None,
    ) -> str:
        payload = {
            "lease_token": lease_token,
            "status": status,
            "result": result,
            "error": error,
            "cold_start": cold_start,
            "startup_ms": startup_ms,
            "run_ms": run_ms,
        }
        for attempt in range(self._completion_retries):
            try:
                response = await self._control.post(
                    f"/v1/internal/invocations/{invocation_id}/complete", json=payload
                )
            except httpx.HTTPError as exc:
                LOG.warning("completion request failed for %s: %s", invocation_id, exc)
                if attempt + 1 < self._completion_retries:
                    await asyncio.sleep(0.2 * (attempt + 1))
                continue
            if response.status_code == 200:
                return "ok"
            if response.status_code == 409:
                return "lease_lost"
            if 400 <= response.status_code < 500:
                LOG.warning(
                    "completion rejected for %s (HTTP %s): %s",
                    invocation_id,
                    response.status_code,
                    response.text[:300],
                )
                return "error"
            LOG.warning(
                "completion failed for %s (HTTP %s): %s",
                invocation_id,
                response.status_code,
                response.text[:300],
            )
            if attempt + 1 < self._completion_retries:
                await asyncio.sleep(0.2 * (attempt + 1))
        return "error"

    async def _execute_job(self, job: dict[str, Any]) -> None:
        invocation_id = str(job["invocation_id"])
        lease_token = str(job["lease_token"])
        spec = FunctionSpec.from_lease(job)
        payload = job.get("payload")
        context = {
            "request_id": invocation_id,
            "function": spec.function_name,
            "version": spec.version,
            "attempt": int(job.get("attempt", 1)),
            "idempotency_key": job.get("idempotency_key"),
        }
        started_at = self._clock()
        instance: WarmInstance | None = None
        cold_start = False
        startup_ms = 0.0
        run_ms = 0.0
        result: Any = None
        error: str | None = None
        status = "failed"
        run_started: float | None = None
        log_task: asyncio.Task[Any] | None = None
        log_progress = {"sent": 0}
        remaining = job.get("remaining_seconds")
        if (
            isinstance(remaining, (int, float))
            and not isinstance(remaining, bool)
            and math.isfinite(float(remaining))
        ):
            timeout_budget = max(0.0, float(remaining))
        else:
            timeout_budget = spec.timeout_seconds
        try:
            try:
                async with asyncio.timeout(timeout_budget):
                    acquire_started = time.monotonic()
                    instance, cold_start = await self._acquire_instance(spec, invocation_id)
                    if cold_start:
                        startup_ms = round((time.monotonic() - acquire_started) * 1000.0, 3)
                    run_started = time.monotonic()
                    log_task = asyncio.create_task(
                        self._stream_logs(
                            instance,
                            invocation_id,
                            lease_token,
                            started_at,
                            log_progress,
                        ),
                        name=f"rime-logs-{invocation_id}",
                    )
                    result = await self._call_function(instance, payload, context)
                    run_ms = round((time.monotonic() - run_started) * 1000.0, 3)
                    status = "succeeded"
            except TimeoutError:
                status = "timed_out"
                error = f"invocation timed out after {timeout_budget:g}s"
                if run_started is not None:
                    run_ms = round((time.monotonic() - run_started) * 1000.0, 3)
            except FunctionCallError as exc:
                status = "failed"
                error = str(exc)
                if run_started is not None:
                    run_ms = round((time.monotonic() - run_started) * 1000.0, 3)
            except asyncio.CancelledError:
                await self._stop_log_task(log_task)
                if instance is not None:
                    await self._discard_instance(instance)
                raise
            except Exception as exc:
                status = "failed"
                error = f"worker failure: {type(exc).__name__}: {exc}"
                if run_started is not None:
                    run_ms = round((time.monotonic() - run_started) * 1000.0, 3)
            await self._stop_log_task(log_task)
            log_task = None
            self._finishing.add(invocation_id)
            try:
                if instance is not None:
                    try:
                        await self._upload_missing_logs(
                            instance,
                            invocation_id,
                            lease_token,
                            started_at,
                            log_progress,
                        )
                    except Exception as exc:
                        LOG.warning("final log upload failed for %s: %s", invocation_id, exc)
                outcome = await self._complete_invocation(
                    invocation_id,
                    lease_token,
                    status=status,
                    result=result if status == "succeeded" else None,
                    error=error,
                    cold_start=cold_start if instance is not None else None,
                    startup_ms=startup_ms,
                    run_ms=run_ms,
                )
                if outcome == "ok" and status == "succeeded" and instance is not None:
                    if spec.gpu > 0:
                        await self._discard_instance(instance)
                    else:
                        await self._release_instance(instance)
                elif instance is not None:
                    await self._discard_instance(instance)
            finally:
                self._finishing.discard(invocation_id)
        finally:
            await self._stop_log_task(log_task)

    async def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self._started = False
        self._stop_event.set()
        background = list(self._background)
        self._background.clear()
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        active = list(self._tasks.values())
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        async with self._pool_lock:
            remaining = list(self._instances)
            self._instances.clear()
        for entry in remaining:
            await self._stop_instance(entry.runtime_instance, "shutdown instance")
        with suppress(Exception):
            await self.retry_cleanup_once()
        with suppress(Exception):
            await self._control.post(
                f"/v1/internal/workers/{self.worker_id}/deregister", timeout=5.0
            )
        with suppress(Exception):
            await self.runtime.close()
        if self._owns_control:
            with suppress(Exception):
                await self._control.aclose()
        if self._owns_invoke:
            with suppress(Exception):
                await self._invoke.aclose()


def _env_float(source: Mapping[str, str], key: str, default: float) -> float:
    raw = source.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be a number") from exc


def _env_int(source: Mapping[str, str], key: str, default: int) -> int:
    raw = source.get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be an integer") from exc


def _worker_env_config(source: Mapping[str, str]) -> dict[str, Any]:
    token = source.get("RIME_WORKER_TOKEN", "")
    if not token:
        raise ConfigurationError("RIME_WORKER_TOKEN is required")
    labels_raw = source.get("RIME_WORKER_LABELS", "{}")
    try:
        labels = json.loads(labels_raw)
    except ValueError as exc:
        raise ConfigurationError("RIME_WORKER_LABELS must be a JSON object") from exc
    if not isinstance(labels, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in labels.items()
    ):
        raise ConfigurationError("RIME_WORKER_LABELS must be a JSON object of string values")
    state_domain = source.get("RIME_STATE_DOMAIN") or None
    safe_token = token
    return {
        "worker_token": safe_token,
        "control_url": source.get("RIME_CONTROL_URL", "http://127.0.0.1:8000"),
        "worker_id": source.get("RIME_WORKER_ID") or None,
        "worker_name": source.get("RIME_WORKER_NAME") or None,
        "runtime_name": source.get("RIME_RUNTIME", "docker"),
        "max_slots": _env_int(source, "RIME_MAX_SLOTS", 4),
        "gpu_count": _env_int(source, "RIME_GPU_COUNT", 0),
        "state_domain": state_domain,
        "labels": labels,
        "heartbeat_seconds": _env_float(source, "RIME_HEARTBEAT_SECONDS", 3.0),
        "poll_interval": _env_float(source, "RIME_POLL_INTERVAL", 0.2),
        "log_poll_interval": _env_float(source, "RIME_LOG_POLL_INTERVAL", 0.5),
        "idle_check_interval": _env_float(source, "RIME_IDLE_CHECK_INTERVAL", 1.0),
        "runtime": _build_runtime(source),
    }


def _build_runtime(source: Mapping[str, str]) -> RuntimeBackend:
    runtime_name = source.get("RIME_RUNTIME", "docker")
    if runtime_name == "docker":
        from rime_faas.runtime.docker_runtime import DockerRuntime

        return DockerRuntime(
            runtime_image=source.get("RIME_CODE_RUNTIME_IMAGE", "rime/runtime-python:local"),
            network=source.get("RIME_DOCKER_NETWORK") or None,
            startup_timeout=_env_float(source, "RIME_STARTUP_TIMEOUT_SECONDS", 30.0),
        )
    if runtime_name == "kubernetes":
        try:
            from rime_faas.runtime.kubernetes_runtime import build_runtime_from_env
        except ImportError as exc:
            raise ConfigurationError(
                "RIME_RUNTIME=kubernetes requires the k8s extra: pip install 'rime-faas[k8s]'"
            ) from exc
        return build_runtime_from_env(source)
    raise ConfigurationError("RIME_RUNTIME must be 'docker' or 'kubernetes'")


def create_worker_from_env(env: Mapping[str, str] | None = None) -> Worker:
    source = os.environ if env is None else env
    return Worker(**_worker_env_config(source))


async def _run_worker_from_env() -> None:
    worker = create_worker_from_env()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    installed = False
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            installed = True
        except (NotImplementedError, RuntimeError):
            continue
    await worker.start()
    try:
        if installed:
            await stop.wait()
        else:
            await asyncio.Event().wait()
    finally:
        await worker.shutdown()


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("RIME_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        asyncio.run(_run_worker_from_env())
    except KeyboardInterrupt:
        pass
