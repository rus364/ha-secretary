"""Time windows, calendar identity and validation. No Home Assistant state."""

import re
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from unicodedata import normalize
from zoneinfo import ZoneInfo

DOMAIN = "secretary"
MINUTE = timedelta(minutes=1)
MAX_WINDOW = timedelta(days=62)


class Problem(Exception):
    """A short, non-sensitive user-facing error code."""


class EditFormatError(Problem):
    """An edit reply did not match the prompt's strict input format."""


def literal_address(value: str) -> str:
    """Validate a simple address and preserve the local part for display and delivery."""
    if (
        not isinstance(value, str)
        or len(value) > 254
        or not re.fullmatch(
            r"[A-Za-z0-9_%+.'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value
        )
    ):
        raise Problem("invalid_email")
    local_part, domain = value.split("@")
    return f"{local_part}@{domain.lower()}"


def address(value: str) -> str:
    """Case-insensitive comparison key for simple addresses, never a delivery target."""
    return literal_address(value).casefold()


def folded(value: str) -> str:
    """Comparison key for names. Russian text often spells the letter yo as ye."""
    value = normalize("NFC", value).casefold().replace("\u0451", "\u0435")
    return " ".join(value.split())


def _boundaries(day, tz, hour):
    """UTC instants where the local clock crosses a given hour."""
    wall = datetime.combine(day, time(hour), tz)
    first = wall.astimezone(UTC)
    second = wall.replace(fold=1).astimezone(UTC)
    if first == second:
        return (first,)

    # The two interpretations bracket the jump. A gap skips the boundary,
    # while a fold can cross it forward, backward and forward again.
    before, after = sorted((first, second))
    offset = before.astimezone(tz).utcoffset()
    while after - before > timedelta.resolution:
        middle = before + (after - before) // 2
        if middle.astimezone(tz).utcoffset() == offset:
            before = middle
        else:
            after = middle
    return (after,) if first > second else (first, after, second)


def local(value, tz):
    if isinstance(value, datetime):
        start = value
    elif isinstance(value, date):
        start = _boundaries(value, tz, 0)[0].astimezone(tz)
        if start.date() != value:
            raise Problem("bad_interval")
        return start
    else:
        start = datetime.fromisoformat(value)
    if start.tzinfo:
        return instant(start).astimezone(tz)
    value = start.replace(tzinfo=tz)
    if value.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != start:
        raise Problem("bad_interval")
    return value


