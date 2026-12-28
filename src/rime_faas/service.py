from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from rime_faas import __version__
from rime_faas.auth import tokens_match
from rime_faas.cron import next_run, parse_cron
from rime_faas.db import Database
from rime_faas.errors import (
    ConflictError,
    InvalidError,
    LeaseLostError,
    NotFoundError,
    PayloadTooLargeError,
)
from rime_faas.models import (
    PublishFunctionRequest,
    validate_function_name,
    validate_state_domain,
)

_LATEST_VERSION_SQL = (
    "SELECT * FROM function_versions WHERE function_id = ? ORDER BY version DESC LIMIT 1"
)

INVOCATION_STATUSES = ("queued", "running", "succeeded", "failed", "timed_out")
TERMINAL_STATUSES = ("succeeded", "failed", "timed_out")
_WORKER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

_INVOCATION_SELECT = (
    "SELECT i.*, f.name AS function_name, v.version AS version_number, "
    "v.runtime AS runtime, v.public_invoke AS public_invoke "
    "FROM invocations i "
    "JOIN functions f ON f.id = i.function_id "
    "JOIN function_versions v ON v.id = i.version_id"
)

_SCHEDULE_SELECT = (
    "SELECT s.*, f.name AS function_name FROM schedules s JOIN functions f ON f.id = s.function_id"
)


