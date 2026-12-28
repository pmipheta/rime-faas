from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

STATE_DOMAIN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class ConfigurationError(ValueError):
    """Raised when Rime settings are missing or invalid."""


def _parse_bool(value: str, key: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(f"{key} must be a boolean (true/false), got {value!r}")


def _parse_int(value: str, key: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be an integer, got {value!r}") from exc


def _parse_float(value: str, key: str) -> float:
    try:
        return float(value)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be a number, got {value!r}") from exc


def _state_domain(value: str, key: str) -> str:
    if not STATE_DOMAIN_PATTERN.fullmatch(value):
        raise ConfigurationError(
            f"{key} must be 1-64 lowercase letters, digits, hyphens or underscores "
            "and start with a letter or digit"
        )
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path = Path("data")
    db_path: Path = Path("data/rime.db")
    admin_token: str = ""
    worker_token: str = ""
    admin_disabled: bool = False
    public_read: bool = False
    sync_wait_seconds: float = 20.0
    lease_seconds: float = 15.0
    heartbeat_seconds: float = 3.0
    offline_after_seconds: float = 15.0
    reaper_interval_seconds: float = 2.0
    scheduler_interval_seconds: float = 5.0
    max_attempts: int = 3
    max_payload_bytes: int = 1_000_000
    max_log_lines: int = 2000
    max_log_bytes: int = 262_144
    public_invoke_per_minute: int = 20
    public_invoke_window_seconds: float = 60.0
    trust_proxy: bool = False
    seed_demo: bool = False
    demo_state_domain: str = "local"
    state_domain: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source = os.environ if env is None else env
        data_dir = Path(source.get("RIME_DATA_DIR", "data")).expanduser()
        db_path = Path(source.get("RIME_DB_PATH", str(data_dir / "rime.db"))).expanduser()
        state_domain_raw = source.get("RIME_STATE_DOMAIN", "")
        state_domain = state_domain_raw if state_domain_raw else None
        settings = cls(
            data_dir=data_dir,
            db_path=db_path,
            admin_token=source.get("RIME_ADMIN_TOKEN", ""),
            worker_token=source.get("RIME_WORKER_TOKEN", ""),
            admin_disabled=_parse_bool(
                source.get("RIME_ADMIN_DISABLED", "false"), "RIME_ADMIN_DISABLED"
            ),
            public_read=_parse_bool(source.get("RIME_PUBLIC_READ", "false"), "RIME_PUBLIC_READ"),
            sync_wait_seconds=_parse_float(
                source.get("RIME_SYNC_WAIT_SECONDS", "20"), "RIME_SYNC_WAIT_SECONDS"
            ),
            lease_seconds=_parse_float(
                source.get("RIME_LEASE_SECONDS", "15"), "RIME_LEASE_SECONDS"
            ),
            heartbeat_seconds=_parse_float(
                source.get("RIME_HEARTBEAT_SECONDS", "3"), "RIME_HEARTBEAT_SECONDS"
            ),
            offline_after_seconds=_parse_float(
                source.get("RIME_OFFLINE_AFTER_SECONDS", "15"), "RIME_OFFLINE_AFTER_SECONDS"
            ),
            reaper_interval_seconds=_parse_float(
                source.get("RIME_REAPER_INTERVAL_SECONDS", "2"), "RIME_REAPER_INTERVAL_SECONDS"
            ),
            scheduler_interval_seconds=_parse_float(
                source.get("RIME_SCHEDULER_INTERVAL_SECONDS", "5"),
                "RIME_SCHEDULER_INTERVAL_SECONDS",
            ),
            max_attempts=_parse_int(source.get("RIME_MAX_ATTEMPTS", "3"), "RIME_MAX_ATTEMPTS"),
            max_payload_bytes=_parse_int(
                source.get("RIME_MAX_PAYLOAD_BYTES", "1000000"), "RIME_MAX_PAYLOAD_BYTES"
            ),
            max_log_lines=_parse_int(
                source.get("RIME_MAX_LOG_LINES", "2000"), "RIME_MAX_LOG_LINES"
            ),
            max_log_bytes=_parse_int(
                source.get("RIME_MAX_LOG_BYTES", "262144"), "RIME_MAX_LOG_BYTES"
            ),
            public_invoke_per_minute=_parse_int(
                source.get("RIME_PUBLIC_INVOKE_PER_MINUTE", "20"), "RIME_PUBLIC_INVOKE_PER_MINUTE"
            ),
            public_invoke_window_seconds=_parse_float(
                source.get("RIME_PUBLIC_INVOKE_WINDOW_SECONDS", "60"),
                "RIME_PUBLIC_INVOKE_WINDOW_SECONDS",
            ),
            trust_proxy=_parse_bool(source.get("RIME_TRUST_PROXY", "false"), "RIME_TRUST_PROXY"),
            seed_demo=_parse_bool(source.get("RIME_SEED_DEMO", "false"), "RIME_SEED_DEMO"),
            demo_state_domain=source.get("RIME_DEMO_STATE_DOMAIN", "local"),
            state_domain=state_domain,
        )
        return settings.validate()

    def validate(self) -> Settings:
        if not self.worker_token:
            raise ConfigurationError("RIME_WORKER_TOKEN must be set to a non-empty secret")
        if not self.admin_disabled and not self.admin_token:
            raise ConfigurationError("RIME_ADMIN_TOKEN must be set unless RIME_ADMIN_DISABLED=true")
        if self.admin_token and self.admin_token == self.worker_token:
            raise ConfigurationError("RIME_ADMIN_TOKEN and RIME_WORKER_TOKEN must differ")
        if self.sync_wait_seconds < 0:
            raise ConfigurationError("RIME_SYNC_WAIT_SECONDS must be >= 0")
        if self.lease_seconds <= 0:
            raise ConfigurationError("RIME_LEASE_SECONDS must be > 0")
        if self.heartbeat_seconds <= 0:
            raise ConfigurationError("RIME_HEARTBEAT_SECONDS must be > 0")
        if self.heartbeat_seconds >= self.lease_seconds:
            raise ConfigurationError(
                "RIME_HEARTBEAT_SECONDS must be shorter than RIME_LEASE_SECONDS"
            )
        if self.offline_after_seconds < self.heartbeat_seconds:
            raise ConfigurationError(
                "RIME_OFFLINE_AFTER_SECONDS must be at least RIME_HEARTBEAT_SECONDS"
            )
        if self.reaper_interval_seconds < 0:
            raise ConfigurationError("RIME_REAPER_INTERVAL_SECONDS must be >= 0")
        if self.scheduler_interval_seconds < 0:
            raise ConfigurationError("RIME_SCHEDULER_INTERVAL_SECONDS must be >= 0")
        if self.max_attempts < 1:
            raise ConfigurationError("RIME_MAX_ATTEMPTS must be >= 1")
        for name in (
            "max_payload_bytes",
            "max_log_lines",
            "max_log_bytes",
            "public_invoke_per_minute",
        ):
            if getattr(self, name) < 1:
                raise ConfigurationError(f"{name} must be >= 1")
        if self.public_invoke_window_seconds <= 0:
            raise ConfigurationError("RIME_PUBLIC_INVOKE_WINDOW_SECONDS must be > 0")
        _state_domain(self.demo_state_domain, "RIME_DEMO_STATE_DOMAIN")
        if self.state_domain is not None:
            _state_domain(self.state_domain, "RIME_STATE_DOMAIN")
        return self
