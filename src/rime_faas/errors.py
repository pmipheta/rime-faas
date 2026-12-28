from __future__ import annotations

from typing import Any


class ServiceError(Exception):
    """Base error that the API maps to an HTTP response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = "bad_request",
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.headers = headers or {}
        self.extra = extra or {}


class InvalidError(ServiceError):
    def __init__(self, message: str, *, code: str = "invalid_request") -> None:
        super().__init__(message, status_code=422, code=code)


class NotFoundError(ServiceError):
    def __init__(self, message: str = "resource not found", *, code: str = "not_found") -> None:
        super().__init__(message, status_code=404, code=code)


class ConflictError(ServiceError):
    def __init__(self, message: str, *, code: str = "conflict") -> None:
        super().__init__(message, status_code=409, code=code)


class LeaseLostError(ServiceError):
    def __init__(self, message: str = "worker no longer owns this lease") -> None:
        super().__init__(message, status_code=409, code="lease_lost")


class PayloadTooLargeError(ServiceError):
    def __init__(self, message: str = "request payload is too large") -> None:
        super().__init__(message, status_code=413, code="payload_too_large")


class MigrationError(RuntimeError):
    pass
