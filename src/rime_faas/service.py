from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from rime_faas.db import Database
from rime_faas.errors import (
    ConflictError,
    InvalidError,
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
            await tx.execute(
                "UPDATE workers SET instances_json = ?, last_heartbeat_at = ? WHERE id = ?",
                (instances_json, timestamp, worker_id),
            )
            await tx.execute(
                "UPDATE invocations SET lease_expires_at = ?, updated_at = ? "
                "WHERE worker_id = ? AND status = 'running'",
                (timestamp + self.settings.lease_seconds, timestamp, worker_id),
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

    async def _expire_lease_tx(self, tx: Any, row: dict[str, Any], now: float, reason: str) -> str:
        invocation_id = row["id"]
        worker_id = row["worker_id"]
        deadline = row["deadline_at"]
        attempts = row["attempts"]
        max_attempts = row["max_attempts"]
        if deadline is not None and deadline <= now:
            await tx.execute(
                "UPDATE invocations SET status = 'timed_out', error = ?, finished_at = ?, "
                "worker_id = NULL, lease_token = NULL, lease_expires_at = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'running'",
                ("invocation timed out", now, now, invocation_id),
            )
            await self._append_system_log_tx(
                tx,
                invocation_id,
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
                jobs.append(
                    {
                        "invocation_id": row["id"],
                        "lease_token": lease_token,
                        "attempt": attempt,
                        "payload": json.loads(row["payload_json"]),
                        "deadline_at": deadline_at,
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
