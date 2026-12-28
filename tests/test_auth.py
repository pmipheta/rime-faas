import pytest

from rime_faas.auth import SlidingWindowLimiter, parse_bearer, tokens_match


def test_parse_bearer_variants() -> None:
    assert parse_bearer("Bearer secret-token") == "secret-token"
    assert parse_bearer("bearer   secret-token  ") == "secret-token"
    assert parse_bearer("BEARER abc.def") == "abc.def"
    assert parse_bearer(None) is None
    assert parse_bearer("") is None
    assert parse_bearer("Basic abc") is None
    assert parse_bearer("Bearer") is None
    assert parse_bearer("Bearer   ") is None
    assert parse_bearer("Token abc") is None


def test_tokens_match() -> None:
    assert tokens_match("secret", "secret") is True
    assert tokens_match("secret", "other") is False
    assert tokens_match("", "") is False
    assert tokens_match("", "secret") is False
    assert tokens_match("secret", "") is False
    assert tokens_match(None, "secret") is False
    assert tokens_match("sécret", "sécret") is True


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_rate_limiter_allows_up_to_limit_then_blocks() -> None:
    clock = FakeClock()
    limiter = SlidingWindowLimiter(2, 10.0, clock=clock)
    assert limiter.check("1.2.3.4") == (True, 0.0)
    assert limiter.check("1.2.3.4") == (True, 0.0)
    allowed, retry_after = limiter.check("1.2.3.4")
    assert allowed is False
    assert 9.9 <= retry_after <= 10.0


def test_rate_limiter_recovers_after_window() -> None:
    clock = FakeClock(100.0)
    limiter = SlidingWindowLimiter(1, 5.0, clock=clock)
    assert limiter.check("key") == (True, 0.0)
    assert limiter.check("key")[0] is False
    clock.now = 104.0
    allowed, retry_after = limiter.check("key")
    assert allowed is False
    assert 0.9 <= retry_after <= 1.0
    clock.now = 105.01
    assert limiter.check("key")[0] is True


def test_rate_limiter_is_per_key_and_does_not_count_rejected_attempts() -> None:
    clock = FakeClock()
    limiter = SlidingWindowLimiter(1, 10.0, clock=clock)
    assert limiter.check("a")[0] is True
    assert limiter.check("a")[0] is False
    assert limiter.check("b")[0] is True
    clock.now = 9.0
    assert limiter.check("a")[0] is False
    clock.now = 10.1
    assert limiter.check("a")[0] is True


def test_rate_limiter_invalid_config() -> None:
    with pytest.raises(ValueError):
        SlidingWindowLimiter(0, 10)
    with pytest.raises(ValueError):
        SlidingWindowLimiter(1, 0)
