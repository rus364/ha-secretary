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
    return start.astimezone(tz) if start.tzinfo else start.replace(tzinfo=tz)


def window(args, now):
    start = local(args["start"], now.tzinfo) if args.get("start") else now
    end = (
        local(args["end"], now.tzinfo) if args.get("end") else start + timedelta(days=1)
    )
    if not start < end <= start + timedelta(days=62):
        raise Problem("bad_interval")
    return start, end


def ydate(raw, tz):
    if not raw:
        raise Problem("missing_time")
    if raw.get("date_time"):
        return local(
            raw["date_time"], ZoneInfo(raw.get("time_zone") or str(tz))
        ).astimezone(tz)
    return date.fromisoformat(raw["date"])


def gdate(raw, tz):
    if raw.get("dateTime"):
        return local(raw["dateTime"], tz)
    return date.fromisoformat(raw["date"])


def key(event):
    uid = event.get("uid")
    if not uid:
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
    return sorted(out.values(), key=lambda e: local(e["start"], tz))


def free(start, end, busy, minutes, hours=None):
    """Subtract the union of busy ranges. Return actual continuous windows."""
    if not 1 <= minutes <= 1440 or start >= end:
        raise Problem("bad_interval")
    tz = start.tzinfo
    intervals = []
    if hours:
        morning, evening = hours
        day = start.date()
        while day <= end.date():
            midnight = local(day, tz)
            intervals.extend(
                [
                    (midnight, midnight + timedelta(hours=morning)),
                    (midnight + timedelta(hours=evening), midnight + timedelta(days=1)),
                ]
            )
            day += timedelta(days=1)
    for a, b in busy:
        if a >= b:
            raise Problem("missing_time")
        intervals.append((a.astimezone(tz), b.astimezone(tz)))
    cursor = start
    result = []
    for a, b in sorted(intervals) + [(end, end)]:
        if cursor >= end:
            break
        if min(a, end).astimezone(UTC) - cursor.astimezone(UTC) >= minutes * MINUTE:
            result.append([cursor.isoformat(), min(a, end).isoformat()])
        cursor = max(b, cursor)
    return result
