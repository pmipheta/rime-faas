from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from rime_faas.errors import MigrationError

SCHEMA_VERSION = 2

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS functions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS function_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    function_id INTEGER NOT NULL REFERENCES functions(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    runtime TEXT NOT NULL CHECK (runtime IN ('python', 'image')),
    code TEXT,
    image TEXT,
    sha256 TEXT NOT NULL,
    timeout_seconds REAL NOT NULL,
    idle_ttl_seconds REAL NOT NULL,
    memory_mb INTEGER NOT NULL,
    cpu REAL NOT NULL,
    max_concurrency INTEGER NOT NULL,
    gpu INTEGER NOT NULL DEFAULT 0,
    stateful INTEGER NOT NULL DEFAULT 0,
    state_domain TEXT,
    public_invoke INTEGER NOT NULL DEFAULT 0,
    env_json TEXT NOT NULL DEFAULT '{}',
    description TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE (function_id, version)
);

CREATE INDEX IF NOT EXISTS idx_versions_function ON function_versions(function_id);

CREATE TABLE IF NOT EXISTS invocations (
    id TEXT PRIMARY KEY,
    function_id INTEGER NOT NULL REFERENCES functions(id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL REFERENCES function_versions(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'running', 'succeeded', 'failed', 'timed_out')
    ),
    payload_json TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    worker_id TEXT,
    lease_token TEXT,
    lease_expires_at REAL,
    deadline_at REAL,
    queued_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    cold_start INTEGER,
    queue_ms REAL,
    startup_ms REAL,
    run_ms REAL,
    idempotency_key TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_invocations_idempotency
    ON invocations(function_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_invocations_status_queued ON invocations(status, queued_at);
CREATE INDEX IF NOT EXISTS idx_invocations_function_queued ON invocations(function_id, queued_at);

CREATE TABLE IF NOT EXISTS invocation_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invocation_id TEXT NOT NULL REFERENCES invocations(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    stream TEXT NOT NULL,
    line TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_logs_invocation ON invocation_logs(invocation_id, id);

CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    runtime TEXT NOT NULL DEFAULT 'docker',
    version TEXT NOT NULL DEFAULT '',
    max_slots INTEGER NOT NULL DEFAULT 1,
    gpu_count INTEGER NOT NULL DEFAULT 0,
    state_domain TEXT,
    labels_json TEXT NOT NULL DEFAULT '{}',
    instances_json TEXT NOT NULL DEFAULT '[]',
    registered_at REAL NOT NULL,
    last_heartbeat_at REAL NOT NULL
);
"""

SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    function_id INTEGER NOT NULL REFERENCES functions(id) ON DELETE CASCADE,
    cron TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at REAL,
    last_run_at REAL,
    last_invocation_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled, next_run_at);
CREATE INDEX IF NOT EXISTS idx_schedules_function ON schedules(function_id);
"""


class _Transaction:
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        cursor = await self._connection.execute(sql, params)
        try:
            return int(cursor.lastrowid or 0)
        finally:
            await cursor.close()

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        cursor = await self._connection.execute(sql, params)
        try:
            row = await cursor.fetchone()
            return dict(row) if row is not None else None
        finally:
            await cursor.close()

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        cursor = await self._connection.execute(sql, params)
        try:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            await cursor.close()


class Database:
    """A single-writer SQLite ledger.

    One connection and one asyncio lock give the controller a serializable write
    path. Reads on this connection are serialized with writes for simplicity;
    WAL still allows external readers (for example backups) to read snapshots.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    def _require_connection(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("Database is not connected")
        return self._connection

    async def connect(self) -> None:
        if self._connection is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(self.path, isolation_level=None)
        connection.row_factory = aiosqlite.Row
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.execute("PRAGMA journal_mode = WAL")
        await connection.execute("PRAGMA synchronous = NORMAL")
        await connection.execute("PRAGMA busy_timeout = 5000")
        self._connection = connection

    async def close(self) -> None:
        async with self._lock:
            if self._connection is not None:
                await self._connection.close()
                self._connection = None

    async def init_schema(self) -> None:
        async with self._lock:
            connection = self._require_connection()
            cursor = await connection.execute("PRAGMA user_version")
            row = await cursor.fetchone()
            await cursor.close()
            version = int(row[0]) if row is not None else 0
            if version > SCHEMA_VERSION:
                raise MigrationError(
                    f"Database schema version {version} is newer than this build supports "
                    f"({SCHEMA_VERSION})"
                )
            if version < 0:
                raise MigrationError(f"Invalid database schema version {version}")
            if version == 0:
                await connection.executescript(SCHEMA_V1)
                await connection.execute("PRAGMA user_version = 1")
                version = 1
            if version < SCHEMA_VERSION:
                await connection.executescript(SCHEMA_V2)
                await connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        async with self._lock:
            connection = self._require_connection()
            cursor = await connection.execute(sql, params)
            try:
                return int(cursor.lastrowid or 0)
            finally:
                await cursor.close()

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        async with self._lock:
            connection = self._require_connection()
            cursor = await connection.execute(sql, params)
            try:
                row = await cursor.fetchone()
                return dict(row) if row is not None else None
            finally:
                await cursor.close()

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        async with self._lock:
            connection = self._require_connection()
            cursor = await connection.execute(sql, params)
            try:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]
            finally:
                await cursor.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Transaction]:
        connection = self._require_connection()
        await self._lock.acquire()
        try:
            await connection.execute("BEGIN IMMEDIATE")
            transaction = _Transaction(connection)
            try:
                yield transaction
            except BaseException:
                await connection.rollback()
                raise
            else:
                await connection.commit()
        finally:
            self._lock.release()
