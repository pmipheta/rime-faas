from __future__ import annotations

from typing import Any

from rime_faas.models import PublishFunctionRequest
from rime_faas.service import source_sha256

DEMO_HELLO_CODE = """def handler(event, context):
    name = event.get("name", "world") if isinstance(event, dict) else "world"
    print(f"hello called for {name}")
    return {
        "message": f"Hello, {name}!",
        "request_id": context.get("request_id"),
        "function": context.get("function"),
        "version": context.get("version"),
    }
"""

DEMO_COUNTER_CODE = """from pathlib import Path

STATE_FILE = Path("/state/counter.txt")


def handler(event, context):
    try:
        current = int(STATE_FILE.read_text(encoding="utf-8").strip() or "0")
    except (FileNotFoundError, ValueError):
        current = 0
    current += 1
    STATE_FILE.write_text(str(current), encoding="utf-8")
    print(f"counter: {current}")
    return {"count": current, "request_id": context.get("request_id")}
"""

DEMO_SLOW_CODE = """import time


def handler(event, context):
    seconds = 6.0
    if isinstance(event, dict):
        try:
            seconds = float(event.get("seconds", 6))
        except (TypeError, ValueError):
            seconds = 6.0
    seconds = max(1.0, min(seconds, 20.0))
    whole = max(1, int(round(seconds)))
    print(f"slow job starting: {seconds:g}s")
    for step in range(1, whole + 1):
        time.sleep(seconds / whole)
        print(f"progress {step}/{whole}")
    print("slow job complete")
    return {"slept_seconds": seconds, "request_id": context.get("request_id")}
"""

DEMO_DESCRIPTIONS = {
    "hello": (
        "Return a greeting with the invocation id. The fastest way to watch "
        "a cold start become warm."
    ),
    "counter": "Increment a durable counter stored in /state. The volume survives scale-to-zero.",
    "slow-job": (
        "A deliberately slow async job that streams progress while its lease is kept alive."
    ),
}


def demo_functions(state_domain: str) -> list[tuple[str, PublishFunctionRequest]]:
    common = {"memory_mb": 128, "cpu": 0.25, "idle_ttl_seconds": 20.0, "public_invoke": True}
    return [
        (
            "hello",
            PublishFunctionRequest(
                runtime="python",
                code=DEMO_HELLO_CODE,
                description=DEMO_DESCRIPTIONS["hello"],
                timeout_seconds=10.0,
                max_concurrency=2,
                **common,
            ),
        ),
        (
            "counter",
            PublishFunctionRequest(
                runtime="python",
                code=DEMO_COUNTER_CODE,
                description=DEMO_DESCRIPTIONS["counter"],
                timeout_seconds=10.0,
                stateful=True,
                state_domain=state_domain,
                **common,
            ),
        ),
        (
            "slow-job",
            PublishFunctionRequest(
                runtime="python",
                code=DEMO_SLOW_CODE,
                description=DEMO_DESCRIPTIONS["slow-job"],
                timeout_seconds=30.0,
                max_concurrency=1,
                **common,
            ),
        ),
    ]


def _matches(version: dict[str, Any], request: PublishFunctionRequest) -> bool:
    comparisons = {
        "runtime": request.runtime,
        "image": request.image,
        "timeout_seconds": request.timeout_seconds,
        "idle_ttl_seconds": request.idle_ttl_seconds,
        "memory_mb": request.memory_mb,
        "cpu": request.cpu,
        "max_concurrency": request.max_concurrency,
        "gpu": request.gpu,
        "stateful": request.stateful,
        "state_domain": request.state_domain,
        "public_invoke": request.public_invoke,
        "description": request.description,
    }
    for key, value in comparisons.items():
        if version.get(key) != value:
            return False
    return version.get("sha256") == source_sha256(request)


async def seed_demo_functions(service: Any, state_domain: str = "local") -> list[str]:
    """Create or update the three public demo functions.

    Runs in the controller process before the API starts serving, so the
    controller remains the single writer to the ledger. Existing identical
    versions are left untouched; changed code or configuration produces a new
    immutable version. Returns the names that were created or updated.
    """
    changed: list[str] = []
    for name, request in demo_functions(state_domain):
        current = await service.get_function(name)
        if current is not None and _matches(current["current_version"], request):
            continue
        await service.publish_function(name, request)
        changed.append(name)
    return changed
