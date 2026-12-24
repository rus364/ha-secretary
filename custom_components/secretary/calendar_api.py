"""Read-only calendar protocols. Keep paging, identities and range checks here."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from .planner import Problem, gdate, instance, instant, local, provider_datetime, ydate

GOOGLE = "https://www.googleapis.com/calendar/v3"
YANDEX = "https://cloud-api.yandex.net/v1/calendar"
GOOGLE_WRITERS = ("owner", "writer", "writerWithoutPrivateAccess")
GOOGLE_EVENT_ROLES = (*GOOGLE_WRITERS, "reader")
YANDEX_PARTICIPANT_ROLES = ("ORGANIZER", "ATTENDEE")
RATE_LIMIT_REASONS = ("rateLimitExceeded", "userRateLimitExceeded")
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_ITEMS = PAGE_SIZE * MAX_PAGES


class LostCalendar(Problem):
    """One collection is gone. The account and its other calendars are intact."""


@dataclass(frozen=True)
class CalendarRef:
    account: str
    calendar: str


@dataclass(frozen=True)
class CalendarInfo:
    id: str
    name: str
    relation: str
    can_create: bool
    can_edit: bool
    primary: bool = False


@dataclass
class Snapshot:
    rows: dict
    sync_token: str | None
    checked_at: datetime


REFUSAL_REASONS = ("notFound", "forbidden", "accessDenied")


def _id(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise Problem("partial")
    return value


def _complete(data):
    """Never interpret an error object or an explicitly incomplete page as empty."""
    if not isinstance(data, dict):
        raise Problem("partial")
    if "error" in data or ("errors" in data and data["errors"] != []):
        reasons = [
            error.get("reason") for error in (data.get("errors") or [])
            if isinstance(error, dict)
        ]
        if any(reason in RATE_LIMIT_REASONS for reason in reasons):
            raise Problem("rate_limited")
        if any(reason in REFUSAL_REASONS for reason in reasons):
            raise Problem("denied")
        raise Problem("partial")
    status = str(data.get("status", "")).lower()
    if status in ("denied", "forbidden", "not_found") or data.get("denied"):
        raise Problem("denied")
    if status == "stale" or data.get("stale"):
        raise Problem("stale")
    if (
        status in ("error", "unavailable", "partial", "truncated", "incomplete")
        or data.get("partial") or data.get("truncated") or data.get("incomplete")
        or data.get("success", True) is not True
        or data.get("complete", True) is not True
        or data.get("available", True) is False
    ):
        raise Problem("partial")


def _items(data, field="items"):
    items = data.get(field)
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise Problem("partial")
    return items


async def _pages(request, google, url, params, body=None, *, observe_page=None):
    cursor = "nextPageToken" if google else "iteration_key"
    argument = "pageToken" if google else "iteration_key"
    params = {**params, "maxResults" if google else "limit": PAGE_SIZE}
    seen = set()
    count = 0
    total = None
    for _ in range(MAX_PAGES):
        page = await request(url, params=params.copy(), body=body)
        if observe_page:
            observe_page(page)
        _complete(page)
        items = _items(page)
        count += len(items)
        # CalDAV has no pages. Its complete reply still has the overall limit.
        if (len(items) > PAGE_SIZE and not page.get("unpaged")) or count > MAX_ITEMS:
            raise Problem("partial")
        if "total" in page:
            if type(page["total"]) is not int or total not in (None, page["total"]):
                raise Problem("partial")
            total = page["total"]
        token = page.get(cursor)
        if token is None:
            if page.get("has_more") or page.get("nextPageToken") or page.get("iteration_key"):
                raise Problem("partial")
            if total is not None and total != count:
                raise Problem("partial")
            yield page, items, True
            return
        # Even an empty page can point to more results.
        if _id(token) in seen:
            raise Problem("partial")
        seen.add(token)
        params[argument] = token
        yield page, items, False
    raise Problem("partial")


async def calendars(request, google, selected=None, observe=None, names=None, primary=None):
    """Read the whole list, returning only the selected calendars when supplied."""
    if isinstance(selected, str):
        selected = {selected}
    url = GOOGLE + "/users/me/calendarList" if google else YANDEX + "/user-calendars"
    result = []
    primaries = []
    params = {"showHidden": "true", "showDeleted": "true"} if google else {}

    def observe_roles(page):
        # A malformed sibling, cursor or page must not hide a revocation.
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            return
        for item in page["items"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                role = "none" if item.get("deleted") else item.get("accessRole")
                observe(item["id"], role or "none")

    async for _, items, _ in _pages(
        request, google, url, params, observe_page=observe_roles if google and observe else None
    ):
        for item in items:
            cid = _id(item["id" if google else "calendar_id"])
            if item.get("deleted"):
                continue
            # Check uniqueness across the complete list, including unselected pages.
            if google and item.get("primary", False) is not False:
                primaries.append(cid if item["primary"] is True else None)
            name = (item.get("summaryOverride") or item.get("summary")) if google else item.get("name")
            if names is not None:
                names[cid] = name if isinstance(name, str) and name.strip() else ""
            if selected is not None and cid not in selected:
                continue
            if google:
                role = _id(item["accessRole"])
                if role not in (*GOOGLE_EVENT_ROLES, "freeBusyReader", "none"):
                    raise Problem("denied")
                create = edit = role in GOOGLE_WRITERS
            else:
                role = _id(item.get("relation_type"))
                user_calendar = item.get("type") == "USER"
                caps = item.get("capabilities") or {}
                create = user_calendar and caps.get("can_create_events") is True
                edit = user_calendar and caps.get("can_edit_events") is True
            result.append(CalendarInfo(cid, name or cid, role, create, edit))
    if len(primaries) == 1:
        if primary is not None and primaries[0] is not None:
            primary.append(primaries[0])
        return [replace(info, primary=info.id == primaries[0]) for info in result]
    return result


def _timestamp(value):
    parsed = provider_datetime(value)
    if parsed.utcoffset() is None:
        raise Problem("partial")
    return instant(parsed)


def _original(item, google, tz):
    if google:
        original = item.get("originalStartTime")
        return instance(gdate(original, tz)) if original is not None else None

    original = item.get("recurrence_id")
    if original is None:
        if item.get("repetition") is not None:
            # A series definition cannot tell us which occurrences block this range.
            raise Problem("partial")
        return None
    if "T" not in _id(original).upper():
        return instance(ydate({"date": original}, tz))
    # A moved occurrence can have a different zone. A floating ID identifies
    # the occurrence but cannot establish an instant for cross-provider merging.
    parsed = provider_datetime(original)
    if parsed.tzinfo is None:
        return original
    return instance(parsed)


def source_instance(row):
    """Use the exact provider key for selection, replacement and verification."""
    return row["recurrence_id"] if row["provider"] == "yandex" else row["instance"]


def _bounds(item, google, tz):
    """Use the same half-open boundaries for events and Yandex busy records."""
    parse = gdate if google else ydate
    start, end = parse(item.get("start"), tz), parse(item.get("end"), tz)
    if (
        type(start) is not type(end)
        or instant(local(start, tz)) >= instant(local(end, tz))
    ):
        raise Problem("partial")
    return start, end


def google_obscured(item, role):
    visibility = item.get("visibility", "default")
    if role not in GOOGLE_EVENT_ROLES or visibility not in (
        "default", "public", "private", "confidential"
    ):
        return True
    return role in ("reader", "writerWithoutPrivateAccess") and visibility not in (
        "public", "default"
    )


def _event(item, google, ref, tz, role):
    """Map an expanded instance, retaining the provider's own identity and ACL."""
    eid = _id(item.get("id" if google else "event_id"))
    start, end = _bounds(item, google, tz)
    original = _original(item, google, tz)
    if google:
        declined = any(
            a.get("self") is True and a.get("responseStatus") == "declined"
            for a in item.get("attendees", [])
        )
        series = item.get("recurringEventId")
        transparent = item.get("transparency") == "transparent"
        visibility = item.get("visibility")
    else:
        links = _items(item, "calendars")
        if ref.calendar not in {_id(link.get("calendar_id")) for link in links}:
            raise Problem("partial")
        role = item.get("relation_type")
        # Yandex filters these on the request. The event relation is not an RSVP.
        declined = transparent = None
        series = eid if original is not None else None
        visibility = (item.get("rules") or {}).get("visibility")
    uid = item.get("iCalUID" if google else "ical_uid")
    updated = item.get("updated" if google else "updated_at")
    title = item.get("summary") or ""
    if not isinstance(title, str):
        raise Problem("partial")
    obscured = google_obscured(item, role) if google else (
        visibility in ("PRIVATE", "CONFIDENTIAL") and role not in YANDEX_PARTICIPANT_ROLES
    )
    return {
        "provider": "google" if google else "yandex",
        "account": ref.account,
        "calendar": ref.calendar,
        "id": eid,
        "uid": _id(uid) if uid else None,
        "instance": original,
        "recurrence_id": None if google else item.get("recurrence_id"),
        "invitation": (
            any(a.get("self") is True and a.get("responseStatus") == "needsAction"
                for a in item.get("attendees", []))
            if google else role == "ATTENDEE"
        ),
        "recurring": bool(series) or original is not None,
        "series_id": series,
        "organizer": None if obscured else item.get("organizer"),
        "access": role,
        "visibility": visibility,
        "title": "" if obscured else title,
        "start": start,
        "end": end,
        "sequence": int(item.get("sequence") or 0),
        "updated": _timestamp(updated).isoformat() if updated else "",
        "declined": declined,
        "transparent": transparent,
    }


