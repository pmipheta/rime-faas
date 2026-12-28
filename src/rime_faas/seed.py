from __future__ import annotations

import hashlib
import logging
from typing import Any

from rime_faas.errors import ConflictError
from rime_faas.models import PublishFunctionRequest
from rime_faas.service import source_sha256

LOG = logging.getLogger("rime_faas.seed")

# The original placeholder demos. Kept only so seeding can retire them when
# their latest source still exactly matches what the seed originally shipped.
LEGACY_DEMO_CODES = {
    "hello": """def handler(event, context):
    name = event.get("name", "world") if isinstance(event, dict) else "world"
    print(f"hello called for {name}")
    return {
        "message": f"Hello, {name}!",
        "request_id": context.get("request_id"),
        "function": context.get("function"),
        "version": context.get("version"),
    }
""",
    "counter": """from pathlib import Path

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
""",
    "slow-job": """import time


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
""",
}

DEMO_CRON_CODE = r"""import re
from datetime import datetime, timedelta, timezone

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
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
WEEKDAYS = {
    "SUN": 7, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
}


def _value(token, names):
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


def _field(spec, low, high, names=None, *, day_of_week=False):
    values = set()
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
            if step != 1 or "/" in part:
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


def _normalized_field(values, low, high):
    if values == set(range(low, high + 1)):
        return "*"
    return ",".join(str(value) for value in sorted(values))


def _parse(expression):
    text = expression.strip()
    if text.startswith("@"):
        macro = MACROS.get(text.lower())
        if macro is None:
            raise ValueError(f"unknown cron macro {text!r}")
        text = macro
    parts = text.split()
    if len(parts) != 5:
        raise ValueError("cron expressions need five fields: minute hour day month weekday")
    minute, hour, dom, month, dow = parts
    parsed = {
        "minutes": _field(minute, 0, 59),
        "hours": _field(hour, 0, 23),
        "days": _field(dom, 1, 31),
        "months": _field(month, 1, 12, MONTHS),
        "weekdays": _field(dow, 0, 7, WEEKDAYS, day_of_week=True),
        "dom_star": dom.startswith("*"),
        "dow_star": dow.startswith("*"),
    }
    parsed["normalized"] = " ".join(
        (
            _normalized_field(parsed["minutes"], 0, 59),
            _normalized_field(parsed["hours"], 0, 23),
            _normalized_field(parsed["days"], 1, 31),
            _normalized_field(parsed["months"], 1, 12),
            _normalized_field(parsed["weekdays"], 0, 6),
        )
    )
    return parsed


def _day_matches(day, parsed):
    dom = day.day in parsed["days"]
    dow = (day.weekday() + 1) % 7 in parsed["weekdays"]
    if parsed["dom_star"] or parsed["dow_star"]:
        return dom and dow
    return dom or dow


def _next_runs(parsed, start, count):
    runs = []
    day = start.date()
    for _ in range(366 * 12 + 1):
        if day.month in parsed["months"] and _day_matches(day, parsed):
            for hour in sorted(parsed["hours"]):
                for minute in sorted(parsed["minutes"]):
                    candidate = datetime(
                        day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc
                    )
                    if candidate >= start:
                        runs.append(candidate)
                        if len(runs) >= count:
                            return runs
        day += timedelta(days=1)
    raise ValueError("no matching run found in the next 12 years")


def _iso(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def handler(event, context):
    if not isinstance(event, dict):
        raise ValueError("event must be an object with a cron 'expression'")
    expression = event.get("expression", event.get("cron", event.get("schedule")))
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("provide 'expression', for example '0 9 * * MON-FRI'")
    count = event.get("count", 3)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
        raise ValueError("'count' must be an integer from 1 to 10")
    raw_from = event.get("from")
    if raw_from is None:
        reference = datetime.now(timezone.utc)
    elif isinstance(raw_from, str):
        try:
            parsed_from = datetime.fromisoformat(raw_from.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("'from' must be an ISO-8601 timestamp") from exc
        if parsed_from.tzinfo is None:
            reference = parsed_from.replace(tzinfo=timezone.utc)
        else:
            reference = parsed_from.astimezone(timezone.utc)
    else:
        raise ValueError("'from' must be an ISO-8601 timestamp string")
    parsed = _parse(expression)
    start = reference.replace(second=0, microsecond=0) + timedelta(minutes=1)
    runs = _next_runs(parsed, start, count)
    print(f"cron {expression.strip()!r} -> {parsed['normalized']}")
    for run in runs:
        print("next run (UTC):", _iso(run))
    return {
        "expression": expression.strip(),
        "normalized": parsed["normalized"],
        "timezone": "UTC",
        "from": _iso(start),
        "runs": [{"utc": _iso(run), "weekday": run.strftime("%a")} for run in runs],
        "request_id": context.get("request_id"),
    }
"""

