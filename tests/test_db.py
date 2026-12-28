import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from rime_faas.db import SCHEMA_V1, Database, MigrationError

TABLES = {
    "functions",
    "function_versions",
    "invocations",
    "invocation_logs",
    "workers",
    "schedules",
}


async def open_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "rime.db")
    await db.connect()
    await db.init_schema()
    return db


async def test_schema_creates_tables_and_version(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    try:
        rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
        names = {row["name"] for row in rows}
        assert TABLES <= names
        assert await db.fetchone("PRAGMA user_version") == {"user_version": 2}
        assert await db.fetchone("PRAGMA foreign_keys") == {"foreign_keys": 1}
        journal = await db.fetchone("PRAGMA journal_mode")
        assert journal is not None and journal["journal_mode"].lower() == "wal"
    finally:
        await db.close()


async def test_init_schema_is_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "rime.db")
    await db.connect()
    try:
        await db.init_schema()
        row_id = await db.execute(
            "INSERT INTO functions(name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("hello", "", 1.0, 1.0),
        )
        assert row_id == 1
        await db.init_schema()
        assert await db.fetchone("SELECT COUNT(*) AS n FROM functions") == {"n": 1}
    finally:
        await db.close()


async def test_v1_database_migrates_to_schedule_schema(tmp_path: Path) -> None:
    path = tmp_path / "v1.db"
    connection = sqlite3.connect(path)
    try:
        connection.executescript(SCHEMA_V1)
        connection.execute("PRAGMA user_version = 1")
        connection.execute(
            "INSERT INTO functions(name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("existing", "kept", 1.0, 1.0),
        )
        connection.commit()
    finally:
        connection.close()
    db = Database(path)
    await db.connect()
    try:
        await db.init_schema()
        assert await db.fetchone("PRAGMA user_version") == {"user_version": 2}
        rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
        assert "schedules" in {row["name"] for row in rows}
        assert await db.fetchone("SELECT name FROM functions") == {"name": "existing"}
    finally:
        await db.close()


async def test_newer_schema_version_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "future.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA user_version = 99")
        connection.commit()
    finally:
        connection.close()
    db = Database(path)
    await db.connect()
    try:
        with pytest.raises(MigrationError):
            await db.init_schema()
    finally:
        await db.close()


async def test_transaction_rolls_back_and_releases_lock(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    try:
        with pytest.raises(RuntimeError):
            async with db.transaction() as tx:
                await tx.execute(
                    "INSERT INTO functions(name, description, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    ("rolled-back", "", 1.0, 1.0),
                )
                raise RuntimeError("abort")
        assert await db.fetchone("SELECT * FROM functions WHERE name = ?", ("rolled-back",)) is None
        assert await db.fetchone("SELECT COUNT(*) AS n FROM functions") == {"n": 0}
    finally:
        await db.close()


async def test_foreign_keys_cascade_from_functions(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    try:
        await db.execute(
            "INSERT INTO functions(id, name, description, created_at, updated_at) "
            "VALUES (1, 'hello', '', 1, 1)"
        )
        await db.execute(
            "INSERT INTO function_versions(function_id, version, runtime, code, sha256, "
            "timeout_seconds, idle_ttl_seconds, memory_mb, cpu, max_concurrency, created_at) "
            "VALUES (1, 1, 'python', 'def handler(event, context): return 1', 'abc', 10, 10, 64, "
            "0.1, 1, 1)"
        )
        await db.execute(
            "INSERT INTO invocations(id, function_id, version_id, status, payload_json, "
            "attempts, max_attempts, queued_at, created_at, updated_at) "
            "VALUES ('inv_1', 1, 1, 'queued', '{}', 0, 3, 1, 1, 1)"
        )
        await db.execute(
            "INSERT INTO invocation_logs(invocation_id, ts, stream, line) "
            "VALUES ('inv_1', 2.0, 'stdout', 'hello')"
        )
        await db.execute("DELETE FROM functions WHERE id = 1")
        assert await db.fetchone("SELECT COUNT(*) AS n FROM function_versions") == {"n": 0}
        assert await db.fetchone("SELECT COUNT(*) AS n FROM invocations") == {"n": 0}
        assert await db.fetchone("SELECT COUNT(*) AS n FROM invocation_logs") == {"n": 0}
    finally:
        await db.close()


async def test_concurrent_transactions_do_not_lose_updates(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    try:
        await db.execute("CREATE TABLE counters (id INTEGER PRIMARY KEY, value INTEGER NOT NULL)")
        await db.execute("INSERT INTO counters(id, value) VALUES (1, 0)")

        async def increment() -> None:
            async with db.transaction() as tx:
                row = await tx.fetchone("SELECT value FROM counters WHERE id = 1")
                assert row is not None
                await asyncio.sleep(0)
                await tx.execute("UPDATE counters SET value = ? WHERE id = 1", (row["value"] + 1,))

        await asyncio.gather(*(increment() for _ in range(25)))
        assert await db.fetchone("SELECT value FROM counters WHERE id = 1") == {"value": 25}
    finally:
        await db.close()


async def test_queries_return_plain_dicts(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    try:
        await db.execute(
            "INSERT INTO functions(name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("typed", "x", 1.0, 2.0),
        )
        row = await db.fetchone(
            "SELECT id, name, description FROM functions WHERE name = ?", ("typed",)
        )
        assert row == {"id": 1, "name": "typed", "description": "x"}
        rows = await db.fetchall("SELECT name FROM functions")
        assert rows == [{"name": "typed"}]
    finally:
        await db.close()


async def test_database_roundtrip_persists_across_reconnect(tmp_path: Path) -> None:
    path = tmp_path / "persist.db"
    db = Database(path)
    await db.connect()
    await db.init_schema()
    await db.execute(
        "INSERT INTO functions(name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
        ("persisted", "", 1.0, 1.0),
    )
    await db.close()

    reopened = Database(path)
    await reopened.connect()
    try:
        await reopened.init_schema()
        row = await reopened.fetchone("SELECT name FROM functions WHERE name = ?", ("persisted",))
        assert row == {"name": "persisted"}
    finally:
        await reopened.close()


async def test_fetchone_returns_none_and_execute_returns_lastrowid(tmp_path: Path) -> None:
    db = await open_db(tmp_path)
    try:
        assert await db.fetchone("SELECT * FROM functions WHERE name = ?", ("missing",)) is None
        first = await db.execute(
            "INSERT INTO functions(name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("one", "", 1.0, 1.0),
        )
        second = await db.execute(
            "INSERT INTO functions(name, description, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("two", "", 1.0, 1.0),
        )
        assert (first, second) == (1, 2)
        assert time.time() > 0
    finally:
        await db.close()
