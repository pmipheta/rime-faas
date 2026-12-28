from pathlib import Path

import pytest

from rime_faas.config import Settings
from rime_faas.db import Database


def build_settings(tmp_path: Path, **overrides: str) -> Settings:
    env = {
        "RIME_DATA_DIR": str(tmp_path),
        "RIME_ADMIN_TOKEN": "admin-test-token",
        "RIME_WORKER_TOKEN": "worker-test-token",
    }
    env.update(overrides)
    return Settings.from_env(env)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "rime.db")
    await database.connect()
    await database.init_schema()
    yield database
    await database.close()