DEMO_MARKDOWN_CODE = r"""import html
import re
from urllib.parse import urlsplit

MAX_CHARS = 200000
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_ORDERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_UNORDERED = re.compile(r"^\s*[-*+]\s+(.*)$")
_HR = re.compile(r"^(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$")
_CODE_SPAN = re.compile(r"(`[^`\n]+`)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)")


def _safe_url(value):
    if value.startswith("/") or value.startswith("#"):
        return True
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https", "mailto"}


def _emphasis(text):
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    return _ITALIC.sub(r"<em>\1</em>", text)


def _format_text(text):
    escaped = html.escape(text)
    tokens = []

    def replace_link(match):
        label, url = match.group(1), match.group(2)
        candidate = html.unescape(url)
        if not _safe_url(candidate):
            return match.group(0)
        target = f'<a href="{url}" target="_blank" rel="noopener noreferrer">'
        target += _emphasis(label) + "</a>"
        token = "\x00" + str(len(tokens)) + "\x00"
        tokens.append(target)
        return token

    escaped = _LINK.sub(replace_link, escaped)
    escaped = _emphasis(escaped)
    for index, value in enumerate(tokens):
        escaped = escaped.replace("\x00" + str(index) + "\x00", value)
    return escaped


def _inline(text):
    pieces = []
    for part in _CODE_SPAN.split(text):
        if not part:
            continue
        if part.startswith("`") and part.endswith("`") and len(part) >= 2:
            pieces.append("<code>" + html.escape(part[1:-1]) + "</code>")
        else:
            pieces.append(_format_text(part))
    return "".join(pieces)


def _render(markdown):
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = []
    paragraph = []
    list_type = None
    list_items = []
    quote_lines = []

    def flush_paragraph():
        if paragraph:
            out.append("<p>" + _inline(" ".join(paragraph)) + "</p>")
            paragraph.clear()

    def flush_list():
        nonlocal list_type
        if not list_items:
            return
        tag = "ul" if list_type == "ul" else "ol"
        items = "".join("<li>" + _inline(item) + "</li>" for item in list_items)
        out.append("<" + tag + ">" + items + "</" + tag + ">")
        list_items.clear()
        list_type = None

    def flush_quote():
        if not quote_lines:
            return
        body = "<br>".join(_inline(line) for line in quote_lines)
        out.append("<blockquote><p>" + body + "</p></blockquote>")
        quote_lines.clear()

    def flush_all():
        flush_paragraph()
        flush_list()
        flush_quote()

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush_all()
            code = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                code.append(lines[index])
                index += 1
            out.append("<pre><code>" + html.escape("\n".join(code)) + "</code></pre>")
            if index < len(lines):
                index += 1
            continue
        if not stripped:
            flush_all()
            index += 1
            continue
        heading = _HEADING.match(line)
        if heading:
            flush_all()
            level = len(heading.group(1))
            text = _inline(heading.group(2).strip())
            out.append("<h" + str(level) + ">" + text + "</h" + str(level) + ">")
            index += 1
            continue
        if _HR.match(stripped):
            flush_all()
            out.append("<hr>")
            index += 1
            continue
        if stripped.startswith(">"):
            flush_paragraph()
            flush_list()
            quote_lines.append(stripped[1:].lstrip())
            index += 1
            continue
        unordered = _UNORDERED.match(line)
        ordered = _ORDERED.match(line) if unordered is None else None
        if unordered is not None or ordered is not None:
            flush_paragraph()
            flush_quote()
            kind = "ul" if unordered is not None else "ol"
            if list_type is not None and list_type != kind:
                flush_list()
            list_type = kind
            item = unordered.group(1) if unordered is not None else ordered.group(1)
            list_items.append(item.strip())
            index += 1
            continue
        flush_quote()
        flush_list()
        paragraph.append(stripped)
        index += 1
    flush_all()
    return "\n".join(out)


def handler(event, context):
    if not isinstance(event, dict):
        raise ValueError("event must be an object with a 'text' field")
    text = event.get("text", event.get("markdown"))
    if not isinstance(text, str):
        raise ValueError("provide Markdown in 'text' (or 'markdown')")
    if len(text) > MAX_CHARS:
        raise ValueError("Markdown text must be at most 200000 characters")
    rendered = _render(text)
    word_count = len(re.findall(r"\w+", text))
    print(f"rendered {len(text)} characters, {word_count} words")
    return {
        "html": rendered,
        "stats": {
            "characters": len(text),
            "words": word_count,
            "lines": len(text.splitlines()),
        },
        "request_id": context.get("request_id"),
    }
"""