def instant(value):
    """Compare physical instants even for two folds of the same wall time."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise Problem("missing_time")
    utc = value.astimezone(UTC)
    if utc.astimezone(value.tzinfo) != value:
        raise Problem("bad_interval")
    return utc


def window(args, now):
    start = local(args["start"], now.tzinfo) if args.get("start") else now
    end = (
        local(args["end"], now.tzinfo) if args.get("end") else start + timedelta(days=1)
    )
    limit = (start + MAX_WINDOW).astimezone(UTC)
    if not instant(start) < instant(end) <= limit:
        raise Problem("bad_interval")
    return start, end


def provider_datetime(value):
    """Check the wire format before fromisoformat can normalize invalid offsets."""
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?"
        r"(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)?", value, re.ASCII,
    ):
        raise Problem("partial")
    try:
        return datetime.fromisoformat(value.upper())
    except ValueError:
        raise Problem("partial") from None


def _provider_time(value, zone, tz):
    parsed = provider_datetime(value)
    source = ZoneInfo(zone) if zone is not None else None
    if parsed.tzinfo:
        # An offset selects one fold. It must also be valid in the declared zone.
        if source is not None and parsed.astimezone(source).utcoffset() != parsed.utcoffset():
            raise Problem("partial")
        return parsed.astimezone(tz)
    if source is None:
        raise Problem("missing_time")
    local_time = local(parsed, source)
    if local_time.utcoffset() != local_time.replace(fold=1).utcoffset():
        # A wall time in a repeated hour needs an explicit offset.
        raise Problem("missing_time")
    return local_time.astimezone(tz)


def _provider_day(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise Problem("partial")
    return parsed


def ydate(raw, tz):
    """Read a Yandex EventDateTime without guessing a zone or a missing end."""
    if not isinstance(raw, dict):
        raise Problem("partial")
    day, timestamp = raw.get("date"), raw.get("date_time")
    try:
        if day is not None:
            if timestamp is not None or raw.get("time_zone") is not None:
                raise Problem("partial")
            return _provider_day(day)
        return _provider_time(timestamp, raw.get("time_zone"), tz)
    except (KeyError, TypeError, ValueError, OverflowError, Problem):
        raise Problem("partial") from None


def gdate(raw, tz):
    """Require exactly one Google all-day date or timed boundary."""
    if not isinstance(raw, dict) or ("date" in raw) == ("dateTime" in raw):
        raise Problem("partial")
    try:
        if "date" in raw:
            return _provider_day(raw["date"])
        return _provider_time(raw["dateTime"], raw.get("timeZone"), tz)
    except (KeyError, TypeError, ValueError, OverflowError, Problem):
        raise Problem("partial") from None


def key(event):
    uid = event.get("uid")
    if not uid or (event.get("recurring") and not event.get("instance")):
        return (
            "source",
            event["account"],
            event["calendar"],
            event["id"],
            event.get("instance"),
        )
    return ("ical", uid, event.get("instance"))


def instance(value):
    return (
        value.astimezone(UTC).isoformat()
        if isinstance(value, datetime)
        else value.isoformat()
    )


def merge(events, tz):
    """Retain every source. Only equal iCalendar identities are duplicates."""
    out = {}
    for e in events:
        ident = key(e)
        if ident not in out:
            out[ident] = {**e, "sources": [e]}
            continue
        old = out[ident]
        sources = old["sources"] + [e]
        if (e.get("sequence", 0), e.get("updated", "")) > (
            old.get("sequence", 0),
            old.get("updated", ""),
        ):
            out[ident] = dict(e)
        out[ident]["sources"] = sources
    return sorted(out.values(), key=lambda e: instant(local(e["start"], tz)))


def _off_hours(first, last, tz, morning, evening):
    """Block only the parts of the UTC range outside local working hours."""
    if morning == 0 and evening == 24:
        return
    cuts = {first, last}
    # UTC offsets are less than a day. Include adjacent dates even when
    # a clock change takes the local date back across midnight.
    first_day = max(date.min.toordinal(), first.toordinal() - 1)
    last_day = min(date.max.toordinal(), last.toordinal() + 1)
    for ordinal in range(first_day, last_day + 1):
        day = date.fromordinal(ordinal)
        for hour in (morning, evening % 24):
            cuts.update(t for t in _boundaries(day, tz, hour) if first < t < last)
    for a, b in pairwise(sorted(cuts)):
        if not morning <= a.astimezone(tz).hour < evening:
            yield a, b


def free(start, end, busy, minutes, hours=None):
    """Subtract the union of busy ranges. Return actual continuous windows."""
    first, last = instant(start), instant(end)
    if type(minutes) is not int or not 1 <= minutes <= 1440 or first >= last:
        raise Problem("bad_interval")
    tz = start.tzinfo
    intervals = []
    if hours is not None:
        if not isinstance(hours, (tuple, list)) or len(hours) != 2:
            raise Problem("bad_interval")
        morning, evening = hours
        if (
            type(morning) is not int
            or type(evening) is not int
            or not 0 <= morning < evening <= 24
        ):
            raise Problem("bad_interval")
        intervals.extend(_off_hours(first, last, tz, morning, evening))
    for a, b in busy:
        a, b = instant(a), instant(b)
        if a >= b:
            raise Problem("missing_time")
        intervals.append((a, b))
    cursor = first
    result = []
    for a, b in sorted(intervals) + [(last, last)]:
        if cursor >= last:
            break
        stop = min(a, last)
        if stop - cursor >= minutes * MINUTE:
            result.append(
                [cursor.astimezone(tz).isoformat(), stop.astimezone(tz).isoformat()]
            )
        cursor = max(b, cursor)
    return result
