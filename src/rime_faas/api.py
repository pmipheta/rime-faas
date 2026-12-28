from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from rime_faas import __version__
from rime_faas.auth import SlidingWindowLimiter, parse_bearer, tokens_match
from rime_faas.config import Settings
from rime_faas.db import Database
from rime_faas.errors import (
    InvalidError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceError,
)
from rime_faas.models import PublishFunctionRequest, validate_function_name
from rime_faas.service import (
    TERMINAL_STATUSES,
    RimeService,
    iso_utc,
)

LOG = logging.getLogger("rime_faas.api")
MAX_IDEMPOTENCY_KEY_LENGTH = 255


class WorkerRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str
    name: str | None = None
    runtime: Literal["docker", "kubernetes"] = "docker"
    version: str = "unknown"
    max_slots: int = 4
    gpu_count: int = 0
    labels: dict[str, str] = Field(default_factory=dict)
    state_domain: str | None = None


class WorkerHeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instances: list[dict[str, Any]]


class LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str
    max_jobs: int = 4


class LogEntryModel(BaseModel):
    ts: float
    stream: Literal["stdout", "stderr"]
    line: str


class InvocationLogsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lease_token: str
    entries: list[LogEntryModel] = Field(default_factory=list)
    replace: bool = False


class CompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lease_token: str
    status: Literal["succeeded", "failed", "timed_out"]
    result: Any = None
    error: str | None = None
    cold_start: bool | None = None
    startup_ms: float | None = None
    run_ms: float | None = None


class ScheduleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    function: str
    cron: str = Field(min_length=1, max_length=120)
    payload: Any = None
    enabled: bool = True


class ScheduleReplaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cron: str = Field(min_length=1, max_length=120)
    payload: Any = None
    enabled: bool = True