DEMO_SHORT_LINKS_CODE = r"""import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

STATE_FILE = Path(os.environ.get("RIME_SHORT_LINKS_FILE", "/state/links.json"))
CODE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,23}$")
ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
MAX_LINKS = 5000


def _load():
    try:
        text = STATE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("link store is not valid JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("link store must contain a JSON object")
    return data


def _save(data):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, STATE_FILE)


def _new_code(data):
    for _ in range(25):
        code = "".join(secrets.choice(ALPHABET) for _ in range(7))
        if code not in data:
            return code
    raise RuntimeError("could not allocate an unused short code")


def _valid_url(value):
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value or len(value) > 2000:
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _valid_code(value):
    return isinstance(value, str) and bool(CODE_PATTERN.fullmatch(value.strip().lower()))


def handler(event, context):
    if not isinstance(event, dict):
        raise ValueError("event must be an object with an 'action'")
    action = event.get("action")
    if action is None:
        if "url" in event:
            action = "create"
        elif "code" in event:
            action = "resolve"
        else:
            action = "list"
    if not isinstance(action, str):
        raise ValueError("'action' must be create, resolve or list")
    action = action.strip().lower()
    if action not in ("create", "resolve", "list"):
        raise ValueError("'action' must be create, resolve or list")
    data = _load()
    request_id = context.get("request_id")
    if action == "create":
        raw_url = event.get("url")
        if not _valid_url(raw_url):
            raise ValueError("'url' must be a valid http or https URL")
        url = raw_url.strip()
        alias = event.get("alias")
        if alias is not None:
            if not _valid_code(alias):
                raise ValueError("alias must be 3-24 lowercase letters, digits or hyphens")
            code = alias.strip().lower()
            existing = data.get(code)
            if existing is not None and (
                not isinstance(existing, dict) or existing.get("url") != url
            ):
                raise ValueError(f"alias {code!r} already points to another URL")
            if existing is None and len(data) >= MAX_LINKS:
                raise ValueError("link store is full")
            created = existing is None
            if created:
                data[code] = {"url": url, "created_at": int(time.time())}
                _save(data)
        else:
            if len(data) >= MAX_LINKS:
                raise ValueError("link store is full")
            code = _new_code(data)
            created = True
            data[code] = {"url": url, "created_at": int(time.time())}
            _save(data)
        print(f"{'created' if created else 'existing'} link {code} -> {url}")
        return {
            "action": "create",
            "code": code,
            "url": url,
            "created": created,
            "links": len(data),
            "request_id": request_id,
        }
    if action == "resolve":
        raw_code = event.get("code")
        if not _valid_code(raw_code):
            raise ValueError("'code' must be 3-24 lowercase letters, digits or hyphens")
        code = raw_code.strip().lower()
        entry = data.get(code)
        if entry is None or not isinstance(entry, dict):
            print(f"code {code} not found")
            return {
                "action": "resolve",
                "code": code,
                "url": None,
                "found": False,
                "request_id": request_id,
            }
        print(f"resolved {code} -> {entry.get('url')}")
        return {
            "action": "resolve",
            "code": code,
            "url": entry.get("url"),
            "found": True,
            "request_id": request_id,
        }
    limit = event.get("limit", 20)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("'limit' must be an integer from 1 to 100")
    links = [
        {"code": code, "url": value.get("url"), "created_at": value.get("created_at")}
        for code, value in sorted(data.items())[:limit]
        if isinstance(value, dict)
    ]
    print(f"listed {len(links)} of {len(data)} links")
    return {
        "action": "list",
        "links": links,
        "total": len(data),
        "request_id": request_id,
    }
"""

