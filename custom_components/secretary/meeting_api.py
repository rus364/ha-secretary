"""Calendar wire contracts for a single reviewed event or occurrence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import json
import re
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import calendar_api as api
from .bounded import read_json
from .planner import Problem, address, instant, provider_datetime, ydate
from .providers import digest

RESPONSES = {"accept": "accepted", "decline": "declined", "tentative": "tentative"}
ACTIONS = ("create", "reschedule", "cancel", *RESPONSES)


def identifier(value):
    value = api._id(value)
    if len(value) > 1024 or not value.isprintable() or value in (".", ".."):
        raise Problem("invalid_meeting")
    return value


def zone(name):
    try:
        return ZoneInfo(name)
    except (ValueError, KeyError, TypeError):
        raise Problem("bad_interval") from None


def resource(google, event_id, original):
    """Google has unique instance IDs. Yandex reuses the series ID."""
    identifier(event_id)
    if google:
        return event_id
    return json.dumps([event_id, original], separators=(",", ":"), ensure_ascii=False)


def event_id(p):
    if p.provider == "google":
        return identifier(p.resource)
    value = json.loads(p.resource)
    if (
        not isinstance(value, list) or len(value) != 2
        or resource(False, value[0], p.meeting.original) != p.resource
    ):
        raise Problem("invalid_meeting")
    return identifier(value[0])


def endpoint(google, calendar, eid="", original="", suffix=""):
    if google:
        if calendar.lower() == "primary":
            raise Problem("choose_calendar")
        path = api.GOOGLE + "/calendars/" + quote(identifier(calendar), safe="") + "/events"
    else:
        path = api.YANDEX + "/events"
    if eid:
        path += "/" + quote(identifier(eid), safe="")
    params = {}
    if original and not google:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}", original):
            raise Problem("invalid_meeting")
        provider_datetime(original)
        params["recurrence_id"] = original
    return path + suffix, params


async def request(session, provider, token, method, url, params, *, body=None, etag=None):
    """Never follow redirects or release a provider error, email or URL."""
    google = provider == "google"
    headers = {"Authorization": ("Bearer " if google else "OAuth ") + token}
    if etag is not None:
        headers["If-Match"] = etag
    expected = 204 if method == "DELETE" else 201 if not google and method == "POST" else 200
    # aiohttp can internally retry an idempotent DELETE on a broken connection.
    # Even a cancellation can notify people, so guard the actual transport call.
    sent = False

    async def once(req, handler):
        nonlocal sent
        if sent:
            raise Problem("unavailable")
        sent = True
        return await handler(req)

    options = {"middlewares": (once,)} if method == "DELETE" else {}
    try:
        async with session.request(
            method, url, headers=headers, params=params, json=body,
            allow_redirects=False, timeout=12, **options,
        ) as response:
            if response.status == 412:
                raise Problem("stale")
            if response.status in (401, 403):
                raise Problem("denied")
            if response.status in (404, 410):
                raise Problem("missing_event")
            if response.status == 429:
                raise Problem("rate_limited")
            if response.status != expected:
                raise Problem("unavailable")
            if expected == 204:
                return None
            row = await read_json(response)
            api._complete(row)
            return row
    except Problem:
        raise
    except Exception:
        raise Problem("unavailable") from None


@dataclass(frozen=True, repr=False)
class Event:
    event_id: str
    original: str
    revision: str
    etag: str | None
    title: str
    location: str
    organizer: str
    host: bool
    attendees: tuple[str, ...]
    self_email: str
    decision: str
    start: datetime
    end: datetime
    time_zone: str
    instance: str | None


def _email(row):
    return address(row.get("email") if isinstance(row, dict) else row)


def _google(row, role):
    if (
        row.get("status") not in ("confirmed", "tentative")
        or row.get("eventType", "default") != "default"
        or row.get("locked") or row.get("attendeesOmitted") or row.get("privateCopy")
        or row.get("recurrence") is not None
        or (role == "writerWithoutPrivateAccess" and
            row.get("visibility", "default") not in ("public", "default"))
    ):
        raise Problem("denied")
    etag = identifier(row.get("etag"))
    if not re.fullmatch(r'"[^"\\,\s]+"', etag):
        raise Problem("partial")
    host = row["organizer"].get("self") is True
    guests = api._items(row, "attendees") if "attendees" in row else []
    mine = [a for a in guests if a.get("self") is True]
    if len(mine) > 1 or (not host and (not mine or row.get("guestsCanSeeOtherGuests") is False)):
        raise Problem("denied")
    if any(a.get("additionalGuests") for a in guests):
        raise Problem("partial")
    return etag, host, guests, mine[0] if mine else {}


async def _yandex(get, url, params, row, calendar):
    links = api._items(row, "calendars")
    if sum(link.get("calendar_id") == calendar for link in links) != 1:
        raise Problem("denied")
    relation = row.get("relation_type")
    if relation not in ("ORGANIZER", "ATTENDEE"):
        raise Problem("denied")
    guests = []
    async for _, items, _ in api._pages(get, False, url + "/participants", params):
        for item in items:
            api._complete(item)
            if item.get("participation_type") == "ORGANIZER":
                if _email(item) != _email(row["organizer"]):
                    raise Problem("partial")
            elif item.get("participation_type") != "ATTENDEE":
                raise Problem("partial")
            guests.append(item)
    guests.sort(key=_email)
    mine = {}
    if relation == "ATTENDEE":
        mine = await get(url + "/participants/me", params=params)
        if mine.get("participation_type") != "ATTENDEE":
            raise Problem("denied")
        matches = [a for a in guests if _email(a) == _email(mine)]
        if len(matches) != 1 or matches[0].get("decision") != mine.get("decision"):
            raise Problem("partial")
    return None, relation == "ORGANIZER", guests, mine


async def read_event(get, google, ref, eid, original, role):
    """Read the precise provider item and all participant pages before hashing it."""
    url, params = endpoint(google, ref.calendar, identifier(eid), original)
    row = await get(url, params=params)
    if (
        row.get("id" if google else "event_id") != eid
        or row.get("cancelled") or row.get("deleted") or row.get("is_cancelled")
        or str(row.get("status")).lower() in ("cancelled", "canceled")
    ):
        raise Problem("stale")
    instance = api._original(row, google, UTC)
    if google:
        series = row.get("recurringEventId")
        if (
            bool(series) != bool(instance) or series == eid
            or (instance or "") != original
        ):
            raise Problem("invalid_meeting")
        etag, host, guests, mine = _google(row, role)
    else:
        if (row.get("recurrence_id") or "") != original:
            raise Problem("invalid_meeting")
        etag, host, guests, mine = await _yandex(get, url, params, row, ref.calendar)
    organizer = _email(row["organizer"])
    if google and host and organizer != ref.calendar.lower():
        raise Problem("denied")
    emails = [_email(a) for a in guests]
    if len(set(emails)) != len(emails):
        raise Problem("partial")
    decision = mine.get("responseStatus" if google else "decision", "")
    if not host and (not isinstance(decision, str) or not decision):
        raise Problem("partial")
    key = "timeZone" if google else "time_zone"
    name = row["start"].get(key) or ("UTC" if google else None)
    tz = zone(name)
    start, end = api._bounds(row, google, tz)
    if (
        not isinstance(start, datetime) or row["end"].get(key, name) != name
        or not isinstance(row.get("summary"), str) or not row["summary"].strip()
        or not isinstance(row.get("location", ""), str)
    ):
        raise Problem("invalid_meeting")
    revision = digest(json.dumps([row, guests, mine], sort_keys=True))
    return Event(
        eid, original, revision, etag, row["summary"], row.get("location", ""),
        organizer, host, tuple(sorted(set(emails) - {organizer})),
        _email(mine) if mine and not host else "", decision.lower(),
        start, end, name, instance,
    )


def times(google, start, end, time_zone):
    def encode(value):
        if google:
            return {"dateTime": value.isoformat(), "timeZone": time_zone}
        raw = {"date_time": value.replace(tzinfo=None).isoformat(), "time_zone": time_zone}
        if instant(ydate(raw, UTC)) != instant(value):
            raise Problem("bad_interval")
        return raw

    return {"start": encode(start), "end": encode(end)}


def insert_id(key):
    # Hex digits are a subset of Google's base32hex alphabet.
    return digest("secretary-meeting-" + key)


def mutation(p, key, before):
    google = p.provider == "google"
    suffix = "/participants/me" if not google and p.action in RESPONSES else ""
    url, params = endpoint(
        google, p.destination, before.event_id if before else "", p.meeting.original, suffix
    )
    if google:
        params["sendUpdates"] = "all"
    if p.action == "cancel":
        return "DELETE", url, params, None
    if p.action in RESPONSES:
        decision = RESPONSES[p.action]
        body = {
            "attendeesOmitted": True,
            "attendees": [{"email": p.meeting.responding_as, "responseStatus": decision}],
        } if google else {"decision": decision.upper()}
        return "PATCH", url, params, body
    body = times(google, provider_datetime(p.start), provider_datetime(p.end), p.time_zone)
    if p.action == "reschedule":
        return "PATCH", url, params, body
    if p.action != "create":
        raise Problem("invalid_meeting")
    body.update(summary=p.title, location=p.content)
    if google:
        body.update(id=insert_id(key), attendees=[{"email": e} for e in p.attendees])
    else:
        body.update(calendar_id=p.destination, participants=[
            {"participation_type": "ATTENDEE", "email": e} for e in p.attendees
        ])
    return "POST", url, params, body
