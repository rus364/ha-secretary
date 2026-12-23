"""Yandex CalDAV, translated to the Calendar API records that calendar_api validates.

The API needs a paid plan. CalDAV is free, so personal accounts use this route. Grants,
revision checks, receipts and readback stay in the shared callers.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from zoneinfo import ZoneInfo

from aiohttp import BasicAuth, ClientTimeout
from defusedxml.ElementTree import fromstring
from icalendar import Calendar, Event, vCalAddress
from recurring_ical_events import of

from .bounded import read_bytes
from .calendar_api import YANDEX
from .planner import Problem, address, instant, provider_datetime

SERVER = "https://caldav.yandex.ru"
DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"
NAMESPACES = 'xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
# Every resource repeats the zone's full history, so allow more than other replies.
LIMIT = 8 * 1024 * 1024
DAY = timedelta(days=1)
# One mailbox answers on all of these domains, and treats dots and hyphens alike.
DOMAINS = {f"yandex.{zone}" for zone in ("ru", "com", "by", "kz", "ua", "uz")} | {"ya.ru"}
TIMES = {"DTSTART", "DTEND", "DURATION", "RRULE", "RDATE", "EXDATE", "RECURRENCE-ID"}
# An update rewrites or adds these. Every other property comes back as it was sent.
SERVER_OWNED = ("DTSTAMP", "CREATED", "LAST-MODIFIED", "SEQUENCE", "ORGANIZER", "URL")
FREQUENCIES = {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}


async def _unguarded():
    """Direct callers without an approval, such as checks against a test account."""


def _mailbox(email):
    local, _, domain = address(email).partition("@")
    return (local.replace(".", "-"), "yandex") if domain in DOMAINS else (local, domain)


def _email(value):
    text = str(value or "")
    if text[:7].lower() != "mailto:":
        return None
    try:
        address(text[7:])
    except Problem:
        return None
    return text[7:]


def _parse(text):
    """Yandex names IANA zones, so drop its historical definitions of them."""
    text = re.sub(r"BEGIN:VTIMEZONE.*?END:VTIMEZONE\r?\n", "", text, flags=re.DOTALL)
    try:
        calendar = Calendar.from_ical(text)
        events = calendar.walk("VEVENT")
    except (ValueError, KeyError, IndexError):
        raise Problem("partial") from None
    for event in events:
        # The library skips values it cannot read. Never guess around a missing time.
        if any(str(name).upper() in TIMES for name, _ in event.errors) or "DTSTART" not in event:
            raise Problem("partial")
        rules = event.get("RRULE", [])
        for rule in rules if isinstance(rules, list) else [rules]:
            if not {str(f).upper() for f in rule.get("FREQ", [""])} <= FREQUENCIES:
                raise Problem("partial")
    return calendar


def _series(calendar):
    events = calendar.walk("VEVENT")
    masters = [event for event in events if "RECURRENCE-ID" not in event]
    if len(masters) > 1:
        raise Problem("partial")
    master = masters[0] if masters else None
    recurring = len(events) > len(masters) or (
        master is not None and ("RRULE" in master or "RDATE" in master)
    )
    return master, [event for event in events if "RECURRENCE-ID" in event], recurring


def _exclusions(calendar):
    """List every excluded or added date of a series, including repeated ones."""
    found = []
    for event in calendar.walk("VEVENT"):
        for name in ("EXDATE", "RDATE"):
            rows = event.get(name, [])
            for row in rows if isinstance(rows, list) else [rows]:
                found += [(name, repr(item.dt)) for item in row.dts]
    return found


def _editable(calendar):
    """Refuse a series that Yandex would damage.

    An update adds a new exclusion twice, keeps a single one and removes a repeated
    one, which brings a cancelled occurrence back. Other clients can leave such pairs.
    A change to "this and future" events also cannot be split for one occurrence.
    """
    found = _exclusions(calendar)
    if len(found) != len(set(found)) or any(
        "RANGE" in event["RECURRENCE-ID"].params for event in _series(calendar)[1]
    ):
        raise Problem("invalid_meeting")


@dataclass(frozen=True, repr=False)
class CalDAV:
    """One authorized call for one account and calendar. Never keep an instance."""

    session: Any
    user: str
    password: str
    calendar: str | None
    tz: ZoneInfo

    # Transport

    @property
    def _home(self):
        return f"/calendars/{self.user}/"

    def _path(self, eid=None):
        path = self._home + (self.calendar + "/" if self.calendar else "")
        return quote(path, safe="/@") + (quote(eid, safe="@") + ".ics" if eid else "")

    def _segment(self, href, parent):
        """Accept only a direct child of a known collection on this server."""
        try:
            parts = urlsplit(href or "")
        except ValueError:
            raise Problem("partial") from None
        path = unquote(parts.path)
        if parts.netloc not in ("", "caldav.yandex.ru") or (
            path[:len(parent)].casefold() != parent.casefold()
        ):
            raise Problem("partial")
        name = path[len(parent):].removesuffix("/")
        if "/" in name or not name.isprintable():
            raise Problem("partial")
        return name

    async def _send(self, method, path, body=None, *, headers=None, limit=LIMIT):
        # aiohttp can repeat PUT and DELETE on a dropped connection. A repeated
        # write can notify guests twice, so allow just one actual call.
        sent = False

        async def once(request, handler):
            nonlocal sent
            if sent:
                raise Problem("unavailable")
            sent = True
            return await handler(request)

        options = {"middlewares": (once,)} if method in ("PUT", "DELETE") else {}
        failure = "unavailable"
        try:
            async with self.session.request(
                method, SERVER + path, data=body.encode() if body else None,
                headers=headers or {},
                auth=BasicAuth(self.user, self.password, encoding="utf-8"),
                allow_redirects=False, timeout=ClientTimeout(total=15), **options,
            ) as response:
                if response.status in (200, 201, 204, 207):
                    text = (await read_bytes(response, limit)).decode()
                    return text, response.headers.get("ETag")
                failure = {
                    401: "denied", 403: "denied", 404: "missing_event", 410: "missing_event",
                    412: "precondition_failed", 429: "rate_limited",
                }.get(response.status, "unavailable")
        except asyncio.CancelledError:
            raise
        except Problem as err:
            failure = str(err)
        except Exception:
            # Client errors can contain the address and request data.
            pass
        raise Problem(failure)

    async def _xml(self, method, path, body, root, *, depth=None, content="application/xml"):
        headers = {"Content-Type": content + "; charset=utf-8"}
        if depth is not None:
            headers["Depth"] = depth
        text, _ = await self._send(method, path, body, headers=headers)
        try:
            xml = fromstring(text, forbid_dtd=True)
        except Exception:
            raise Problem("partial") from None
        if xml.tag != root:
            raise Problem("partial")
        return xml

    async def _collection(self, method, path, body, depth="1"):
        try:
            xml = await self._xml(method, path, body, DAV + "multistatus", depth=depth)
        except Problem as err:
            # A missing collection is a lost calendar, not a cancelled event.
            raise Problem("denied" if str(err) == "missing_event" else str(err)) from None
        for item in xml.findall(DAV + "response"):
            if item.find(DAV + "status") is not None:
                raise Problem("partial")
            yield item

    # Calendar API operations

    async def __call__(
        self, url, params=None, body=None, *, method=None, etag=None, uid=None,
        guard=_unguarded,
    ):
        params = params or {}
        parts = [unquote(part) for part in url.removeprefix(YANDEX + "/").split("/")]
        method = method or ("GET" if body is None else "POST")
        original = params.get("recurrence_id", "")
        match method, parts:
            case "GET", ["user-calendars"]:
                return await self._calendars()
            case "POST", ["free-busy", "users", "search"]:
                return await self._busy(body)
            case "GET", ["events"]:
                return await self._events(params)
            case "POST", ["events"]:
                return await self._create(body, uid, guard)
            case "GET", ["events", eid]:
                calendar, version = await self._load(eid)
                event, recurring = await asyncio.to_thread(self._select, calendar, original)
                _editable(calendar)
                row = await self._claim([self._row(event, eid, version, recurring)])
                row = row[0]
                # A whole series is not one meeting. The caller refuses it.
                return {**row, "repetition": {}} if recurring and not original else row
            case "GET", ["events", eid, "participants", *me]:
                calendar, _ = await self._load(eid)
                event, _ = await asyncio.to_thread(self._select, calendar, original)
                people = self._participants(event)
                if not me:
                    return {"items": people, "unpaged": True}
                mine = [p for p in people if _mailbox(p["email"]) == _mailbox(self.user)]
                if len(mine) != 1:
                    raise Problem("denied")
                return mine[0]
            case ("PATCH" | "DELETE"), ["events", eid, *_]:
                return await self._change(method, eid, original, body, etag, guard)
        raise Problem("unsupported")

    async def _calendars(self):
        items = []
        async for item in self._collection(
            "PROPFIND", quote(self._home, safe="/@"),
            f"<propfind {NAMESPACES}><prop><resourcetype/><displayname/><owner/>"
            "<current-user-privilege-set/><c:supported-calendar-component-set/></prop></propfind>",
        ):
            props = {}
            for found in item.findall(DAV + "propstat"):
                if (found.findtext(DAV + "status") or "").split()[1:2] == ["200"]:
                    props.update({prop.tag: prop for prop in found.find(DAV + "prop")})
            kind = props.get(DAV + "resourcetype")
            if kind is None or kind.find(CAL + "calendar") is None:
                continue
            components = props.get(CAL + "supported-calendar-component-set")
            if components is not None and "VEVENT" not in [c.get("name") for c in components]:
                continue
            owner = props.get(DAV + "owner")
            href = unquote(owner.findtext(DAV + "href") or "") if owner is not None else ""
            privileges = props.get(DAV + "current-user-privilege-set")
            write = privileges is not None and any(
                privileges.find(f".//{DAV}{name}") is not None for name in ("write", "all")
            )
            name = props.get(DAV + "displayname")
            items.append({
                "calendar_id": self._segment(item.findtext(DAV + "href"), self._home),
                "name": (name.text or "").strip() if name is not None else "",
                "relation_type": (
                    "OWNER" if href.casefold() == f"/principals/users/{self.user}/".casefold()
                    else "SHARED"
                ),
                "type": "USER",
                "capabilities": {"can_create_events": write, "can_edit_events": write},
            })
        return {"items": items, "unpaged": True}

    async def _events(self, params):
        start, end = (instant(provider_datetime(params[key])) for key in ("from", "to"))
        # The server places floating dates in its own zone. Widen the query and let
        # the caller apply the exact range.
        start, end = start - DAY, end + DAY
        bounds = 'start="{:%Y%m%dT%H%M%SZ}" end="{:%Y%m%dT%H%M%SZ}"'.format(start, end)
        found = []
        async for item in self._collection(
            "REPORT", self._path(),
            f"<c:calendar-query {NAMESPACES}><prop><getetag/><c:calendar-data/></prop>"
            '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f"<c:time-range {bounds}/></c:comp-filter></c:comp-filter></c:filter>"
            "</c:calendar-query>",
        ):
            href = self._segment(item.findtext(DAV + "href"), self._home + self.calendar + "/")
            data = item.findtext(f".//{CAL}calendar-data")
            if not href.endswith(".ics") or not data:
                raise Problem("partial")
            found.append((href.removesuffix(".ics"), item.findtext(f".//{DAV}getetag"), data))
        available = params.get("opacity") == "OPAQUE_ONLY"
        items = await asyncio.to_thread(self._expand, found, start, end, available)
        return {"items": await self._claim(items), "unpaged": True}

    async def _claim(self, rows):
        """An event without participants belongs to the owner of its calendar."""
        solo = [row for row in rows if row["relation_type"] is None]
        if solo:
            own = any(
                c["calendar_id"] == self.calendar and c["relation_type"] == "OWNER"
                for c in (await self._calendars())["items"]
            )
            for row in solo:
                row["relation_type"] = "ORGANIZER" if own else "NONE"
                row["organizer"] = {"email": self.user} if own else None
        return rows

    def _expand(self, found, start, end, available):
        """Yandex returns whole series. Repeat rules can be slow, so use a worker thread."""
        items = []
        for eid, etag, data in found:
            calendar = _parse(data)
            _, _, recurring = _series(calendar)
            events = self._occurrences(calendar, start, end) if recurring else (
                calendar.walk("VEVENT")
            )
            for event in events:
                if str(event.get("STATUS", "")).upper() == "CANCELLED":
                    continue
                if available and (
                    str(event.get("TRANSP", "")).upper() == "TRANSPARENT"
                    or any(
                        p["decision"] == "DECLINED" and _mailbox(p["email"]) == _mailbox(self.user)
                        for p in self._participants(event)
                    )
                ):
                    continue
                first, last = self._times(event)
                # A reminder without a duration takes no time. Compare instants, because
                # an hour that a clock change repeats has equal wall times at both ends.
                if self._key(first) != self._key(last):
                    items.append(self._row(event, eid, etag, recurring))
        return items

    @staticmethod
    def _occurrences(calendar, start, end):
        try:
            return of(calendar).between(start, end)
        except Exception:
            # Third-party rules can fail in many ways. An incomplete series is not free time.
            raise Problem("partial") from None

    async def _load(self, eid):
        text, etag = await self._send("GET", self._path(eid))
        if not etag:
            raise Problem("partial")
        return await asyncio.to_thread(_parse, text), etag

    def _select(self, calendar, original):
        """Return the event or one generated occurrence, still detached from the series."""
        master, overrides, recurring = _series(calendar)
        if not original:
            if master is None:
                raise Problem("missing_event")
            return master, recurring
        for event in overrides:
            if self._key(event["RECURRENCE-ID"].dt) == original:
                return event, True
        if master is not None and recurring:
            if "T" in original:
                start = provider_datetime(original)
                end = start + timedelta(seconds=1)
            else:
                start = date.fromisoformat(original)
                end = start + DAY
            for event in self._occurrences(calendar, start, end):
                if self._key(event["RECURRENCE-ID"].dt) == original:
                    return event, True
        raise Problem("missing_event")

    def _aware(self, value):
        if not isinstance(value, datetime):
            return value
        zone = value.tzinfo or self.tz
        # A round trip moves a nonexistent wall time to the instant it stands for.
        return value.replace(tzinfo=zone).astimezone(UTC).astimezone(zone)

    def _key(self, value):
        value = self._aware(value)
        return (value.astimezone(UTC) if isinstance(value, datetime) else value).isoformat()

    def _times(self, event):
        start = event["DTSTART"]
        end = event.get("DTEND")
        for value in (start, end):
            if (
                value is not None and "TZID" in value.params
                and isinstance(value.dt, datetime) and value.dt.tzinfo is None
            ):
                # An unknown zone is not a floating time.
                raise Problem("partial")
        first = self._aware(start.dt)
        if end is not None:
            return first, self._aware(end.dt)
        if "DURATION" in event:
            length = event["DURATION"].dt
            if isinstance(first, datetime):
                # Yandex replaces DURATION with DTEND, also in lists, so this is a fallback.
                # Like Yandex, it counts PT24H as a calendar day. Shorter parts are elapsed.
                last = self._aware(first + timedelta(days=length.days))
                last = last.astimezone(UTC) + timedelta(seconds=length.seconds)
                return first, last.astimezone(first.tzinfo)
            return first, first + length
        return first, first if isinstance(first, datetime) else first + DAY

    def _participants(self, event):
        organizer = _email(event.get("ORGANIZER"))
        people = []
        if organizer:
            people.append({"participation_type": "ORGANIZER", "email": organizer, "decision": ""})
        rows = event.get("ATTENDEE", [])
        for row in rows if isinstance(rows, list) else [rows]:
            email = _email(row)
            if email is None:
                raise Problem("partial")
            if organizer and address(email) == address(organizer):
                continue
            people.append({
                "participation_type": "ATTENDEE", "email": email,
                "decision": str(row.params.get("PARTSTAT", "NEEDS-ACTION")).upper(),
            })
        return people

    def _row(self, event, eid, etag, recurring):
        def edge(value):
            if not isinstance(value, datetime):
                return {"date": value.isoformat()}
            return {
                "date_time": value.isoformat(),
                "time_zone": getattr(value.tzinfo, "key", None) or "UTC",
            }

        people = self._participants(event)
        me = _mailbox(self.user)
        organizer = _email(event.get("ORGANIZER"))
        if "ORGANIZER" not in event and not people:
            relation = None  # _claim() looks up the calendar's owner.
        elif organizer and _mailbox(organizer) == me:
            relation = "ORGANIZER"
        elif any(_mailbox(p["email"]) == me for p in people):
            relation = "ATTENDEE"
        else:
            relation = "NONE"
        start, end = map(edge, self._times(event))
        updated = event.get("LAST-MODIFIED")
        return {
            "event_id": eid,
            "etag": etag,
            "ical_uid": str(event.get("UID", "")).strip() or None,
            "recurrence_id": self._key(event["RECURRENCE-ID"].dt) if (
                recurring and "RECURRENCE-ID" in event
            ) else None,
            "summary": str(event.get("SUMMARY", "")),
            "location": str(event.get("LOCATION", "")),
            "start": start,
            "end": end,
            "sequence": int(event.get("SEQUENCE", 0)),
            "updated_at": self._key(updated.dt) if updated is not None else None,
            "status": str(event.get("STATUS", "")).lower(),
            "calendars": [{"calendar_id": self.calendar}],
            "relation_type": relation,
            "organizer": {"email": organizer} if organizer else None,
            "rules": {
                "visibility": "PRIVATE" if str(event.get("CLASS", "")).upper() in (
                    "PRIVATE", "CONFIDENTIAL"
                ) else "PUBLIC"
            },
        }

    async def _busy(self, body):
        start, end = (instant(provider_datetime(body[key])) for key in ("from", "to"))
        person = body["user_email"]
        address(person)
        request = "\r\n".join((
            "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Secretary//EN", "METHOD:REQUEST",
            "BEGIN:VFREEBUSY", "UID:secretary-availability",
            f"DTSTAMP:{datetime.now(UTC):%Y%m%dT%H%M%SZ}",
            f"DTSTART:{start:%Y%m%dT%H%M%SZ}",
            # Round outwards. The caller applies the exact range.
            f"DTEND:{end + timedelta(seconds=1 if end.microsecond else 0):%Y%m%dT%H%M%SZ}",
            f"ORGANIZER:mailto:{self.user}", f"ATTENDEE:mailto:{person}",
            "END:VFREEBUSY", "END:VCALENDAR", "",
        ))
        xml = await self._xml(
            "POST", quote(self._home, safe="/@") + "outbox/", request,
            CAL + "schedule-response", content="text/calendar",
        )
        replies = xml.findall(CAL + "response")
        if len(replies) != 1:
            raise Problem("partial")
        recipient = _email(replies[0].findtext(f"{CAL}recipient/{DAV}href"))
        if not recipient or _mailbox(recipient) != _mailbox(person):
            raise Problem("partial")
        status = (replies[0].findtext(CAL + "request-status") or "").partition(";")[0]
        if status in ("3.7", "3.8", "5.3"):
            # RFC 5546: unknown user, no authority or no scheduling support.
            # Yandex does not share this person's availability. Unknown is not free.
            raise Problem("hidden")
        if not status.startswith("2."):
            raise Problem("partial")
        try:
            reply = Calendar.from_ical(replies[0].findtext(CAL + "calendar-data") or "")
            [found] = reply.walk("VFREEBUSY")
            covered = [self._key(found[name].dt) for name in ("DTSTART", "DTEND")]
            periods = found.get("FREEBUSY", [])
            items = []
            for period in periods if isinstance(periods, list) else [periods]:
                if str(period.params.get("FBTYPE", "BUSY")).upper() == "FREE":
                    continue
                first, last = period.dt
                last = first + last if isinstance(last, timedelta) else last
                first, last = instant(first), instant(last)
                if last > start and first < end:
                    items.append({
                        "event_id": f"busy-{len(items)}",
                        "start": {"date_time": first.isoformat(), "time_zone": "UTC"},
                        "end": {"date_time": last.isoformat(), "time_zone": "UTC"},
                    })
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Problem("partial") from None
        if found.errors:
            raise Problem("partial")
        return {
            "user_email": person, "from": covered[0], "to": covered[1],
            "items": items, "unpaged": True,
        }

    # Writes

    @staticmethod
    def _set(event, name, value):
        event.pop(name, None)
        event.add(name, value)

    @staticmethod
    def _local(raw):
        return datetime.fromisoformat(raw["date_time"]).replace(tzinfo=ZoneInfo(raw["time_zone"]))

    async def _put(self, eid, calendar, etag=None):
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        headers["If-Match" if etag else "If-None-Match"] = etag or "*"
        await self._send("PUT", self._path(eid), calendar.to_ical().decode(), headers=headers)

    async def _create(self, body, uid, guard):
        event = Event()
        event.add("UID", uid)
        event.add("DTSTAMP", datetime.now(UTC))
        event.add("DTSTART", self._local(body["start"]))
        event.add("DTEND", self._local(body["end"]))
        event.add("SUMMARY", body["summary"])
        if body.get("location"):
            event.add("LOCATION", body["location"])
        if body["participants"]:
            event.add("ORGANIZER", vCalAddress("mailto:" + self.user))
        for person in body["participants"]:
            guest = vCalAddress("mailto:" + person["email"])
            guest.params.update(ROLE="REQ-PARTICIPANT", PARTSTAT="NEEDS-ACTION", RSVP="TRUE")
            event.add("ATTENDEE", guest, encode=False)
        calendar = Calendar()
        calendar.add("VERSION", "2.0")
        calendar.add("PRODID", "-//Secretary//EN")
        calendar.add_component(event)
        # The ID comes from the approved request. A lost reply can be checked by
        # reading it back, and a repeated upload cannot create a second event.
        await guard()
        await self._put(uid, calendar)
        return {"event_id": uid}

    async def _change(self, method, eid, original, body, etag, guard):
        """Apply one approved change to the exact version that was reviewed.

        The caller's guard runs right before each write and marks it as sent.
        """
        reply, calendar, delete = await self._prepare(method, eid, original, body, etag)
        await guard()
        if delete:
            # Yandex ignores If-Match here and drops STATUS:CANCELLED from an update.
            # The read above is the only version check it allows.
            await self._send("DELETE", self._path(eid), headers={"If-Match": etag})
            return None
        await self._put(eid, calendar, etag)
        if not original:
            return reply
        try:
            if method == "DELETE" and self._detached(calendar, original):
                calendar = await self._exclude(eid, original, calendar, guard)
            stored, _ = await self._load(eid)
        except Problem as err:
            # The first write is stored. No later refusal may count as "nothing was sent".
            raise Problem(
                "rate_limited" if str(err) == "rate_limited" else "unavailable"
            ) from None
        if sorted(_exclusions(stored)) != sorted(_exclusions(calendar)):
            # Other occurrences changed, or a repeated exclusion would be lost later.
            raise Problem("partial")
        return reply

    async def _exclude(self, eid, original, written, guard):
        """Exclude the occurrence that the first write detached without changing it.

        Yandex then stores one date. Excluding it directly would store two and lose
        them on a later update.
        """
        calendar, etag = await self._load(eid)
        if self._content(calendar) != self._content(written):
            # Someone changed the series between the two writes.
            raise Problem("stale")
        _editable(calendar)
        await asyncio.to_thread(self._edit, calendar, "DELETE", eid, original, None)
        await guard()
        await self._put(eid, calendar, etag)
        return calendar

    @staticmethod
    def _content(calendar):
        """Everything a person can change in a series."""
        events = [deepcopy(event) for event in calendar.walk("VEVENT")]
        for event in events:
            for name in SERVER_OWNED:
                event.pop(name, None)
        return sorted(event.to_ical() for event in events)

    async def _prepare(self, method, eid, original, body, etag):
        try:
            calendar, version = await self._load(eid)
            if not etag or version != etag:
                raise Problem("stale")
            _editable(calendar)
            reply, delete = await asyncio.to_thread(
                self._edit, calendar, method, eid, original, body
            )
        except (KeyError, TypeError, ValueError):
            raise Problem("partial") from None
        return reply, calendar, delete

    def _detached(self, calendar, original):
        return any(self._key(e["RECURRENCE-ID"].dt) == original for e in _series(calendar)[1])

    def _edit(self, calendar, method, eid, original, body):
        event, recurring = self._select(calendar, original)
        if recurring and not original:
            raise Problem("invalid_meeting")
        master, overrides, _ = _series(calendar)
        if method == "DELETE":
            if not original:
                return None, True
            if master is None:
                raise Problem("invalid_meeting")
            if not any(event is item for item in overrides):
                self._detach(calendar, master, event)
                return None, False
            moment = event["RECURRENCE-ID"].dt
            calendar.subcomponents = [
                part for part in calendar.subcomponents
                if not any(part is item for item in overrides)
                or self._key(part["RECURRENCE-ID"].dt) != original
            ]
            master.add("EXDATE", moment)
            self._touch(master)
            return None, False
        if original and not any(event is item for item in overrides):
            event = self._detach(calendar, master, event)
        if "decision" in body:
            rows = event.get("ATTENDEE", [])
            mine = [
                row for row in (rows if isinstance(rows, list) else [rows])
                if (email := _email(row)) and _mailbox(email) == _mailbox(self.user)
            ]
            if len(mine) != 1:
                raise Problem("denied")
            mine[0].params["PARTSTAT"] = body["decision"]
            mine[0].params.pop("RSVP", None)
            return {
                "participation_type": "ATTENDEE", "email": _email(mine[0]),
                "decision": body["decision"],
            }, False
        event.pop("DURATION", None)
        self._set(event, "DTSTART", self._local(body["start"]))
        self._set(event, "DTEND", self._local(body["end"]))
        self._touch(event)
        return {"event_id": eid}, False

    def _detach(self, calendar, master, occurrence):
        """Store one occurrence separately. Keep every other property of the series."""
        moment, (start, end) = occurrence["RECURRENCE-ID"].dt, self._times(occurrence)
        event = deepcopy(master)
        for name in ("RRULE", "RDATE", "EXDATE", "EXRULE", "DURATION"):
            event.pop(name, None)
        self._set(event, "RECURRENCE-ID", moment)
        self._set(event, "DTSTART", start)
        self._set(event, "DTEND", end)
        calendar.add_component(event)
        return event

    def _touch(self, event):
        self._set(event, "SEQUENCE", int(event.get("SEQUENCE", 0)) + 1)
        self._set(event, "DTSTAMP", datetime.now(UTC))


async def verify_calendar(session, user, password, tz):
    """Return the account's calendars. Only an authentication failure blames the password."""
    try:
        return await CalDAV(session, user, password, None, tz)(YANDEX + "/user-calendars")
    except Problem as err:
        raise Problem(
            "invalid_calendar_password" if str(err) == "denied" else "calendar_server"
        ) from None
