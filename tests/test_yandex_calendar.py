"""A synthetic Yandex CalDAV server behind the real account gates and private reviews."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
import re
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from urllib.parse import unquote
from uuid import uuid4
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from custom_components.secretary import (
    accounts, calendars, meeting_api, meetings, people, review,
)
from custom_components.secretary.calendar_api import YANDEX, CalendarRef
from custom_components.secretary.planner import Problem
from custom_components.secretary.providers import digest, permissions, scopes

if __package__:
    from . import test_meetings as harness
else:
    import test_meetings as harness

AVAILABLE = all(find_spec(name) for name in ("aiohttp", "defusedxml", "icalendar", "recurring_ical_events"))
if AVAILABLE:
    from custom_components.secretary import yandex_calendar as dav

USER, GUEST = "test.user@yandex.ru", harness.GUEST
START, END = harness.START, harness.END
CAL = "events-1"
ZONE = (
    "BEGIN:VTIMEZONE\r\nTZID:Europe/Moscow\r\nBEGIN:STANDARD\r\nTZOFFSETFROM:+023017\r\n"
    "TZOFFSETTO:+0300\r\nDTSTART:18800101T000000\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\n"
)


def stamp(value):
    return f"{value.astimezone(UTC):%Y%m%dT%H%M%SZ}"


def ics(*events, **defaults):
    """Build a resource from property maps. A None value removes a default."""
    lines = []
    for event in events or ({},):
        rows = {
            "UID": "one", "DTSTART": stamp(START), "DTEND": stamp(END), "SUMMARY": "Design",
            "LOCATION": "Room", "CATEGORIES": "Kept", **defaults, **event,
        }
        lines += ["BEGIN:VEVENT"]
        for name, value in rows.items():
            for item in value if isinstance(value, list) else [value]:
                if item is not None:
                    lines.append(name + ("" if item[:1] == ";" else ":") + item)
        lines += ["END:VEVENT"]
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *lines, "END:VCALENDAR", ""])


class Server:
    """Behave like caldav.yandex.ru: no expand, no If-Match on DELETE, unquoted versions."""

    def __init__(self, password):
        self.password = password
        self.store = {}
        self.version = 100
        self.calls = []
        self.writes = []
        self.fail = {}
        self.busy = {USER: []}
        self.status = "3.8;No authority"
        self.shared = self.writable = True
        self.owner = USER
        self.ref = CalendarRef("green", CAL)
        self.google, self.notify, self.original, self.key = False, "provider", "", "one"

    def put(self, name, text):
        self.version += 1
        self.store[name] = (str(self.version), text)

    def text(self, name="one"):
        return self.store[name][1]

    def exclude(self, name, body):
        """An update keeps a single exclusion, doubles a new one and drops a doubled one."""
        if name not in self.store:
            return body
        old = re.findall(r"EXDATE\S+", self.text(name))
        detached = {re.split("[;:]", row, maxsplit=1)[1] for row in re.findall(r"RECURRENCE-ID\S+", self.text(name))}
        rows = []
        for row in dict.fromkeys(re.findall(r"EXDATE\S+", body)):
            single = old.count(row) == 1 or re.split("[;:]", row, maxsplit=1)[1] in detached
            rows += [row] * (1 if single else 0 if row in old else 2)
        lines = [line for line in body.split("\r\n") if not line.startswith("EXDATE")]
        at = lines.index("BEGIN:VEVENT") + 1
        return "\r\n".join(lines[:at] + rows + lines[at:])

    def collection(self, name, *, kind="VEVENT", owner=USER, write=True):
        privileges = "<D:privilege><D:read/></D:privilege>" + (
            "<D:privilege><D:write/></D:privilege>" if write else ""
        )
        return (
            f"<D:response><D:href>/calendars/{USER.replace('@', '%40')}/{name}/</D:href><D:propstat><D:prop>"
            f"<D:displayname>{name} &amp; co</D:displayname><D:resourcetype><D:collection/><C:calendar/></D:resourcetype>"
            f"<D:owner><D:href>/principals/users/{owner}/</D:href></D:owner>"
            f"<D:current-user-privilege-set>{privileges}</D:current-user-privilege-set>"
            f'<C:supported-calendar-component-set><C:comp name="{kind}"/></C:supported-calendar-component-set>'
            "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
        )

    def respond(self, method, path, headers, body):
        self.calls.append((method, path))
        if method in self.fail:
            failure = self.fail[method]
            if isinstance(failure, BaseException):
                raise failure
            return failure, "", None
        xml = '<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">{}</D:multistatus>'
        home = f"/calendars/{USER}/"
        assert path.startswith(home), path
        rest = path[len(home):]
        if method == "PROPFIND":
            items = "".join((
                "<D:response><D:href>/calendars/x/</D:href><D:propstat><D:prop><D:resourcetype>"
                "<D:collection/></D:resourcetype></D:prop><D:status>HTTP/1.1 200 OK</D:status>"
                "</D:propstat></D:response>",
                self.collection(CAL, owner=self.owner, write=self.writable), self.collection("todos-1", kind="VTODO"),
                self.collection("events-2", owner="other@yandex.ru", write=False) if self.shared else "",
            ))
            return 207, xml.format(items), None
        if method == "REPORT":
            if rest != CAL + "/":
                return 404, "", None
            return 207, xml.format("".join(
                f"<D:response><D:href>{path}{name}.ics</D:href><D:propstat><D:prop><D:getetag>{etag}</D:getetag>"
                f"<C:calendar-data>{escape(text.replace('BEGIN:VEVENT', ZONE + 'BEGIN:VEVENT', 1))}</C:calendar-data>"
                "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                for name, (etag, text) in self.store.items()
            )), '"None"'
        if method == "POST":
            assert rest == "outbox/"
            person = re.search(r"ATTENDEE:mailto:(\S+)", body)[1]
            first, last = (re.search(name + r":(\S+)", body)[1] for name in ("DTSTART", "DTEND"))
            reply = f"<C:request-status>{self.status}</C:request-status>"
            if person in self.busy:
                periods = "".join(f"FREEBUSY;FBTYPE=BUSY:{period}\r\n" for period in self.busy[person])
                reply = (
                    "<C:request-status>2.0;Success</C:request-status><C:calendar-data><![CDATA["
                    f"BEGIN:VCALENDAR\r\nBEGIN:VFREEBUSY\r\n{periods}DTSTART:{first}\r\nDTEND:{last}\r\n"
                    "END:VFREEBUSY\r\nEND:VCALENDAR\r\n]]></C:calendar-data>"
                )
            return 200, (
                '<C:schedule-response xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav"><C:response>'
                f"<C:recipient><D:href>mailto:{person}</D:href></C:recipient>{reply}</C:response></C:schedule-response>"
            ), None
        name = rest.removeprefix(CAL + "/").removesuffix(".ics")
        if method == "GET":
            etag, text = self.store.get(name, (None, None))
            if not etag:
                return 404, "", None
            # Every event names its visibility here, even if the upload did not.
            return 200, re.sub(
                "(?s)BEGIN:VEVENT(?!((?!END:VEVENT).)*CLASS:)", "BEGIN:VEVENT\r\nCLASS:PRIVATE", text
            ), etag
        self.writes.append((method, name, headers.get("If-Match")))
        if method == "DELETE":
            # The real server deletes even a newer version.
            return (204 if self.store.pop(name, None) else 404), "", None
        if headers.get("If-Match") and headers["If-Match"] != self.store.get(name, ("",))[0]:
            return 412, "", None
        if "ORGANIZER" not in body:
            body = body.replace("END:VEVENT", f"ORGANIZER;CN=x:mailto:{USER}\r\nEND:VEVENT")
        # Every stored event gets its own link.
        links = iter(range(self.version * 10, self.version * 10 + 9))
        body = re.sub(r"URL:\S+\r\n", "", body)
        body = re.sub("END:VEVENT", lambda m: f"URL:https://example.invalid/{next(links)}\r\nEND:VEVENT", body)
        self.put(name, self.exclude(name, body.replace("Europe/Kiev", "Europe/Kyiv")))
        if "lost" in self.fail:
            raise TimeoutError
        return 201, "", None

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        assert url.startswith(dav.SERVER + "/") and not kwargs["allow_redirects"]
        assert kwargs["auth"].login == USER and kwargs["auth"].password == self.password
        assert ("middlewares" in kwargs) == (method in ("PUT", "DELETE"))
        status, text, etag = self.respond(
            method, unquote(url.removeprefix(dav.SERVER)), kwargs["headers"],
            (kwargs["data"] or b"").decode(),
        )

        async def chunks(size):
            yield text.encode()

        yield NS(status=status, headers={"ETag": etag} if etag else {}, content=NS(iter_chunked=chunks))


@unittest.skipUnless(AVAILABLE, "Requires aiohttp, defusedxml and the iCalendar libraries")
class CalDAVTest(harness.harness.ProviderChat, unittest.IsolatedAsyncioTestCase):
    stop, restart = harness.MeetingsTest.stop, harness.MeetingsTest.restart
    select, prepare = harness.MeetingsTest.select, harness.MeetingsTest.prepare
    prepare_solo = harness.MeetingsTest.prepare_solo

    async def start(self, entry):
        if entry is not self.service and entry.data["provider"] == "yandex":
            entry.data.update(
                calendar_route="caldav", calendar_password=self.password, calendar_user=digest(USER),
            )
            entry.data["token"]["scope"] = "login:email login:info"
        await harness.harness.TaskTest.start(self, entry)
        if entry is not self.service and entry.data["provider"] == "yandex":
            entry.runtime_data._verify.return_value = USER

    async def asyncSetUp(self):
        self.password = "a" * 16
        await harness.MeetingsTest.asyncSetUp(self)
        self.server = Server(self.password)
        self.enterContext(patch.object(calendars, "_session", return_value=self.server))
        self.service.options["accounts"]["green"]["calendars"] = [CAL]
        await self.restart()

    async def agenda(self, start=START, end=END):
        return await calendars.async_agenda(
            self.hass, self.writer.id, [self.server.ref], start, end, refresh=True
        )

    async def slots(self, start, end, minutes=30, people=()):
        return await calendars.async_common_slots(
            self.hass, self.writer.id, [self.server.ref], people, start, end, minutes
        )

    def screen(self):
        return self.sent[-1]["message"]

    def status(self):
        history = self.book.data.get("history") or [{}]
        return history[0].get("status")

    async def test_lists_event_calendars_with_owner_and_write_access(self):
        found = await calendars._discover(self.hass, "green")
        self.assertEqual(
            [(c.id, c.name, c.relation, c.can_create, c.can_edit) for c in found],
            [(CAL, f"{CAL} & co", "OWNER", True, True),
             ("events-2", "events-2 & co", "SHARED", False, False)],
        )
        found = await calendars._discover_token(self.hass, "yandex", "unused", caldav=(USER, self.password))
        self.assertEqual(len(found), 2)
        self.assertNotIn(USER, repr(found))

    async def test_agenda_expands_series_with_moved_and_excluded_occurrences(self):
        moscow = ZoneInfo("Europe/Moscow")
        first = START.astimezone(moscow)

        def wall(days, hours=0):
            return f";TZID=Europe/Moscow:{first + timedelta(days=days, hours=hours):%Y%m%dT%H%M%S}"

        self.server.put("one", ics(
            {"DTSTART": wall(0), "DTEND": wall(0, 1), "RRULE": "FREQ=DAILY;COUNT=4", "EXDATE": wall(2)},
            {"DTSTART": wall(1, 3), "DTEND": wall(1, 4), "RECURRENCE-ID": wall(1), "SUMMARY": "Moved"},
        ))
        result = await self.agenda(START, START + timedelta(days=6))
        self.assertEqual(result.status, "ok")
        self.assertEqual([(e["title"], e["start"]) for e in result.events], [
            ("Design", START), ("Moved", START + timedelta(days=1, hours=3)),
            ("Design", START + timedelta(days=3)),
        ])
        ids = [e["sources"][0]["instance"] for e in result.events]
        self.assertEqual(ids, [(START + timedelta(days=d)).isoformat() for d in (0, 1, 3)])

    async def test_agenda_handles_dates_floating_times_and_cancelled_events(self):
        day = START.date()
        self.server.put("day", ics(UID="day", DTSTART=f";VALUE=DATE:{day:%Y%m%d}", DTEND=None))
        self.server.put("local", ics(UID="local", DTSTART=f"{START:%Y%m%dT%H%M%S}", DTEND=None, DURATION="PT30M"))
        self.server.put("gone", ics(UID="gone", STATUS="CANCELLED"))
        self.server.put("mark", ics(UID="mark", DTEND=None))
        result = await self.agenda()
        self.assertEqual(result.status, "ok")
        self.assertEqual(sorted(e["uid"] for e in result.events), ["day", "local"])
        spans = {e["uid"]: (e["start"], e["end"]) for e in result.events}
        self.assertEqual(spans["day"], (day, day + timedelta(days=1)))
        self.assertEqual(spans["local"], (START, START + timedelta(minutes=30)))

    async def test_an_event_across_a_repeated_hour_takes_time(self):
        zone = ZoneInfo("Europe/Berlin")
        first = datetime(2027, 10, 31, 2, 30, tzinfo=zone)
        self.server.put("one", ics(
            DTSTART=f";TZID=Europe/Berlin:{first:%Y%m%dT%H%M%S}", DTEND=None, DURATION="PT1H",
        ))
        begin = first.astimezone(UTC)
        event, = (await self.agenda(begin, begin + timedelta(hours=1))).events
        self.assertEqual(event["end"].astimezone(UTC) - event["start"].astimezone(UTC), timedelta(hours=1))
        self.assertFalse((await self.slots(begin, begin + timedelta(hours=1))).slots)

    async def test_a_day_long_duration_follows_the_calendar(self):
        first = datetime(2027, 10, 30, 12, tzinfo=ZoneInfo("Europe/Berlin"))
        for duration, last in (("P1D", "2027-10-31T12:00"), ("P1DT2H", "2027-10-31T14:00"), ("PT2H", "2027-10-30T14:00")):
            event, = dav._parse(ics(
                DTSTART=f";TZID=Europe/Berlin:{first:%Y%m%dT%H%M%S}", DTEND=None, DURATION=duration,
            )).walk("VEVENT")
            client = dav.CalDAV(self.server, USER, self.password, CAL, ZoneInfo("UTC"))
            self.assertEqual(f"{client._times(event)[1]:%Y-%m-%dT%H:%M}", last)

    async def test_unreadable_times_and_rules_never_look_free(self):
        for change in (
            {"DTSTART": ";TZID=Nowhere/Zone:20270101T100000"}, {"DTSTART": None},
            {"DTEND": "garbage"}, {"RRULE": "FREQ=SECONDLY"}, {"RRULE": "FREQ=NOPE"},
            {"DTEND": stamp(START - timedelta(hours=1))},
        ):
            with self.subTest(change=change):
                self.server.store.clear()
                self.server.put("one", ics(**change))
                self.assertEqual((await self.agenda()).status, "partial")
                self.assertFalse((await self.slots(START, END)).slots)

    async def test_availability_ignores_free_and_declined_events(self):
        self.server.put("free", ics(UID="free", TRANSP="TRANSPARENT"))
        mine = f";PARTSTAT=DECLINED:mailto:{USER}"
        invited = {"ORGANIZER": f"mailto:{GUEST}", "ATTENDEE": [mine]}
        self.server.put("no", ics(UID="no", **invited))
        self.assertTrue((await self.slots(START, END)).slots)
        self.assertEqual(len((await self.agenda()).events), 2)
        # Another spelling of the same Yandex mailbox is still this account.
        invited["ATTENDEE"] = [";PARTSTAT=ACCEPTED:mailto:test-user@ya.ru"]
        self.server.put("no", ics(UID="no", **invited))
        self.assertFalse((await self.slots(START, END)).slots)

    async def test_hides_private_events_of_other_people(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{GUEST}", CLASS="PRIVATE"))
        event, = (await self.agenda()).events
        self.assertEqual((event["title"], event["sources"][0]["organizer"]), ("", None))

    async def test_confidential_is_not_reported_as_the_private_default(self):
        for level, visibility, title in (
            ("PRIVATE", "PRIVATE", ""), ("CONFIDENTIAL", "CONFIDENTIAL", ""),
            ("PUBLIC", "PUBLIC", "Design"), ("X-OTHER", "PUBLIC", "Design"),
        ):
            with self.subTest(level=level):
                self.server.put("one", ics(ORGANIZER=f"mailto:{GUEST}", CLASS=level))
                event, = (await self.agenda()).events
                self.assertEqual(
                    (event["sources"][0]["visibility"], event["title"]), (visibility, title),
                )

    async def test_an_event_without_participants_belongs_to_the_calendar_owner(self):
        self.server.put("one", ics(CLASS="PRIVATE"))
        event, = (await self.agenda()).events
        self.assertEqual((event["title"], event["sources"][0]["access"]), ("Design", "ORGANIZER"))
        self.server.owner = "other@yandex.ru"
        event, = (await self.agenda()).events
        self.assertEqual((event["title"], event["sources"][0]["organizer"]), ("", None))
        with self.assertRaisesRegex(Problem, "denied"):
            await self.select(self.server)

    async def test_free_busy_reports_unknown_people_as_denied(self):
        person = calendars.VerifiedPerson(self.writer.id, self.server.ref, GUEST)
        self.assertEqual((await self.slots(START, END, people=[person])).status, "denied")
        self.server.busy[GUEST] = [f"{stamp(START)}/PT30M"]
        result = await self.slots(START, END, people=[person])
        self.assertEqual((result.status, len(result.slots)), ("ok", 1))
        self.assertEqual(result.slots[0][0], (START + timedelta(minutes=30)).isoformat())

    async def test_solo_event_is_created_once_after_approval(self):
        prepared = await self.prepare_solo(
            self.server, title="Dentist, 5; floor", location="Main\\st", time_zone="Europe/Kiev"
        )
        self.assertFalse(self.server.writes)
        await asyncio.gather(self.tap("Approve"), self.tap("Approve"))
        # Yandex renames the zone and adds itself as the organizer.
        self.assertEqual(self.status(), "applied")
        uid = meeting_api.insert_id(prepared.request_id)
        self.assertEqual(self.server.writes, [("PUT", uid, None)])
        self.assertIn("Europe/Kyiv", self.server.text(uid))
        event, = (await self.agenda()).events
        self.assertEqual((event["title"], event["start"]), ("Dentist, 5; floor", START))
        conflict = await self.prepare_solo(self.server)
        self.assertEqual(conflict.status, "meeting_conflict")

    async def test_invitation_names_the_account_and_checks_the_guest(self):
        person = await people.async_resolve(
            self.hass, self.writer.id, self.server.ref, GUEST, source="email", confirmed_email=GUEST
        )
        self.server.status = "5.1;Service unavailable"
        with self.assertRaisesRegex(Problem, "partial"):
            await self.prepare(self.server, person=person)
        self.server.busy[GUEST] = []
        prepared = await self.prepare(self.server, person=person)
        await self.tap("Approve")
        self.assertEqual(self.status(), "applied")
        text = self.server.text(meeting_api.insert_id(prepared.request_id)).replace("\r\n ", "")
        self.assertIn(f"ORGANIZER:mailto:{USER}", text)
        self.assertRegex(text, f"ATTENDEE;.*PARTSTAT=NEEDS-ACTION.*:mailto:{GUEST}")

    async def test_a_guest_with_hidden_availability_needs_an_informed_approval(self):
        prepared = await self.prepare(self.server)
        self.assertEqual((prepared.status, prepared.unchecked), ("pending", (GUEST,)))
        self.assertIn(f"⚠️ Availability unknown, ask the guest: <code>{GUEST}</code>", self.screen())
        self.assertNotIn("No conflict found", self.screen())
        await self.tap("Approve")
        self.assertEqual((self.status(), len(self.server.writes)), ("applied", 1))
        # The owner's own calendar still has to be free, and the search stays honest.
        conflict = await self.prepare(self.server)
        self.assertEqual((conflict.status, conflict.unchecked), ("meeting_conflict", (GUEST,)))
        person = calendars.VerifiedPerson(self.writer.id, self.server.ref, GUEST)
        search = self.hass, self.writer.id, [self.server.ref], [person], START, END, 60
        self.assertEqual((await calendars.async_common_slots(*search)).status, "denied")

    async def test_availability_hidden_after_the_request_is_reviewed_again(self):
        self.server.busy[GUEST] = []
        prepared = await self.prepare(self.server)
        self.assertEqual(prepared.unchecked, ())
        self.assertIn("No conflict found", self.screen())
        del self.server.busy[GUEST]
        await self.tap("Approve")
        self.assertFalse(self.server.writes)
        self.assertIn("Availability unknown", self.screen())
        await self.restart()
        await self.open_request(prepared.request_id)
        self.assertIn("Availability unknown", self.screen())
        # A warned owner may approve even if the guest shares the schedule again.
        self.server.busy[GUEST] = []
        await self.tap("Approve")
        self.assertEqual((self.status(), len(self.server.writes)), ("applied", 1))

    async def test_availability_hidden_while_queueing_is_reported_to_the_requester(self):
        self.server.busy[GUEST] = []
        check = meetings.MeetingAdapter._check

        async def later(adapter, proposal):
            self.server.busy.pop(GUEST, None)
            return await check(adapter, proposal)

        with patch.object(meetings.MeetingAdapter, "_check", later):
            prepared = await self.prepare(self.server)
        self.assertEqual(prepared.unchecked, (GUEST,))
        self.assertIn("Availability unknown", self.screen())

    async def test_availability_hidden_after_approval_stops_the_write(self):
        self.server.busy[GUEST] = []
        await self.prepare(self.server)
        check, checks = meetings.MeetingAdapter._check, []

        async def later(adapter, proposal):
            checks.append(proposal)
            if len(checks) == 2:
                del self.server.busy[GUEST]
            return await check(adapter, proposal)

        with patch.object(meetings.MeetingAdapter, "_check", later):
            await self.tap("Approve")
        self.assertEqual(len(checks), 2)
        self.assertFalse(self.server.writes)

    async def test_reschedule_keeps_other_properties_and_the_reviewed_version(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}", DTEND=None, DURATION="PT1H"))
        version = self.server.store["one"][0]
        await self.prepare(self.server, "reschedule")
        await self.tap("Approve")
        self.assertEqual(self.status(), "applied")
        self.assertEqual(self.server.writes, [("PUT", "one", version)])
        text = self.server.text()
        self.assertIn("CATEGORIES:Kept", text)
        self.assertIn("SEQUENCE:1", text)
        self.assertNotIn("DURATION", text)
        event, = (await self.agenda(START, END + timedelta(hours=2))).events
        self.assertEqual((event["start"], event["end"]), (END, END + timedelta(hours=1)))

    def series(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}", RRULE="FREQ=DAILY;COUNT=3"))
        self.server.original = (START + timedelta(days=1)).isoformat()

    async def test_one_occurrence_moves_or_cancels_without_touching_the_series(self):
        whole = START, START + timedelta(days=4)
        for action, expected in (
            ("reschedule", [START, END, START + timedelta(days=2)]),
            ("cancel", [START, START + timedelta(days=2)]),
        ):
            with self.subTest(action=action):
                self.series()
                await self.prepare(self.server, action)
                await self.tap("Approve")
                self.assertEqual(self.status(), "applied")
                self.assertEqual({w[0] for w in self.server.writes}, {"PUT"})
                self.assertIn("RRULE", self.server.text())
                found = [e["start"] for e in (await self.agenda(*whole)).events]
                self.assertEqual(sorted(found), sorted(expected))

    async def test_cancelled_occurrences_survive_later_changes(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}", RRULE="FREQ=DAILY;COUNT=5"))
        for action, day in (("cancel", 1), ("cancel", 3), ("reschedule", 2), ("cancel", 2)):
            self.server.original = (START + timedelta(days=day)).isoformat()
            await self.prepare(self.server, action)
            await self.tap("Approve")
            self.assertEqual(self.status(), "applied")
        found = [e["start"] for e in (await self.agenda(START, START + timedelta(days=6))).events]
        self.assertEqual(found, [START, START + timedelta(days=4)])
        self.assertEqual(self.server.text().count("EXDATE"), 3)

    async def test_refuses_a_series_that_an_update_would_damage(self):
        excluded = stamp(START + timedelta(days=2))
        self.server.put("one", ics(
            ORGANIZER=f"mailto:{USER}", RRULE="FREQ=DAILY;COUNT=5", EXDATE=[excluded, excluded],
        ))
        self.assertEqual(len((await self.agenda(START, START + timedelta(days=6))).events), 4)
        self.server.original = (START + timedelta(days=1)).isoformat()
        with self.assertRaisesRegex(Problem, "invalid_meeting"):
            await self.select(self.server)
        future = stamp(START + timedelta(days=1))
        self.server.put("one", ics(
            {"RRULE": "FREQ=DAILY;COUNT=5"},
            {"RECURRENCE-ID": f";RANGE=THISANDFUTURE:{future}", "DTSTART": future, "DTEND": None, "DURATION": "PT2H"},
            ORGANIZER=f"mailto:{USER}",
        ))
        with self.assertRaisesRegex(Problem, "invalid_meeting"):
            await self.select(self.server)
        self.assertFalse(self.server.writes)

    async def test_lost_exclusions_are_never_reported_as_success(self):
        self.server.put("one", ics(
            ORGANIZER=f"mailto:{USER}", RRULE="FREQ=DAILY;COUNT=5", EXDATE=stamp(START + timedelta(days=2)),
        ))
        self.server.original = (START + timedelta(days=1)).isoformat()
        await self.prepare(self.server, "reschedule")
        with patch.object(self.server, "exclude", side_effect=lambda name, body: re.sub(r"EXDATE\S+\r\n", "", body)):
            await self.tap("Approve")
        self.assertIsNone(self.status())
        self.assertTrue(self.book.data["pending"][0]["uncertain"])

    async def uncertain_cancel(self, before_second_read, *, untouched=True):
        """Cancel one occurrence and interfere right after its first update."""
        self.series()
        prepared = await self.prepare(self.server, "cancel")
        put = dav.CalDAV._put

        async def interfere(client, *args):
            await put(client, *args)
            if len(self.server.writes) == 1:
                before_second_read()

        with patch.object(dav.CalDAV, "_put", interfere):
            await self.tap("Approve")
        self.assertEqual(len(self.server.writes), 1)
        if untouched:
            self.assertNotIn("EXDATE", self.server.text())
        self.server.fail.clear()
        # The series was changed. The check must not claim that nothing was sent.
        await self.open_request(prepared.request_id)
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])

    async def test_an_occurrence_moved_between_two_updates_is_not_excluded(self):
        def move():
            text = self.server.text()
            row = "DTSTART:" + stamp(START + timedelta(days=1))
            self.assertIn(row, text)
            self.server.put("one", text.replace(row, "DTSTART:" + stamp(START + timedelta(days=1, minutes=5))))

        await self.uncertain_cancel(move)

    async def edited_cancel(self, new, drop="\0"):
        def edit():
            series, occurrence = self.server.text().rsplit("BEGIN:VEVENT", 1)
            self.assertIn("RECURRENCE-ID", occurrence)
            self.server.put("one", series + "BEGIN:VEVENT" + occurrence.replace(drop, "").replace("SUMMARY:Design", new))

        await self.uncertain_cancel(edit)
        self.assertIn(new, self.server.text())

    async def test_an_occurrence_renamed_between_two_updates_is_left_alone(self):
        await self.edited_cancel("SUMMARY:Renamed")

    async def test_an_occurrence_freed_between_two_updates_is_left_alone(self):
        await self.edited_cancel("SUMMARY:Design\r\nTRANSP:TRANSPARENT")

    async def test_an_occurrence_annotated_between_two_updates_is_left_alone(self):
        await self.edited_cancel("SUMMARY:Design\r\nCOMMENT:Edited")

    async def test_an_occurrence_with_new_visibility_between_two_updates_is_left_alone(self):
        await self.edited_cancel("SUMMARY:Design\r\nCLASS:PUBLIC", drop="CLASS:PRIVATE\r\n")

    def test_a_missing_visibility_is_not_private(self):
        plain, private = (dav._parse(ics(CLASS=value)) for value in (None, "PRIVATE"))
        self.assertNotEqual(dav.CalDAV._content(plain), dav.CalDAV._content(private))

    async def test_another_exclusion_between_two_updates_is_kept(self):
        other = stamp(START + timedelta(days=2))

        def exclude():
            self.server.put("one", self.server.text().replace(
                "RRULE", f"EXDATE:{other}\r\nEXDATE:{other}\r\nRRULE", 1
            ))

        await self.uncertain_cancel(exclude, untouched=False)
        self.assertEqual(self.server.text().count(other), 2)

    async def test_an_event_without_an_organizer_can_be_cancelled(self):
        self.series()
        self.server.put("one", ics(RRULE="FREQ=DAILY;COUNT=3"))
        await self.prepare(self.server, "cancel")
        await self.tap("Approve")
        self.assertEqual(self.status(), "applied")
        self.assertEqual(len((await self.agenda(START, START + timedelta(days=4))).events), 2)

    async def test_a_failed_read_after_the_first_update_stays_uncertain(self):
        await self.uncertain_cancel(lambda: self.server.fail.update(GET=503))

    async def test_a_refused_second_update_stays_uncertain(self):
        await self.uncertain_cancel(lambda: self.server.fail.update(PUT=412))

    async def test_an_approval_that_expires_during_the_last_read_sends_nothing(self):
        prepare = dav.CalDAV._prepare
        for action in ("reschedule", "cancel"):
            with self.subTest(action=action):
                self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
                await self.prepare(self.server, action)
                expires = self.book.data["pending"][0]["expires"]
                with patch.object(review, "_now", return_value=expires - 1) as now:

                    async def late(*args):
                        now.return_value = expires
                        return await prepare(*args)

                    with patch.object(dav.CalDAV, "_prepare", late):
                        await self.tap("Approve")
                    self.assertEqual(now.return_value, expires)
                self.assertFalse(self.server.writes)

    async def test_access_lost_during_the_last_read_stops_the_write(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
        prepare = dav.CalDAV._prepare
        runtime = self.providers["green"].runtime_data
        for target, name, lost in ((self.owner, "is_active", False), (runtime, "granted", [])):
            await self.prepare(self.server, "cancel")
            kept = getattr(target, name)

            async def late(*args):
                setattr(target, name, lost)
                return await prepare(*args)

            with self.subTest(name), patch.object(dav.CalDAV, "_prepare", late):
                await self.tap("Approve")
                self.assertFalse(self.server.writes)
                self.assertEqual(getattr(target, name), lost)
            setattr(target, name, kept)

    async def test_a_rate_limit_before_the_write_starts_the_cooldown(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
        await self.prepare(self.server, "cancel")
        prepare = dav.CalDAV._prepare

        async def limited(*args):
            self.server.fail["GET"] = 429
            return await prepare(*args)

        with patch.object(dav.CalDAV, "_prepare", limited):
            await self.tap("Approve")
        entry = self.providers["green"]
        with self.assertRaisesRegex(Problem, "rate_limited"):
            calendars.check_cooldown(entry.runtime_data)
        self.assertFalse(self.server.writes)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])

    async def test_a_timeout_in_the_last_read_is_not_uncertain(self):
        for action in ("reschedule", "cancel"):
            with self.subTest(action=action):
                self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
                await self.prepare(self.server, action)
                with patch.object(dav.CalDAV, "_prepare", side_effect=TimeoutError):
                    await self.tap("Approve")
                self.assertFalse(self.server.writes)
                self.assertFalse(self.book.data["pending"][0]["uncertain"])

    async def test_a_receipt_read_that_times_out_sends_nothing_and_can_be_retried(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
        prepared = await self.prepare(self.server, "cancel")
        store = meetings.receipt_store(self.hass, self.providers["green"])
        with patch.object(store, "async_load", side_effect=TimeoutError):
            await self.tap("Approve")
        self.assertFalse(self.server.writes)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        await self.open_request(prepared.request_id)
        await self.tap("Approve")
        self.assertEqual(self.status(), "applied")

    async def test_menu_explains_a_paid_plan(self):
        adapter = self.providers["green"].runtime_data.meetings
        with patch.object(calendars, "async_agenda", return_value=calendars.Result("calendar_plan")):
            for section in ("agenda", "invitations"):
                self.assertIn("app password", (await adapter.browse(section, CAL)).notes[0])

    async def test_a_repeated_exclusion_is_never_reported_as_success(self):
        self.series()
        await self.prepare(self.server, "cancel")
        double = lambda name, body: re.sub(r"(EXDATE\S+\r\n)", r"\1\1", body)
        with patch.object(self.server, "exclude", side_effect=double):
            await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])

    async def test_a_detached_occurrence_can_be_cancelled(self):
        self.series()
        moved = START + timedelta(days=1, hours=2)
        self.server.put("one", ics(
            {"RRULE": "FREQ=DAILY;COUNT=3"},
            {"RECURRENCE-ID": stamp(START + timedelta(days=1)), "DTSTART": stamp(moved),
             "DTEND": stamp(moved + timedelta(hours=1))},
            ORGANIZER=f"mailto:{USER}",
        ))
        await self.prepare(self.server, "cancel")
        await self.tap("Approve")
        self.assertEqual(self.status(), "applied")
        self.assertNotIn("RECURRENCE-ID", self.server.text())
        self.assertEqual(len((await self.agenda(START, START + timedelta(days=4))).events), 2)

    async def test_a_whole_series_cannot_be_selected(self):
        self.series()
        self.server.original = ""
        with self.assertRaisesRegex(Problem, "partial"):
            await self.select(self.server)

    async def test_single_event_is_deleted_and_verified(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
        await self.prepare(self.server, "cancel")
        await self.tap("Approve")
        self.assertEqual(self.status(), "applied")
        self.assertFalse(self.server.store)

    async def test_reply_changes_only_this_guest(self):
        other = f";PARTSTAT=TENTATIVE:mailto:{GUEST}"
        self.server.put("one", ics(
            ORGANIZER="mailto:host@example.invalid",
            ATTENDEE=[f";PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{USER}", other],
        ))
        self.server.busy.update({GUEST: [], "host@example.invalid": []})
        await self.prepare(self.server, "accept")
        await self.tap("Approve")
        self.assertEqual(self.status(), "applied")
        text = self.server.text()
        self.assertIn(f"PARTSTAT=ACCEPTED:mailto:{USER}", text)
        self.assertIn(f"ATTENDEE{other}", text)

    async def test_a_changed_event_is_never_overwritten_or_deleted(self):
        change = dav.CalDAV._change
        for action in ("reschedule", "cancel"):
            with self.subTest(action=action):
                self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
                prepared = await self.prepare(self.server, action)

                async def late(client, *args):
                    # Someone edits the event after the last review, right before the write.
                    self.server.put("one", ics(ORGANIZER=f"mailto:{USER}", SUMMARY="Changed"))
                    return await change(client, *args)

                with patch.object(dav.CalDAV, "_change", late):
                    await self.tap("Approve")
                self.assertFalse(self.server.writes)
                self.assertIn("Changed", self.server.text())
                self.assertFalse(self.book.data["pending"][0]["uncertain"])
                await self.open_request(prepared.request_id)
                await self.tap("Reject")
                self.assertFalse(self.server.writes)

    async def test_the_server_refuses_an_update_of_a_newer_version(self):
        self.server.put("one", ics(ORGANIZER=f"mailto:{USER}"))
        prepared = await self.prepare(self.server, "reschedule")
        put = dav.CalDAV._put

        async def late(client, *args):
            self.server.put("one", ics(ORGANIZER=f"mailto:{USER}", SUMMARY="Changed"))
            return await put(client, *args)

        with patch.object(dav.CalDAV, "_put", late):
            await self.tap("Approve")
        self.assertIn("Changed", self.server.text())
        receipts = self.receipts[self.providers["green"].entry_id].data
        self.assertIsNone(receipts[prepared.request_id][1])
        # The refusal is proof, so the check closes the attempt without a resend.
        await self.open_request(prepared.request_id)
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(len(self.server.writes), 1)

    async def test_a_lost_create_reply_is_found_by_its_own_id(self):
        prepared = await self.prepare_solo(self.server)
        self.server.fail["lost"] = True
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.server.fail.clear()
        await self.open_request(prepared.request_id)
        await self.tap("Check result")
        self.assertEqual(self.status(), "applied")
        self.assertEqual(len(self.server.writes), 1)

    async def test_revoked_password_denies_reads_without_blaming_the_event(self):
        self.server.put("one", ics())
        self.assertEqual((await self.agenda()).status, "ok")
        self.server.fail.update(REPORT=401, PROPFIND=401)
        self.assertEqual((await self.agenda()).status, "denied")
        runtime = self.providers["green"].runtime_data
        with patch("homeassistant.helpers.aiohttp_client.async_get_clientsession", return_value=self.server):
            allowed, _ = await runtime.check(self.hass, self.providers["green"], check_passwords=True)
        self.assertFalse(allowed)
        self.assertIsNone(runtime.calendar_login)
        self.server.fail.update(REPORT=404)
        self.assertEqual((await self.agenda()).status, "denied")
        self.server.fail.update(REPORT=503)
        self.assertEqual((await self.agenda()).status, "unavailable")

    async def test_a_lost_calendar_leaves_the_others_of_its_account(self):
        self.service.options["accounts"]["green"]["calendars"].append("events-2")
        await self.restart()
        self.server.put("one", ics())
        runtime = self.providers["green"].runtime_data
        gone = calendars.CalendarRef("green", "events-2")

        async def read(ref):
            result = await calendars.async_agenda(
                self.hass, self.writer.id, [ref], START, END, refresh=True
            )
            return result.status

        self.assertEqual(await read(self.server.ref), "ok")
        before = runtime.calendar_roles, runtime.calendar_cache, runtime.calendar_roles.get(CAL)
        kept, lost = (
            accounts.calendar_review_guard(self.hass, "green", name) for name in (CAL, "events-2")
        )
        self.assertEqual(await read(gone), "denied")
        self.assertIs(runtime.calendar_roles, before[0])
        self.assertIs(runtime.calendar_cache, before[1])
        self.assertIs(runtime.calendar_roles.get(CAL), before[2])
        self.assertTrue(kept())
        # An earlier answer from the lost calendar is still withheld.
        self.assertFalse(lost())
        # A missing home of all calendars is a loss of the account.
        self.server.fail.update(PROPFIND=404)
        self.assertEqual(await read(self.server.ref), "denied")
        self.assertIsNot(runtime.calendar_roles, before[0])
        self.assertFalse(kept())
        self.server.fail.clear()
        self.assertEqual(await read(self.server.ref), "ok")
        before = (runtime.calendar_roles,)
        self.server.fail.update(REPORT=403)
        self.assertEqual(await read(gone), "denied")
        self.assertIsNot(runtime.calendar_roles, before[0])

    async def test_password_works_only_for_the_verified_address(self):
        entry = self.providers["green"]
        self.assertTrue(set(permissions(entry.data, USER)) >= {"calendar_read", "calendar_write"})
        self.assertFalse(permissions(entry.data, "other@yandex.ru"))
        # Without the password CalDAV stays off, even if the token covers the paid API.
        broad = {"scope": " ".join(scopes("yandex", ["calendar_read", "calendar_list"]))}
        self.assertFalse(permissions({**entry.data, "token": broad, "calendar_password": None}, USER))
        self.assertFalse(permissions({**entry.data, "token": {"scope": "login:info"}}, USER))
        entry.runtime_data._verify.return_value = "other@yandex.ru"
        self.assertEqual((await self.agenda()).status, "denied")
        entry.runtime_data._verify.return_value = None
        self.assertEqual((await self.agenda()).status, "denied")
        self.assertFalse(self.server.calls)
        self.assertEqual(
            scopes("yandex", ["calendar_list", "calendar_write", "free_busy"], caldav=True),
            ["login:email", "login:info"],
        )

    async def test_rejects_other_servers_paths_and_malformed_replies(self):
        client = dav.CalDAV(self.server, USER, self.password, CAL, ZoneInfo("UTC"))
        home = f"/calendars/{USER}/"
        for href in ("https://other.invalid" + home + "a/", "/calendars/x/a/", home + "a/b/", "//x" + home, None):
            with self.assertRaises(Problem):
                client._segment(href, home)
        self.assertEqual(client._path("a/b?@x"), f"{home}{CAL}/a%2Fb%3F@x.ics")
        for reply in ("<x/>", "no", '<!DOCTYPE x [<!ENTITY a "b">]><x/>'):
            with (
                patch.object(self.server, "respond", return_value=(207, reply, None)),
                self.assertRaisesRegex(Problem, "partial"),
            ):
                await client(YANDEX + "/user-calendars")
        with self.assertRaisesRegex(Problem, "unsupported"):
            await client(YANDEX + "/anything")


if __name__ == "__main__":
    unittest.main()