def iso_utc(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return (
        datetime.fromtimestamp(epoch, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def source_sha256(request: PublishFunctionRequest) -> str:
    if request.runtime == "python":
        payload = request.code or ""
    else:
        payload = request.image or ""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def image_is_digest_pinned(image: str | None) -> bool:
    return bool(image and "@sha256:" in image)


def version_public(row: dict[str, Any]) -> dict[str, Any]:
    runtime = row["runtime"]
    image = row["image"] if runtime == "image" else None
    return {
        "version": row["version"],
        "runtime": runtime,
        "image": image,
        "image_digest_pinned": image_is_digest_pinned(image),
        "sha256": row["sha256"],
        "timeout_seconds": row["timeout_seconds"],
        "idle_ttl_seconds": row["idle_ttl_seconds"],
        "memory_mb": row["memory_mb"],
        "cpu": row["cpu"],
        "max_concurrency": row["max_concurrency"],
        "gpu": row["gpu"],
        "stateful": bool(row["stateful"]),
        "state_domain": row["state_domain"],
        "public_invoke": bool(row["public_invoke"]),
        "description": row["description"],
        "created_at": iso_utc(row["created_at"]),
    }


def function_public(func: dict[str, Any], version: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": func["name"],
        "description": func["description"],
        "created_at": iso_utc(func["created_at"]),
        "updated_at": iso_utc(func["updated_at"]),
        "current_version": version_public(version),
    }


def schedule_public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "function": row["function_name"],
        "cron": row["cron"],
        "payload": json.loads(row["payload_json"]),
        "enabled": bool(row["enabled"]),
        "next_run_at": iso_utc(row["next_run_at"]),
        "last_run_at": iso_utc(row["last_run_at"]),
        "last_invocation_id": row["last_invocation_id"],
        "created_at": iso_utc(row["created_at"]),
        "updated_at": iso_utc(row["updated_at"]),
    }


class RimeService:
    def __init__(
        self,
        db: Database,
        settings: Any,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.settings = settings
        self._clock = clock

    def _now(self) -> float:
        return self._clock()

    @staticmethod
    def _validate_name(name: str) -> str:
        try:
            return validate_function_name(name)
        except ValueError as exc:
            raise InvalidError(str(exc)) from exc

    async def publish_function(self, name: str, request: PublishFunctionRequest) -> dict[str, Any]:
        name = self._validate_name(name)
        now = self._now()
        sha256 = source_sha256(request)
        env_json = json.dumps(request.env, sort_keys=True, separators=(",", ":"))
        async with self.db.transaction() as tx:
            existing = await tx.fetchone("SELECT id FROM functions WHERE name = ?", (name,))
            if existing is not None:
                function_id = existing["id"]
                latest = await tx.fetchone(
                    "SELECT COALESCE(MAX(version), 0) AS version FROM function_versions "
                    "WHERE function_id = ?",
                    (function_id,),
                )
                next_version = int(latest["version"]) + 1 if latest is not None else 1
                await tx.execute(
                    "UPDATE functions SET description = ?, updated_at = ? WHERE id = ?",
                    (request.description, now, function_id),
                )
            else:
                function_id = await tx.execute(
                    "INSERT INTO functions(name, description, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (name, request.description, now, now),
                )
                next_version = 1
            version_id = await tx.execute(
                "INSERT INTO function_versions(function_id, version, runtime, code, image, "
                "sha256, timeout_seconds, idle_ttl_seconds, memory_mb, cpu, max_concurrency, "
                "gpu, stateful, state_domain, public_invoke, env_json, description, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    function_id,
                    next_version,
                    request.runtime,
                    request.code,
                    request.image,
                    sha256,
                    request.timeout_seconds,
                    request.idle_ttl_seconds,
                    request.memory_mb,
                    request.cpu,
                    request.max_concurrency,
                    request.gpu,
                    int(request.stateful),
                    request.state_domain,
                    int(request.public_invoke),
                    env_json,
                    request.description,
                    now,
                ),
            )
            function_row = await tx.fetchone("SELECT * FROM functions WHERE id = ?", (function_id,))
            version_row = await tx.fetchone(
                "SELECT * FROM function_versions WHERE id = ?", (version_id,)
            )
            assert function_row is not None
            assert version_row is not None
            return {
                "function": function_public(function_row, version_row),
                "version": version_public(version_row),
            }

    @staticmethod
    def _normalize_idempotency_key(key: str | None) -> str | None:
        if key is None or key == "":
            return None
        if len(key) > 255 or any(ord(character) < 32 or ord(character) == 127 for character in key):
            raise InvalidError(
                "Idempotency-Key must be at most 255 characters without control characters"
            )
        return key

    def _encode_payload(self, payload: Any) -> str:
        if payload is None:
            payload = {}
        try:
            encoded = json.dumps(
                payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            )
        except (TypeError, ValueError) as exc:
            raise InvalidError(f"payload must be JSON-serializable: {exc}") from exc
        if len(encoded.encode("utf-8")) > self.settings.max_payload_bytes:
            raise PayloadTooLargeError(
                f"payload exceeds the {self.settings.max_payload_bytes}-byte limit"
            )
        return encoded

    async def create_invocation(
        self,
        function_name: str,
        payload: Any,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        function_name = self._validate_name(function_name)
        key = self._normalize_idempotency_key(idempotency_key)
        payload_json = self._encode_payload(payload)
        now = self._now()
        invocation_id = "inv_" + secrets.token_hex(12)
        async with self.db.transaction() as tx:
            function_row = await tx.fetchone(
                "SELECT id FROM functions WHERE name = ?", (function_name,)
            )
            if function_row is None:
                raise NotFoundError(f"function {function_name!r} not found")
            version_row = await tx.fetchone(_LATEST_VERSION_SQL, (function_row["id"],))
            if version_row is None:
                raise NotFoundError(f"function {function_name!r} has no published version")
            if key is not None:
                existing = await tx.fetchone(
                    _INVOCATION_SELECT + " WHERE i.function_id = ? AND i.idempotency_key = ?",
                    (function_row["id"], key),
                )
                if existing is not None:
                    return existing
            await tx.execute(
                "INSERT INTO invocations(id, function_id, version_id, status, payload_json, "
                "attempts, max_attempts, queued_at, idempotency_key, created_at, updated_at) "
                "VALUES (?, ?, ?, 'queued', ?, 0, ?, ?, ?, ?, ?)",
                (
                    invocation_id,
                    function_row["id"],
                    version_row["id"],
                    payload_json,
                    self.settings.max_attempts,
                    now,
                    key,
                    now,
                    now,
                ),
            )
            row = await tx.fetchone(_INVOCATION_SELECT + " WHERE i.id = ?", (invocation_id,))
            assert row is not None
            return row

    async def get_invocation(self, invocation_id: str) -> dict[str, Any] | None:
        return await self.db.fetchone(_INVOCATION_SELECT + " WHERE i.id = ?", (invocation_id,))

    async def list_invocations(
        self,
        *,
        function: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 200:
            raise InvalidError("limit must be between 1 and 200")
        if offset < 0:
            raise InvalidError("offset must be >= 0")
        if status is not None and status not in INVOCATION_STATUSES:
            raise InvalidError(f"status must be one of {', '.join(INVOCATION_STATUSES)}")
        clauses = ["1 = 1"]
        params: list[Any] = []
        if function is not None:
            function = self._validate_name(function)
            clauses.append("f.name = ?")
            params.append(function)
        if status is not None:
            clauses.append("i.status = ?")
            params.append(status)
        params.extend([limit, offset])
        sql = (
            _INVOCATION_SELECT
            + " WHERE "
            + " AND ".join(clauses)
            + " ORDER BY i.queued_at DESC, i.id DESC LIMIT ? OFFSET ?"
        )
        return await self.db.fetchall(sql, tuple(params))

    @staticmethod
    def _validate_worker_id(worker_id: str) -> str:
        if not isinstance(worker_id, str) or not _WORKER_ID_PATTERN.fullmatch(worker_id):
            raise InvalidError(
                "worker_id must be 1-128 letters, digits or . _ : - and start with a letter "
                "or digit"
            )
        return worker_id

    async def register_worker(
        self,
        worker_id: str,
        *,
        name: str | None = None,
        runtime: str = "docker",
        version: str = "unknown",
        max_slots: int = 4,
        gpu_count: int = 0,
        labels: dict[str, str] | None = None,
        state_domain: str | None = None,
    ) -> dict[str, Any]:
        worker_id = self._validate_worker_id(worker_id)
        if name is None:
            name = worker_id
        if not isinstance(name, str) or not name or len(name) > 128:
            raise InvalidError("worker name must be 1-128 characters")
        if runtime not in {"docker", "kubernetes"}:
            raise InvalidError("runtime must be 'docker' or 'kubernetes'")
        if not isinstance(version, str) or len(version) > 64:
            raise InvalidError("version must be a string of at most 64 characters")
        if (
            isinstance(max_slots, bool)
            or not isinstance(max_slots, int)
            or not 1 <= max_slots <= 256
        ):
            raise InvalidError("max_slots must be an integer between 1 and 256")
        if (
            isinstance(gpu_count, bool)
            or not isinstance(gpu_count, int)
            or not 0 <= gpu_count <= 64
        ):
            raise InvalidError("gpu_count must be an integer between 0 and 64")
        if state_domain is not None:
            try:
                state_domain = validate_state_domain(state_domain)
            except ValueError as exc:
                raise InvalidError(str(exc)) from exc
        labels = {} if labels is None else labels
        if not isinstance(labels, dict) or len(labels) > 64:
            raise InvalidError("labels must be an object with at most 64 string entries")
        for key, value in labels.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise InvalidError("label keys and values must be strings")
            if len(key) > 128 or len(value) > 256:
                raise InvalidError("label keys must be <=128 and values <=256 characters")
        labels_json = json.dumps(labels, sort_keys=True, separators=(",", ":"))
        if len(labels_json.encode("utf-8")) > 4096:
            raise InvalidError("labels are too large")
        now = self._now()
        async with self.db.transaction() as tx:
            existing = await tx.fetchone("SELECT id FROM workers WHERE id = ?", (worker_id,))
            if existing is None:
                await tx.execute(
                    "INSERT INTO workers(id, name, runtime, version, max_slots, gpu_count, "
                    "state_domain, labels_json, instances_json, registered_at, last_heartbeat_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?)",
                    (
                        worker_id,
                        name,
                        runtime,
                        version,
                        max_slots,
                        gpu_count,
                        state_domain,
                        labels_json,
                        now,
                        now,
                    ),
                )
            else:
                await tx.execute(
                    "UPDATE workers SET name = ?, runtime = ?, version = ?, max_slots = ?, "
                    "gpu_count = ?, state_domain = ?, labels_json = ?, last_heartbeat_at = ? "
                    "WHERE id = ?",
                    (
                        name,
                        runtime,
                        version,
                        max_slots,
                        gpu_count,
                        state_domain,
                        labels_json,
                        now,
                        worker_id,
                    ),
                )
            row = await tx.fetchone("SELECT * FROM workers WHERE id = ?", (worker_id,))
            assert row is not None
            return row

    async def heartbeat_worker(
        self,
        worker_id: str,
        instances: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(instances, list) or len(instances) > 1000:
            raise InvalidError("instances must be a list of up to 1000 objects")
        if any(not isinstance(item, dict) for item in instances):
            raise InvalidError("each instance must be an object")
        try:
            instances_json = json.dumps(instances, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise InvalidError("instances must be JSON-serializable") from exc
        if len(instances_json.encode("utf-8")) > 1_000_000:
            raise InvalidError("instances payload is too large")
        timestamp = self._now() if now is None else now
        async with self.db.transaction() as tx:
            worker = await tx.fetchone("SELECT id FROM workers WHERE id = ?", (worker_id,))
            if worker is None:
                raise NotFoundError(f"worker {worker_id!r} is not registered")
            # A heartbeat is not a way to keep expired work alive. Reap first,
            # then only extend leases that are still running and owned.
            await self._reap_in_tx(tx, timestamp)
            await tx.execute(
                "UPDATE workers SET instances_json = ?, last_heartbeat_at = ? WHERE id = ?",
                (instances_json, timestamp, worker_id),
            )
            new_expiry = timestamp + self.settings.lease_seconds
            await tx.execute(
                "UPDATE invocations SET lease_expires_at = CASE "
                "WHEN deadline_at IS NOT NULL AND deadline_at < ? THEN deadline_at ELSE ? END, "
                "updated_at = ? "
                "WHERE worker_id = ? AND status = 'running'",
                (new_expiry, new_expiry, timestamp, worker_id),
            )
            owned = await tx.fetchall(
                "SELECT id FROM invocations WHERE worker_id = ? AND status = 'running' "
                "ORDER BY queued_at ASC, id ASC",
                (worker_id,),
            )
            return {"owned_invocations": [row["id"] for row in owned]}

    async def _append_system_log_tx(
        self, tx: Any, invocation_id: str, now: float, line: str
    ) -> None:
        await tx.execute(
            "INSERT INTO invocation_logs(invocation_id, ts, stream, line) "
            "VALUES (?, ?, 'system', ?)",
            (invocation_id, now, line[:4000]),
        )

    async def _timeout_running_tx(
        self, tx: Any, row: dict[str, Any], now: float, log_line: str
    ) -> None:
        await tx.execute(
            "UPDATE invocations SET status = 'timed_out', error = ?, finished_at = ?, "
            "worker_id = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            ("invocation timed out", now, now, row["id"]),
        )
        await self._append_system_log_tx(tx, row["id"], now, log_line)

    async def _expire_lease_tx(self, tx: Any, row: dict[str, Any], now: float, reason: str) -> str:
        invocation_id = row["id"]
        worker_id = row["worker_id"]
        deadline = row["deadline_at"]
        attempts = row["attempts"]
        max_attempts = row["max_attempts"]
        if deadline is not None and deadline <= now:
            await self._timeout_running_tx(
                tx,
                row,
                now,
                f"{reason} on worker {worker_id}; invocation timed out",
            )
            return "timed_out"
        if attempts >= max_attempts:
            error = f"{reason}; maximum attempts reached"
            await tx.execute(
                "UPDATE invocations SET status = 'failed', error = ?, finished_at = ?, "
                "worker_id = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'running'",
                (error, now, now, invocation_id),
            )
            await self._append_system_log_tx(
                tx,
                invocation_id,
                now,
                f"{reason} on worker {worker_id}; failed after {attempts} of {max_attempts} "
                "attempts (maximum attempts reached)",
            )
            return "failed"
        await tx.execute(
            "UPDATE invocations SET status = 'queued', worker_id = NULL, lease_token = NULL, "
            "lease_expires_at = NULL, updated_at = ? WHERE id = ? AND status = 'running'",
            (now, invocation_id),
        )
        await self._append_system_log_tx(
            tx,
            invocation_id,
            now,
            f"{reason} on worker {worker_id}; requeued (attempt {attempts} of {max_attempts})",
        )
        return "queued"

    async def _reap_in_tx(self, tx: Any, now: float) -> int:
        count = 0
        # A running invocation has a total wall-clock budget. Enforce it even
        # while its lease is still valid: extending the lease must never extend
        # the invocation deadline.
        overdue = await tx.fetchall(
            "SELECT * FROM invocations WHERE status = 'running' "
            "AND deadline_at IS NOT NULL AND deadline_at <= ?",
            (now,),
        )
        for row in overdue:
            await self._timeout_running_tx(
                tx,
                row,
                now,
                f"invocation deadline reached on worker {row['worker_id']}; timed out",
            )
            count += 1
        running = await tx.fetchall(
            "SELECT * FROM invocations WHERE status = 'running' "
            "AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
            (now,),
        )
        for row in running:
            await self._expire_lease_tx(tx, row, now, "worker lease expired")
            count += 1
        queued = await tx.fetchall(
            "SELECT * FROM invocations WHERE status = 'queued' "
            "AND deadline_at IS NOT NULL AND deadline_at <= ?",
            (now,),
        )
        for row in queued:
            await tx.execute(
                "UPDATE invocations SET status = 'timed_out', error = ?, finished_at = ?, "
                "worker_id = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (
                    "invocation timed out before it could be retried",
                    now,
                    now,
                    row["id"],
                ),
            )
            await self._append_system_log_tx(
                tx,
                row["id"],
                now,
                "invocation deadline expired while queued; timed out",
            )
            count += 1
        return count

    async def reap_expired_leases(self, *, now: float | None = None) -> int:
        timestamp = self._now() if now is None else now
        async with self.db.transaction() as tx:
            return await self._reap_in_tx(tx, timestamp)

    async def deregister_worker(
        self, worker_id: str, *, now: float | None = None
    ) -> dict[str, int]:
        timestamp = self._now() if now is None else now
        async with self.db.transaction() as tx:
            worker = await tx.fetchone("SELECT id FROM workers WHERE id = ?", (worker_id,))
            if worker is None:
                return {"requeued": 0}
            rows = await tx.fetchall(
                "SELECT * FROM invocations WHERE worker_id = ? AND status = 'running' "
                "ORDER BY queued_at ASC, id ASC",
                (worker_id,),
            )
            requeued = 0
            for row in rows:
                outcome = await self._expire_lease_tx(tx, row, timestamp, "worker deregistered")
                if outcome == "queued":
                    requeued += 1
            await tx.execute("DELETE FROM workers WHERE id = ?", (worker_id,))
            return {"requeued": requeued}

    async def lease_jobs(
        self, worker_id: str, max_jobs: int, *, now: float | None = None
    ) -> list[dict[str, Any]]:
        worker_id = self._validate_worker_id(worker_id)
        if isinstance(max_jobs, bool) or not isinstance(max_jobs, int) or not 1 <= max_jobs <= 64:
            raise InvalidError("max_jobs must be an integer between 1 and 64")
        timestamp = self._now() if now is None else now
        async with self.db.transaction() as tx:
            worker = await tx.fetchone("SELECT * FROM workers WHERE id = ?", (worker_id,))
            if worker is None:
                raise NotFoundError(f"worker {worker_id!r} is not registered")
            await self._reap_in_tx(tx, timestamp)
            running_rows = await tx.fetchall(
                "SELECT function_id, COUNT(*) AS n FROM invocations "
                "WHERE status = 'running' GROUP BY function_id"
            )
            running_counts = {row["function_id"]: row["n"] for row in running_rows}
            gpu_rows = await tx.fetchall(
                "SELECT COALESCE(SUM(v.gpu), 0) AS n FROM invocations i "
                "JOIN function_versions v ON v.id = i.version_id "
                "WHERE i.worker_id = ? AND i.status = 'running'",
                (worker_id,),
            )
            gpu_reserved = int(gpu_rows[0]["n"]) if gpu_rows else 0
            conditions = ["i.status = 'queued'", "v.gpu <= ?"]
            params: list[Any] = [worker["gpu_count"]]
            if worker["state_domain"] is None:
                conditions.append("v.stateful = 0")
            else:
                conditions.append("(v.stateful = 0 OR v.state_domain = ?)")
                params.append(worker["state_domain"])
            query = (
                "SELECT i.id, i.payload_json, i.attempts, i.max_attempts, i.deadline_at, "
                "i.queued_at, i.idempotency_key, i.function_id, i.version_id, "
                "f.name AS function_name, v.version AS version_number, v.runtime, v.code, "
                "v.image, v.sha256, v.timeout_seconds, v.idle_ttl_seconds, v.memory_mb, "
                "v.cpu, v.max_concurrency, v.gpu, v.stateful, v.state_domain, v.env_json, "
                "v.description AS function_description "
                "FROM invocations i "
                "JOIN functions f ON f.id = i.function_id "
                "JOIN function_versions v ON v.id = i.version_id "
                "WHERE " + " AND ".join(conditions) + " "
                "ORDER BY i.queued_at ASC, i.id ASC"
            )
            candidates = await tx.fetchall(query, tuple(params))
            jobs: list[dict[str, Any]] = []
            for row in candidates:
                if len(jobs) >= max_jobs:
                    break
                function_id = row["function_id"]
                if running_counts.get(function_id, 0) >= row["max_concurrency"]:
                    continue
                if row["attempts"] >= row["max_attempts"]:
                    continue
                if row["deadline_at"] is not None and row["deadline_at"] <= timestamp:
                    continue
                if gpu_reserved + int(row["gpu"]) > int(worker["gpu_count"]):
                    continue
                lease_token = secrets.token_urlsafe(24)
                attempt = row["attempts"] + 1
                deadline_at = (
                    row["deadline_at"]
                    if row["deadline_at"] is not None
                    else timestamp + row["timeout_seconds"]
                )
                await tx.execute(
                    "UPDATE invocations SET status = 'running', worker_id = ?, lease_token = ?, "
                    "lease_expires_at = ?, deadline_at = ?, attempts = ?, "
                    "started_at = COALESCE(started_at, ?), updated_at = ?, finished_at = NULL, "
                    "result_json = NULL, error = NULL, cold_start = NULL, startup_ms = NULL, "
                    "run_ms = NULL, queue_ms = NULL WHERE id = ? AND status = 'queued'",
                    (
                        worker_id,
                        lease_token,
                        timestamp + self.settings.lease_seconds,
                        deadline_at,
                        attempt,
                        timestamp,
                        timestamp,
                        row["id"],
                    ),
                )
                running_counts[function_id] = running_counts.get(function_id, 0) + 1
                gpu_reserved += int(row["gpu"])
                jobs.append(
                    {
                        "invocation_id": row["id"],
                        "lease_token": lease_token,
                        "attempt": attempt,
                        "payload": json.loads(row["payload_json"]),
                        "deadline_at": deadline_at,
                        "remaining_seconds": max(0.0, deadline_at - timestamp),
                        "queued_at": row["queued_at"],
                        "idempotency_key": row["idempotency_key"],
                        "function": {
                            "id": function_id,
                            "name": row["function_name"],
                            "version_id": row["version_id"],
                            "version": row["version_number"],
                            "runtime": row["runtime"],
                            "code": row["code"],
                            "image": row["image"],
                            "sha256": row["sha256"],
                            "timeout_seconds": row["timeout_seconds"],
                            "idle_ttl_seconds": row["idle_ttl_seconds"],
                            "memory_mb": row["memory_mb"],
                            "cpu": row["cpu"],
                            "max_concurrency": row["max_concurrency"],
                            "gpu": row["gpu"],
                            "stateful": bool(row["stateful"]),
                            "state_domain": row["state_domain"],
                            "env": json.loads(row["env_json"]),
                            "description": row["function_description"],
                        },
                    }
                )
            return jobs

    async def get_function(
        self, name: str, *, include_versions: bool = False
    ) -> dict[str, Any] | None:
        function_row = await self.db.fetchone("SELECT * FROM functions WHERE name = ?", (name,))
        if function_row is None:
            return None
        version_row = await self.db.fetchone(_LATEST_VERSION_SQL, (function_row["id"],))
        if version_row is None:
            return None
        result = function_public(function_row, version_row)
        if include_versions:
            rows = await self.db.fetchall(
                "SELECT * FROM function_versions WHERE function_id = ? ORDER BY version ASC",
                (function_row["id"],),
            )
            result["versions"] = [version_public(row) for row in rows]
        return result

    async def list_functions(self) -> list[dict[str, Any]]:
        functions = await self.db.fetchall("SELECT * FROM functions ORDER BY name ASC")
        result: list[dict[str, Any]] = []
        for function_row in functions:
            version_row = await self.db.fetchone(_LATEST_VERSION_SQL, (function_row["id"],))
            if version_row is not None:
                result.append(function_public(function_row, version_row))
        return result

    async def delete_function(self, name: str) -> None:
        async with self.db.transaction() as tx:
            function_row = await tx.fetchone("SELECT id FROM functions WHERE name = ?", (name,))
            if function_row is None:
                raise NotFoundError(f"function {name!r} not found")
            active = await tx.fetchone(
                "SELECT COUNT(*) AS n FROM invocations WHERE function_id = ? "
                "AND status IN ('queued', 'running')",
                (function_row["id"],),
            )
            if active is not None and active["n"] > 0:
                raise ConflictError("function has queued or running invocations")
            await tx.execute("DELETE FROM functions WHERE id = ?", (function_row["id"],))

    async def create_schedule(
        self,
        function_name: str,
        cron: str,
        payload: Any = None,
        *,
        enabled: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        function_name = self._validate_name(function_name)
        if not isinstance(enabled, bool):
            raise InvalidError("enabled must be a boolean")
        payload_json = self._encode_payload(payload)
        timestamp = self._now() if now is None else now
        try:
            parsed = parse_cron(cron)
            next_run_at = parsed.next_runs(timestamp, 1)[0] if enabled else None
        except ValueError as exc:
            raise InvalidError(str(exc)) from exc
        schedule_id = "sch_" + secrets.token_hex(8)
        async with self.db.transaction() as tx:
            function_row = await tx.fetchone(
                "SELECT id FROM functions WHERE name = ?", (function_name,)
            )
            if function_row is None:
                raise NotFoundError(f"function {function_name!r} not found")
            await tx.execute(
                "INSERT INTO schedules(id, function_id, cron, payload_json, enabled, "
                "next_run_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    schedule_id,
                    function_row["id"],
                    parsed.expression,
                    payload_json,
                    int(enabled),
                    next_run_at,
                    timestamp,
                    timestamp,
                ),
            )
            row = await tx.fetchone(_SCHEDULE_SELECT + " WHERE s.id = ?", (schedule_id,))
            assert row is not None
            return schedule_public(row)

    async def list_schedules(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(_SCHEDULE_SELECT + " ORDER BY s.created_at ASC, s.id ASC")
        return [schedule_public(row) for row in rows]

    async def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        row = await self.db.fetchone(_SCHEDULE_SELECT + " WHERE s.id = ?", (schedule_id,))
        return None if row is None else schedule_public(row)

    async def replace_schedule(
        self,
        schedule_id: str,
        cron: str,
        payload: Any = None,
        *,
        enabled: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise InvalidError("enabled must be a boolean")
        payload_json = self._encode_payload(payload)
        timestamp = self._now() if now is None else now
        try:
            parsed = parse_cron(cron)
        except ValueError as exc:
            raise InvalidError(str(exc)) from exc
        async with self.db.transaction() as tx:
            existing = await tx.fetchone("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
            if existing is None:
                raise NotFoundError(f"schedule {schedule_id!r} not found")
            next_run_at: float | None = None
            if enabled:
                reuse = (
                    bool(existing["enabled"])
                    and existing["next_run_at"] is not None
                    and existing["next_run_at"] > timestamp
                    and existing["cron"] == parsed.expression
                )
                if reuse:
                    next_run_at = float(existing["next_run_at"])
                else:
                    try:
                        next_run_at = parsed.next_runs(timestamp, 1)[0]
                    except ValueError as exc:
                        raise InvalidError(str(exc)) from exc
            await tx.execute(
                "UPDATE schedules SET cron = ?, payload_json = ?, enabled = ?, "
                "next_run_at = ?, updated_at = ? WHERE id = ?",
                (
                    parsed.expression,
                    payload_json,
                    int(enabled),
                    next_run_at,
                    timestamp,
                    schedule_id,
                ),
            )
            row = await tx.fetchone(_SCHEDULE_SELECT + " WHERE s.id = ?", (schedule_id,))
            assert row is not None
            return schedule_public(row)

    async def delete_schedule(self, schedule_id: str) -> None:
        async with self.db.transaction() as tx:
            existing = await tx.fetchone("SELECT id FROM schedules WHERE id = ?", (schedule_id,))
            if existing is None:
                raise NotFoundError(f"schedule {schedule_id!r} not found")
            await tx.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))

    async def run_due_schedules(self, *, now: float | None = None) -> list[str]:
        timestamp = self._now() if now is None else now
        created: list[str] = []
        async with self.db.transaction() as tx:
            due = await tx.fetchall(
                "SELECT s.* FROM schedules s JOIN functions f ON f.id = s.function_id "
                "WHERE s.enabled = 1 AND s.next_run_at IS NOT NULL AND s.next_run_at <= ? "
                "ORDER BY s.next_run_at ASC, s.id ASC LIMIT 100",
                (timestamp,),
            )
            for schedule in due:
                version = await tx.fetchone(_LATEST_VERSION_SQL, (schedule["function_id"],))
                if version is None:
                    await tx.execute(
                        "UPDATE schedules SET enabled = 0, next_run_at = NULL, updated_at = ? "
                        "WHERE id = ?",
                        (timestamp, schedule["id"]),
                    )
                    continue
                invocation_id = "inv_" + secrets.token_hex(12)
                await tx.execute(
                    "INSERT INTO invocations(id, function_id, version_id, status, payload_json, "
                    "attempts, max_attempts, queued_at, idempotency_key, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'queued', ?, 0, ?, ?, NULL, ?, ?)",
                    (
                        invocation_id,
                        schedule["function_id"],
                        version["id"],
                        schedule["payload_json"],
                        self.settings.max_attempts,
                        timestamp,
                        timestamp,
                        timestamp,
                    ),
                )
                try:
                    next_run_at: float | None = next_run(schedule["cron"], timestamp)
                except ValueError:
                    await tx.execute(
                        "UPDATE schedules SET enabled = 0, next_run_at = NULL, last_run_at = ?, "
                        "last_invocation_id = ?, updated_at = ? WHERE id = ?",
                        (timestamp, invocation_id, timestamp, schedule["id"]),
                    )
                else:
                    await tx.execute(
                        "UPDATE schedules SET next_run_at = ?, last_run_at = ?, "
                        "last_invocation_id = ?, updated_at = ? WHERE id = ?",
                        (next_run_at, timestamp, invocation_id, timestamp, schedule["id"]),
                    )
                created.append(invocation_id)
        return created

    async def append_logs(
        self,
        invocation_id: str,
        lease_token: str,
        entries: list[dict[str, Any]],
        *,
        replace: bool = False,
        now: float | None = None,
    ) -> int:
        if not isinstance(entries, list) or len(entries) > 10_000:
            raise InvalidError("entries must be a list of at most 10000 log objects")
        if not isinstance(replace, bool):
            raise InvalidError("replace must be a boolean")
        clean: list[tuple[float, str, str]] = []
        for item in entries:
            if not isinstance(item, dict):
                raise InvalidError("each log entry must be an object")
            ts = item.get("ts")
            stream = item.get("stream")
            line = item.get("line")
            if (
                isinstance(ts, bool)
                or not isinstance(ts, (int, float))
                or not math.isfinite(float(ts))
            ):
                raise InvalidError("log entry ts must be a finite number")
            if stream not in ("stdout", "stderr"):
                raise InvalidError("log entry stream must be 'stdout' or 'stderr'")
            if not isinstance(line, str):
                raise InvalidError("log entry line must be a string")
            clean.append((float(ts), stream, line))
        timestamp = self._now() if now is None else now
        timed_out = False
        inserted = 0
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT id, status, lease_token, deadline_at FROM invocations WHERE id = ?",
                (invocation_id,),
            )
            if row is None:
                raise NotFoundError(f"invocation {invocation_id!r} not found")
            if (
                row["status"] != "running"
                or not isinstance(lease_token, str)
                or not tokens_match(lease_token, row["lease_token"] or "")
            ):
                raise LeaseLostError()
            if row["deadline_at"] is not None and row["deadline_at"] <= timestamp:
                await self._timeout_running_tx(
                    tx,
                    row,
                    timestamp,
                    "invocation deadline passed while recording logs; timed out",
                )
                timed_out = True
            else:
                if replace:
                    await tx.execute(
                        "DELETE FROM invocation_logs WHERE invocation_id = ?", (invocation_id,)
                    )
                stats = await tx.fetchone(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(CAST(line AS BLOB))), 0) AS bytes "
                    "FROM invocation_logs WHERE invocation_id = ?",
                    (invocation_id,),
                )
                used_lines = int(stats["n"]) if stats is not None else 0
                used_bytes = int(stats["bytes"]) if stats is not None else 0
                truncated = False
                for ts, stream, line in clean:
                    size = len(line.encode("utf-8"))
                    if (
                        used_lines >= self.settings.max_log_lines
                        or used_bytes + size > self.settings.max_log_bytes
                    ):
                        truncated = True
                        break
                    await tx.execute(
                        "INSERT INTO invocation_logs(invocation_id, ts, stream, line) "
                        "VALUES (?, ?, ?, ?)",
                        (invocation_id, ts, stream, line),
                    )
                    inserted += 1
                    used_lines += 1
                    used_bytes += size
                if truncated:
                    last = await tx.fetchone(
                        "SELECT stream, line FROM invocation_logs WHERE invocation_id = ? "
                        "ORDER BY id DESC LIMIT 1",
                        (invocation_id,),
                    )
                    if (
                        last is None
                        or last["stream"] != "system"
                        or last["line"] != "[logs truncated]"
                    ):
                        await tx.execute(
                            "INSERT INTO invocation_logs(invocation_id, ts, stream, line) "
                            "VALUES (?, ?, 'system', '[logs truncated]')",
                            (invocation_id, timestamp),
                        )
        if timed_out:
            raise LeaseLostError()
        return inserted

    async def get_logs(self, invocation_id: str, after_id: int = 0) -> list[dict[str, Any]]:
        if isinstance(after_id, bool) or not isinstance(after_id, int) or after_id < 0:
            raise InvalidError("after_id must be a non-negative integer")
        exists = await self.db.fetchone("SELECT id FROM invocations WHERE id = ?", (invocation_id,))
        if exists is None:
            raise NotFoundError(f"invocation {invocation_id!r} not found")
        return await self.db.fetchall(
            "SELECT id, ts, stream, line FROM invocation_logs "
            "WHERE invocation_id = ? AND id > ? ORDER BY id ASC",
            (invocation_id, after_id),
        )

    async def complete_invocation(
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
        now: float | None = None,
    ) -> dict[str, Any]:
        if status not in TERMINAL_STATUSES:
            raise InvalidError("status must be succeeded, failed or timed_out")
        if status == "succeeded":
            if error not in (None, ""):
                raise InvalidError("succeeded invocations must not include an error")
            error_value: str | None = None
            try:
                result_json: str | None = json.dumps(
                    result, separators=(",", ":"), ensure_ascii=False, allow_nan=False
                )
            except (TypeError, ValueError) as exc:
                raise InvalidError("result must be JSON-serializable") from exc
        else:
            if not isinstance(error, str) or not error:
                raise InvalidError("failed and timed_out invocations require an error message")
            error_value = error
            result_json = None
        if cold_start is not None and not isinstance(cold_start, bool):
            raise InvalidError("cold_start must be a boolean or null")

        def validate_metric(name: str, value: float | None) -> float | None:
            if value is None:
                return None
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < 0
            ):
                raise InvalidError(f"{name} must be a non-negative finite number or null")
            return float(value)

        startup = validate_metric("startup_ms", startup_ms)
        run = validate_metric("run_ms", run_ms)
        timestamp = self._now() if now is None else now
        timed_out = False
        completed: dict[str, Any] | None = None
        async with self.db.transaction() as tx:
            row = await tx.fetchone("SELECT * FROM invocations WHERE id = ?", (invocation_id,))
            if row is None:
                raise NotFoundError(f"invocation {invocation_id!r} not found")
            if (
                row["status"] != "running"
                or not isinstance(lease_token, str)
                or not tokens_match(lease_token, row["lease_token"] or "")
            ):
                raise LeaseLostError()
            if row["deadline_at"] is not None and row["deadline_at"] <= timestamp:
                await self._timeout_running_tx(
                    tx,
                    row,
                    timestamp,
                    "invocation deadline passed before completion; timed out",
                )
                timed_out = True
            else:
                started_at = row["started_at"] if row["started_at"] is not None else timestamp
                queue_ms = round(max(0.0, (started_at - row["queued_at"]) * 1000.0), 3)
                await tx.execute(
                    "UPDATE invocations SET status = ?, result_json = ?, error = ?, "
                    "finished_at = ?, cold_start = ?, queue_ms = ?, startup_ms = ?, run_ms = ?, "
                    "lease_token = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?",
                    (
                        status,
                        result_json,
                        error_value,
                        timestamp,
                        None if cold_start is None else int(cold_start),
                        queue_ms,
                        startup,
                        run,
                        timestamp,
                        invocation_id,
                    ),
                )
                completed = await tx.fetchone(
                    _INVOCATION_SELECT + " WHERE i.id = ?", (invocation_id,)
                )
                assert completed is not None
        if timed_out:
            raise LeaseLostError()
        assert completed is not None
        return completed

    async def get_workers(self, *, now: float | None = None) -> list[dict[str, Any]]:
        timestamp = self._now() if now is None else now
        rows = await self.db.fetchall("SELECT * FROM workers ORDER BY id ASC")
        workers: list[dict[str, Any]] = []
        for row in rows:
            try:
                labels = json.loads(row["labels_json"])
            except (TypeError, ValueError):
                labels = {}
            try:
                instances = json.loads(row["instances_json"])
            except (TypeError, ValueError):
                instances = []
            if not isinstance(labels, dict):
                labels = {}
            if not isinstance(instances, list):
                instances = []
            online = timestamp - row["last_heartbeat_at"] <= self.settings.offline_after_seconds
            workers.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "runtime": row["runtime"],
                    "version": row["version"],
                    "max_slots": row["max_slots"],
                    "gpu_count": row["gpu_count"],
                    "state_domain": row["state_domain"],
                    "labels": labels,
                    "instances": instances,
                    "online": online,
                    "registered_at": iso_utc(row["registered_at"]),
                    "last_heartbeat_at": iso_utc(row["last_heartbeat_at"]),
                }
            )
        return workers

    async def get_overview(self, *, now: float | None = None) -> dict[str, Any]:
        timestamp = self._now() if now is None else now
        functions = await self.list_functions()
        workers = await self.get_workers(now=timestamp)
        online_workers = [worker for worker in workers if worker["online"]]
        status_rows = await self.db.fetchall(
            "SELECT status, COUNT(*) AS n FROM invocations GROUP BY status"
        )
        status_counts: dict[str, int] = {status: 0 for status in INVOCATION_STATUSES}
        for row in status_rows:
            if row["status"] in status_counts:
                status_counts[row["status"]] = row["n"]
        function_status_rows = await self.db.fetchall(
            "SELECT i.function_id AS function_id, i.status AS status, COUNT(*) AS n "
            "FROM invocations i GROUP BY i.function_id, i.status"
        )
        function_rows = await self.db.fetchall("SELECT id, name FROM functions")
        function_names = {row["id"]: row["name"] for row in function_rows}
        function_counts: dict[str, dict[str, int]] = {}
        for row in function_status_rows:
            name = function_names.get(row["function_id"])
            if name is None:
                continue
            function_counts.setdefault(name, {})[row["status"]] = row["n"]
        replica_counts: dict[tuple[str, int], int] = {}
        for worker in online_workers:
            for instance in worker["instances"]:
                if not isinstance(instance, dict):
                    continue
                function_name = instance.get("function")
                version = _normalized_version(instance.get("version"))
                if isinstance(function_name, str) and version is not None:
                    key = (function_name, version)
                    replica_counts[key] = replica_counts.get(key, 0) + 1
        for function in functions:
            name = function["name"]
            version = function["current_version"]["version"]
            counts = function_counts.get(name, {})
            function["replicas"] = replica_counts.get((name, version), 0)
            function["running"] = counts.get("running", 0)
            function["queued"] = counts.get("queued", 0)
        cold_metrics = await self.db.fetchone(
            "SELECT COALESCE(SUM(CASE WHEN cold_start = 1 THEN 1 ELSE 0 END), 0) AS cold, "
            "COALESCE(SUM(CASE WHEN cold_start = 0 THEN 1 ELSE 0 END), 0) AS warm "
            "FROM invocations"
        )
        duration_rows = await self.db.fetchall(
            "SELECT queued_at, finished_at FROM invocations WHERE finished_at IS NOT NULL"
        )
        durations = [
            max(0.0, (row["finished_at"] - row["queued_at"]) * 1000.0) for row in duration_rows
        ]
        terminal = status_counts["succeeded"] + status_counts["failed"] + status_counts["timed_out"]
        total_invocations = sum(status_counts.values())
        warm_replicas = sum(len(worker["instances"]) for worker in online_workers)
        stats = {
            "functions": len(functions),
            "queued": status_counts["queued"],
            "running": status_counts["running"],
            "succeeded": status_counts["succeeded"],
            "failed": status_counts["failed"],
            "timed_out": status_counts["timed_out"],
            "total_invocations": total_invocations,
            "success_rate": round(status_counts["succeeded"] / terminal, 4) if terminal else 0.0,
            "cold_starts": int(cold_metrics["cold"]),
            "warm_starts": int(cold_metrics["warm"]),
            "p50_ms": _percentile_nearest_rank(durations, 50),
            "p95_ms": _percentile_nearest_rank(durations, 95),
            "warm_replicas": warm_replicas,
            "online_workers": len(online_workers),
            "total_workers": len(workers),
        }
        recent = await self.db.fetchall(
            _INVOCATION_SELECT + " ORDER BY i.queued_at DESC, i.id DESC LIMIT 50"
        )
        return {
            "functions": functions,
            "workers": workers,
            "stats": stats,
            "invocations": recent,
        }

    async def metrics_text(self, *, now: float | None = None) -> str:
        timestamp = self._now() if now is None else now
        functions = await self.list_functions()
        workers = await self.get_workers(now=timestamp)
        online_workers = [worker for worker in workers if worker["online"]]
        status_rows = await self.db.fetchall(
            "SELECT f.name AS function_name, i.status AS status, COUNT(*) AS n "
            "FROM invocations i JOIN functions f ON f.id = i.function_id "
            "GROUP BY f.name, i.status"
        )
        status_counts = {
            (row["function_name"], row["status"]): int(row["n"]) for row in status_rows
        }
        lifecycle_rows = await self.db.fetchall(
            "SELECT f.name AS function_name, "
            "COALESCE(SUM(CASE WHEN i.cold_start = 1 THEN 1 ELSE 0 END), 0) AS cold, "
            "COALESCE(SUM(CASE WHEN i.cold_start = 0 THEN 1 ELSE 0 END), 0) AS warm "
            "FROM invocations i JOIN functions f ON f.id = i.function_id "
            "GROUP BY f.name"
        )
        lifecycle = {
            row["function_name"]: (int(row["cold"]), int(row["warm"])) for row in lifecycle_rows
        }
        duration_rows = await self.db.fetchall(
            "SELECT f.name AS function_name, "
            "COALESCE(SUM(i.finished_at - i.queued_at), 0) AS seconds, "
            "COUNT(*) AS n FROM invocations i JOIN functions f ON f.id = i.function_id "
            "WHERE i.finished_at IS NOT NULL GROUP BY f.name"
        )
        durations = {
            row["function_name"]: (float(row["seconds"]), int(row["n"])) for row in duration_rows
        }
        warm_counts: dict[str, int] = {}
        for worker in online_workers:
            for instance in worker["instances"]:
                if isinstance(instance, dict) and isinstance(instance.get("function"), str):
                    name = instance["function"]
                    warm_counts[name] = warm_counts.get(name, 0) + 1

        lines: list[str] = [
            "# HELP rime_info Build information for the Rime controller.",
            "# TYPE rime_info gauge",
            f'rime_info{{version="{_escape_prometheus_label(__version__)}"}} 1',
            "# HELP rime_functions Number of registered functions.",
            "# TYPE rime_functions gauge",
            f"rime_functions {len(functions)}",
            "# HELP rime_workers_total Number of registered workers.",
            "# TYPE rime_workers_total gauge",
            f"rime_workers_total {len(workers)}",
            "# HELP rime_workers_online Number of workers with a recent heartbeat.",
            "# TYPE rime_workers_online gauge",
            f"rime_workers_online {len(online_workers)}",
        ]

        def add_samples(help_text: str, name: str, samples: list[str]) -> None:
            lines.extend([f"# HELP {name} {help_text}", f"# TYPE {name} gauge", *samples])

        escape = _escape_prometheus_label
        add_samples(
            "Warm function container instances reported by online workers.",
            "rime_warm_instances",
            [
                f'rime_warm_instances{{function="{escape(fn["name"])}"}} '
                f"{warm_counts.get(fn['name'], 0)}"
                for fn in functions
            ],
        )
        add_samples(
            "Queued invocations per function.",
            "rime_queue_depth",
            [
                f'rime_queue_depth{{function="{escape(fn["name"])}"}} '
                f"{status_counts.get((fn['name'], 'queued'), 0)}"
                for fn in functions
            ],
        )
        add_samples(
            "Running invocations per function.",
            "rime_running_invocations",
            [
                f'rime_running_invocations{{function="{escape(fn["name"])}"}} '
                f"{status_counts.get((fn['name'], 'running'), 0)}"
                for fn in functions
            ],
        )
        add_samples(
            "Invocations by function and terminal/live status.",
            "rime_invocation_status_total",
            [
                f'rime_invocation_status_total{{function="{escape(fn["name"])}",'
                f'status="{status}"}} {status_counts.get((fn["name"], status), 0)}'
                for fn in functions
                for status in INVOCATION_STATUSES
            ],
        )
        add_samples(
            "Cold starts per function.",
            "rime_cold_starts_total",
            [
                f'rime_cold_starts_total{{function="{escape(fn["name"])}"}} '
                f"{lifecycle.get(fn['name'], (0, 0))[0]}"
                for fn in functions
            ],
        )
        add_samples(
            "Warm starts per function.",
            "rime_warm_starts_total",
            [
                f'rime_warm_starts_total{{function="{escape(fn["name"])}"}} '
                f"{lifecycle.get(fn['name'], (0, 0))[1]}"
                for fn in functions
            ],
        )
        add_samples(
            "Total finished invocation duration in seconds per function.",
            "rime_invocation_duration_seconds_sum",
            [
                f'rime_invocation_duration_seconds_sum{{function="{escape(fn["name"])}"}} '
                f"{_prom_number(durations.get(fn['name'], (0.0, 0))[0])}"
                for fn in functions
            ],
        )
        add_samples(
            "Finished invocations contributing to duration per function.",
            "rime_invocation_duration_seconds_count",
            [
                f'rime_invocation_duration_seconds_count{{function="{escape(fn["name"])}"}} '
                f"{durations.get(fn['name'], (0.0, 0))[1]}"
                for fn in functions
            ],
        )
        return "\n".join(lines) + "\n"


def _percentile_nearest_rank(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(percentile / 100.0 * len(ordered)))
    return round(float(ordered[rank - 1]), 3)


def _escape_prometheus_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _prom_number(value: float | int) -> str:
    if isinstance(value, int):
        return str(value)
    if float(value).is_integer():
        return str(int(value))
    return f"{float(value):.6f}".rstrip("0").rstrip(".")


def _normalized_version(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None
