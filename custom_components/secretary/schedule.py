"""Parse watch schedules and find their next run in the home time zone."""

from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import pairwise
import re

from . import messages
from .planner import Problem

MIN_GAP = timedelta(minutes=15)
MAX_GAP = timedelta(days=31)
MAX_LENGTH = 254
_INTERVAL = re.compile(r"every\s+([0-9]+)\s*(m(?:inutes?)?|h(?:ours?)?|d(?:ays?)?)", re.I)
_MOMENT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}
_CANONICAL_INTERVAL = re.compile(r"every ([0-9]+)([mhd])\Z")
_CRON = re.compile(r"([0-9]{1,2}) ([0-9]{1,2}) \* \* ([^ ]+)\Z")
_WEEKDAYS = {name: index for index, name in enumerate(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"))}
_WEEKDAYS.update((str(index), index) for index in range(8))


def _invalid(hint="Use every 30m, a five-field cron expression or 2027-03-15T18:00"):
    error = Problem("invalid_schedule")
    error.hint = hint
    return error


def _cron(text, after):
    # The integration manifest installs this dependency. Offline tools can use intervals
    # and local moments without loading cron support.
    from cronsim import CronSim, CronSimError

    try:
        return CronSim(text, after)
    except CronSimError:
        raise _invalid() from None


def _matches_consecutive_days(cron) -> bool:
    # These 28 years contain every combination of leap status and starting weekday.
    # Include the following January 1 to check the final December 31 as well.
    start = date(2028, 1, 1).toordinal()
    end = date(2056, 1, 1).toordinal()
    previous = False
    for ordinal in range(start, end + 1):
        day = date.fromordinal(ordinal)
        matches = day.month in cron.months and cron.match_day(day)
        if previous and matches:
            return True
        previous = matches
    return False


def interval(text: str) -> timedelta | None:
    """Return the elapsed period for a canonical interval schedule."""
    if match := _INTERVAL.fullmatch(text):
        return timedelta(**{_UNITS[match[2][0].lower()]: int(match[1])})
    return None


def moment(text: str, tz: tzinfo) -> datetime | None:
    """Resolve a single local moment, even after it became due."""
    if _MOMENT.fullmatch(text):
        try:
            return datetime.fromisoformat(text).replace(tzinfo=tz).astimezone(UTC)
        except OverflowError:
            raise _invalid("Use a date and time that can be represented in the home time zone") from None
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
    cron = _cron(text, datetime(2027, 12, 31, 23, 59, 59, tzinfo=UTC))
    if next(cron, None) is None:
        raise _invalid("This cron expression never runs")
    minutes = sorted(hour * 60 + minute for hour in cron.hours for minute in cron.minutes)
    minimum = MIN_GAP // timedelta(minutes=1)
    midnight_gap = 24 * 60 - minutes[-1] + minutes[0]
    if any(right - left < minimum for left, right in pairwise(minutes)) or (
        midnight_gap < minimum and _matches_consecutive_days(cron)
    ):
        raise _invalid("Runs must be at least 15 minutes apart")
    return text


def upcoming(text: str, after: datetime, tz: tzinfo) -> datetime | None:
    """Return the next UTC instant after an aware datetime for a canonical schedule."""
    after = after.astimezone(UTC)
    try:
        if gap := interval(text):
            return after + gap
        if when := moment(text, tz):
            return when if when > after else None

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


def _weekdays(field: str) -> list[int] | None:
    """Return the matching days with Monday as 0, or None for anything but days and ranges."""
    days = set()
    for part in field.split(","):
        ends = [_WEEKDAYS.get(end) for end in part.split("-")]
        if None in ends or len(ends) > 2 or ends[0] > ends[-1]:
            return None
        days.update((day - 1) % 7 for day in range(ends[0], ends[-1] + 1))
    return sorted(days)


def describe(text: str, preference: str, ha_language: str) -> str:
    """Return an unambiguous canonical schedule in words, or the text as written."""
    if not isinstance(text, str):
        return text
    language = messages.language(preference, ha_language)

    def label(key: str) -> str:
        return messages.message(key, preference, ha_language)

    if match := _CANONICAL_INTERVAL.fullmatch(text):
        count, unit = int(match[1]), match[2]
        if count == 1 and unit != "m":
            return label(f"schedule_{dict(h='hour', d='day')[unit]}")
        base = dict(m="schedule_minutes", h="schedule_hours", d="schedule_days")[unit]
        if language == "ru":
            if count % 10 == 1 and count % 100 != 11:
                form = "one"
            elif 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
                form = "few"
            else:
                form = "many"
        else:
            form = "many"
        return label(f"{base}_{form}").format(count=count)

    if _MOMENT.fullmatch(text):
        try:
            stamp = datetime.fromisoformat(text)
        except (ValueError, OverflowError):
            return text
        months = label("months").split()
        if not 1 <= stamp.month <= len(months):
            return text
        return f"{stamp.day} {months[stamp.month - 1]} {stamp.year}, {stamp.hour}:{stamp.minute:02d}"

    match = _CRON.fullmatch(text)
    if match is None:
        return text
    minute, hour = int(match[1]), int(match[2])
    days = list(range(7)) if match[3] == "*" else _weekdays(match[3])
    if days is None or minute > 59 or hour > 23:
        return text
    clock = f"{hour}:{minute:02d}"
    if len(days) == 7:
        return label("schedule_daily").format(time=clock)
    if days == [0, 1, 2, 3, 4]:
        return label("schedule_weekdays").format(time=clock)
    names = label("weekdays_plural").split()
    *rest, last = (names[day] for day in days)
    listed = ", ".join(rest) + label("schedule_and") + last if rest else last
    return label("schedule_weekday_list").format(days=listed, time=clock)