def _sse_event(name: str, data: dict[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _service(request: Request) -> RimeService:
    return request.app.state.service


def _is_admin(request: Request) -> bool:
    settings = _settings(request)
    if settings.admin_disabled:
        return False
    return tokens_match(parse_bearer(request.headers.get("authorization")), settings.admin_token)


def _require_admin(request: Request) -> None:
    if _settings(request).admin_disabled:
        raise ServiceError(
            "Admin actions are disabled on this deployment",
            status_code=403,
            code="admin_disabled",
        )
    if not _is_admin(request):
        raise ServiceError(
            "Admin authentication required",
            status_code=401,
            code="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _require_read(request: Request) -> None:
    settings = _settings(request)
    if _is_admin(request) or settings.public_read:
        return
    if settings.admin_disabled:
        raise ServiceError(
            "Read access is disabled on this deployment",
            status_code=403,
            code="read_access_disabled",
        )
    raise ServiceError(
        "Admin authentication required to read this deployment",
        status_code=401,
        code="unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _require_worker(request: Request) -> None:
    settings = _settings(request)
    if not tokens_match(parse_bearer(request.headers.get("authorization")), settings.worker_token):
        raise ServiceError(
            "Worker authentication required",
            status_code=401,
            code="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _client_ip(request: Request, settings: Settings) -> str:
    if settings.trust_proxy:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first
    if request.client is not None:
        return request.client.host
    return "unknown"


def _total_ms(row: dict[str, Any]) -> float | None:
    if row["finished_at"] is None or row["queued_at"] is None:
        return None
    return round(max(0.0, (row["finished_at"] - row["queued_at"]) * 1000.0), 3)


def invocation_urls(invocation_id: str) -> dict[str, str]:
    return {
        "self": f"/v1/invocations/{invocation_id}",
        "logs": f"/v1/invocations/{invocation_id}/logs",
        "stream": f"/v1/invocations/{invocation_id}/stream",
    }


def invocation_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "function": row["function_name"],
        "version": row["version_number"],
        "status": row["status"],
        "attempts": row["attempts"],
        "max_attempts": row["max_attempts"],
        "cold_start": None if row["cold_start"] is None else bool(row["cold_start"]),
        "queue_ms": row["queue_ms"],
        "startup_ms": row["startup_ms"],
        "run_ms": row["run_ms"],
        "total_ms": _total_ms(row),
        "queued_at": iso_utc(row["queued_at"]),
        "started_at": iso_utc(row["started_at"]),
        "finished_at": iso_utc(row["finished_at"]),
        "deadline_at": iso_utc(row["deadline_at"]),
        "created_at": iso_utc(row["created_at"]),
        "updated_at": iso_utc(row["updated_at"]),
        "public_invoke": bool(row.get("public_invoke", 0)),
        "urls": invocation_urls(row["id"]),
    }


def invocation_detail(row: dict[str, Any]) -> dict[str, Any]:
    result = invocation_summary(row)
    result["payload"] = json.loads(row["payload_json"])
    result["result"] = None if row["result_json"] is None else json.loads(row["result_json"])
    result["error"] = row["error"]
    return result


async def _wait_for_terminal(service: RimeService, invocation_id: str, wait_seconds: float):
    row = await service.get_invocation(invocation_id)
    if wait_seconds <= 0 or row is None:
        return row
    deadline = time.monotonic() + wait_seconds
    while row is not None and row["status"] not in TERMINAL_STATUSES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(0.05, remaining))
        row = await service.get_invocation(invocation_id)
    return row


async def _authorize_invocation(request: Request, invocation_id: str) -> dict[str, Any]:
    service = _service(request)
    settings = _settings(request)
    row = await service.get_invocation(invocation_id)
    if row is None:
        raise NotFoundError(f"invocation {invocation_id!r} not found")
    if _is_admin(request):
        return row
    if bool(row["public_invoke"]):
        return row
    if settings.admin_disabled:
        raise ServiceError(
            "Invocation details for non-public functions are restricted",
            status_code=403,
            code="details_restricted",
        )
    raise ServiceError(
        "Admin authentication required for this invocation",
        status_code=401,
        code="unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _reaper_loop(service: RimeService, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await service.reap_expired_leases()
        except Exception:
            LOG.exception("lease reaper pass failed")


async def _scheduler_loop(service: RimeService, interval: float) -> None:
    while True:
        try:
            created = await service.run_due_schedules()
            if created:
                LOG.info("scheduler queued %d invocation(s)", len(created))
        except Exception:
            LOG.exception("schedule runner pass failed")
        await asyncio.sleep(interval)


def _error_response(error: ServiceError) -> JSONResponse:
    content: dict[str, Any] = {"detail": error.message, "code": error.code}
    content.update(error.extra)
    return JSONResponse(status_code=error.status_code, content=content, headers=error.headers)


def create_app(settings: Settings | None = None, *, start_reaper: bool = True) -> FastAPI:
    resolved = Settings.from_env() if settings is None else settings
    resolved.validate()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        database = Database(resolved.db_path)
        await database.connect()
        await database.init_schema()
        service = RimeService(database, resolved)
        application.state.db = database
        application.state.service = service
        if resolved.seed_demo:
            from rime_faas.seed import seed_demo_functions, seed_demo_schedules

            seeded = await seed_demo_functions(service, resolved.demo_state_domain)
            if seeded:
                LOG.info("seeded demo functions: %s", ", ".join(seeded))
            seeded_schedules = await seed_demo_schedules(service)
            if seeded_schedules:
                LOG.info("seeded demo schedules: %s", ", ".join(seeded_schedules))
        reaper_task: asyncio.Task[None] | None = None
        scheduler_task: asyncio.Task[None] | None = None
        if start_reaper and resolved.reaper_interval_seconds > 0:
            reaper_task = asyncio.create_task(
                _reaper_loop(service, resolved.reaper_interval_seconds)
            )
        if start_reaper and resolved.scheduler_interval_seconds > 0:
            scheduler_task = asyncio.create_task(
                _scheduler_loop(service, resolved.scheduler_interval_seconds)
            )
        try:
            yield
        finally:
            if scheduler_task is not None:
                scheduler_task.cancel()
                with suppress(asyncio.CancelledError):
                    await scheduler_task
            if reaper_task is not None:
                reaper_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reaper_task
            await database.close()

    application = FastAPI(
        title="Rime",
        version=__version__,
        description="Distributed scale-to-zero FaaS engine",
        lifespan=lifespan,
    )
    application.state.settings = resolved
    application.state.public_limiter = SlidingWindowLimiter(
        resolved.public_invoke_per_minute, resolved.public_invoke_window_seconds
    )

    @application.exception_handler(ServiceError)
    async def handle_service_error(request: Request, error: ServiceError) -> JSONResponse:
        return _error_response(error)

    @application.middleware("http")
    async def guard_privileged_routes(request: Request, call_next):
        # Authenticate before FastAPI parses/validates a request body so an
        # unauthenticated caller cannot receive validation details (422) from a
        # protected endpoint.
        path = request.url.path
        if path.startswith("/v1/internal/"):
            if not tokens_match(
                parse_bearer(request.headers.get("authorization")), resolved.worker_token
            ):
                return JSONResponse(
                    status_code=401,
                    content={
                        "detail": "Worker authentication required",
                        "code": "unauthorized",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )
        elif (
            (request.method in {"PUT", "DELETE"} and path.startswith("/v1/functions/"))
            or path == "/v1/schedules"
            or path.startswith("/v1/schedules/")
        ):
            if resolved.admin_disabled:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "Admin actions are disabled on this deployment",
                        "code": "admin_disabled",
                    },
                )
            if not tokens_match(
                parse_bearer(request.headers.get("authorization")), resolved.admin_token
            ):
                return JSONResponse(
                    status_code=401,
                    content={
                        "detail": "Admin authentication required",
                        "code": "unauthorized",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )
        return await call_next(request)

    @application.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/v1/system")
    async def system(request: Request) -> dict[str, Any]:
        settings = _settings(request)
        return {
            "name": "Rime",
            "version": __version__,
            "admin_enabled": not settings.admin_disabled,
            "public_read": settings.public_read,
            "public_invoke_per_minute": settings.public_invoke_per_minute,
            "sync_wait_seconds": settings.sync_wait_seconds,
            "max_timeout_seconds": 86400.0,
            "max_payload_bytes": settings.max_payload_bytes,
        }

    @application.get("/v1/auth")
    async def auth(request: Request) -> dict[str, Any]:
        settings = _settings(request)
        admin = _is_admin(request)
        return {
            "admin": admin,
            "admin_enabled": not settings.admin_disabled,
            "public_read": settings.public_read,
            "read": admin or settings.public_read,
        }

    @application.get("/v1/functions")
    async def list_functions(request: Request) -> list[dict[str, Any]]:
        _require_read(request)
        return await _service(request).list_functions()

    @application.get("/v1/functions/{name}")
    async def get_function(name: str, request: Request) -> dict[str, Any]:
        _require_read(request)
        detail = await _service(request).get_function(name, include_versions=True)
        if detail is None:
            raise NotFoundError(f"function {name!r} not found")
        return detail

    @application.put("/v1/functions/{name}", status_code=201)
    async def put_function(
        name: str, payload: PublishFunctionRequest, request: Request
    ) -> dict[str, Any]:
        _require_admin(request)
        return await _service(request).publish_function(name, payload)

    @application.delete("/v1/functions/{name}", status_code=204)
    async def remove_function(name: str, request: Request) -> Response:
        _require_admin(request)
        await _service(request).delete_function(name)
        return Response(status_code=204)

    @application.get("/v1/schedules")
    async def list_schedules(request: Request) -> dict[str, Any]:
        _require_admin(request)
        return {"items": await _service(request).list_schedules()}

    @application.post("/v1/schedules", status_code=201)
    async def create_schedule(payload: ScheduleCreateRequest, request: Request) -> dict[str, Any]:
        _require_admin(request)
        return await _service(request).create_schedule(
            payload.function,
            payload.cron,
            payload.payload,
            enabled=payload.enabled,
        )

    @application.get("/v1/schedules/{schedule_id}")
    async def get_schedule(schedule_id: str, request: Request) -> dict[str, Any]:
        _require_admin(request)
        schedule = await _service(request).get_schedule(schedule_id)
        if schedule is None:
            raise NotFoundError(f"schedule {schedule_id!r} not found")
        return schedule

    @application.put("/v1/schedules/{schedule_id}")
    async def replace_schedule(
        schedule_id: str, payload: ScheduleReplaceRequest, request: Request
    ) -> dict[str, Any]:
        _require_admin(request)
        return await _service(request).replace_schedule(
            schedule_id,
            payload.cron,
            payload.payload,
            enabled=payload.enabled,
        )

    @application.delete("/v1/schedules/{schedule_id}", status_code=204)
    async def delete_schedule(schedule_id: str, request: Request) -> Response:
        _require_admin(request)
        await _service(request).delete_schedule(schedule_id)
        return Response(status_code=204)

    @application.post("/v1/functions/{name}/invoke")
    async def invoke_function(name: str, request: Request):
        settings = _settings(request)
        service = _service(request)
        try:
            name = validate_function_name(name)
        except ValueError as exc:
            raise InvalidError(str(exc)) from exc
        function = await service.get_function(name)
        if function is None:
            raise NotFoundError(f"function {name!r} not found")
        admin = _is_admin(request)
        if not admin and not bool(function["current_version"]["public_invoke"]):
            raise ServiceError(
                "This function is not public; admin authentication required to invoke it",
                status_code=401,
                code="unauthorized",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not admin:
            allowed, retry_after = request.app.state.public_limiter.check(
                _client_ip(request, settings)
            )
            if not allowed:
                raise ServiceError(
                    "Public invoke rate limit exceeded",
                    status_code=429,
                    code="rate_limited",
                    headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
                )
        limit = settings.max_payload_bytes
        declared_length = request.headers.get("content-length")
        if declared_length is not None:
            try:
                declared = int(declared_length)
            except ValueError:
                declared = 0
            if declared > limit:
                raise PayloadTooLargeError(f"request body exceeds the {limit}-byte limit")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > limit:
                raise PayloadTooLargeError(f"request body exceeds the {limit}-byte limit")
            raw.extend(chunk)
        if len(raw) > limit:
            raise PayloadTooLargeError(f"request body exceeds the {limit}-byte limit")
        payload: Any = {}
        if raw.strip():
            try:
                payload = json.loads(bytes(raw))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ServiceError(
                    "Request body must be valid JSON",
                    status_code=400,
                    code="invalid_json",
                ) from exc
        async_mode = request.headers.get("x-rime-async", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        key = request.headers.get("idempotency-key")
        if key is not None and not key.strip():
            key = None
        if key is not None and len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise InvalidError(
                f"Idempotency-Key must be at most {MAX_IDEMPOTENCY_KEY_LENGTH} characters"
            )
        row = await service.create_invocation(name, payload, idempotency_key=key)
        if not async_mode:
            row = await _wait_for_terminal(service, row["id"], settings.sync_wait_seconds) or row
        status_code = 202 if async_mode or row["status"] not in TERMINAL_STATUSES else 200
        return JSONResponse(invocation_detail(row), status_code=status_code)

    @application.get("/v1/invocations")
    async def list_invocations(
        request: Request,
        function: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        _require_read(request)
        rows = await _service(request).list_invocations(
            function=function, status=status, limit=limit, offset=offset
        )
        return {
            "items": [invocation_summary(row) for row in rows],
            "limit": limit,
            "offset": offset,
        }

    @application.get("/v1/invocations/{invocation_id}")
    async def get_invocation(invocation_id: str, request: Request) -> dict[str, Any]:
        row = await _authorize_invocation(request, invocation_id)
        return invocation_detail(row)

    @application.get("/v1/invocations/{invocation_id}/logs")
    async def get_invocation_logs(invocation_id: str, request: Request) -> dict[str, Any]:
        await _authorize_invocation(request, invocation_id)
        return {"items": await _service(request).get_logs(invocation_id)}

    @application.get("/v1/invocations/{invocation_id}/stream")
    async def stream_invocation(invocation_id: str, request: Request):
        await _authorize_invocation(request, invocation_id)
        service = _service(request)

        async def event_stream() -> AsyncIterator[str]:
            last_log_id = 0
            last_status: str | None = None
            while True:
                row = await service.get_invocation(invocation_id)
                if row is None:
                    return
                if row["status"] != last_status:
                    last_status = row["status"]
                    yield _sse_event("status", invocation_summary(row))
                for entry in await service.get_logs(invocation_id, after_id=last_log_id):
                    last_log_id = max(last_log_id, entry["id"])
                    yield _sse_event("log", entry)
                if row["status"] in TERMINAL_STATUSES:
                    for entry in await service.get_logs(invocation_id, after_id=last_log_id):
                        last_log_id = max(last_log_id, entry["id"])
                        yield _sse_event("log", entry)
                    yield _sse_event("done", invocation_summary(row))
                    return
                if await request.is_disconnected():
                    return
                await asyncio.sleep(0.05)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @application.get("/v1/workers")
    async def list_workers(request: Request) -> dict[str, Any]:
        _require_read(request)
        return {"items": await _service(request).get_workers()}

    @application.get("/v1/overview")
    async def overview(request: Request) -> dict[str, Any]:
        _require_read(request)
        result = await _service(request).get_overview()
        result["invocations"] = [invocation_summary(row) for row in result["invocations"]]
        result["generated_at"] = iso_utc(time.time())
        return result

    @application.get("/metrics")
    async def metrics(request: Request):
        _require_read(request)
        text = await _service(request).metrics_text()
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4; charset=utf-8")

    @application.post("/v1/internal/workers/register")
    async def register_worker(payload: WorkerRegisterRequest, request: Request) -> dict[str, Any]:
        _require_worker(request)
        row = await _service(request).register_worker(
            payload.worker_id,
            name=payload.name,
            runtime=payload.runtime,
            version=payload.version,
            max_slots=payload.max_slots,
            gpu_count=payload.gpu_count,
            labels=payload.labels,
            state_domain=payload.state_domain,
        )
        return {
            "worker_id": row["id"],
            "registered_at": iso_utc(row["registered_at"]),
        }

    @application.post("/v1/internal/workers/{worker_id}/heartbeat")
    async def heartbeat_worker(
        worker_id: str, payload: WorkerHeartbeatRequest, request: Request
    ) -> dict[str, Any]:
        _require_worker(request)
        return await _service(request).heartbeat_worker(worker_id, payload.instances)

    @application.post("/v1/internal/workers/{worker_id}/deregister")
    async def deregister_worker(worker_id: str, request: Request) -> dict[str, Any]:
        _require_worker(request)
        return await _service(request).deregister_worker(worker_id)

    @application.post("/v1/internal/jobs/lease")
    async def lease_jobs(payload: LeaseRequest, request: Request) -> dict[str, Any]:
        _require_worker(request)
        jobs = await _service(request).lease_jobs(payload.worker_id, payload.max_jobs)
        return {"jobs": jobs}

    @application.post("/v1/internal/invocations/{invocation_id}/logs")
    async def append_invocation_logs(
        invocation_id: str, payload: InvocationLogsRequest, request: Request
    ) -> dict[str, Any]:
        _require_worker(request)
        count = await _service(request).append_logs(
            invocation_id,
            payload.lease_token,
            [entry.model_dump() for entry in payload.entries],
            replace=payload.replace,
        )
        return {"lines": count}

    @application.post("/v1/internal/invocations/{invocation_id}/complete")
    async def complete_invocation(
        invocation_id: str, payload: CompletionRequest, request: Request
    ) -> dict[str, Any]:
        _require_worker(request)
        row = await _service(request).complete_invocation(
            invocation_id,
            payload.lease_token,
            status=payload.status,
            result=payload.result,
            error=payload.error,
            cold_start=payload.cold_start,
            startup_ms=payload.startup_ms,
            run_ms=payload.run_ms,
        )
        return {"id": row["id"], "status": row["status"]}

    ui_dir = Path(__file__).resolve().parent / "ui"
    if ui_dir.is_dir():
        application.mount("/ui", StaticFiles(directory=ui_dir, html=True), name="ui")

    @application.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/ui/", status_code=307)

    return application