# 00:00 UTC every day (07:00 Asia/Bangkok).
DEMO_SITE_HEALTH_CRON = "0 0 * * *"
DEMO_SITE_HEALTH_CODE = r"""import ssl
import time
from datetime import datetime, timezone
from http.client import HTTPSConnection
from urllib.parse import urlsplit

TARGETS = (
    "https://rime.srv1971066.hstgr.cloud/",
    "https://infra.srv1971066.hstgr.cloud/",
    "https://shorten.srv1971066.hstgr.cloud/",
)
TIMEOUT_SECONDS = 5.0
MAX_BODY_BYTES = 2048


def _check(target):
    parsed = urlsplit(target)
    host = parsed.hostname or ""
    port = parsed.port or 443
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    started = time.monotonic()
    connection = HTTPSConnection(
        host,
        port,
        timeout=TIMEOUT_SECONDS,
        context=ssl.create_default_context(),
    )
    try:
        connection.connect()
        cert = connection.sock.getpeercert() if connection.sock is not None else None
        expires_at = ssl.cert_time_to_seconds(cert["notAfter"]) if cert else None
        connection.request(
            "GET",
            path,
            headers={"User-Agent": "Rime-site-health/1.0", "Cache-Control": "no-store"},
        )
        response = connection.getresponse()
        response.read(MAX_BODY_BYTES)
        latency_ms = round((time.monotonic() - started) * 1000.0, 1)
        days_left = (
            round((expires_at - time.time()) / 86400.0, 1) if expires_at is not None else None
        )
        return {
            "url": target,
            "ok": 200 <= response.status < 400,
            "status": response.status,
            "latency_ms": latency_ms,
            "tls_days_left": days_left,
            "error": None,
        }
    except Exception as exc:
        return {
            "url": target,
            "ok": False,
            "status": None,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "tls_days_left": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        connection.close()


def handler(event, context):
    results = [_check(target) for target in TARGETS]
    healthy = sum(1 for item in results if item["ok"])
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"site-health: {healthy}/{len(results)} targets healthy at {checked_at}")
    for item in results:
        print(
            f"{item['url']} status={item['status']} "
            f"latency_ms={item['latency_ms']} tls_days_left={item['tls_days_left']} "
            f"error={item['error']}"
        )
    return {
        "checked_at": checked_at,
        "all_ok": healthy == len(results),
        "healthy": healthy,
        "total": len(results),
        "targets": results,
        "request_id": context.get("request_id"),
    }
"""

DEMO_DESCRIPTIONS = {
    "cron-next": "Explain a five-field cron expression and list its next runs in UTC.",
    "markdown": (
        "Convert Markdown to clean HTML with bold, code, lists, quotes, links and fenced blocks."
    ),
    "short-links": (
        "Create, resolve and list short codes backed by a durable /state link registry."
    ),
    "site-health": (
        "Runs once daily at 00:00 UTC. Check uptime, response time and TLS certificate days "
        "left for my public project sites."
    ),
}


