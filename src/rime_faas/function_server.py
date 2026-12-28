from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
import traceback
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field


class InvokeRequest(BaseModel):
    event: Any = None
    context: dict[str, Any] = Field(default_factory=dict)


def load_handler(path: str | Path) -> Callable[..., Any]:
    """Import handler.py from a file and return its callable handler."""
    handler_path = Path(path)
    if not handler_path.is_file():
        raise FileNotFoundError(f"function handler not found at {handler_path}")
    module_name = f"rime_faas_user_handler_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, handler_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load function module from {handler_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    handler = getattr(module, "handler", None)
    if not callable(handler):
        sys.modules.pop(module_name, None)
        raise RuntimeError("handler.py must define a callable handler(event, context)")
    return handler


def default_handler_loader() -> Callable[..., Any]:
    function_dir = Path(os.environ.get("RIME_FUNCTION_DIR", "/app/function"))
    return load_handler(function_dir / "handler.py")


def create_app(load_handler: Callable[[], Callable[..., Any]] | None = None) -> FastAPI:
    loader = load_handler or default_handler_loader

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        application.state.handler = loader()
        yield

    application = FastAPI(title="Rime function runtime", lifespan=lifespan)

    @application.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @application.post("/invoke")
    async def invoke(payload: InvokeRequest):
        handler = application.state.handler
        try:
            result = handler(payload.event, payload.context)
            if inspect.isawaitable(result):
                result = await result
            encoded = jsonable_encoder(result)
            json.dumps(encoded, allow_nan=False)
            return {"result": encoded}
        except Exception as exc:
            traceback_text = traceback.format_exc()
            print(traceback_text, file=sys.stderr, flush=True)
            return JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "type": type(exc).__name__,
                        "message": str(exc),
                        "traceback": traceback_text,
                    }
                },
            )

    return application


app = create_app()
