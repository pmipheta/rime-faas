from datetime import UTC, datetime

import pytest

from rime_faas.cron import next_run, parse_cron


def ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_cron_normalizes_and_lists_next_runs():
    parsed = parse_cron("0 9 * * MON-FRI")
    assert parsed.normalized == "0 9 * * 1,2,3,4,5"
    assert [iso(value) for value in parsed.next_runs(ts("2026-01-01T00:00:00Z"), 3)] == [
        "2026-01-01T09:00:00Z",
        "2026-01-02T09:00:00Z",
        "2026-01-05T09:00:00Z",
    ]
    assert next_run("* * * * *", ts("2026-01-01T00:00:00Z")) == ts("2026-01-01T00:01:00Z")


def test_cron_macros_and_steps():
    assert parse_cron(" @daily ").normalized == "0 0 * * *"
    assert next_run("@daily", ts("2026-01-01T12:34:00Z")) == ts("2026-01-02T00:00:00Z")
    assert next_run("@hourly", ts("2026-01-01T00:00:00Z")) == ts("2026-01-01T01:00:00Z")
    parsed = parse_cron("*/30 9-10 * * *")
    assert [iso(value) for value in parsed.next_runs(ts("2026-01-01T08:59:30Z"), 4)] == [
        "2026-01-01T09:00:00Z",
        "2026-01-01T09:30:00Z",
        "2026-01-01T10:00:00Z",
        "2026-01-01T10:30:00Z",
    ]


def test_cron_uses_or_for_restricted_day_fields():
    parsed = parse_cron("0 0 13 * FRI")
    assert [iso(value) for value in parsed.next_runs(ts("2026-01-01T00:00:00Z"), 2)] == [
        "2026-01-02T00:00:00Z",
        "2026-01-09T00:00:00Z",
    ]
    assert next_run("0 0 * * 7", ts("2026-01-01T00:00:00Z")) == ts("2026-01-04T00:00:00Z")


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "* * * *",
        "61 * * * *",
        "*/0 * * * *",
        "0 0 * * FUNDAY",
        "@sometimes",
        "*/5/2 * * * *",
        "0 0 * * * *",
        "0 0 31 2 *",
    ],
)
def test_cron_rejects_invalid_or_impossible_expressions(expression):
    with pytest.raises(ValueError):
        next_run(expression, ts("2026-01-01T00:00:00Z"))