def demo_functions(state_domain: str) -> list[tuple[str, PublishFunctionRequest]]:
    common = {"memory_mb": 128, "cpu": 0.25, "idle_ttl_seconds": 20.0, "public_invoke": True}
    return [
        (
            "cron-next",
            PublishFunctionRequest(
                runtime="python",
                code=DEMO_CRON_CODE,
                description=DEMO_DESCRIPTIONS["cron-next"],
                timeout_seconds=10.0,
                max_concurrency=2,
                **common,
            ),
        ),
        (
            "markdown",
            PublishFunctionRequest(
                runtime="python",
                code=DEMO_MARKDOWN_CODE,
                description=DEMO_DESCRIPTIONS["markdown"],
                timeout_seconds=10.0,
                max_concurrency=2,
                **common,
            ),
        ),
        (
            "short-links",
            PublishFunctionRequest(
                runtime="python",
                code=DEMO_SHORT_LINKS_CODE,
                description=DEMO_DESCRIPTIONS["short-links"],
                timeout_seconds=10.0,
                stateful=True,
                state_domain=state_domain,
                **common,
            ),
        ),
        (
            "site-health",
            PublishFunctionRequest(
                runtime="python",
                code=DEMO_SITE_HEALTH_CODE,
                description=DEMO_DESCRIPTIONS["site-health"],
                timeout_seconds=30.0,
                max_concurrency=2,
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


async def retire_legacy_demo_functions(service: Any) -> list[str]:
    """Delete the original placeholder demos when their code is unchanged.

    The latest version source must match the exact legacy seed code. A custom
    function that shares one of the old names is left alone. Deleting a demo
    also removes its historical invocation rows through the ledger cascade.
    """
    retired: list[str] = []
    for name, code in LEGACY_DEMO_CODES.items():
        current = await service.get_function(name)
        if current is None:
            continue
        version = current["current_version"]
        expected = hashlib.sha256(code.encode("utf-8")).hexdigest()
        if version.get("runtime") != "python" or version.get("sha256") != expected:
            continue
        try:
            await service.delete_function(name)
        except ConflictError:
            LOG.warning("could not retire legacy demo %r because it has active work", name)
        else:
            retired.append(name)
    return retired


async def seed_demo_functions(service: Any, state_domain: str = "local") -> list[str]:
    """Create or update the four public demo functions.

    Runs in the controller process before the API starts serving, so the
    controller remains the single writer to the ledger. Existing identical
    versions are left untouched; changed code or configuration produces a new
    immutable version. Unmodified legacy placeholder demos are retired first.
    Returns the names that were created or updated.
    """
    await retire_legacy_demo_functions(service)
    changed: list[str] = []
    for name, request in demo_functions(state_domain):
        current = await service.get_function(name)
        if current is not None and _matches(current["current_version"], request):
            continue
        await service.publish_function(name, request)
        changed.append(name)
    return changed


async def seed_demo_schedules(service: Any) -> list[str]:
    """Ensure the demo site-health schedule exists and uses the seeded cron.

    An older seeded schedule is migrated in place to the daily cron while keeping
    its enabled state. A schedule with a custom payload (or several schedules for
    the same function) belongs to the operator and is left alone.
    """
    existing = [
        schedule
        for schedule in await service.list_schedules()
        if schedule["function"] == "site-health"
    ]
    if not existing:
        await service.create_schedule("site-health", DEMO_SITE_HEALTH_CRON, {})
        return ["site-health"]
    if len(existing) != 1:
        return []
    schedule = existing[0]
    if schedule["payload"] not in (None, {}) or schedule["cron"] == DEMO_SITE_HEALTH_CRON:
        return []
    await service.replace_schedule(
        schedule["id"],
        DEMO_SITE_HEALTH_CRON,
        schedule["payload"] or {},
        enabled=bool(schedule["enabled"]),
    )
    return ["site-health"]
