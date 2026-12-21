"""Time windows, calendar identity and validation. No Home Assistant state."""

import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

DOMAIN = "secretary"
MINUTE = timedelta(minutes=1)


class Problem(Exception):
    """A short, non-sensitive user-facing error code."""


def address(value):
    if (
        not isinstance(value, str)
        or len(value) > 254
        or not re.fullmatch(
            r"[A-Za-z0-9_%+.'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value
        )
    ):
        raise Problem("invalid_email")
    return value.lower()


def local(value, tz):
    if isinstance(value, datetime):
        start = value
    elif isinstance(value, date):
        start = datetime.combine(value, datetime.min.time())
    else:
        start = datetime.fromisoformat(value)
    if start.tzinfo:
        return start.astimezone(tz)
    value = start.replace(tzinfo=tz)
    if value.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != start:
        raise Problem("bad_interval")
    return value


def instant(value):
    """Compare physical instants even for two folds of the same wall time."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise Problem("missing_time")
    return value.astimezone(UTC)


def window(args, now):
    start = local(args["start"], now.tzinfo) if args.get("start") else now
    end = (
        local(args["end"], now.tzinfo) if args.get("end") else start + timedelta(days=1)
    )
    if not instant(start) < instant(end) <= instant(start + timedelta(days=62)):
        raise Problem("bad_interval")
    return start, end


def _provider_time(value, zone, tz):
    parsed = datetime.fromisoformat(value)
    source = ZoneInfo(zone) if zone is not None else None
    if parsed.tzinfo:
        return parsed.astimezone(tz)
    if source is None:
        raise Problem("missing_time")
    local_time = local(parsed, source)
    if local_time.utcoffset() != local_time.replace(fold=1).utcoffset():
        # A wall time in a repeated hour needs an explicit offset.
        raise Problem("missing_time")
    return local_time.astimezone(tz)


def ydate(raw, tz):
    """Read a Yandex EventDateTime without guessing a zone or a missing end."""
    if not isinstance(raw, dict):
        raise Problem("partial")
    day, timestamp = raw.get("date"), raw.get("date_time")
    try:
        if day is not None:
            if timestamp is not None or raw.get("time_zone") is not None:
                raise Problem("partial")
            parsed = date.fromisoformat(day)
            if parsed.isoformat() != day:
                raise Problem("partial")
            return parsed
        if not isinstance(timestamp, str) or "T" not in timestamp:
            raise Problem("partial")
        return _provider_time(timestamp, raw.get("time_zone"), tz)
    except (KeyError, TypeError, ValueError, OverflowError, Problem):
        raise Problem("partial") from None


def gdate(raw, tz):
    if raw.get("dateTime"):
        return _provider_time(raw["dateTime"], raw.get("timeZone"), tz)
    return date.fromisoformat(raw["date"])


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
        day = start.date()
        while day <= last.astimezone(tz).date():
            midnight = datetime.combine(day, datetime.min.time(), tz)
            if morning:
                intervals.append(
                    (instant(midnight), instant(midnight + timedelta(hours=morning)))
                )
            if evening < 24:
                intervals.append(
                    (
                        instant(midnight + timedelta(hours=evening)),
                        instant(midnight + timedelta(days=1)),
                    )
                )
            day += timedelta(days=1)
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
