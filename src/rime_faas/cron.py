from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
WEEKDAYS = {
    "SUN": 7,
    "MON": 1,
    "TUE": 2,
    "WED": 3,
    "THU": 4,
    "FRI": 5,
    "SAT": 6,
}
_CRON_WHITESPACE = re.compile(r"\s+")


def _value(token: str, names: dict[str, int] | None) -> int:
    token = token.strip()
    if not token:
        raise ValueError("empty cron value")
    upper = token.upper()
    if names is not None and upper in names:
        return names[upper]
    try:
        return int(token)
    except ValueError as exc:
        raise ValueError(f"invalid cron value {token!r}") from exc


def _field(
    spec: str,
    low: int,
    high: int,
    names: dict[str, int] | None = None,
    *,
    day_of_week: bool = False,
) -> set[int]:
    values: set[int] = set()
    for raw_part in spec.split(","):
        part = raw_part.strip()
        if not part:
            raise ValueError("empty item in cron field")
        step = 1
        base = part
        if "/" in part:
            base, step_text = part.split("/", 1)
            try:
                step = int(step_text)
            except ValueError as exc:
                raise ValueError(f"invalid cron step {step_text!r}") from exc
            if step < 1:
                raise ValueError("cron steps must be positive")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            first, last = base.split("-", 1)
            start = _value(first, names)
            end = _value(last, names)
        else:
            if "/" in part:
                raise ValueError("a cron step needs * or a range")
            start = _value(base, names)
            end = start
        if start < low or end > high or start > end:
            raise ValueError(f"cron value out of range in {part!r}")
        for value in range(start, end + 1, step):
            values.add(0 if day_of_week and value == 7 else value)
    if not values:
        raise ValueError("cron field matched no values")
    return values


def _normalized(values: set[int], low: int, high: int) -> str:
    if values == set(range(low, high + 1)):
        return "*"
    return ",".join(str(value) for value in sorted(values))


@dataclass(frozen=True, slots=True)
class CronExpression:
    expression: str
    normalized: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    dom_star: bool
    dow_star: bool

    def matches_day(self, day) -> bool:
        dom = day.day in self.days
        dow = (day.weekday() + 1) % 7 in self.weekdays
        if self.dom_star or self.dow_star:
            return dom and dow
        return dom or dow

    def next_runs(self, after: float, count: int = 1) -> list[float]:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
            raise ValueError("count must be an integer from 1 to 100")
        reference = datetime.fromtimestamp(after, tz=UTC)
        start = reference.replace(second=0, microsecond=0) + timedelta(minutes=1)
        runs: list[float] = []
        day = start.date()
        for _ in range(366 * 12 + 1):
            if day.month in self.months and self.matches_day(day):
                for hour in sorted(self.hours):
                    for minute in sorted(self.minutes):
                        candidate = datetime(
                            day.year,
                            day.month,
                            day.day,
                            hour,
                            minute,
                            tzinfo=UTC,
                        )
                        if candidate >= start:
                            runs.append(candidate.timestamp())
                            if len(runs) >= count:
                                return runs
            day += timedelta(days=1)
        raise ValueError("no matching cron run found in the next 12 years")


def parse_cron(expression: str) -> CronExpression:
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("cron expression is required")
    original = _CRON_WHITESPACE.sub(" ", expression.strip())
    text = original
    if text.startswith("@"):
        macro = MACROS.get(text.lower())
        if macro is None:
            raise ValueError(f"unknown cron macro {text!r}")
        text = macro
    parts = text.split()
    if len(parts) != 5:
        raise ValueError("cron expression must have five fields: minute hour day month weekday")
    minute, hour, dom, month, dow = parts
    minutes = _field(minute, 0, 59)
    hours = _field(hour, 0, 23)
    days = _field(dom, 1, 31)
    months = _field(month, 1, 12, MONTHS)
    weekdays = _field(dow, 0, 7, WEEKDAYS, day_of_week=True)
    normalized = " ".join(
        (
            _normalized(minutes, 0, 59),
            _normalized(hours, 0, 23),
            _normalized(days, 1, 31),
            _normalized(months, 1, 12),
            _normalized(weekdays, 0, 6),
        )
    )
    return CronExpression(
        expression=original,
        normalized=normalized,
        minutes=frozenset(minutes),
        hours=frozenset(hours),
        days=frozenset(days),
        months=frozenset(months),
        weekdays=frozenset(weekdays),
        dom_star=dom.startswith("*"),
        dow_star=dow.startswith("*"),
    )


def next_run(expression: str, after: float) -> float:
    return parse_cron(expression).next_runs(after, 1)[0]
