from __future__ import annotations

import ast
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_CODE_BYTES = 256 * 1024
MAX_IMAGE_LENGTH = 512
MAX_TIMEOUT_SECONDS = 86_400.0
MAX_IDLE_TTL_SECONDS = 86_400.0
MAX_DESCRIPTION_LENGTH = 500
MAX_ENV_ENTRIES = 32
MAX_ENV_VALUE_LENGTH = 4096

FUNCTION_NAME_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
STATE_DOMAIN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DIGEST_PATTERN = re.compile(r"@sha256:[0-9a-f]{64}$")


def validate_function_name(name: str) -> str:
    if not isinstance(name, str) or not FUNCTION_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            "function name must be 1-40 lowercase letters, digits or hyphens, "
            "start/end with a letter or digit, and not start with a hyphen"
        )
    return name


def validate_state_domain(value: str) -> str:
    if not STATE_DOMAIN_PATTERN.fullmatch(value):
        raise ValueError(
            "state_domain must be 1-64 lowercase letters, digits, hyphens or underscores "
            "and start with a letter or digit"
        )
    return value


def validate_python_source(code: str) -> str:
    encoded = code.encode("utf-8")
    if len(encoded) > MAX_CODE_BYTES:
        raise ValueError(f"function code must be at most {MAX_CODE_BYTES} bytes")
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise ValueError(f"function code has a syntax error: {exc}") from exc
    if not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "handler"
        for node in tree.body
    ):
        raise ValueError("handler.py must define a top-level handler(event, context)")
    return code


def validate_image_reference(image: str) -> str:
    if not image or len(image) > MAX_IMAGE_LENGTH:
        raise ValueError(f"image reference must be 1-{MAX_IMAGE_LENGTH} characters")
    if any(character.isspace() or character == "\x00" for character in image):
        raise ValueError("image reference must not contain whitespace or NUL bytes")
    if "@" in image and not DIGEST_PATTERN.search(image):
        raise ValueError("digest-pinned images must end with @sha256:<64 lowercase hex chars>")
    return image


class PublishFunctionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime: Literal["python", "image"]
    code: str | None = None
    image: str | None = None
    description: str = Field(default="", max_length=MAX_DESCRIPTION_LENGTH)
    timeout_seconds: float = Field(default=300, gt=0, le=MAX_TIMEOUT_SECONDS, allow_inf_nan=False)
    idle_ttl_seconds: float = Field(default=300, gt=0, le=MAX_IDLE_TTL_SECONDS, allow_inf_nan=False)
    memory_mb: int = Field(default=256, ge=32, le=8192)
    cpu: float = Field(default=0.5, ge=0.05, le=8, allow_inf_nan=False)
    max_concurrency: int | None = Field(default=None, ge=1, le=100)
    gpu: int = Field(default=0, ge=0, le=8)
    stateful: bool = False
    state_domain: str | None = Field(default=None, max_length=64)
    public_invoke: bool = False
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("state_domain")
    @classmethod
    def _check_state_domain(cls, value: str | None) -> str | None:
        return None if value is None else validate_state_domain(value)

    @field_validator("env")
    @classmethod
    def _check_env(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_ENV_ENTRIES:
            raise ValueError(f"env may contain at most {MAX_ENV_ENTRIES} entries")
        for key, item in value.items():
            if not ENV_KEY_PATTERN.fullmatch(key):
                raise ValueError(f"invalid environment variable name: {key!r}")
            if not item or len(item) > MAX_ENV_VALUE_LENGTH or "\x00" in item:
                raise ValueError(
                    f"environment variable {key!r} must be 1-{MAX_ENV_VALUE_LENGTH} characters "
                    "without NUL bytes"
                )
        return value

    @model_validator(mode="after")
    def _check_runtime_and_state(self) -> PublishFunctionRequest:
        if self.runtime == "python":
            if self.image is not None:
                raise ValueError("code functions must not set image")
            if self.code is None:
                raise ValueError("python functions require code")
            validate_python_source(self.code)
            self.image = None
        else:
            if self.code is not None:
                raise ValueError("image functions must not set code")
            if self.image is None:
                raise ValueError("image functions require image")
            validate_image_reference(self.image)
            self.code = None

        if self.stateful:
            if self.state_domain is None:
                raise ValueError("stateful functions must declare state_domain")
            if self.max_concurrency is None:
                self.max_concurrency = 1
            elif self.max_concurrency != 1:
                raise ValueError("stateful functions require max_concurrency=1")
        else:
            if self.state_domain is not None:
                raise ValueError("state_domain is only valid for stateful functions")
            if self.max_concurrency is None:
                self.max_concurrency = 2
        return self