def _apply(rows, seen, cancelled, item, google, ref, tz, role, start, end):
    _complete(item)
    # Google sends sparse cancellations. Yandex replaces the whole range,
    # so an occurrence removed from the next complete read disappears.
    if google and (
        str(item.get("status")).lower() in ("cancelled", "canceled")
        or item.get("cancelled") is True or item.get("is_cancelled") is True
        or item.get("deleted") is True
    ):
        for field in ("start", "end", "originalStartTime"):
            if field in item:
                gdate(item[field], tz)
        cancelled.add(_id(item["id"]))
        return
    row = _event(item, google, ref, tz, role)
    key = row["id"] if google else (row["id"], source_instance(row))
    a, b = instant(local(row["start"], tz)), instant(local(row["end"], tz))
    # Same-zone datetime equality ignores fold. Compare UTC bounds as well,
    # including for records that moved outside the requested range.
    record = (row, a, b)
    if not google:
        # Conversion to the display zone can hide conflicting endpoint zones.
        record += (item["start"], item["end"])
    if seen.setdefault(key, record) != record:
        raise Problem("partial")
    rows.pop(key, None)
    if b > start and a < end:
        rows[key] = row


async def events(
    request, google, ref, start, end, tz, previous=None, *, opaque_only=False,
):
    """Commit a sync cursor and all changes together, only after the final page."""
    checked = datetime.now(UTC)
    start, end = instant(start), instant(end)
    bounds = {"from": start.isoformat(), "to": end.isoformat()}
    delta = google and previous and previous.sync_token
    if google:
        if ref.calendar in (".", ".."):
            raise Problem("denied")
        url = GOOGLE + "/calendars/" + quote(ref.calendar, safe="") + "/events"
        params = {"singleEvents": "true", "showDeleted": "true", "timeZone": str(tz)}
        if delta:
            params["syncToken"] = delta
        else:
            # Google ignores fractional seconds. Round outwards and filter locally.
            upper = end + timedelta(seconds=1) if end.microsecond else end
            params.update(
                timeMin=start.replace(microsecond=0).isoformat(),
                timeMax=upper.replace(microsecond=0).isoformat(),
            )
    else:
        url = YANDEX + "/events"
        params = {
            **bounds, "calendar_ids": ref.calendar, "time_zone": str(tz),
            "opacity": "OPAQUE_ONLY" if opaque_only else "ALL",
            "include_declined_events": "false" if opaque_only else "true",
        }

    rows = previous.rows.copy() if delta else {}
    seen = {}  # A delta may replace an older snapshot, but must agree across pages.
    token = None
    cancelled = set()
    roles = set()
    try:
        async for page, items, final in _pages(request, google, url, params):
            if google and ("timeMin" in page or "timeMax" in page):
                _coverage(page, start, end, "timeMin", "timeMax")
            if not google and ("from" in page or "to" in page):
                _coverage(page, start, end, "from", "to")
            role = page.get("accessRole")
            if google:
                if role not in GOOGLE_EVENT_ROLES:
                    raise Problem("denied")
                roles.add(role)
                if len(roles) > 1:
                    # Do not combine pages from different access levels.
                    raise Problem("partial")
            if delta and any(row["access"] != role for row in rows.values()):
                # Existing titles may now be private. Fetch the new projection.
                raise Problem("reset_sync")
            for item in items:
                _apply(rows, seen, cancelled, item, google, ref, tz, role, start, end)
            if len(rows) > MAX_ITEMS:
                raise Problem("partial")
            if google and final and "nextSyncToken" in page:
                token = _id(page["nextSyncToken"])
    except Problem as err:
        if delta and str(err) == "reset_sync":
            return await events(request, google, ref, start, end, tz)
        raise
    # A sparse cancellation can precede an older copy on a different page.
    # A cancelled Google master removes all of its expanded occurrences.
    if cancelled:
        rows = {
            key: row for key, row in rows.items()
            if key not in cancelled and not (google and row["series_id"] in cancelled)
        }
    return Snapshot(rows, token, checked)


