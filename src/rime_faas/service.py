from __future__ import annotations

import hashlib
import json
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
from rime_faas.models import PublishFunctionRequest, validate_function_name

_LATEST_VERSION_SQL = (
    "SELECT * FROM function_versions WHERE function_id = ? ORDER BY version DESC LIMIT 1"
)

INVOCATION_STATUSES = ("queued", "running", "succeeded", "failed", "timed_out")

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
