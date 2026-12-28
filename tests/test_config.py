from pathlib import Path

import pytest

from rime_faas.config import ConfigurationError, Settings


def base_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    env = {
        "RIME_DATA_DIR": str(tmp_path),
        "RIME_ADMIN_TOKEN": "admin-test-token",
        "RIME_WORKER_TOKEN": "worker-test-token",
    }
    env.update(overrides)
    return env


def test_defaults_and_paths(tmp_path: Path) -> None:
    settings = Settings.from_env(base_env(tmp_path))
    assert settings.data_dir == tmp_path
    assert settings.db_path == tmp_path / "rime.db"
    assert settings.admin_token == "admin-test-token"
    assert settings.worker_token == "worker-test-token"
    assert settings.admin_disabled is False
    assert settings.public_read is False
    assert settings.sync_wait_seconds == 20.0
    assert settings.lease_seconds == 15.0
    assert settings.heartbeat_seconds == 3.0
    assert settings.offline_after_seconds == 15.0
    assert settings.reaper_interval_seconds == 2.0
    assert settings.max_attempts == 3
    assert settings.max_payload_bytes == 1_000_000
    assert settings.max_log_lines == 2000
    assert settings.max_log_bytes == 262_144
    assert settings.public_invoke_per_minute == 20
    assert settings.public_invoke_window_seconds == 60.0
    assert settings.trust_proxy is False
    assert settings.seed_demo is False
    assert settings.demo_state_domain == "local"
    assert settings.state_domain is None


def test_env_overrides_and_type_parsing(tmp_path: Path) -> None:
    settings = Settings.from_env(
        base_env(
            tmp_path,
            RIME_DB_PATH=str(tmp_path / "custom.db"),
            RIME_ADMIN_DISABLED="true",
            RIME_PUBLIC_READ="YES",
            RIME_SYNC_WAIT_SECONDS="1.5",
            RIME_LEASE_SECONDS="4",
            RIME_HEARTBEAT_SECONDS="1",
            RIME_OFFLINE_AFTER_SECONDS="8",
            RIME_REAPER_INTERVAL_SECONDS="0",
            RIME_MAX_ATTEMPTS="5",
            RIME_PUBLIC_INVOKE_PER_MINUTE="7",
            RIME_TRUST_PROXY="on",
            RIME_SEED_DEMO="1",
            RIME_DEMO_STATE_DOMAIN="vps_1",
            RIME_STATE_DOMAIN="local-domain",
        )
    )
    assert settings.db_path == tmp_path / "custom.db"
    assert settings.admin_disabled is True
    assert settings.public_read is True
    assert settings.sync_wait_seconds == 1.5
    assert settings.lease_seconds == 4.0
    assert settings.heartbeat_seconds == 1.0
    assert settings.offline_after_seconds == 8.0
    assert settings.reaper_interval_seconds == 0.0
    assert settings.max_attempts == 5
    assert settings.public_invoke_per_minute == 7
    assert settings.trust_proxy is True
    assert settings.seed_demo is True
    assert settings.demo_state_domain == "vps_1"
    assert settings.state_domain == "local-domain"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("true", True),
        ("1", True),
        ("yes", True),
        ("ON", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ],
)
def test_boolean_values(tmp_path: Path, value: str, expected: bool) -> None:
    settings = Settings.from_env(base_env(tmp_path, RIME_TRUST_PROXY=value))
    assert settings.trust_proxy is expected


def test_invalid_boolean_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_env(base_env(tmp_path, RIME_PUBLIC_READ="sometimes"))


def test_admin_token_required_when_admin_enabled(tmp_path: Path) -> None:
    env = base_env(tmp_path)
    env.pop("RIME_ADMIN_TOKEN")
    with pytest.raises(ConfigurationError):
        Settings.from_env(env)


def test_admin_can_be_disabled_without_token(tmp_path: Path) -> None:
    env = base_env(tmp_path, RIME_ADMIN_DISABLED="true")
    env.pop("RIME_ADMIN_TOKEN")
    settings = Settings.from_env(env)
    assert settings.admin_disabled is True
    assert settings.admin_token == ""


def test_worker_token_always_required(tmp_path: Path) -> None:
    env = base_env(tmp_path, RIME_ADMIN_DISABLED="true")
    env.pop("RIME_WORKER_TOKEN")
    with pytest.raises(ConfigurationError):
        Settings.from_env(env)


def test_equal_tokens_rejected(tmp_path: Path) -> None:
    env = base_env(tmp_path, RIME_WORKER_TOKEN="admin-test-token")
    with pytest.raises(ConfigurationError):
        Settings.from_env(env)


def test_admin_disabled_still_rejects_equal_tokens(tmp_path: Path) -> None:
    env = base_env(
        tmp_path,
        RIME_ADMIN_DISABLED="true",
        RIME_ADMIN_TOKEN="same-token",
        RIME_WORKER_TOKEN="same-token",
    )
    with pytest.raises(ConfigurationError):
        Settings.from_env(env)


@pytest.mark.parametrize(
    "key,value",
    [
        ("RIME_SYNC_WAIT_SECONDS", "-1"),
        ("RIME_LEASE_SECONDS", "0"),
        ("RIME_HEARTBEAT_SECONDS", "0"),
        ("RIME_MAX_ATTEMPTS", "0"),
        ("RIME_PUBLIC_INVOKE_PER_MINUTE", "0"),
        ("RIME_PUBLIC_INVOKE_WINDOW_SECONDS", "0"),
        ("RIME_MAX_PAYLOAD_BYTES", "0"),
        ("RIME_MAX_LOG_LINES", "0"),
        ("RIME_MAX_LOG_BYTES", "0"),
        ("RIME_HEARTBEAT_SECONDS", "not-a-number"),
        ("RIME_DEMO_STATE_DOMAIN", "Bad Domain"),
        ("RIME_STATE_DOMAIN", "-bad"),
    ],
)
def test_invalid_settings_values_rejected(tmp_path: Path, key: str, value: str) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_env(base_env(tmp_path, **{key: value}))


def test_heartbeat_must_be_shorter_than_lease(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_env(base_env(tmp_path, RIME_LEASE_SECONDS="2", RIME_HEARTBEAT_SECONDS="2"))


def test_offline_threshold_cannot_be_shorter_than_heartbeat(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_env(
            base_env(tmp_path, RIME_HEARTBEAT_SECONDS="3", RIME_OFFLINE_AFTER_SECONDS="2")
        )
