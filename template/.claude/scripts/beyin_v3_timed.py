"""Strict contract for timed preferences (``preference_until`` / ``preference_override``).

Pure helpers: stdlib only, no I/O, no clock reads except ``utc_now``. Reasons are
fixed strings; the offending raw value is never part of any message.
"""
from __future__ import annotations

import calendar
from datetime import datetime, timedelta, timezone
from math import floor
import re
import time
import unicodedata

UNTIL_KEY = "preference_until"
OVERRIDE_KEY = "preference_override"

REASON_KIND = "preference_until is only allowed on kind: preference"
REASON_UNTIL = "preference_until must be an exact timestamp with Z or +HH:MM/-HH:MM"
REASON_OVERRIDE = "preference_override must be one vault-relative .md path"
REASON_OVERRIDE_UNTIMED = "preference_override requires a valid preference_until"
REASON_SELF = "preference_override points to the note itself"
REASON_SUPERSEDES = "a timed preference cannot supersede another note"

# ASCII digits only: ``\d`` would also accept other Unicode digits.
_INSTANT = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,6}))?(Z|([+-])([0-9]{2}):([0-9]{2}))"
)
_ONE_LINE = str.maketrans(dict.fromkeys('\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029', ' '))


def one_line(text: str) -> str:
    """Keep a value within a single line of a label."""
    return text.translate(_ONE_LINE)


def timed_label(record: dict) -> str:
    """Return the complete expiry and scope suffix for a delivered preference."""
    until = record.get(UNTIL_KEY)
    scope = record.get("preference_scope")
    if not scope or parse_instant(until) is None:
        return ""
    return f" | until {until} | scope {one_line(scope)}"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def next_local_day_start(now: datetime) -> str:
    """Return the first instant of the next local date as an exact timestamp.

    A forward minute scan handles a skipped or repeated midnight. A clock rollback
    can make the local date non-monotonic. Offsets with seconds are written in UTC.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    try:
        ts = floor(now.timestamp())
        today = time.localtime(ts)[:3]
        first = ts - ts % 60 + 60
        for moment in range(first, first + 50 * 3600 + 1, 60):
            local = time.localtime(moment)
            if local[:3] <= today:
                continue
            # An offset with seconds can put the boundary between UTC minute ticks.
            for second in range(max(ts + 1, moment - 59), moment):
                earlier = time.localtime(second)
                if earlier[:3] > today:
                    moment, local = second, earlier
                    break
            offset = getattr(local, "tm_gmtoff", None)
            if offset is None:
                offset = calendar.timegm(local) - moment
            zone = timezone(timedelta(seconds=offset)) if offset % 60 == 0 and offset else timezone.utc
            result = datetime.fromtimestamp(moment, zone).isoformat(timespec="seconds")
            return result.replace("+00:00", "Z") if zone is timezone.utc else result
    except (OverflowError, OSError) as error:  # beyond the platform's time range
        raise ValueError("no local day start available") from error
    raise ValueError("no local day start within 50 hours")


def parse_instant(value: object) -> datetime | None:
    """Return an aware UTC datetime for an exact timestamp, otherwise ``None``."""
    if type(value) is not str:
        return None
    match = _INSTANT.fullmatch(value)
    if match is None:
        return None
    year, month, day, hour, minute, second, fraction, zone, sign, off_h, off_m = match.groups()
    if zone == "Z":
        tz = timezone.utc
    else:
        offset_hours, offset_minutes = int(off_h), int(off_m)
        if offset_hours > 23 or offset_minutes > 59:
            return None
        if sign == "-" and offset_hours == 0 and offset_minutes == 0:
            return None
        delta = timedelta(hours=offset_hours, minutes=offset_minutes)
        tz = timezone(-delta if sign == "-" else delta)
    micro = int((fraction or "").ljust(6, "0"))
    try:
        instant = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), micro, tzinfo=tz)
        return instant.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def is_timed(record: dict) -> bool:
    return UNTIL_KEY in record or OVERRIDE_KEY in record


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _override_syntax_ok(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    path = _nfc(value)
    if path.startswith("/") or "\\" in path or "[[" in path or "]]" in path or not path.endswith(".md"):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def contract_error(record: dict) -> str | None:
    """Return one fixed reason when the timed keys break the contract, else ``None``.

    Order: kind, expiry, override syntax, untimed override, self link. The target's
    existence is not checked here.
    """
    if not is_timed(record):
        return None
    if record.get("kind") != "preference":
        return REASON_KIND
    if UNTIL_KEY in record and parse_instant(record[UNTIL_KEY]) is None:
        return REASON_UNTIL
    if OVERRIDE_KEY in record:
        override = record[OVERRIDE_KEY]
        if not _override_syntax_ok(override):
            return REASON_OVERRIDE
        if UNTIL_KEY not in record:
            return REASON_OVERRIDE_UNTIMED
        source = record.get("source")
        if isinstance(source, str) and _nfc(override) == _nfc(source):
            return REASON_SELF
    return None


def timed_state(record: dict, now: datetime) -> str:
    """Classify a record as ``untimed``, ``active``, ``expired`` or ``invalid`` at ``now``."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if not is_timed(record):
        return "untimed"
    if contract_error(record) is not None:
        return "invalid"
    until = parse_instant(record[UNTIL_KEY])
    return "active" if now < until else "expired"
