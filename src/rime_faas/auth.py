from __future__ import annotations

import hmac
import time
from collections import deque
from collections.abc import Callable


def parse_bearer(header: str | None) -> str | None:
    """Return the token from an Authorization: Bearer header, or None."""
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def tokens_match(presented: str | None, expected: str) -> bool:
    """Constant-time token comparison. Empty tokens never match."""
    if not presented or not expected:
        return False
    try:
        return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))
    except TypeError:
        return False


class SlidingWindowLimiter:
    """In-memory sliding-window limiter keyed by client identifier."""

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._events: dict[str, deque[float]] = {}

    def check(self, key: str) -> tuple[bool, float]:
        now = self._clock()
        cutoff = now - self.window_seconds
        events = self._events.get(key)
        if events is None:
            events = deque()
            self._events[key] = events
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= self.limit:
            retry_after = max(0.0, events[0] + self.window_seconds - now)
            return False, retry_after
        events.append(now)
        return True, 0.0
