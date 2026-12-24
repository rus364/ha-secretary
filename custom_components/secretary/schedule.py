"""Parse watch schedules and find their next run in the home time zone."""

from datetime import UTC, datetime, timedelta, tzinfo
from itertools import islice, pairwise
import re

from .planner import Problem

MIN_GAP = timedelta(minutes=15)
MAX_GAP = timedelta(days=31)
MAX_LENGTH = 254
_INTERVAL = re.compile(r"every\s+([0-9]+)\s*(m(?:inutes?)?|h(?:ours?)?|d(?:ays?)?)", re.I)
_MOMENT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def _invalid(hint="Use every 30m, a five-field cron expression or 2027-03-15T18:00"):
    error = Problem("invalid_schedule")
    error.hint = hint
    return error


def _cron(text, after):
    # The integration manifest installs this dependency. Offline tools can use intervals
    # and local moments without loading cron support.
    from cronsim import CronSim, CronSimError

    try:
        yield from CronSim(text, after)
    except CronSimError:
        raise _invalid() from None


def interval(text: str) -> timedelta | None:
    """Return the elapsed period for a canonical interval schedule."""
    if match := _INTERVAL.fullmatch(text):
        return timedelta(**{_UNITS[match[2][0].lower()]: int(match[1])})
    return None


def parse(text: str) -> str:
    """Validate and canonicalize an interval, local moment or cron expression."""
    if not isinstance(text, str) or len(text) > MAX_LENGTH or not text.isprintable():
        raise _invalid()
    text = text.strip()
    if match := _INTERVAL.fullmatch(text):
        try:
            gap = interval(text)
        except OverflowError:
            gap = MAX_GAP + MIN_GAP
        if not MIN_GAP <= gap <= MAX_GAP:
            raise _invalid("Use an interval from 15 minutes to 31 days")
        return f"every {int(match[1])}{match[2][0].lower()}"
    if _MOMENT.fullmatch(text):
        try:
            return datetime.fromisoformat(text).isoformat(timespec="minutes")
        except ValueError:
            raise _invalid("Use a valid local date and time, such as 2027-03-15T18:00") from None
    if len(fields := text.upper().split()) != 5:
        raise _invalid()
    text = " ".join(fields)
    runs = list(islice(_cron(text, datetime(2028, 1, 1, tzinfo=UTC)), 200))
    if not runs:
        raise _invalid("This cron expression never runs")
    if any(right - left < MIN_GAP for left, right in pairwise(runs)):
        raise _invalid("Runs must be at least 15 minutes apart")
    return text


def upcoming(text: str, after: datetime, tz: tzinfo) -> datetime | None:
    """Return the next UTC instant after an aware datetime for a canonical schedule."""
    after = after.astimezone(UTC)
    try:
        if gap := interval(text):
            return after + gap
        if _MOMENT.fullmatch(text):
            moment = datetime.fromisoformat(text).replace(tzinfo=tz).astimezone(UTC)
            return moment if moment > after else None

        # CronSim can catch up skipped wall times and can return a past instant
        # when started in the repeated hour. Use elapsed UTC time for both checks.
        previous = None
        for run in _cron(text, (after - MIN_GAP).astimezone(tz)):
            run = run.astimezone(UTC)
            if run > after and (previous is None or run - previous >= MIN_GAP):
                return run
            previous = run
    except OverflowError:
        raise _invalid("Use a date and time that can be represented in the home time zone") from None
    return None