def _coverage(data, start, end, first, last):
    if _timestamp(data.get(first)) > start or _timestamp(data.get(last)) < end:
        raise Problem("partial")


def _interval(item, first, last):
    _complete(item)
    a, b = _timestamp(item[first]), _timestamp(item[last])
    if a >= b:
        raise Problem("partial")
    return a, b


@dataclass(frozen=True)
class Occurrence:
    """Exclude only this verified source at its exact previous interval."""

    ref: CalendarRef
    event_id: str
    instance: str | None
    start: datetime
    end: datetime


async def busy(request, google, email, start, end, replacing=None):
    """A successful, complete response for exactly one person. No event titles."""
    if google:
        start, end = instant(start), instant(end)
        body = {
            "timeMin": start.isoformat(), "timeMax": end.isoformat(),
            "items": [{"id": email}],
        }
        page = await request(GOOGLE + "/freeBusy", body=body)
        _complete(page)
        _coverage(page, start, end, "timeMin", "timeMax")
        if page.get("groups") or page.get("nextPageToken") or page.get("has_more"):
            raise Problem("partial")
        result = page["calendars"][email]
        errors = result.get("errors")
        if errors and all(
            isinstance(e, dict) and e.get("reason") in REFUSAL_REASONS for e in errors
        ):
            # Only this person's entry was refused, and nothing else went wrong.
            raise Problem("hidden")
        _complete(result)
        if result.get("nextPageToken") or result.get("has_more"):
            raise Problem("partial")
        if "timeMin" in result or "timeMax" in result:
            _coverage(result, start, end, "timeMin", "timeMax")
        return [_interval(item, "start", "end") for item in _items(result, "busy")]

    # Keep the request's local dates for floating all-day intervals across DST.
    tz = start.tzinfo
    body = {
        "user_email": email,
        "from": start.isoformat(),
        "to": end.astimezone(tz).isoformat(),
    }
    start, end = instant(start), instant(end)
    intervals = []
    seen = {}
    async for page, items, _ in _pages(
        request, False, YANDEX + "/free-busy/users/search", {}, body
    ):
        if page.get("user_email", email) != email:
            raise Problem("partial")
        if "from" in page or "to" in page:
            _coverage(page, start, end, "from", "to")
        for item in items:
            if item.get("user_email", email) != email:
                raise Problem("partial")
            _complete(item)
            event_id = _id(item.get("event_id"))
            first, last = _bounds(item, False, tz)
            _original(item, False, tz)
            original = item.get("recurrence_id")
            bounds = (item["start"], item["end"])
            if seen.setdefault((event_id, original), bounds) != bounds:
                raise Problem("partial")
            a, b = instant(local(first, tz)), instant(local(last, tz))
            if b <= start or a >= end:
                raise Problem("partial")
            if replacing and Occurrence(replacing.ref, event_id, original, a, b) == replacing:
                continue
            intervals.append((a, b))
    return intervals
