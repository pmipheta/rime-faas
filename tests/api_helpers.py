from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from asgi_lifespan import LifespanManager

from rime_faas.api import create_app
from tests.conftest import build_settings

ADMIN_TOKEN = "admin-test-token"
WORKER_TOKEN = "worker-test-token"
ADMIN_HEADERS = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
WORKER_HEADERS = {"Authorization": f"Bearer {WORKER_TOKEN}"}
CODE = "def handler(event, context):\n    return {'ok': True}\n"


@asynccontextmanager
async def running_app(tmp_path: Path, **overrides: str):
    env = {"RIME_SYNC_WAIT_SECONDS": "0", "RIME_REAPER_INTERVAL_SECONDS": "0"}
    env.update(overrides)
    settings = build_settings(tmp_path, **env)
    application = create_app(settings, start_reaper=False)
    async with LifespanManager(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, application


async def publish(
    client: httpx.AsyncClient,
    name: str = "hello",
    *,
    headers: dict[str, str] | None = None,
    **overrides: object,
) -> httpx.Response:
    body: dict[str, object] = {"runtime": "python", "code": CODE}
    body.update(overrides)
    return await client.put(
        f"/v1/functions/{name}", json=body, headers=ADMIN_HEADERS if headers is None else headers
    )
