"""Synthetic provider HTTP with real account gates, private reviews and lifecycle."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from custom_components.secretary import (
    _bind_adapters, accounts, calendars, meeting_api, meetings, people, review, telegram,
)
from custom_components.secretary.approvals import PREVIOUS, Handler, Outcome, Proposal, status_key
from custom_components.secretary.calendar_api import GOOGLE, YANDEX, CalendarRef
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import digest, scopes
from custom_components.secretary.settings import Settings, telegram_channel_options
from custom_components.secretary.telegram_ui import VIEW, plain, split_button

if __package__:
    from . import test_tasks as harness
else:
    import test_tasks as harness

HOST = "calendar+blue@example.invalid"
GUEST = "Guest@example.invalid"
GUEST_DOMAIN = "Guest@EXAMPLE.INVALID"
START = (datetime.now(UTC) + timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)
END = START + timedelta(hours=1)
CONTACT = {
    "resourceName": "people/1", "names": [{"displayName": "Leslie Reed"}],
    "nicknames": [{"value": "Lee"}], "emailAddresses": [{"value": GUEST}],
}


class Provider:
    def __init__(self, google):
        self.google = google
        self.ref = CalendarRef("blue" if google else "green", HOST if google else "42")
        self.events = GOOGLE + "/calendars/calendar%2Bblue%40example.invalid/events" if google else YANDEX + "/events"
        self.notify = "all" if google else "provider"
        self.role = "writer"
        self.relation = "OWNER"
        self.primary = None
        self.extra_calendars = []
        self.row = None
        self.calls = []
        self.writes = []
        self.writable = True
        self.read_error = None
        self.notifications = []
        self.searches = []
        self.search_error = None
        self.contacts = [CONTACT]
        self.busy = False
        self.busy_error = None
        self.expected_guests = {GUEST}
        self.busy_queries = []
        self.partial = False
        self.failure = None
        self.more = []
        self.key = "id/one?"
        self.guests = []
        self.original = ""
        self.on_read = None
        self.name = ""
        self.on_write = None

    def use_primary_calendar(self):
        self.role = "owner"
        self.primary = True

    def existing(self, *, recurring=False, invited=False):
        self.row = {
            "summary": "Design", "location": "Room",
            **meeting_api.times(self.google, START, END, "UTC"),
        }
        if self.google:
            self.row.update(
                id=self.key, status="confirmed", etag='"old"',
                organizer={"email": GUEST if invited else HOST, "self": not invited},
                attendees=[{"email": HOST, "self": True, "responseStatus": "needsAction"}]
                if invited else [{"email": GUEST}],
            )
            if recurring:
                self.row.update(recurringEventId="master", originalStartTime=self.row["start"])
                self.original = START.isoformat()
        else:
            self.row.update(
                event_id=self.key, relation_type="ATTENDEE" if invited else "ORGANIZER",
                organizer=GUEST if invited else HOST, calendars=[{"calendar_id": "42"}],
                updated_at=START.isoformat(),
            )
            self.guests = [{
                "participation_type": "ATTENDEE", "email": HOST if invited else GUEST,
                "decision": "UNDECIDED",
            }]
            if recurring:
                self.original = START.replace(tzinfo=None).isoformat()
                self.row.update(recurrence_id=self.original)

    def cross_zone(self, *, recurring=False, invited=False):
        self.existing(recurring=recurring, invited=invited)
        wall = "2026-01-15T09:00:00"
        if self.google:
            self.row.update(
                start={"dateTime": wall + "-05:00", "timeZone": "America/New_York"},
                end={"dateTime": wall + "-06:00", "timeZone": "America/Chicago"},
            )
            if recurring:
                self.row["originalStartTime"] = dict(self.row["start"])
                self.original = "2026-01-15T14:00:00+00:00"
        else:
            self.row.update(
                start={"date_time": wall, "time_zone": "America/New_York"},
                end={"date_time": wall, "time_zone": "America/Chicago"},
            )
            if recurring:
                self.row["recurrence_id"] = self.original = wall

    def add_guests(self, emails):
        for email in emails:
            if self.google:
                self.row["attendees"].append({"email": email})
            else:
                self.guests.append({
                    "participation_type": "ATTENDEE", "email": email, "decision": "ACCEPTED",
                })

    def respond(self, method, url, headers, params, body):
        self.calls.append((method, url))
        if "people.googleapis.com" in url:
            self.searches.append((url, params))
            assert method == "GET" and "readMask" in params
            if self.search_error:
                return self.search_error
            if "Directory" in url:
                return 200, {"people": self.contacts}
            return 200, {"results": [{"person": c} for c in self.contacts]}
        if url == GOOGLE + "/users/me/calendarList":
            item = {"id": HOST, "accessRole": self.role}
            if self.name:
                item["summary"] = self.name
            if self.primary is not None:
                item["primary"] = self.primary
            return 200, {"items": [item, *self.extra_calendars]}
        if url == YANDEX + "/user-calendars":
            return 200, {"items": [{
                "calendar_id": "42", "name": "Home", "relation_type": self.relation, "type": "USER",
                "capabilities": {
                    "can_create_events": self.writable, "can_edit_events": self.writable,
                },
            }]}
        if url == GOOGLE + "/freeBusy":
            item, = body["items"]
            assert set(item) == {"id"} and item["id"] in self.expected_guests
            self.busy_queries.append(item["id"])
            if self.busy_error:
                errors = [{"domain": "global", "reason": r} for r in self.busy_error.split()]
                return 200, {**body, "calendars": {item["id"]: {"errors": errors, "busy": []}}}
            return 200, {
                **body, "partial": self.partial,
                "calendars": {item["id"]: {"busy": [
                    {"start": START.isoformat(), "end": END.isoformat()}
                ] if self.busy else []}},
            }
        if url == YANDEX + "/free-busy/users/search":
            assert body["user_email"] in self.expected_guests
            self.busy_queries.append(body["user_email"])
            return 200, {"items": [], "partial": self.partial}
        if url == self.events and method == "GET":
            return 200, {
                "accessRole": self.role, "items": ([self.row] if self.row else []) + self.more
            }
        if method == "GET":
            if self.on_read:
                self.on_read()
            if self.read_error:
                return self.read_error
            if not self.row:
                return 404, {}
            if url.endswith("/participants/me"):
                return 200, self.guests[0]
            if url.endswith("/participants"):
                if "iteration_key" not in params:
                    return 200, {"items": [], "iteration_key": "next"}
                return 200, {"items": self.guests}
            return 200, self.row

        self.writes.append((method, url, params, body, headers.get("If-Match")))
        if self.on_write:
            self.on_write()
        if isinstance(self.failure, tuple):
            return self.failure
        if self.failure == "race":
            return 412, {}
        if method == "POST":
            self.existing()
            self.row.pop("location", None)
            if self.google:
                self.row.update(body)
            else:
                self.row.update({k: v for k, v in body.items() if k not in ("participants", "calendar_id")})
                self.guests = body["participants"]
        elif method == "DELETE":
            self.row = None
            self.notifications.append(GUEST)
            return 204, None
        elif url.endswith("/participants/me"):
            self.guests[0].update(body)
        elif self.google and body.get("attendeesOmitted"):
            self.row["attendees"][0].update(body["attendees"][0])
        else:
            self.row.update(body)
        self.row["etag" if self.google else "updated_at"] = '"new"' if self.google else END.isoformat()
        if method != "POST" or body.get("attendees") or body.get("participants"):
            self.notifications.append(GUEST)
        if self.failure == "lost":
            raise TimeoutError
        if self.failure == "cancelled":
            raise asyncio.CancelledError
        if self.failure == "wrong_item":
            return 200, dict(self.row, id="unrelated")
        if self.failure == "stale":
            return 200, {"stale": True}
        if self.failure == "mismatch":
            self.row.update(location="Wrong")
        if self.google:
            return 200, self.row
        if url.endswith("/participants/me"):
            return 200, self.guests[0]
        return (201 if method == "POST" else 200), {"event_id": self.key}

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        assert not kwargs["allow_redirects"]
        status, value = self.respond(
            method, url, kwargs["headers"], kwargs.get("params") or {}, kwargs.get("json")
        )

        async def chunks(size):
            if isinstance(value, BaseException):
                raise value
            yield json.dumps(value).encode()

        yield NS(status=status, content=NS(iter_chunked=chunks))


class MeetingsTest(harness.ProviderChat, unittest.IsolatedAsyncioTestCase):
    stop = harness.TaskTest.stop
    restart = harness.TaskTest.restart

    async def start(self, entry):
        await harness.TaskTest.start(self, entry)
        if entry is not self.service and entry.data["provider"] == "yandex":
            entry.runtime_data._verify.return_value = HOST

    async def asyncSetUp(self):
        self.owner, self.writer = harness.user(), harness.user()
        self.users = {u.id: u for u in (self.owner, self.writer)}
        self.book = harness.MemoryStore()
        self.receipts = {}
        self.mock_provider_chat()
        self.enterContext(patch.object(
            meetings, "receipt_store",
            side_effect=lambda hass, e: self.receipts.setdefault(e.entry_id, harness.MemoryStore()),
        ))
        self.chat = harness.private_chat()
        self.service = harness.entry(
            unique_id=DOMAIN, data={},
            options={
                "accounts": {}, **harness.telegram_options(self.owner.id, self.chat),
            },
        )
        self.entries = {self.service.entry_id: self.service}
        self.providers = {}
        self.blue, self.green = Provider(True), Provider(False)
        sessions = {}
        for backend in (self.blue, self.green):
            ref = backend.ref
            provider = "google" if backend.google else "yandex"
            uid, binding = provider + ":" + uuid4().hex, uuid4().hex
            self.service.options["accounts"][ref.account] = {
                "binding": binding, "provider": provider, "identity": uid,
                "features": ["calendars", "contacts"], "calendars": [ref.calendar],
                "owner_id": self.owner.id,
                "feature_read": {"calendars": list(self.users), "contacts": list(self.users)},
                "feature_propose": {"calendars": [self.writer.id]},
            }
            ops = ["calendar_list", "calendar_read", "free_busy", "calendar_write"]
            if backend.google:
                ops.append("contacts_read")
            token = uuid4().hex
            e = harness.entry(unique_id=uid, data={
                "profile": ref.account, "provider": provider, "binding": binding,
                "service_id": self.service.entry_id, "operations": ops,
                "token": {"scope": " ".join(scopes(provider, ops)), "access_token": token},
            })
            self.entries[e.entry_id] = self.providers[ref.account] = e
            sessions[("Bearer " if backend.google else "OAuth ") + token] = backend

        def request(method, url, **kwargs):
            return sessions[kwargs["headers"]["Authorization"]].request(method, url, **kwargs)

        self.enterContext(patch.object(calendars, "_session", return_value=NS(request=request)))
        self.hass = NS(
            data={}, config=NS(time_zone="UTC", language="en"),
            auth=NS(
                async_get_user=AsyncMock(side_effect=self.users.get),
                async_get_users=AsyncMock(side_effect=lambda: list(self.users.values())),
            ),
            config_entries=NS(
                async_entries=lambda domain: list(self.entries.values()),
                async_get_entry=self.entries.get,
                async_update_entry=lambda e, **kw: vars(e).update(kw),
            ),
        )
        await self.start(self.service)
        for e in self.providers.values():
            await self.start(e)

    async def select(self, backend, *, new=False):
        return await meetings.async_select(
            self.hass, self.writer.id, backend.ref,
            scope="instance" if backend.original else "single",
            event_id="" if new else backend.key, original=backend.original,
        )

    async def prepare(self, backend, action="create", person=None):
        target = await self.select(backend, new=action == "create")
        fields = {}
        if action == "create":
            if person is None:
                person = await people.async_resolve(
                    self.hass, self.writer.id, backend.ref, GUEST,
                    source="email", confirmed_email=GUEST_DOMAIN,
                )
            fields.update(title="Design", location="Room", attendees=[person])
        if action in ("create", "reschedule"):
            fields.update(start=START if action == "create" else END, minutes=60, time_zone="UTC")
        return await meetings.async_prepare(
            self.hass, self.writer.id, target, action=action, notification=backend.notify, **fields
        )

    async def prepare_addresses(self, backend, *emails):
        target = await self.select(backend, new=True)
        guests = [
            await people.async_resolve(
                self.hass, self.writer.id, backend.ref, email,
                source="email", confirmed_email=email,
            )
            for email in emails
        ]
        return await meetings.async_prepare(
            self.hass, self.writer.id, target, action="create", notification=backend.notify,
            title="Planning", location="Studio", attendees=guests,
            start=START, minutes=60, time_zone="UTC",
        )

    def resolve(self, query, **kwargs):
        return people.async_resolve(self.hass, self.writer.id, self.blue.ref, query, **kwargs)

    async def test_ambiguous_unknown_directory_and_no_access(self):
        for rows, error in (
            ([], "unknown_person"),
            ([CONTACT, dict(CONTACT, resourceName="people/2")], "clarify_person"),
            ([dict(CONTACT, emailAddresses=[{"value": GUEST}, {"value": HOST}])], "clarify_address"),
            ([dict(CONTACT, emailAddresses=[{"value": GUEST}, {"value": GUEST.lower()}])],
             "clarify_address"),
            ([CONTACT] * 30, "clarify_person"),
            ([CONTACT] * 29 + [dict(CONTACT, emailAddresses=[{"value": " "}])], "clarify_person"),
            ([CONTACT] * 29 + [dict(CONTACT, emailAddresses=[{"value": "broken"}])], "invalid_email"),
        ):
            self.blue.contacts = rows
            with self.assertRaisesRegex(Problem, error):
                await self.resolve("Lee")
        self.assertFalse(self.sent)
        self.assertFalse(self.blue.writes)
        count = len(self.blue.searches)
        for call in (
            self.resolve("Lee", source="directory"),
            self.resolve(GUEST, source="email"),
            self.resolve(GUEST, source="email", confirmed_email=HOST),
            people.async_resolve(self.hass, "absent", self.blue.ref, "Lee"),
        ):
            with self.assertRaises(Problem):
                await call
        self.assertEqual(len(self.blue.searches), count)
        self.assertEqual((await self.resolve(GUEST, source="email", confirmed_email=GUEST)).email, GUEST)
        self.blue.contacts = [CONTACT]
        data = self.providers["blue"].data
        data["operations"].append("directory_read")
        data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
        self.assertEqual((await self.resolve("Lee", source="directory")).email, GUEST)
        self.assertIn("searchDirectoryPeople", self.blue.searches[-1][0])

    async def test_capped_google_page_offers_unique_names_exact_first(self):
        fuzzy = dict(CONTACT, names=[{"displayName": "Leena Pace"}], nicknames=[])
        exact = dict(CONTACT, resourceName="people/two", names=[{"displayName": "Leon Franks"}])
        self.blue.contacts = [fuzzy] * 27 + [CONTACT, exact, exact]
        with self.assertRaises(people.ClarifyPerson) as caught:
            await self.resolve("Lee")
        self.assertEqual(caught.exception.names, ("Leslie Reed", "Leon Franks", "Leena Pace"))
        self.blue.contacts[0] = {"resourceName": "people/broken", "names": [{"displayName": 42}]}
        with self.assertRaisesRegex(Problem, "contact_server"):
            await self.resolve("Lee")

    async def test_longer_nickname_does_not_hide_the_full_names(self):
        nickname = [{"value": "Lee from the work chat"}, {"value": "Lee"}]
        self.blue.contacts = [
            dict(CONTACT, resourceName=f"people/{name}", names=[{"displayName": f"Lee {name}"}], nicknames=nickname)
            for name in ("Kim", "Park")
        ]
        with self.assertRaises(people.ClarifyPerson) as caught:
            await self.resolve("Lee")
        self.assertEqual(set(caught.exception.names), {"Lee Kim", "Lee Park"})
        self.assertEqual({name for _, _, name in caught.exception.choices}, {"Lee Kim", "Lee Park"})

    async def test_google_stem_query_only_supplies_suggestions_after_zero_results(self):
        request = self.blue.respond
        person = dict(CONTACT, names=[{"displayName": "Кристина Орлова"}])
        queries = []
        fallback = {"results": [{"person": person}]}

        def contact_search(method, url, headers, params, body):
            if "people.googleapis.com" not in url:
                return request(method, url, headers, params, body)
            query = params["query"]
            queries.append(query)
            if query == "Кристи":
                return 200, fallback
            return 200, {"people": []} if "Directory" in url else {"results": []}

        with patch.object(self.blue, "respond", side_effect=contact_search):
            with self.assertRaises(people.UnknownPerson) as caught:
                await self.resolve("Кристинка")
            self.assertEqual(caught.exception.names, ("Кристина Орлова",))
            self.assertEqual(queries, ["", "Кристинка", "Кристи"])

            # Even a row matching the full query is evidence for a suggestion only.
            person["nicknames"] = [{"value": "Кристинка"}]
            with self.assertRaises(people.UnknownPerson) as caught:
                await self.resolve("Кристинка")
            self.assertEqual(caught.exception.names, ("Кристина Орлова",))

            fallback["results"] *= 30
            with self.assertRaises(people.UnknownPerson) as caught:
                await self.resolve("Кристинка")
            self.assertEqual(caught.exception.names, ())

            fallback["results"] = [{}]
            with self.assertRaises(people.UnknownPerson) as caught:
                await self.resolve("Кристинка")
            self.assertEqual(caught.exception.names, ())

            fallback = TimeoutError()
            with self.assertRaises(people.UnknownPerson):
                await self.resolve("Кристинка")
            fallback = asyncio.CancelledError()
            with self.assertRaises(asyncio.CancelledError):
                await self.resolve("Кристинка")

            data = self.providers["blue"].data
            data["operations"].append("directory_read")
            data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
            queries.clear()
            with self.assertRaises(people.UnknownPerson):
                await self.resolve("Кристинка", source="directory")
            self.assertEqual(queries, ["Кристинка"])
        self.blue.contacts = [dict(person, nicknames=[])]
        with self.assertRaises(people.UnknownPerson) as caught:
            await self.resolve("Кристинкой")
        self.assertEqual(caught.exception.names, ("Кристина Орлова",))
        self.assertEqual([params["query"] for _, params in self.blue.searches], ["", "Кристинкой"])

    async def test_google_stem_query_times_out_without_changing_the_exact_miss(self):
        queries = []
        person = dict(CONTACT, names=[{"displayName": "Кристина Орлова"}])

        async def search(session, grant, query, directory):
            queries.append(query)
            if query == "Кристи":
                await asyncio.sleep(0)
                return {"results": [{"person": person}]}
            return {"results": []}

        with patch.object(people, "_google", side_effect=search), \
                patch.object(people, "_STEM_TIMEOUT", 0):
            with self.assertRaises(people.UnknownPerson) as caught:
                await self.resolve("Кристинка")
        self.assertEqual(caught.exception.names, ())
        self.assertEqual(queries, ["", "Кристинка", "Кристи"])

    async def test_contacts_reader_needs_an_allowed_position_and_cannot_schedule(self):
        reads = self.service.options["accounts"]["blue"]["feature_read"]
        reads["calendars"] = [self.owner.id]
        await self.restart()
        person = await self.resolve("Lee")
        calls = list(self.blue.calls)
        with self.assertRaisesRegex(Problem, "no_access"):
            await people.async_resolve(
                self.hass, self.writer.id, CalendarRef("blue", "other"), "Lee"
            )
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.resolve(GUEST, source="email", confirmed_email=GUEST)
        with self.assertRaisesRegex(Problem, "no_access"):
            await people.verify(
                self.hass, self.writer.id, self.blue.ref, person.binding, person.proof()
            )
        with self.assertRaisesRegex(Problem, "no_access"):
            await people.async_openings(
                self.hass, self.writer.id, self.blue.ref, [person], START, END, 30
            )
        self.assertEqual(self.blue.calls, calls)

    async def test_confirmation_preserves_exact_local_part(self):
        for backend in (self.blue, self.green):
            for confirmation in (GUEST.lower(), GUEST.upper()):
                with self.assertRaisesRegex(Problem, "clarify_address"):
                    await people.async_resolve(
                        self.hass, self.writer.id, backend.ref, GUEST,
                        source="email", confirmed_email=confirmation,
                    )
            person = await people.async_resolve(
                self.hass, self.writer.id, backend.ref, GUEST_DOMAIN,
                source="email", confirmed_email=GUEST,
            )
            self.assertEqual((person.email, person.query), (GUEST, GUEST))
            self.assertFalse(backend.writes)
        self.assertFalse(self.sent)

    async def test_literal_proof_requires_target_calendar_and_binding(self):
        person = await self.resolve(GUEST, source="email", confirmed_email=GUEST)
        binding = self.providers["green"].data["binding"]
        for invalid in (replace(person, via=self.green.ref), replace(person, binding=binding)):
            with self.assertRaisesRegex(Problem, "^no_access$"):
                await self.prepare(self.green, person=invalid)
        self.assertFalse(self.sent)
        result = await self.prepare(self.green, person=replace(person, via=self.green.ref, binding=binding))
        self.assertEqual(result.status, "pending")
        proposal = Proposal.load(self.book.data["pending"][0]["proposal"])
        self.assertEqual(proposal.meeting.proofs, (person.proof(),))
        self.assertFalse(self.blue.writes + self.green.writes)

    async def test_contact_local_part_change_blocks_approval(self):
        person = await self.resolve("Lee")
        self.assertEqual(person.email, GUEST)
        self.blue.contacts = [
            dict(CONTACT, emailAddresses=[{"value": GUEST}, {"value": GUEST_DOMAIN}])
        ]
        self.assertEqual(await self.resolve("Lee"), person)
        self.blue.contacts = [CONTACT]
        await self.prepare(self.blue, person=person)
        self.blue.contacts = [dict(CONTACT, emailAddresses=[{"value": GUEST.lower()}])]
        changed = await self.resolve("Lee")
        self.assertNotEqual(changed.fingerprint, person.fingerprint)
        await self.tap("Approve")
        self.assertFalse(self.blue.writes)
        self.assertFalse(self.blue.notifications)

    async def test_contact_changed_after_review_and_openings(self):
        person = await self.resolve("lee")
        self.assertEqual([params["query"] for _, params in self.blue.searches], ["", "lee"])
        self.assertTrue((await people.async_openings(
            self.hass, self.writer.id, self.blue.ref, [person], START, END, 30
        )).slots)
        await self.prepare(self.blue, person=person)
        self.blue.contacts = [dict(CONTACT, resourceName="people/other")]
        await self.tap("Approve")
        self.assertFalse(self.blue.writes)
        self.assertFalse(self.green.writes)

    async def test_cross_account_proof_survives_restart_and_uses_the_inviting_calendar(self):
        profiles = self.service.options["accounts"]
        profiles["blue"]["feature_read"]["calendars"] = []
        profiles["green"]["feature_read"]["contacts"] = []
        await self.restart()
        person = await self.resolve("Lee")
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.prepare(self.green, person=replace(person, binding="old"))
        result = await self.prepare(self.green, person=person)
        saved = self.book.data["pending"][0]["proposal"]
        proposal = Proposal.load(saved)
        self.assertEqual(proposal.meeting.proofs, ((*person.proof(), "blue"),))
        self.assertEqual(proposal.meeting.contact_proof_accounts(proposal.account), {"blue": {"contacts_read"}})
        self.assertTrue(proposal.permitted(self.service.runtime_data, self.writer.id, self.owner.id))
        for user in (self.owner.id, self.writer.id):
            with patch.dict(profiles["blue"]["feature_read"], contacts=[uid for uid in self.users if uid != user]):
                self.assertFalse(proposal.permitted(Settings.from_options(self.service.options), self.writer.id, self.owner.id))
        for proof in ((*person.proof(), "green"), (GUEST, "email", GUEST, "", "blue")):
            invalid = replace(proposal, meeting=replace(proposal.meeting, proofs=(proof,)))
            self.assertFalse(invalid.dispatchable())
        self.assertFalse(self.blue.busy_queries)
        await self.restart()
        await self.open_request(result.request_id)
        self.assertIn(GUEST, self.sent[-1]["message"])
        await self.tap("Approve")
        self.assertEqual(self.green.notifications, [GUEST])
        self.assertEqual(set(self.green.busy_queries), {GUEST})
        self.assertFalse(self.blue.writes)

    async def test_card_edits_keep_cross_account_proofs(self):
        added = "added@example.invalid"
        self.green.expected_guests.add(added)
        person = await self.resolve("Lee")
        await self.prepare(self.green, person=person)
        proof = (*person.proof(), "blue")
        for button, text in (
            ("Title", "Sample planning"), ("Time and duration", "45"), ("Location", "Sample room"), ("Add guest", added),
        ):
            await self.tap("Edit")
            await self.tap(button)
            await self.reply(text)
            draft = Proposal.load(self.book.data["pending"][0]["proposal"])
            self.assertIn(proof, draft.meeting.proofs)
            self.assertTrue(draft.dispatchable())
        self.assertEqual((draft.title, draft.content), ("Sample planning", "Sample room"))
        self.assertEqual(draft.attendees, (added, GUEST))
        self.assertEqual(draft.meeting.contact_proof_accounts(draft.account), {"blue": {"contacts_read"}})

        # The contact account's grant still decides after the edits.
        contacts, self.blue.contacts = self.blue.contacts, []
        await self.tap("Approve")
        self.assertFalse(self.green.writes)
        self.blue.contacts = contacts
        await self.open_request(self.book.data["pending"][0]["id"])
        await self.tap("Approve")
        (_, _, _, body, _), = self.green.writes
        self.assertEqual([row["email"] for row in body["participants"]], [added, GUEST])
        self.assertFalse(self.blue.writes)

    async def test_cross_account_revocation_during_dispatch_blocks_the_invitation(self):
        entry = self.providers["blue"]
        data = entry.data
        data["operations"].append("directory_read")
        data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
        result = await self.prepare(self.green, person=await self.resolve("Lee", source="directory"))
        proposal = Proposal.load(self.book.data["pending"][0]["proposal"])
        self.assertEqual(proposal.meeting.contact_proof_accounts(proposal.account), {"blue": {"directory_read"}})
        check = accounts.async_check_proposal
        for operations, scope in (
            ([op for op in data["operations"] if op != "directory_read"], data["token"]["scope"]),
            (data["operations"], data["token"]["scope"] + " changed-synthetic-consent"),
        ):
            with self.subTest(operations=operations):
                async def revoke_after_proof(*args, **kwargs):
                    await check(*args, **kwargs)
                    entry.data = {**data, "operations": operations, "token": {**data["token"], "scope": scope}}

                await self.open_request(result.request_id)
                with patch.object(accounts, "async_check_proposal", side_effect=revoke_after_proof):
                    await self.tap("Approve")
                self.assertFalse(self.green.writes)
                self.assertFalse(self.book.data["pending"][0]["uncertain"])
                entry.data = data

    async def test_create_private_decision_and_exact_notification(self):
        for backend in (self.blue, self.green):
            result = await self.prepare(backend)
            self.assertEqual(result.status, "pending")
            self.assertEqual(await meetings.async_status(
                self.hass, self.writer.id, backend.ref, result.request_id
            ), "pending")
            self.assertFalse(backend.writes)
            for text in (
                "Create meeting and invite", GUEST, "Room", "Duration in minutes", "Notifications",
                f"Start: {START:%A, %-d %B %Y}, 12:00\n", f"End: {END:%A, %-d %B %Y}, 13:00\n",
            ):
                self.assertIn(text, self.sent[-1]["message"])
            self.assertNotIn("Task storage", self.sent[-1]["message"])
            await asyncio.gather(self.tap("Approve"), self.tap("Approve"))
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            self.assertIn(
                f"Create meeting and invite · Design · {backend.ref.account}",
                self.sent[-1]["message"],
            )
            self.assertEqual(backend.notifications, [GUEST])
            self.assertEqual(set(backend.busy_queries), {GUEST})
            self.assertEqual(await meetings.async_status(
                self.hass, self.writer.id, backend.ref, result.request_id
            ), "applied")
            with self.assertRaises(Problem):
                await meetings.async_status(self.hass, self.owner.id, backend.ref, result.request_id)
            (method, url, params, body, match), = backend.writes
            self.assertEqual((method, url, match), ("POST", backend.events, None))
            if backend.google:
                self.assertEqual(params["sendUpdates"], "all")
                self.assertEqual(body["id"], meeting_api.insert_id(result.request_id))
                self.assertEqual(body["attendees"], [{"email": GUEST}])
            else:
                self.assertEqual(body["calendar_id"], "42")
                self.assertEqual(body["participants"], [{"participation_type": "ATTENDEE", "email": GUEST}])
                self.assertEqual(body["start"]["date_time"], START.replace(tzinfo=None).isoformat())

    def calendar_only(self, backend):
        entry = self.providers[backend.ref.account]
        operations = ["calendar_list", "calendar_read", "calendar_write"]
        entry.data["operations"] = operations
        entry.data["token"]["scope"] = " ".join(scopes(entry.data["provider"], operations))
        entry.runtime_data._verify.return_value = None

    async def prepare_solo(self, backend, **changes):
        fields = {"title": "Personal appointment", "start": START, "minutes": 60, "time_zone": "UTC"}
        return await meetings.async_prepare(
            self.hass, self.writer.id, await self.select(backend, new=True),
            action="create", notification=backend.notify, **{**fields, **changes},
        )

    async def test_solo_events_check_calendar_and_write_only_after_private_approval(self):
        for backend, lang in ((self.blue, "en"), (self.green, "ru")):
            with self.subTest(provider=backend.ref.account):
                self.calendar_only(backend)
                if not backend.google:
                    entry = self.providers[backend.ref.account]
                    self.assertNotIn("login:email", entry.data["token"]["scope"].split())
                    with self.assertRaisesRegex(Problem, "yandex_organizer"):
                        await self.prepare(backend)
                self.hass.config.language = lang
                backend.existing()
                conflict = await self.prepare_solo(backend)
                self.assertEqual(conflict.status, "meeting_conflict")
                self.assertIsNone(conflict.request_id)
                self.assertTrue(conflict.alternatives)
                self.assertFalse(backend.writes)

                backend.row = None
                fields = {} if backend.google else {"attendees": [], "location": ""}
                prepared = await self.prepare_solo(backend, **fields)
                self.assertEqual(prepared.status, "pending")
                status_args = (self.hass, self.writer.id, backend.ref, prepared.request_id)
                self.assertEqual(await meetings.async_status(*status_args), "pending")
                self.assertFalse(backend.writes)
                screen = self.sent[-1]
                self.assertEqual(screen["chat_id"], self.chat)
                label = "Create calendar event" if backend.google else "Создать событие в календаре"
                self.assertIn(label, screen["message"])
                for field in ("attendees", "meeting_notification"):
                    self.assertNotIn(self.service.runtime_data.message(field, lang), screen["message"])

                await self.tap(self.service.runtime_data.message("approve", lang))
                self.assertEqual(await meetings.async_status(*status_args), "applied")
                (method, url, params, body, match), = backend.writes
                self.assertEqual((method, url, match), ("POST", backend.events, None))
                self.assertNotIn("location", body)
                self.assertEqual(body["attendees" if backend.google else "participants"], [])
                if backend.google:
                    self.assertEqual(params["sendUpdates"], "none")
                    self.assertEqual(body["id"], meeting_api.insert_id(prepared.request_id))
                self.assertFalse(backend.searches)
                self.assertFalse(backend.busy_queries)
                self.assertFalse(backend.notifications)

    async def test_yandex_solo_event_receipt_survives_default_address_change(self):
        entry = self.providers["green"]
        prepared = await self.prepare_solo(self.green)
        self.green.read_error = (503, {})
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        _, event_id = self.receipts[entry.entry_id].data[prepared.request_id]
        self.assertEqual(event_id, self.green.key)

        await self.restart()
        new_address = "changed@example.invalid"
        entry.runtime_data._verify.return_value = new_address
        self.green.read_error = None
        await self.open_request(prepared.request_id)
        await self.tap("Check result")
        self.assertEqual(
            entry.runtime_data.calendar_organizer,
            digest(entry.data["binding"] + "\n" + new_address),
        )
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.green.writes), 1)

    async def test_solo_event_location_edit_is_reviewed_before_writing(self):
        for backend in (self.blue, self.green):
            with self.subTest(provider=backend.ref.account):
                self.calendar_only(backend)
                prepared = await self.prepare_solo(backend, location="Original office")
                approve = self.decision("Approve")
                await self.tap("Edit")
                await self.tap("Clear location")
                self.assertEqual(self.book.data["pending"][0]["proposal"]["content"], "")
                await self.tap("Edit")
                self.assertNotIn("Clear location", self.buttons())
                await self.tap("Location")
                await self.reply_edit(self.sent[-1]["message_id"])
                self.assertIn("New office", self.sent[-1]["message"])
                await self.assert_card_redrawn(*approve, "Approve")
                self.assertFalse(backend.writes)
                await self.tap("Approve")
                (_, _, _, body, _), = backend.writes
                self.assertEqual(body["location"], "New office")
                self.assertEqual(await meetings.async_status(
                    self.hass, self.writer.id, backend.ref, prepared.request_id,
                ), "applied")

    async def test_meeting_title_and_time_edits_keep_the_draft_until_approved(self):
        tz = ZoneInfo("Europe/Istanbul")
        start = START.astimezone(tz)
        prepared = await self.prepare_solo(
            self.blue, start=start, time_zone=str(tz), minutes=30,
        )
        approve = self.decision("Approve")
        await self.tap("Edit")
        old_title = self.decision("Title")
        self.assertEqual(set(self.buttons()), {"Title", "Time and duration", "Location", "Add guest", "Back"})
        await self.tap("Back")
        await self.assert_used(*old_title)
        await self.tap("Edit")
        await self.tap("Title")
        self.assertTrue(self.sent[-1]["force_reply"])
        await self.reply("  Updated <appointment>  ")
        self.assertIn("Updated &lt;appointment&gt;", self.sent[-1]["message"])
        self.assertIn("Details changed. Review again.", self.sent[-1]["message"])
        next_day = start.date() + timedelta(days=1)
        for value, expected, minutes in (
            ("60", start, 60),
            ("10:30 45", start.replace(hour=10, minute=30), 45),
            ("09:00–10:30", start.replace(hour=9), 90),
            (f"{next_day} 11:00 20", start.replace(hour=11) + timedelta(days=1), 20),
            (f"{next_day} 09:00-10:30", start.replace(hour=9) + timedelta(days=1), 90),
        ):
            with self.subTest(value=value):
                await self.tap("Edit")
                await self.tap("Time and duration")
                await self.reply(value)
                saved = Proposal.load(self.book.data["pending"][0]["proposal"])
                self.assertEqual(
                    (saved.start, saved.end, saved.title),
                    (expected.isoformat(), (expected + timedelta(minutes=minutes)).isoformat(),
                     "Updated <appointment>"),
                )
        await self.assert_card_redrawn(*approve, "Approve")
        self.assertFalse(self.blue.writes)
        await self.tap("Approve")
        (_, _, _, body, _), = self.blue.writes
        self.assertEqual(body["summary"], "Updated <appointment>")
        self.assertEqual(body["start"]["dateTime"], saved.start)
        self.assertEqual(body["end"]["dateTime"], saved.end)
        self.assertEqual(await meetings.async_status(
            self.hass, self.writer.id, self.blue.ref, prepared.request_id,
        ), "applied")

    async def test_invalid_meeting_times_and_conflicts_preserve_the_draft(self):
        await self.prepare_solo(self.blue, start=END, time_zone="America/New_York")
        original, = self.book.data["pending"]
        approve = self.decision("Approve")
        local_start = START.astimezone(ZoneInfo("America/New_York"))
        self.blue.existing()
        for field, value, error in (
            ("Title", " ", "Enter a title"),
            ("Title", "line\nbreak", "Enter a title"),
            ("Title", "x" * 1025, "Enter a title"),
            ("Location", "&" * 1000, "The complete text does not fit"),
            ("Time and duration", "0", "Enter 1 to 1440 minutes"),
            ("Time and duration", "1441", "Enter 1 to 1440 minutes"),
            ("Time and duration", "25:00 30", "Enter 1 to 1440 minutes"),
            ("Time and duration", "12:00-11:00", "Enter 1 to 1440 minutes"),
            ("Time and duration", "2027-03-14 02:30 60", "Enter 1 to 1440 minutes"),
            ("Time and duration", "2027-11-07 01:30 15", "Enter 1 to 1440 minutes"),
            ("Time and duration", "2027-11-07 00:30-01:30", "Enter 1 to 1440 minutes"),
            ("Time and duration", f"{local_start:%H:%M} 30", "The change was not saved. That time is busy."),
        ):
            with self.subTest(value=value):
                await self.tap("Edit")
                await self.tap(field)
                await self.reply(value)
                text = self.sent[-1]["message"]
                self.assertTrue(text.startswith(error), text)
                self.assertIn(original["proposal"]["title"], text)
                self.assertIn("Approve", self.buttons())
                self.assertEqual(self.book.data["pending"], [original])
                self.assertFalse(self.blue.writes)
        await self.assert_card_redrawn(*approve, "Approve")
        self.blue.row.update(meeting_api.times(True, END, END + timedelta(minutes=30), "UTC"))
        await self.tap("Approve")
        self.assertNotIn("Approve", self.buttons())
        self.assertEqual(self.book.data["pending"], [original])
        self.assertFalse(self.blue.writes)

    async def test_guest_edits_check_availability_and_bind_yandex_organizer(self):
        for backend in (self.blue, self.green):
            with self.subTest(provider=backend.ref.account):
                prepared = await self.prepare_solo(backend)
                original, = self.book.data["pending"]
                for address, error in (
                    ("Name <bad@example.invalid>", "Check the email address"),
                    (HOST.upper(), "The organizer is already part of the meeting."),
                ):
                    await self.open_request(prepared.request_id)
                    await self.tap("Edit")
                    await self.tap("Add guest")
                    await self.reply(address)
                    self.assertIn(error, self.sent[-1]["message"])
                    self.assertEqual(self.book.data["pending"], [original])
                if backend.google:
                    await self.open_request(prepared.request_id)
                    await self.tap("Edit")
                    await self.tap("Add guest")
                    backend.busy = True
                    await self.reply(GUEST)
                    self.assertIn("The change was not saved. That time is busy.", self.sent[-1]["message"])
                    self.assertEqual(self.book.data["pending"], [original])
                    backend.busy = False
                    backend.busy_error = "notFound"
                await self.open_request(prepared.request_id)
                await self.tap("Edit")
                await self.tap("Add guest")
                await self.reply("pat..reed@example.invalid")
                self.assertIn("Check the email address and try again.", self.sent[-1]["message"])
                self.assertEqual(self.book.data["pending"], [original])
                await self.open_request(prepared.request_id)
                await self.tap("Edit")
                await self.tap("Add guest")
                await self.reply(GUEST_DOMAIN)
                saved = Proposal.load(self.book.data["pending"][0]["proposal"])
                self.assertEqual(saved.attendees, (GUEST,))
                self.assertEqual(saved.meeting.proofs, ((GUEST, "email", GUEST, ""),))
                self.assertIn(GUEST, backend.busy_queries)
                organizer = self.providers[backend.ref.account].runtime_data.calendar_organizer
                self.assertEqual(saved.revision, "new" if backend.google else organizer)
                if not backend.google:
                    self.assertTrue(organizer)
                self.assertEqual(saved.meeting.unchecked, (GUEST,) if backend.google else ())
                await self.tap("Edit")
                await self.tap("Add guest")
                await self.reply(GUEST.lower())
                self.assertIn("already on the guest list", self.sent[-1]["message"])
                self.assertEqual(Proposal.load(self.book.data["pending"][0]["proposal"]), saved)
                await self.open_request(prepared.request_id)
                await self.tap("Edit")
                await self.tap("Clear guests")
                self.assertEqual(self.book.data["pending"], [original])
                self.assertIn("Create calendar event", self.sent[-1]["message"])
                self.assertFalse(backend.writes)
                await self.tap("Approve")
                self.assertEqual(len(backend.writes), 1)
                self.assertFalse(backend.notifications)

    async def test_guest_edit_sorts_proofs_and_enforces_the_limit_before_approval(self):
        backend = self.green
        guests = tuple(f"guest{i:02}@example.invalid" for i in range(24))
        first = "First@example.invalid"
        backend.expected_guests.update((*guests, first))
        prepared = await self.prepare_addresses(backend, *guests)
        await self.tap("Edit")
        await self.tap("Add guest")
        await self.reply(first)
        saved, = self.book.data["pending"]
        draft = Proposal.load(saved["proposal"])
        self.assertEqual(draft.attendees, (first, *guests))
        self.assertEqual(tuple(proof[0] for proof in draft.meeting.proofs), draft.attendees)
        await self.tap("Edit")
        await self.tap("Add guest")
        await self.reply("extra@example.invalid")
        self.assertIn("A meeting can have up to 25 guests.", self.sent[-1]["message"])
        self.assertEqual(self.book.data["pending"], [saved])
        self.assertFalse(backend.writes)
        await self.open_request(prepared.request_id)
        await self.tap("Approve")
        (_, _, _, body, _), = backend.writes
        self.assertEqual([row["email"] for row in body["participants"]], list(draft.attendees))

    async def test_recent_solo_and_invitation_decisions_keep_their_labels_after_restart(self):
        for backend, lang, cases in (
            (self.blue, "en", (
                (self.prepare, "reject", "rejected", "Create meeting and invite"),
                (self.prepare_solo, "approve", "applied", "Create calendar event"),
            )),
            (self.green, "ru", (
                (self.prepare_solo, "reject", "rejected", "Создать событие в календаре"),
                (self.prepare, "approve", "applied", "Создать встречу и пригласить"),
            )),
        ):
            with self.subTest(language=lang):
                self.hass.config.language = lang
                decisions = []
                for prepare, action, outcome, label in cases:
                    prepared = await prepare(backend)
                    self.assertEqual(prepared.status, "pending")
                    await self.tap(self.service.runtime_data.message(action, lang))
                    status_args = (self.hass, self.writer.id, backend.ref, prepared.request_id)
                    self.assertEqual(await meetings.async_status(*status_args), outcome)
                    decisions.append((status_args, outcome, label))

                await self.restart()
                await self.open_menu()
                await self.tap(self.service.runtime_data.message("recent", lang))
                entries = self.sent[-1]["message"].split("\n\n")
                for status_args, outcome, label in decisions:
                    self.assertEqual(await meetings.async_status(*status_args), outcome)
                    outcome_label = self.service.runtime_data.message(outcome, lang)
                    self.assertTrue(any(
                        entry.startswith(f"{label} — {outcome_label}\n")
                        and entry.endswith(f" · {backend.ref.account}") for entry in entries
                    ))

    async def test_solo_event_rejects_blank_title_and_invalid_location(self):
        for fields in (
            {"title": ""}, {"title": "   "}, {"location": "   "},
            {"location": False}, {"location": 0},
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(Problem, "invalid_meeting"):
                await self.prepare_solo(self.blue, **fields)
        self.assertFalse(self.sent)
        self.assertFalse(self.blue.writes)

    async def test_guest_order_and_lowercased_provider_readback(self):
        first = "alex@example.invalid"
        for backend in (self.blue, self.green):
            backend.expected_guests.add(first)
            result = await self.prepare_addresses(backend, GUEST, first)
            pending = telegram.get_reviews(self.hass, owner_id=self.owner.id)._book.pending[result.request_id]
            self.assertEqual(pending.proposal.attendees, (first, GUEST))
            self.assertEqual(set(backend.busy_queries), {first, GUEST})

            def lowercase_guests():
                if backend.google:
                    backend.row["attendees"] = [
                        dict(a, email=a["email"].lower()) for a in backend.row["attendees"]
                    ]
                else:
                    backend.guests = [dict(a, email=a["email"].lower()) for a in backend.guests]

            backend.on_read = lowercase_guests
            await self.tap("Approve")
            self.assertEqual(await meetings.async_status(
                self.hass, self.writer.id, backend.ref, result.request_id
            ), "applied")
            (_, _, _, body, _), = backend.writes
            sent = body["attendees" if backend.google else "participants"]
            self.assertEqual([a["email"] for a in sent], [first, GUEST])
            saved = backend.row["attendees"] if backend.google else backend.guests
            self.assertEqual([a["email"] for a in saved], [first, GUEST.lower()])

    async def test_reject_duplicate_guests_and_self_by_comparison_key(self):
        for backend in (self.blue, self.green):
            with self.assertRaisesRegex(Problem, "invalid_meeting"):
                await self.prepare_addresses(backend, GUEST, GUEST.lower())
            with self.assertRaisesRegex(Problem, "clarify_person"):
                await self.prepare_addresses(backend, HOST.upper())
            backend.existing()
            backend.add_guests([GUEST.lower()])
            with self.assertRaisesRegex(Problem, "partial"):
                await self.select(backend)
            self.assertFalse(backend.busy_queries)
            self.assertFalse(backend.writes)
        self.assertFalse(self.sent)

    async def test_yandex_default_address_is_never_a_guest(self):
        entry = self.providers["green"]
        entry.runtime_data._verify.return_value = HOST.upper()
        target = await self.select(self.green, new=True)
        organizer, other = [
            await people.async_resolve(
                self.hass, self.writer.id, self.green.ref, email,
                source="email", confirmed_email=email.replace("@example.invalid", "@EXAMPLE.INVALID"),
            )
            for email in (HOST, GUEST)
        ]
        for guests in ([organizer], [other, organizer]):
            with self.assertRaisesRegex(Problem, "clarify_person"):
                await meetings.async_prepare(
                    self.hass, self.writer.id, target, action="create", notification="provider",
                    title="Planning", location="Studio", attendees=guests,
                    start=START, minutes=60, time_zone="UTC",
                )
        self.assertFalse(any("free-busy" in url for _, url in self.green.calls))
        self.assertFalse(telegram.get_reviews(self.hass, owner_id=self.owner.id)._book.pending)
        self.assertFalse(self.sent)
        self.assertFalse(self.green.writes)

    async def test_yandex_create_needs_both_consent_and_valid_default_address(self):
        entry = self.providers["green"]
        token = entry.data["token"]
        for email in (None, "invalid", "bad@example", "bad address@example.invalid"):
            entry.runtime_data._verify.return_value = email
            with self.assertRaisesRegex(Problem, "yandex_organizer"):
                await self.prepare(self.green)
        entry.runtime_data._verify.return_value = HOST
        token["scope"] = " ".join(s for s in token["scope"].split() if s != "login:email")
        with self.assertRaisesRegex(Problem, "yandex_organizer"):
            await self.prepare(self.green)
        self.assertFalse(self.sent)
        self.assertFalse(self.green.writes)
        self.assertNotIn("login:email", token["scope"])
        entry.runtime_data._verify.return_value = None
        self.green.existing()
        await self.prepare(self.green, "cancel")
        await self.tap("Approve")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual([w[0] for w in self.green.writes], ["DELETE"])

    async def test_yandex_owner_refresh_rejects_changed_identity_before_queueing(self):
        runtime = self.providers["green"].runtime_data
        adapter = runtime.meetings
        availability = adapter.availability

        async def change_after_requester_check(user, *args, **kwargs):
            result = await availability(user, *args, **kwargs)
            if user == self.writer.id:
                runtime._verify.return_value = GUEST.upper()
            return result

        with patch.object(adapter, "availability", change_after_requester_check):
            with self.assertRaisesRegex(Problem, "unavailable"):
                await self.prepare(self.green)
        self.assertFalse(telegram.get_reviews(self.hass, owner_id=self.owner.id)._book.pending)
        self.assertFalse(self.sent)
        self.assertFalse(self.green.writes)

    async def test_yandex_rechecks_organizer_at_review_and_final_dispatch(self):
        entry = self.providers["green"]
        result = await self.prepare(self.green)
        runtime = entry.runtime_data
        old = self.decision("Approve")
        for email in (GUEST.upper(), None, "other@example.invalid"):
            runtime._verify.return_value = email
            await self.open_request(result.request_id)
            self.assert_redacted()
        runtime._verify.return_value = HOST
        await self.click(*old)
        self.assertFalse(self.green.writes)
        await self.open_request(result.request_id)
        check = accounts.async_check_proposal

        async def change_before_owner_check(*args, **kwargs):
            await check(*args, **kwargs)
            runtime._verify.return_value = GUEST.upper()

        with patch.object(accounts, "async_check_proposal", change_before_owner_check):
            await self.tap("Approve")
        self.assertEqual(runtime._verify.return_value, GUEST.upper())
        self.assertFalse(self.green.writes)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        # Simulate a retained approval from before organizer verification.
        self.book.data["pending"][0]["proposal"]["revision"] = "new"
        await self.restart()
        entry.runtime_data._verify.return_value = GUEST
        await self.open_request(result.request_id)
        self.assert_redacted()
        self.assertFalse(self.green.writes)

    async def test_yandex_create_binds_readback_without_exposing_the_organizer(self):
        entry = self.providers["green"]
        self.service.options["accounts"]["green"]["features"] = ["calendars"]
        self.green.relation = "SHARED"
        await self.restart()
        entry.runtime_data._verify.return_value = HOST.upper()
        result = await self.prepare(self.green)
        p = self.book.data["pending"][0]["proposal"]
        self.assertEqual((p["source"], p["destination"]), ("42", "42"))
        self.assertEqual(p["revision"], digest(entry.data["binding"] + "\n" + HOST))
        self.assertNotIn(p["revision"], str(self.sent))
        self.assertNotIn(HOST, str((
            self.sent, self.book.data, entry.data, accounts.summary(entry)
        )).lower())
        self.green.read_error = (503, {})
        await self.tap("Approve")
        self.assertNotIn(HOST, str(self.green.writes).lower())
        self.read_only(self.green)
        await self.restart()
        entry.runtime_data._verify.return_value = None
        self.green.read_error = None
        await self.open_request(result.request_id)
        self.green.row["organizer"] = "wrong@example.invalid"
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.green.row["organizer"] = HOST
        self.green.add_guests([HOST.upper()])
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.green.guests[-1]["participation_type"] = "ORGANIZER"
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.green.writes), 1)
        self.assertEqual(self.green.notifications, [GUEST])

    async def test_legacy_yandex_create_receipt_needs_no_new_consent(self):
        result = await self.prepare(self.green)
        self.green.read_error = (503, {})
        await self.tap("Approve")
        entry = self.providers["green"]
        saved = self.book.data["pending"][0]["proposal"]
        saved["revision"] = "new"
        receipt = self.receipts[entry.entry_id].data[result.request_id]
        legacy = json.loads(json.dumps(saved))
        for key in ("builtin", *PREVIOUS):
            legacy.pop(key, None)
        for key in ("calendar_name", "previous_zones", "unchecked", "contact_candidates"):
            legacy["meeting"].pop(key, None)
        receipt[0] = digest(json.dumps(legacy, sort_keys=True))
        original = Proposal.load(saved)
        with_routing = replace(original, meeting=replace(original.meeting, contact_candidates=(
            (GUEST, "blue", self.providers["blue"].data["binding"], "contacts"),
        )))
        self.assertEqual(entry.runtime_data.meetings._signature(with_routing), receipt[0])
        self.assertEqual(with_routing.confirmed_digests(), original.confirmed_digests())
        self.assertTrue(with_routing.blocks_retry(original))
        self.read_only(self.green)
        await self.restart()
        entry.runtime_data._verify.return_value = None
        self.green.read_error = None
        await self.open_request(result.request_id)
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.green.writes), 1)

    async def test_reject_stale_slots_and_incomplete_coverage(self):
        await self.prepare(self.blue)
        await self.tap("Reject")
        await self.prepare(self.blue)
        self.blue.busy = True
        await self.tap("Approve")
        conflict = await self.prepare(self.blue)
        self.assertEqual(conflict.status, "meeting_conflict")
        self.assertTrue(conflict.alternatives)
        self.blue.partial = True
        with self.assertRaisesRegex(Problem, "partial"):
            await self.prepare(self.blue)
        self.assertFalse(self.blue.writes)

    async def test_untitled_review_preserves_empty_subject_through_restart_and_write(self):
        self.blue.use_primary_calendar()
        for backend, language, fallback, approve in (
            (self.blue, "en", "Untitled event", "Approve"),
            (self.green, "ru", "Событие без названия", "Подтвердить"),
        ):
            self.service.options = {**self.service.options, "language": language}
            await self.restart()
            for count, action in enumerate(("reschedule", "cancel", "accept")):
                backend.existing(invited=action == "accept")
                if action == "cancel":
                    backend.row["summary"] = ""
                else:
                    del backend.row["summary"]
                agenda = await calendars.async_agenda(
                    self.hass, self.writer.id, [backend.ref], START, END, refresh=True
                )
                self.assertEqual(agenda.events[0]["title"], "")
                result = await self.prepare(backend, action)
                saved = self.book.data["pending"][0]["proposal"]
                self.assertEqual(saved["title"], "")
                self.assertIn(fallback, self.sent[-1]["message"])
                self.assertEqual(len(backend.writes), count)
                await self.restart()
                await self.open_request(result.request_id)
                self.assertIn(fallback, self.sent[-1]["message"])
                request = telegram.get_reviews(self.hass, owner_id=self.owner.id)._book.pending[result.request_id]
                self.assertEqual(request.proposal, Proposal.load(saved))
                renamed = replace(request.proposal, title=fallback)
                self.assertFalse(request.proposal.same_write(renamed))
                await self.tap(approve)
                self.assertEqual(self.book.data["history"][0]["status"], "applied")
                self.assertNotIn("summary", backend.writes[-1][3] or {})
                if action != "cancel":
                    self.assertNotIn("summary", backend.row)
            self.assertEqual([w[0] for w in backend.writes], ["PATCH", "DELETE", "PATCH"])
            self.assertEqual(backend.notifications, [GUEST] * 3)

    async def test_display_fallback_is_never_a_matching_provider_title(self):
        self.blue.existing()
        del self.blue.row["summary"]
        await self.prepare(self.blue, "cancel")
        self.blue.row["summary"] = "Untitled event"
        await self.tap("Approve")
        self.assertFalse(self.blue.writes)

        self.green.existing()
        self.green.row["summary"] = ""
        result = await self.prepare(self.green, "reschedule")

        def rename():
            self.green.row["summary"] = "Untitled event"

        with patch.object(self.green, "on_write", rename):
            await self.tap("Approve")
        await self.tap("Check result")
        self.assertEqual(await meetings.async_status(
            self.hass, self.writer.id, self.green.ref, result.request_id
        ), "uncertain")
        self.assertNotIn("Untitled event", self.sent[-1]["message"])
        del self.green.row["summary"]
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.green.writes), 1)

    async def test_reject_malformed_event_titles_and_blank_creation(self):
        for backend in (self.blue, self.green):
            backend.existing()
            for value in (None, False, 0, [], {}):
                backend.row["summary"] = value
                with self.assertRaisesRegex(Problem, "invalid_meeting"):
                    await self.select(backend)
            target = await self.select(backend, new=True)
            person = await people.async_resolve(
                self.hass, self.writer.id, backend.ref, GUEST, source="email", confirmed_email=GUEST
            )
            for title in (None, "", "   ", False):
                with self.assertRaisesRegex(Problem, "invalid_meeting"):
                    await meetings.async_prepare(
                        self.hass, self.writer.id, target, action="create",
                        notification=backend.notify, title=title, location="Room",
                        attendees=[person], start=START, minutes=60, time_zone="UTC",
                    )
            self.assertFalse(backend.writes)
        self.assertFalse(self.sent)

    async def test_cross_zone_agenda_to_cancellation_in_both_languages(self):
        start = datetime(2026, 1, 15, 14, tzinfo=UTC)
        for backend in (self.blue, self.green):
            backend.cross_zone()
            agenda = await calendars.async_agenda(
                self.hass, self.writer.id, [backend.ref], start, start + timedelta(hours=1)
            )
            source, = agenda.events[0]["sources"]
            target = await meetings.async_select(
                self.hass, self.writer.id, backend.ref, scope="single", event_id=source["id"]
            )
            result = await meetings.async_prepare(
                self.hass, self.writer.id, target, action="cancel", notification=backend.notify
            )
            for language, expected in (
                ("en", (
                    "Start: Thursday, 15 January 2026, 09:00 (America/New_York, UTC-05:00)",
                    "End: Thursday, 15 January 2026, 09:00 (America/Chicago, UTC-06:00)",
                    "Duration in minutes: 60",
                )),
                ("ru", (
                    "Начало: четверг, 15 января 2026, 09:00 (America/New_York, UTC-05:00)",
                    "Окончание: четверг, 15 января 2026, 09:00 (America/Chicago, UTC-06:00)",
                    "Длительность в минутах: 60",
                )),
            ):
                self.service.options["language"] = language
                await self.restart()
                await self.open_request(result.request_id)
                lines = self.sent[-1]["message"].splitlines()
                for line in expected:
                    self.assertIn(line, lines)
            await self.tap("Подтвердить")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            self.assertEqual([write[0] for write in backend.writes], ["DELETE"])
            self.assertEqual(backend.notifications, [GUEST])

    async def test_cross_zone_instance_move_preserves_before_and_books_new_zone(self):
        for backend in (self.blue, self.green):
            backend.cross_zone(recurring=True)
            target = await self.select(backend)
            start = datetime(2026, 1, 15, 14, 30, tzinfo=UTC)

            async def move():
                return await meetings.async_prepare(
                    self.hass, self.writer.id, target, action="reschedule",
                    notification=backend.notify, start=start, minutes=45, time_zone="Europe/Paris",
                )

            backend.more = [
                dict(backend.row, id="sibling") if backend.google
                else dict(backend.row, recurrence_id="2026-01-14T09:00:00")
            ]
            self.assertEqual((await move()).status, "meeting_conflict")
            backend.more.clear()
            result = await move()
            self.assertEqual(result.status, "pending")  # Overlaps only this occurrence.
            await self.restart()
            await self.open_request(result.request_id)
            for value in (
                "09:00 (America/New_York, UTC-05:00) → ", "09:00 (America/Chicago, UTC-06:00)",
                "15:30 (Europe/Paris, UTC+01:00)", "16:15 (Europe/Paris, UTC+01:00)",
            ):
                self.assertIn(value, self.sent[-1]["message"])
            await self.tap("Approve")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            (method, _, params, body, etag), = backend.writes
            self.assertEqual((method, set(body)), ("PATCH", {"start", "end"}))
            key = "timeZone" if backend.google else "time_zone"
            self.assertEqual([row[key] for row in body.values()], ["Europe/Paris"] * 2)
            if backend.google:
                self.assertEqual(etag, '"old"')
            else:
                self.assertEqual(params, {"recurrence_id": backend.original})
            self.assertEqual(backend.notifications, [GUEST])

    async def test_yandex_move_keeps_floating_original_in_new_zone_gap(self):
        backend = self.green
        backend.existing(recurring=True)
        original = "2027-03-14T02:30:00"
        backend.row["recurrence_id"] = backend.original = original
        before = datetime(2027, 3, 14, 2, 30, tzinfo=UTC)
        backend.row.update(meeting_api.times(False, before, before + timedelta(hours=1), "UTC"))
        target = await self.select(backend)
        start = datetime(2027, 3, 15, 14, tzinfo=UTC)
        result = await meetings.async_prepare(
            self.hass, self.writer.id, target, action="reschedule", notification="provider",
            start=start, minutes=60, time_zone="America/New_York",
        )
        self.assertEqual(result.status, "pending")
        await self.tap("Approve")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        (method, _, params, body, _), = backend.writes
        self.assertEqual((method, params), ("PATCH", {"recurrence_id": original}))
        self.assertEqual(body["start"], {
            "date_time": "2027-03-15T10:00:00", "time_zone": "America/New_York",
        })
        self.assertEqual(backend.notifications, [GUEST])
        agenda = await calendars.async_agenda(
            self.hass, self.writer.id, [backend.ref], start, start + timedelta(hours=1),
            refresh=True,
        )
        self.assertEqual(agenda.status, "ok")
        source, = agenda.events[0]["sources"]
        self.assertEqual((source["instance"], source["recurrence_id"]), (original, original))
        self.assertEqual((await self.select(backend)).event.original, original)

    async def test_yandex_original_fold_and_explicit_offset_round_trip(self):
        backend = self.green
        for original in ("2026-11-01T01:15:00", "2026-11-01T01:15:00+03:00"):
            backend.cross_zone(recurring=True)
            backend.row["recurrence_id"] = backend.original = original
            await self.prepare(backend, "cancel")
            await self.tap("Approve")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            self.assertEqual(backend.writes[-1][2], {"recurrence_id": original})
        self.assertEqual(len(backend.writes), 2)

    async def test_independent_folds_require_exact_rsvp_readback_after_restart(self):
        self.blue.use_primary_calendar()
        for backend in (self.blue, self.green):
            backend.cross_zone(invited=True)
            field = "dateTime" if backend.google else "date_time"
            zone = "timeZone" if backend.google else "time_zone"
            backend.row["start"][field] = "2026-11-01T01:15:00-04:00"
            backend.row["end"][field] = "2026-11-01T01:15:00-06:00"
            result = await self.prepare(backend, "accept")
            self.assertIn("120", self.sent[-1]["message"])
            entry = self.providers[backend.ref.account]

            def interrupt(*args):
                if backend.writes:
                    raise TimeoutError
                return HOST if not backend.google else None

            entry.runtime_data._verify.side_effect = interrupt
            await self.tap("Approve")
            self.assertTrue(self.book.data["pending"][0]["uncertain"])
            self.assertEqual(len(backend.writes), 1)
            self.assertFalse({"start", "end"}.intersection(backend.writes[0][3]))
            await self.restart()
            await self.open_request(result.request_id)
            backend.row["end"][zone] = "America/Winnipeg"  # Same instant, different zone.
            await self.tap("Check result")
            self.assertTrue(self.book.data["pending"][0]["uncertain"])
            backend.row["end"][zone] = "America/Chicago"
            await self.tap("Check result")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            self.assertEqual(backend.notifications, [GUEST])

    async def test_invalid_endpoints_and_occurrences_stop_selection_and_dispatch(self):
        for backend in (self.blue, self.green):
            field = "dateTime" if backend.google else "date_time"
            zone = "timeZone" if backend.google else "time_zone"
            for side, stamp in (
                ("start", "2026-01-15T09:00:00-04:00"),
                ("end", "2026-01-15T09:00:00-07:00"),
                ("end", "2026-01-15T09:00:00-06:60"),
                ("end", "2026-01-15T08:00:00-06:00"),
                ("start", "2026-03-08T02:15:00-05:00"),
            ):
                backend.cross_zone(recurring=True)
                backend.row[side][field] = stamp
                with self.assertRaises(Problem):
                    await self.select(backend)
            backend.cross_zone(recurring=True)
            if backend.google:
                backend.row["originalStartTime"][field] = "2026-01-15T10:00:00-04:00"
            else:
                backend.row["recurrence_id"] = backend.original = "2026-11-01T01:15:00-04:60"
            with self.assertRaises(Problem):
                await self.select(backend)
            reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
            for change in ("zone", "occurrence"):
                backend.cross_zone(recurring=True)
                result = await self.prepare(backend, "cancel")

                def change_before_dispatch():
                    if not reviews._dispatch or reviews._dispatch.key is None:
                        return
                    if change == "zone":
                        backend.row["end"][zone] = "America/Winnipeg"
                    elif backend.google:
                        backend.row["originalStartTime"][field] = "2026-01-15T10:00:00-04:00"
                    else:
                        backend.row["recurrence_id"] = "2026-01-16T09:00:00"

                backend.on_read = change_before_dispatch
                await self.tap("Approve")
                await self.click(self.actions()[VIEW + result.request_id])
                self.assert_redacted()
                await self.tap("Reject")
                self.assertFalse(backend.writes)

    async def test_google_guest_with_hidden_availability_needs_an_informed_approval(self):
        for reason in ("backendError", "rateLimitExceeded", "notFound backendError"):
            self.blue.busy_error = reason
            with self.assertRaisesRegex(Problem, "partial|rate_limited|denied"):
                await self.prepare(self.blue)
            await self.restart()
        self.blue.busy_error = "notFound"
        await self.prepare(self.blue)
        self.assertIn("Availability unknown", self.sent[-1]["message"])
        self.assertIn(GUEST, self.sent[-1]["message"])
        saved = self.book.data["pending"][0]["proposal"]
        self.assertEqual(saved["meeting"]["unchecked"], [GUEST])
        # Requests saved by the previous version have no such field.
        del saved["meeting"]["unchecked"]
        self.assertEqual(Proposal.load(saved).meeting.unchecked, ())
        await self.tap("Approve")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_review_names_the_calendar_and_shows_a_new_name_before_approval(self):
        self.blue.name = "Family"
        await self.prepare(self.blue)
        self.assertIn("Calendar: <code>Family</code>\nCalendar ID: ", self.sent[-1]["message"])
        self.blue.name = "Work"
        await self.tap("Approve")
        self.assertIn("Calendar: <code>Work</code>", self.sent[-1]["message"])
        self.assertFalse(self.blue.writes)
        await self.tap("Approve")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_old_single_zone_receipt_uses_original_digest(self):
        self.green.existing()
        result = await self.prepare(self.green, "reschedule")
        entry = self.providers["green"]

        def interrupt(*args):
            if self.green.writes:
                raise TimeoutError
            return HOST

        entry.runtime_data._verify.side_effect = interrupt
        await self.tap("Approve")
        saved = self.book.data["pending"][0]["proposal"]
        self.assertTrue(saved.pop("builtin"))
        for key in PREVIOUS:
            self.assertIsNone(saved.pop(key))
        for key in ("previous_zones", "unchecked", "calendar_name", "contact_candidates"):
            del saved["meeting"][key]
        receipt = self.receipts[entry.entry_id].data[result.request_id]
        self.assertEqual(receipt[0], digest(json.dumps(saved, sort_keys=True)))
        await self.restart()
        await self.open_request(result.request_id)
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.green.writes), 1)

    async def test_pre_marker_cancellation_receipt_and_status_survive_restart(self):
        self.green.existing(recurring=True)
        result = await self.prepare(self.green, "cancel")
        entry = self.providers["green"]

        def interrupt(*args):
            if self.green.writes:
                raise TimeoutError
            return HOST

        entry.runtime_data._verify.side_effect = interrupt
        await self.tap("Approve")
        pending, = self.book.data["pending"]
        self.assertTrue(pending["uncertain"])
        saved = pending["proposal"]
        self.assertTrue(saved.pop("builtin"))
        for key in PREVIOUS:
            self.assertIsNone(saved.pop(key))
        for key in ("previous_zones", "unchecked", "calendar_name", "contact_candidates"):
            del saved["meeting"][key]
        receipt = self.receipts[entry.entry_id].data[result.request_id]
        self.assertEqual(receipt, [digest(json.dumps(saved, sort_keys=True)), self.green.key])
        await self.restart()
        status_args = self.hass, self.writer.id, self.green.ref, result.request_id
        self.assertEqual(await meetings.async_status(*status_args), "uncertain")
        await self.open_request(result.request_id)
        await self.tap("Check result")
        await self.restart()
        self.assertEqual(await meetings.async_status(*status_args), "applied")
        self.assertEqual(len(self.green.writes), 1)

    async def test_one_instance_then_cancel(self):
        for backend in (self.blue, self.green):
            backend.existing(recurring=True)
            await self.prepare(backend, "reschedule")
            self.assertIn(GUEST, self.sent[-1]["message"])
            self.assertEqual(set(backend.busy_queries), {GUEST})
            await self.tap("Approve")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            await self.prepare(backend, "cancel")
            self.assertIn(GUEST, self.sent[-1]["message"])
            await self.tap("Approve")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            self.assertEqual(backend.notifications, [GUEST, GUEST])
            self.assertEqual([w[0] for w in backend.writes], ["PATCH", "DELETE"])
            for method, url, params, body, match in backend.writes:
                self.assertEqual(url, backend.events + "/id%2Fone%3F")
                if backend.google:
                    self.assertEqual(match, '"old"' if method == "PATCH" else '"new"')
                    self.assertEqual(params, {"sendUpdates": "all"})
                else:
                    self.assertEqual(params, {"recurrence_id": backend.original})
                if body:
                    self.assertEqual(set(body), {"start", "end"})

    async def test_long_occurrence_cancel_and_decline_once(self):
        self.blue.use_primary_calendar()
        for backend in (self.blue, self.green):
            data = self.providers[backend.ref.account].data
            data["operations"].remove("free_busy")
            data["token"]["scope"] = " ".join(scopes(data["provider"], data["operations"]))
            for action in ("cancel", "decline"):
                with self.subTest(provider=backend.ref.account, action=action):
                    backend.existing(recurring=True, invited=action == "decline")
                    extra = [f"guest{i}@example.invalid" for i in range(25)]
                    backend.add_guests(extra)
                    backend.writes.clear()
                    backend.notifications.clear()
                    end = START + timedelta(hours=48)
                    backend.row.update(meeting_api.times(backend.google, START, end, "UTC"))
                    result = await self.prepare(backend, action)
                    self.assertEqual(result.status, "pending")
                    for text in (
                        f"Start: {START:%A, %-d %B %Y}, 12:00\n",
                        f"End: {end:%A, %-d %B %Y}, 12:00\n", "2880", "Only this occurrence", *extra,
                    ):
                        self.assertIn(text, self.sent[-1]["message"])
                    await self.tap("Reject")
                    self.assertEqual(self.book.data["history"][0]["status"], "rejected")
                    stale = await self.prepare(backend, action)
                    # The last participant changes without a new event etag.
                    guests = backend.row["attendees"] if backend.google else backend.guests
                    guests[-1]["email"] = "changed@example.invalid"
                    await self.tap("Approve")
                    self.assertFalse(backend.writes)
                    self.assertFalse(backend.notifications)
                    await self.click(self.actions()[VIEW + stale.request_id])
                    self.assert_redacted()
                    await self.tap("Reject")
                    result = await self.prepare(backend, action)
                    await self.restart()
                    await self.open_request(result.request_id)
                    self.assertIn("changed@example.invalid", self.sent[-1]["message"])
                    approve = self.decision("Approve")
                    await self.click(*approve)
                    await self.click(*approve)
                    self.assertEqual(self.book.data["history"][0]["status"], "applied")
                    self.assertEqual(backend.notifications, [GUEST])
                    (method, url, params, body, etag), = backend.writes
                    self.assertEqual(method, "DELETE" if action == "cancel" else "PATCH")
                    suffix = "/participants/me" if not backend.google and action == "decline" else ""
                    self.assertEqual(url, backend.events + "/id%2Fone%3F" + suffix)
                    if backend.google:
                        self.assertEqual((params, etag), ({"sendUpdates": "all"}, '"old"'))
                        if action == "decline":
                            self.assertEqual(body["attendees"], [
                                {"email": HOST, "responseStatus": "declined"}
                            ])
                    else:
                        self.assertEqual(params, {"recurrence_id": backend.original})
                        if action == "decline":
                            self.assertEqual(body, {"decision": "DECLINED"})

            self.assertFalse(any("free" in url for _, url in backend.calls))

    async def test_large_release_needs_complete_review(self):
        self.blue.use_primary_calendar()
        for backend in (self.blue, self.green):
            for action in ("cancel", "decline"):
                backend.existing(invited=action == "decline")
                backend.add_guests(f"p{i}@example.invalid" for i in range(25))
                prepared = await self.prepare(backend, action)
                self.assertEqual(prepared.status, "pending")
                self.assertIn("p24@example.invalid", self.sent[-1]["message"])
                backend.row["summary"] = "Updated"
                await self.tap("Approve")
                await self.click(self.actions()[VIEW + prepared.request_id])
                self.assert_redacted()
                await self.tap("Reject")

                backend.add_guests(f"{'g' * 50}{i}@example.invalid" for i in range(55))
                with self.assertRaisesRegex(Problem, "too_long"):
                    await self.prepare(backend, action)
                self.assertFalse(self.book.data["pending"])
            self.assertFalse(backend.writes)

    async def test_booking_attendee_limit_still_applies(self):
        self.blue.use_primary_calendar()
        for backend in (self.blue, self.green):
            for action in ("reschedule", "accept", "tentative"):
                backend.existing(invited=action != "reschedule")
                backend.add_guests(f"p{i}@example.invalid" for i in range(25))
                with self.assertRaisesRegex(Problem, "invalid_meeting"):
                    await self.prepare(backend, action)
            self.assertFalse(backend.writes)
        self.assertFalse(self.sent)

    async def test_long_delete_readback_requires_every_window(self):
        self.blue.existing()
        end = START + timedelta(days=63, seconds=15)
        self.blue.row.update(meeting_api.times(True, START, end, "UTC"))
        await self.prepare(self.blue, "cancel")
        self.assertIn(f"End: {end:%A, %-d %B %Y}, 12:00:15\n", self.sent[-1]["message"])
        self.assertIn("Duration in seconds", self.sent[-1]["message"])
        self.assertIn("5443215", self.sent[-1]["message"])
        respond = self.blue.respond
        ranges = []

        def incomplete(method, url, headers, params, body):
            if method == "GET" and url == self.blue.events:
                ranges.append((params["timeMin"], params["timeMax"]))
                if len(ranges) == 2:
                    return 200, {"accessRole": "writer", "items": [], "incomplete": True}
            return respond(method, url, headers, params, body)

        with patch.object(self.blue, "respond", incomplete):
            await self.tap("Approve")
        split = (START + timedelta(days=62)).isoformat()
        self.assertEqual(ranges, [(START.isoformat(), split), (split, end.isoformat())])
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_long_booking_and_invalid_release_intervals_still_rejected(self):
        self.blue.use_primary_calendar()
        self.blue.existing(invited=True)
        self.blue.row.update(meeting_api.times(True, START, START + timedelta(days=2), "UTC"))
        for action in ("accept", "tentative"):
            with self.assertRaisesRegex(Problem, "bad_interval"):
                await self.prepare(self.blue, action)
        self.blue.existing()
        target = await self.select(self.blue)
        with self.assertRaisesRegex(Problem, "bad_interval"):
            await meetings.async_prepare(
                self.hass, self.writer.id, target, action="reschedule", notification="all",
                start=END, minutes=1441, time_zone="UTC",
            )
        for end in (START, START - timedelta(minutes=1)):
            self.blue.row.update(meeting_api.times(True, START, end, "UTC"))
            with self.assertRaises(Problem):
                await self.prepare(self.blue, "cancel")
        self.blue.row.update(meeting_api.times(True, START, END, "Unknown/Zone"))
        with self.assertRaises(Problem):
            await self.prepare(self.blue, "cancel")
        self.assertFalse(self.sent)
        self.assertFalse(self.blue.writes)

    async def test_menu_numbers_a_calendar_without_a_name(self):
        self.blue.existing()
        adapter = self.providers["blue"].runtime_data.meetings
        random = calendars.CalendarRef("blue", "c0ffee")
        made = calendars.CalendarRef("blue", "c0ffee@group.calendar.google.com")
        adapter.settings = replace(adapter.settings, accounts={
            "blue": replace(adapter.profile, calendars=(random.calendar, made.calendar, HOST)),
        })
        with patch.object(calendars, "async_calendar", side_effect=Problem("denied")):
            self.assertEqual(await adapter.place(random), "blue · Calendar 1")
            self.assertEqual(await adapter.place(self.blue.ref), "blue · Calendar 3")
            self.assertEqual(await adapter.place(made), "blue · Calendar 2")
            async def stall(*args):
                await asyncio.sleep(60)

            with (
                patch.object(calendars, "async_calendar", stall),
                patch.object(meetings, "_NAME_SECONDS", 0.01),
            ):
                self.assertEqual(await adapter.place(made), "blue · Calendar 2")
        # A provider without a name repeats the ID.
        for name in ("c0ffee", " ", 42):
            with patch.object(calendars, "async_calendar", return_value=NS(id="c0ffee", name=name)):
                self.assertEqual(await adapter.place(random), "blue · Calendar 1")

    async def test_menu_hides_mailbox_names_and_keeps_other_names_with_at_signs(self):
        self.blue.name = "ops!alerts@example.invalid"
        await self.open_menu()
        await self.tap("Agenda")
        self.assertIn("blue · Calendar 1", self.sent[-1]["message"])
        self.assertIn("blue · Calendar 1", self.buttons())
        self.assertNotIn(plain(self.blue.name), self.sent[-1]["message"])
        self.assertNotIn(self.blue.name, self.buttons())

        self.blue.name = "Work@HQ"
        await self.restart()
        await self.open_menu()
        await self.tap("Agenda")
        self.assertIn(plain("Work@HQ"), self.sent[-1]["message"])
        self.assertIn("Work@HQ", self.buttons())

    async def test_menu_switches_calendars_without_refetching_inventory(self):
        inventory = GOOGLE + "/users/me/calendarList"
        second = GOOGLE + "/calendars/work/events"
        unnamed = GOOGLE + "/calendars/unnamed/events"
        self.service.options["accounts"]["blue"]["calendars"].extend(("work", "unnamed"))
        await self.restart()
        respond = self.blue.respond
        role = "reader"
        work_name = "Work"

        def calendars_and_events(method, url, headers, params, body):
            if url == inventory:
                status, result = respond(method, url, headers, params, body)
                result["items"].extend((
                    {"id": "work", "summary": work_name, "accessRole": "reader"},
                    {"id": "unnamed", "accessRole": "reader"},
                ))
                return status, result
            if url in (second, unnamed):
                self.blue.calls.append((method, url))
                return 200, {"accessRole": role, "items": []}
            return respond(method, url, headers, params, body)

        now = [1000.0]
        with (
            patch.object(self.blue, "respond", calendars_and_events),
            patch.object(calendars.time, "monotonic", lambda: now[0]),
            patch.object(meetings.time, "monotonic", lambda: now[0]),
        ):
            await self.open_menu()
            await self.tap("Agenda")
            self.assertEqual(self.blue.calls.count(("GET", inventory)), 1)
            await self.tap("Work")
            self.assertIn("blue · Work", self.sent[-1]["message"])
            self.assertEqual(self.blue.calls[-1], ("GET", second))
            await self.tap("blue · Calendar 3")
            self.assertEqual(self.blue.calls[-1], ("GET", unnamed))
            self.assertEqual(self.blue.calls.count(("GET", inventory)), 1)

            work_name = "Client Work"
            now[0] += meetings._NAME_CACHE_SECONDS + 1
            await self.tap("Work")
            self.assertIn("blue · Client Work", self.sent[-1]["message"])
            self.assertIn("Client Work", self.buttons())
            self.assertIn("✓ Client Work:", json.dumps(self.sent[-1]["inline_keyboard"], ensure_ascii=False))
            self.assertEqual(self.blue.calls.count(("GET", inventory)), 2)

            role = "freeBusyReader"
            adapter = self.providers["blue"].runtime_data.meetings
            with self.assertRaisesRegex(Problem, "^denied$"):
                await adapter.browse("agenda", "work")
            self.assertEqual(self.blue.calls[-1], ("GET", second))
            self.assertEqual(self.blue.calls.count(("GET", inventory)), 2)

            # Visiting a second account populates its names; renaming refreshes on the visible picker after TTL.
            role = "reader"
            green_name = "Projects"
            green_respond = self.green.respond

            def green_renamed(method, url, headers, params, body):
                status, result = green_respond(method, url, headers, params, body)
                if url == YANDEX + "/user-calendars" and status == 200:
                    result["items"][0]["name"] = green_name
                return status, result

            with patch.object(self.green, "respond", green_renamed):
                await self.tap("green · Calendar 1")
                self.assertIn("Projects", self.buttons())
                green_name = "Team"
                now[0] += meetings._NAME_CACHE_SECONDS + 1
                await self.open_menu()
                await self.tap("Agenda")
                self.assertIn("Team", self.buttons())

            # Unsubscribing from the first calendar still refreshes sibling names on that account.
            work_name = "Renamed Sibling"

            def first_unsubscribed(method, url, headers, params, body):
                status, result = calendars_and_events(method, url, headers, params, body)
                if url == inventory and status == 200:
                    result["items"] = [i for i in result["items"] if i["id"] != self.blue.ref.calendar]
                return status, result

            with patch.object(self.blue, "respond", first_unsubscribed):
                now[0] += meetings._NAME_CACHE_SECONDS + 1
                await self.open_menu()
                await self.tap("Agenda")
                self.assertIn("Renamed Sibling", self.buttons())

    async def test_picker_timeout_lets_slow_identity_check_finish_without_clearing_cache(self):
        from custom_components.secretary import telegram_menu

        self.blue.existing()
        self.green.existing()
        green_runtime = self.providers["green"].runtime_data
        green_name = "Initial Green"
        green_respond = self.green.respond

        def green_named(method, url, headers, params, body):
            status, result = green_respond(method, url, headers, params, body)
            if url == YANDEX + "/user-calendars" and status == 200:
                result["items"][0]["name"] = green_name
            return status, result

        verify_entered = asyncio.Event()
        release_verify = asyncio.Event()
        verify_calls = 0
        real_verify = green_runtime._verify

        async def slow_verify(*args, **kwargs):
            nonlocal verify_calls
            verify_calls += 1
            verify_entered.set()
            await release_verify.wait()
            return await real_verify(*args, **kwargs)

        with patch.object(self.green, "respond", green_named):
            warm = await calendars.async_agenda(
                self.hass, self.writer.id, [self.green.ref], START, END
            )
            self.assertEqual(warm.status, "ok")
            self.assertTrue(green_runtime.calendar_cache)
            await self.open_menu()
            await self.tap("Agenda")
            await self.tap("green · Calendar 1")
            self.assertIn("Initial Green", self.buttons())

            green_name = "Fresh Green"
            inventory_before = self.green.calls.count(("GET", YANDEX + "/user-calendars"))
            green_runtime.checked_at = 0.0
            green_runtime.calendar_names_at -= meetings._NAME_CACHE_SECONDS + 1
            green_runtime._verify = slow_verify
            try:
                with patch.object(telegram_menu, "_NAME_REFRESH_SECONDS", 0.02):
                    await self.open_menu()
                    await self.tap("Agenda")
                self.assertTrue(verify_entered.is_set())
                self.assertEqual(verify_calls, 1)
                self.assertIn("Initial Green", self.buttons())
                self.assertEqual(green_runtime.status, "ready")
                self.assertIn("calendar_read", green_runtime.granted)
                self.assertTrue(green_runtime.calendar_cache)
                # Select the calendar while the first refresh is still in flight.
                select_task = asyncio.create_task(self.tap("Initial Green"))
                await asyncio.sleep(0.01)
                self.assertEqual(verify_calls, 1)
                release_verify.set()
                await select_task
            finally:
                green_runtime._verify = real_verify
            self.assertEqual(
                self.green.calls.count(("GET", YANDEX + "/user-calendars")) - inventory_before, 1
            )
            self.assertEqual(green_runtime.status, "ready")
            self.assertIn("calendar_read", green_runtime.granted)
            self.assertTrue(green_runtime.calendar_cache)
            self.assertIn("green · Fresh Green", self.sent[-1]["message"])
            self.assertIn("Fresh Green", self.buttons())

    async def test_menu_reads_events_after_the_calendar_name(self):
        self.blue.existing()
        adapter = self.providers["blue"].runtime_data.meetings

        async def downgrade(via):
            # The listing can report that only free/busy access is left.
            self.blue.role = "freeBusyReader"
            return "Home"

        with patch.object(adapter, "place", downgrade), self.assertRaises(Problem):
            await adapter.browse("agenda", self.blue.ref.calendar)

    async def test_menu_cancels_only_the_occurrence_and_reviews_invitation_responses(self):
        self.blue.existing(recurring=True)
        await self.open_menu()
        await self.tap("Agenda")
        await self.tap("1")
        self.assertIn("Design", self.sent[-1]["message"])
        self.assertNotIn("Cancel meeting", self.buttons())

        for profile in self.service.options["accounts"].values():
            profile["feature_propose"]["calendars"].append(self.owner.id)
        await self.restart()
        for backend in (self.blue, self.green):
            with self.subTest(account=backend.ref.account):
                backend.existing(recurring=True)
                sibling = dict(backend.row, summary="Sibling")
                if backend.google:
                    sibling["id"] = "sibling"
                else:
                    sibling["recurrence_id"] = "2026-01-14T09:00:00"
                backend.more = [sibling]
                await self.open_menu()
                await self.tap("Agenda")
                if not backend.google:
                    await self.tap("green · Calendar 1")
                number = next(
                    line.partition(".")[0] for line in self.sent[-1]["message"].splitlines()
                    if "Design" in line and line[0].isdigit()
                )
                await self.tap(number)
                self.assertNotIn("Accept invitation", self.buttons())
                await self.tap("Cancel meeting")
                proposal = self.book.data["pending"][0]["proposal"]
                self.assertEqual((proposal["action"], proposal["meeting"]["original"]),
                                 ("cancel", backend.original))
                self.assertFalse(backend.writes)
                await self.tap("Approve")
                self.assertEqual(self.book.data["history"][0]["status"], "applied")
                self.assertEqual(backend.more, [sibling])
                backend.more.clear()
                self.assertEqual(backend.writes[0][0], "DELETE")

        self.blue.use_primary_calendar()
        labels = {
            "Accept invitation": "accept",
            "Respond tentatively": "tentative",
            "Decline invitation": "decline",
        }
        for label, action in labels.items():
            with self.subTest(action=action):
                self.blue.existing(recurring=True, invited=True)
                await self.open_menu()
                await self.tap("Invitations")
                await self.tap("1")
                self.assertTrue(labels.keys() <= self.buttons().keys())
                self.assertNotIn("Cancel meeting", self.buttons())
                before = len(self.blue.writes)
                await self.tap(label)
                self.assertEqual(len(self.blue.writes), before)
                self.assertEqual(self.book.data["pending"][0]["proposal"]["action"], action)
                await self.tap("Approve")
                self.assertEqual(self.book.data["history"][0]["status"], "applied")
                self.assertEqual(len(self.blue.writes), before + 1)

    async def test_calendar_buttons_use_the_names_from_one_inventory(self):
        self.blue.name = "Work@HQ"
        self.service.options["accounts"]["blue"]["calendars"].extend(("another", "private-name"))
        await self.restart()
        respond = self.blue.respond
        inventory = GOOGLE + "/users/me/calendarList"
        private_address = "alternate@example.invalid"

        def names(method, url, *args):
            status, data = respond(method, url, *args)
            if url == inventory:
                data["items"].extend((
                    {"id": "another", "summary": "Team: design, planning", "accessRole": "reader"},
                    {"id": "private-name", "summary": private_address, "accessRole": "reader"},
                ))
            return status, data

        with patch.object(self.blue, "respond", names):
            await self.open_menu()
            await self.tap("Agenda")
            self.assertIn("Work@HQ", self.sent[-1]["message"].replace("\u2060", ""))
            self.assertIn("Work@HQ", self.buttons())
            self.assertIn("Team: design, planning", self.buttons())
            self.assertIn("blue · Calendar 3", self.buttons())
            self.assertNotIn(private_address, self.buttons())
            self.assertEqual(self.blue.calls.count(("GET", inventory)), 1)
            for label in self.buttons():
                self.assertNotIn(HOST, label)

    async def test_a_failed_calendar_keeps_its_name(self):
        adapter = self.providers["blue"].runtime_data.meetings
        with (
            patch.object(calendars, "async_calendar", return_value=NS(id="", name="Family")),
            patch.object(calendars, "async_agenda", return_value=NS(status="unavailable")),
        ):
            listing = await adapter.browse("agenda", self.blue.ref.calendar)
        self.assertEqual((listing.place, listing.rows), ("Family", ()))
        self.assertIn("Could not contact", listing.notes[0])

        # The body of the events never ends. Only a refusal in its status is a denial.
        request = self.blue.request
        place = (await adapter.browse("agenda", self.blue.ref.calendar)).place

        def stalled(status):
            @asynccontextmanager
            async def reply(method, url, **kwargs):
                async def chunks(size):
                    await asyncio.sleep(60)
                    yield b""

                if url == self.blue.events:
                    yield NS(status=status, content=NS(iter_chunked=chunks))
                else:
                    async with request(method, url, **kwargs) as response:
                        yield response
            return reply

        for status in (200, 403, 200):
            with (
                self.subTest(status=status),
                patch.object(self.blue, "request", stalled(status)),
                patch.object(meetings, "_EVENTS_SECONDS", 0.2),
            ):
                if status == 403:
                    with self.assertRaisesRegex(Problem, "denied"):
                        await adapter.browse("agenda", self.blue.ref.calendar)
                    await self.restart()
                    adapter = self.providers["blue"].runtime_data.meetings
                else:
                    found = await adapter.browse("agenda", self.blue.ref.calendar)
                    self.assertEqual((found.place, found.notes), (place, listing.notes))
        with (
            patch.object(calendars, "async_agenda", return_value=NS(status="denied")),
            self.assertRaises(Problem),
        ):
            await adapter.browse("agenda", self.blue.ref.calendar)

    async def test_self_only_rsvp_and_browse(self):
        self.blue.use_primary_calendar()
        for backend in (self.blue, self.green):
            backend.existing(invited=True)
            if backend.google:
                backend.row["attendees"][0]["email"] = HOST.upper()
            else:
                backend.guests[0]["email"] = HOST.upper()
                backend.on_write = lambda: backend.guests[0].update(email=HOST)
            adapter = self.providers[backend.ref.account].runtime_data.meetings
            for section in ("agenda", "invitations"):
                listing = await adapter.browse(section, backend.ref.calendar)
                row, = listing.rows
                self.assertEqual((row.title, row.start, row.end), ("Design", START, END))
                self.assertTrue(listing.place)
            result = await self.prepare(backend, "accept")
            await self.tap("Approve")
            self.assertEqual(await meetings.async_status(
                self.hass, self.writer.id, backend.ref, result.request_id
            ), "applied")
            (_, url, _, body, _), = backend.writes
            if backend.google:
                self.assertEqual(body, {
                    "attendeesOmitted": True,
                    "attendees": [{"email": "CALENDAR+BLUE@example.invalid", "responseStatus": "accepted"}],
                })
            else:
                self.assertTrue(url.endswith("/participants/me"))
                self.assertEqual(body, {"decision": "ACCEPTED"})

    async def test_google_reply_requires_one_primary_and_exact_self_attendee(self):
        self.blue.existing(invited=True)
        for role, primary in (
            ("writer", None), ("owner", False), ("owner", "true"), ("owner", 1),
            ("reader", True), ("writer", True), ("writerWithoutPrivateAccess", True),
        ):
            with self.subTest(role=role, primary=primary):
                self.blue.role, self.blue.primary = role, primary
                with self.assertRaises(Problem):
                    await self.select(self.blue)

        self.blue.use_primary_calendar()
        mine, = self.blue.row["attendees"]
        for rows in (
            [dict(mine, email="other@example.invalid")], [dict(mine, self=False)],
            [mine, dict(mine, email="other@example.invalid")],
            [mine, dict(mine, email=HOST.upper(), self=False)],
            [dict(mine, organizer=True)],
        ):
            self.blue.row["attendees"] = rows
            with self.assertRaises(Problem):
                await self.select(self.blue)
        self.assertFalse(self.sent)
        self.assertFalse(self.blue.writes)

    async def test_google_reply_rechecks_primary_before_approval_and_dispatch(self):
        self.blue.use_primary_calendar()
        self.blue.existing(invited=True)
        selected = await self.select(self.blue)
        self.blue.primary = False
        with self.assertRaises(Problem):
            await meetings.async_prepare(
                self.hass, self.writer.id, selected, action="decline", notification="all"
            )
        self.blue.primary = True
        result = await self.prepare(self.blue, "decline")
        self.blue.role = "writer"
        await self.tap("Approve")
        await self.restart()
        await self.open_request(result.request_id)
        self.assert_redacted()
        self.blue.role = "owner"
        self.blue.primary = False
        await self.open_request(result.request_id)
        self.assert_redacted()
        self.blue.primary = True
        await self.open_request(result.request_id)
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)

        def lose_primary_after_reserved_read():
            if reviews._dispatch and reviews._dispatch.key:
                self.blue.primary = False

        self.blue.on_read = lose_primary_after_reserved_read
        await self.tap("Approve")
        self.assertIs(self.blue.primary, False)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        await self.open_request(result.request_id)
        self.assert_redacted()
        await self.tap("Reject")
        self.assertFalse(self.blue.writes)

    async def test_primary_decline_readback_with_read_only_access(self):
        self.blue.use_primary_calendar()
        self.blue.existing(invited=True)
        self.blue.row["visibility"] = "public"
        await self.prepare(self.blue, "decline")

        def interrupt_readback():
            if self.blue.writes:
                self.blue.read_error = (403, {})

        self.blue.on_read = interrupt_readback
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertNotIn(HOST, self.sent[-1]["message"])
        self.blue.on_read = self.blue.read_error = None
        self.read_only(self.blue)
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_overlap_excludes_only_the_selected_event(self):
        self.blue.use_primary_calendar()
        self.blue.existing(invited=True)
        self.blue.more = [dict(self.blue.row, id="second")]
        for action in ("accept", "tentative"):
            with self.subTest(action=action):
                result = await self.prepare(self.blue, action)
                self.assertEqual(result, meetings.Preparation("meeting_conflict"))
        self.assertFalse(self.sent)

    async def test_revision_and_acl_downgrade(self):
        self.blue.existing()
        self.blue.row["visibility"] = "private"
        await self.prepare(self.blue, "cancel")
        self.blue.role = "writerWithoutPrivateAccess"
        await self.tap("Approve")
        with self.assertRaises(Problem):
            await self.select(self.blue)
        self.green.existing()
        await self.prepare(self.green, "cancel")
        self.green.guests[0]["decision"] = "DECLINED"
        await self.tap("Approve")
        self.assertFalse(self.green.writes)
        self.assertFalse(self.blue.writes)

    async def test_reopen_private_event_after_role_loss_only_allows_dismissal(self):
        self.blue.existing()
        self.blue.row["visibility"] = "private"
        result = await self.prepare(self.blue, "cancel")
        old = self.decision("Approve")
        self.blue.role = "reader"
        agenda = await calendars.async_agenda(
            self.hass, self.owner.id, [self.blue.ref], START, END, refresh=True
        )
        self.assertEqual(agenda.events[0]["title"], "")
        await self.open_request(result.request_id)
        self.assert_redacted()
        self.blue.role = "writer"
        await self.click(*old)
        self.assertFalse(self.blue.writes)
        await self.tap("Decide later")
        self.blue.role = "writerWithoutPrivateAccess"
        await self.restart()
        await self.open_request(result.request_id)
        self.assert_redacted()
        await self.tap("Reject")
        self.assertEqual(self.book.data["history"][0]["status"], "rejected")
        self.assertFalse(self.blue.writes)

    async def test_private_review_loses_projection_during_save_and_availability(self):
        self.blue.existing()
        self.blue.row["visibility"] = "private"
        save = self.book.async_save

        async def restrict_while_saving(data):
            await save(data)
            self.blue.role = "writerWithoutPrivateAccess"
            agenda = await calendars.async_agenda(
                self.hass, self.owner.id, [self.blue.ref], START, END, refresh=True
            )
            self.assertEqual(agenda.events[0]["title"], "")

        with patch.object(self.book, "async_save", restrict_while_saving):
            result = await self.prepare(self.blue, "reschedule")
        self.assert_redacted()
        self.blue.role = "writer"
        self.blue.on_read = lambda: setattr(self.blue, "role", "writerWithoutPrivateAccess")
        link = await self.pending_link(result.request_id)
        count = len(self.sent)
        await self.click(*link)
        self.assertEqual(len(self.sent), count + 1)
        self.assert_redacted()
        await self.tap("Reject")
        self.assertFalse(self.blue.writes)

    async def test_reopen_rechecks_both_users_registration_and_expiry_after_event_read(self):
        self.green.existing()
        result = await self.prepare(self.green, "cancel")
        link = await self.pending_link(result.request_id)
        count = len(self.sent)
        for user in (self.owner, self.writer):
            self.green.on_read = lambda user=user: setattr(user, "is_active", False)
            await self.click(*link)
            self.assertFalse(user.is_active)
            self.assertEqual(len(self.sent), count)
            user.is_active = True

        self.green.on_read = lambda: _bind_adapters(
            self.hass, self.service, self.providers["green"]
        )
        await self.click(*link)
        self.assertEqual(len(self.sent), count)
        expires = self.book.data["pending"][0]["expires"]
        with patch.object(review, "_now", return_value=expires - 1) as now:
            self.green.on_read = lambda: setattr(now, "return_value", expires)
            await self.click(*link)
        self.assertEqual(len(self.sent), count)
        self.assertEqual(self.book.data["history"][0]["status"], "expired")
        self.assertFalse(self.green.writes)

    async def test_busy_creation_can_be_edited_and_requires_fresh_approval(self):
        result = await self.prepare(self.blue)
        old = self.decision("Approve")
        self.blue.existing()
        await self.tap("Edit")
        self.assertIn("Time and duration", self.buttons())
        await self.open_request(result.request_id)
        text = self.sent[-1]["message"]
        self.assertTrue(text.startswith("Time is busy. Choose another opening."), text)
        self.assertIn(GUEST, text)
        self.assertEqual(set(self.buttons()), {"Edit", "Reject", "Decide later", "Pending requests", "Secretary"})
        await self.assert_card_redrawn(*old, "Edit")
        await self.tap("Edit")
        await self.tap("Time and duration")
        await self.reply(f"{START:%H:%M} 30")
        self.assertNotIn("Approve", self.buttons())
        self.assertEqual(self.book.data["pending"][0]["proposal"]["start"], START.isoformat())
        await self.tap("Edit")
        await self.tap("Time and duration")
        await self.reply(f"{END:%H:%M} 30")
        self.assertEqual(self.book.data["pending"][0]["proposal"]["start"], END.isoformat())
        self.assertIn("Approve", self.buttons())
        self.assertFalse(self.blue.writes)
        await self.tap("Approve")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_wrong_scope_and_mismatched_target(self):
        self.green.existing(recurring=True)
        with self.assertRaises(Problem):
            await meetings.async_select(
                self.hass, self.writer.id, self.green.ref, scope="single", event_id=self.green.key
            )
        selection = await self.select(self.green)
        with self.assertRaises(Problem):
            await meetings.async_prepare(
                self.hass, self.writer.id, replace(selection, via=self.blue.ref),
                action="cancel", notification="all",
            )
        self.assertFalse(self.sent)

    async def test_reservation_guard_and_stale_callbacks(self):
        result = await self.prepare(self.blue)
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        adapter = self.providers["blue"].runtime_data.meetings
        request = reviews._book.pending[result.request_id]
        with self.assertRaises(Problem):
            await adapter.execute(request.id, request.proposal)
        e = self.providers["blue"]
        await self.stop(e)
        await self.start(e)
        await self.tap("Approve")
        self.assertFalse(self.blue.writes)
        await self.open_request(request.id)
        await self.tap("Approve")
        self.assertEqual(self.blue.notifications, [GUEST])

    async def test_meeting_guard_rejects_refresh_reentry_and_foreign_dispatch(self):
        adapter = self.providers["blue"].runtime_data.meetings
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        check = adapter._check
        attempts = []

        async def try_reentry(p):
            key = reviews._dispatch.key
            attempts.append(key)
            if key is None:
                for invalid in (None, "", 1, "unreserved"):
                    with self.assertRaisesRegex(Problem, "no_access"):
                        await adapter.execute(invalid, p)
            else:
                with self.assertRaisesRegex(Problem, "no_access"):
                    await adapter.execute(key, replace(p))
                with self.assertRaisesRegex(Problem, "no_access"):
                    await asyncio.create_task(adapter.execute(key, p))
                with self.assertRaisesRegex(Problem, "no_access"):
                    await adapter.execute(key, p)
            return await check(p)

        with patch.object(adapter, "_check", side_effect=try_reentry):
            result = await self.prepare(self.blue)
            self.assertFalse(self.blue.writes)
            await self.tap("Approve")
        self.assertEqual(attempts, [None, None, result.request_id])
        self.assertEqual(len(self.blue.writes), 1)
        self.assertFalse(self.book.data["pending"])

    async def test_final_meeting_check_requires_both_live_users(self):
        self.blue.existing()
        for user in (self.writer, self.owner):
            result = await self.prepare(self.blue, "cancel")
            reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)

            def revoke_at_final_check():
                if reviews._dispatch and reviews._dispatch.key:
                    self.users.pop(user.id, None)
                return list(self.users.values())

            with patch.object(self.hass.auth, "async_get_users", side_effect=revoke_at_final_check):
                await self.tap("Approve")
            self.assertNotIn(user.id, self.users)
            self.assertFalse(self.blue.writes)
            self.assertFalse(self.book.data["pending"][0]["uncertain"])
            self.users[user.id] = user
            await self.open_request(result.request_id)
            await self.tap("Reject")

    def assert_redacted(self):
        self.assertIn("Unavailable", self.sent[-1]["message"])
        for detail in ("Design", "Room", HOST, GUEST, "Lee", "Leslie Reed", START.isoformat()):
            self.assertNotIn(detail, self.sent[-1]["message"])
        self.assertFalse(self.buttons().keys() & {"Approve", "Edit", "Check result"})
        self.decision("Reject")
        self.decision("Decide later")

    async def test_busy_after_reservation_requires_new_decision(self):
        result = await self.prepare(self.blue)
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        approve = self.decision("Approve")
        respond = self.blue.respond
        checks = []

        def change_slot(method, url, *args):
            if url == GOOGLE + "/freeBusy":
                self.blue.busy = bool(reviews._dispatch and reviews._dispatch.key)
                checks.append(self.blue.busy)
            return respond(method, url, *args)

        with patch.object(self.blue, "respond", change_slot):
            await self.click(*approve)
        self.assertEqual(checks, [False, True])
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        self.assertFalse(self.blue.writes)
        self.blue.busy = False
        await self.restart()
        await self.open_request(result.request_id)
        await self.assert_card_redrawn(*approve, "Approve")
        self.assertFalse(self.blue.writes)
        await self.tap("Approve")
        self.assertEqual(self.blue.notifications, [GUEST])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")

    async def test_preflight_change_allows_rejection_or_expiry(self):
        self.blue.existing()
        for status in ("rejected", "expired"):
            result = await self.prepare(self.blue, "cancel")
            reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)

            def change_revision():
                if reviews._dispatch and reviews._dispatch.key:
                    self.blue.row["etag"] = f'"{status}"'

            self.blue.on_read = change_revision
            await self.tap("Approve")
            self.assertFalse(self.book.data["pending"][0]["uncertain"])
            if status == "rejected":
                await self.click(self.actions()[VIEW + result.request_id])
                await self.tap("Reject")
            else:
                expires = self.book.data["pending"][0]["expires"]
                with patch.object(review, "_now", return_value=expires):
                    await reviews.expire()
            self.assertEqual(self.book.data["history"][0]["status"], status)
            self.assertFalse(self.book.data["pending"])
        self.assertFalse(self.blue.writes)

    def custom_calendar(self, profile, handler, name="blue"):
        return telegram.register_handler(
            self.hass, name, "calendars", handler, profile=profile
        )

    async def test_reload_claims_only_an_eligible_calendar_and_retires_old_buttons(self):
        result = await self.prepare(self.blue)
        stale = self.decision("Approve")
        entry = self.providers["blue"]
        old = entry.runtime_data.meetings.unregister
        profiles = self.service.runtime_data.accounts
        await self.stop(self.service)
        self.providers["green"].data["operations"].remove("calendar_read")
        custom = Handler(AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock())
        release = self.custom_calendar(profiles["blue"], custom)
        self.custom_calendar(profiles["green"], custom, "green")
        with self.assertRaises(ValueError):
            self.custom_calendar(profiles["blue"], custom)

        await self.start(self.service)
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        self.assertIs(reviews._channel.handler("green", "calendars").refresh, custom.refresh)
        self.assertIsNone(self.providers["green"].runtime_data.meetings)
        release()
        old()
        with self.assertRaises(ValueError):
            self.custom_calendar(profiles["blue"], custom)
        proposal = reviews._book.pending[result.request_id].proposal
        with self.assertRaisesRegex(Problem, "unavailable"):
            await reviews.propose(self.writer.id, replace(proposal, meeting=None, builtin=False))
        await self.assert_card_redrawn(*stale, "Approve")
        await self.open_request(result.request_id)
        stale = self.decision("Approve")
        replaced = entry.runtime_data.meetings.unregister
        _bind_adapters(self.hass, self.service, entry)
        replaced()
        release()
        await self.click(*stale)
        self.assertFalse(self.blue.writes)
        await self.open_request(result.request_id)
        await self.tap("Approve")
        self.assertEqual(self.blue.notifications, [GUEST])
        custom.refresh.assert_not_awaited()
        custom.execute.assert_not_awaited()
        custom.reconcile.assert_not_awaited()

    async def test_recent_custom_calendar_create_keeps_its_literal_action(self):
        await self.prepare_solo(self.blue)
        snapshot = Proposal.load(self.book.data["pending"][0]["proposal"])
        await self.tap("Reject")

        await self.stop(self.providers["blue"])
        profile = self.service.runtime_data.accounts["blue"]
        handler = Handler(AsyncMock(side_effect=lambda p: p), AsyncMock(), AsyncMock())
        self.custom_calendar(profile, handler)
        reviews = telegram.get_reviews(self.hass, account="blue")
        await reviews.propose(self.writer.id, replace(snapshot, meeting=None, builtin=False))
        await self.tap("Reject")

        self.assertEqual(self.book.data["history"][0]["meeting_key"], "")
        await self.open_menu()
        await self.tap("Recent decisions")
        self.assertIn('Rejected · <code>"blue"</code> · <code>"create"</code>', self.sent[-1]["message"])

    async def test_custom_attempt_cannot_be_reconciled_or_retried_by_meetings(self):
        await self.prepare(self.blue)
        meeting = Proposal.load(self.book.data["pending"][0]["proposal"])
        await self.tap("Reject")
        entry = self.providers["blue"]
        await self.stop(entry)
        profile = self.service.runtime_data.accounts["blue"]
        custom = Handler(
            AsyncMock(side_effect=lambda p: p), AsyncMock(return_value=Outcome.UNKNOWN),
            AsyncMock(return_value=Outcome.APPLIED),
        )
        release = self.custom_calendar(profile, custom)
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        with self.assertRaisesRegex(Problem, "unavailable"):
            await reviews.propose(self.writer.id, meeting)
        custom.refresh.assert_not_awaited()
        generic = replace(meeting, meeting=None, builtin=False)
        pending = await reviews.propose(self.writer.id, replace(generic, title="Custom draft"))
        approve = self.decision("Approve")
        key = await reviews.propose(self.writer.id, generic)
        await self.tap("Approve")
        check = self.decision("Check result")
        await self.start(entry)
        release()
        first = len(self.sent)
        await self.click(*approve)
        await self.click(*check)
        for link in (VIEW + pending, VIEW + key):
            await self.assert_used(link)
        await self.open_pending()
        self.assertNotIn(VIEW + pending, self.actions())
        self.assertNotIn(VIEW + key, self.actions())
        for value in (pending, key, "Custom draft", "Check result"):
            self.assertNotIn(value, str(self.sent[first:]))
        for detached in (False, True):
            if detached:
                self.service.options["telegram_channels"][self.owner.id]["nonce"] = uuid4().hex
                await self.restart()
            with self.assertRaisesRegex(Problem, "unavailable"):
                await self.prepare(self.blue)
            if detached:
                self.assertIn(key, self.book.data["unresolved"])
            else:
                self.assertTrue(self.book.data["pending"][1]["uncertain"])
            self.assertNotIn(entry.entry_id, self.receipts)
        self.assertFalse(self.blue.writes)
        custom.execute.assert_awaited_once_with(key, generic)
        custom.reconcile.assert_not_awaited()

    async def test_generic_registration_never_gets_meeting_receipt_or_private_details(self):
        result = await self.prepare(self.blue, person=await self.resolve("Lee"))
        self.blue.failure = "lost"
        await self.tap("Approve")
        check = self.decision("Check result")
        generic = replace(
            Proposal.load(self.book.data["pending"][0]["proposal"]), meeting=None, builtin=False
        )
        entry = self.providers["blue"]
        await self.stop(entry)
        custom = Handler(AsyncMock(), AsyncMock(), AsyncMock(return_value=Outcome.APPLIED))
        self.custom_calendar(self.service.runtime_data.accounts["blue"], custom)
        first = len(self.sent)
        await self.click(*check)
        await self.assert_used(VIEW + result.request_id)
        await self.tap("Pending requests")
        self.assertNotIn(VIEW + result.request_id, self.actions())
        self.assertNotIn(result.request_id, str(self.sent[first:]))
        await self.stop(self.service)
        # A detached pre-marker meeting must also stay with its original adapter.
        self.assertTrue(self.book.data["pending"][0]["proposal"].pop("builtin"))
        for key in PREVIOUS:
            del self.book.data["pending"][0]["proposal"][key]
        self.service.options["telegram_channels"][self.owner.id]["nonce"] = uuid4().hex
        await self.start(self.service)
        with self.assertRaisesRegex(Problem, "unavailable"):
            await telegram.get_reviews(self.hass, owner_id=self.owner.id).propose(self.writer.id, generic)
        self.assertIn(result.request_id, self.book.data["unresolved"])
        custom.reconcile.assert_not_awaited()
        custom.refresh.assert_not_awaited()
        custom.execute.assert_not_awaited()
        self.assertEqual(self.blue.notifications, [GUEST])

    async def test_language_change_during_write_keeps_receipt_for_fresh_readback(self):
        for backend, action, method in (
            (self.blue, "cancel", "DELETE"),
            (self.green, "create", "POST"),
            (self.blue, "reschedule", "PATCH"),
            (self.green, "accept", "PATCH"),
        ):
            if action != "create":
                backend.existing(invited=action == "accept")
            result = await self.prepare(backend, action)
            entry = self.providers[backend.ref.account]
            adapter = entry.runtime_data.meetings
            approval = self.decision(self.service.runtime_data.message("approve", "en"))
            count = len(backend.writes)

            def change_language():
                language = "en" if self.service.options.get("language") == "ru" else "ru"
                self.service.options = {**self.service.options, "language": language}

            with patch.object(backend, "on_write", change_language):
                await self.click(*approval)
            self.assertEqual(backend.calls[-1][0], method)  # No read through the stale adapter.
            pending, = self.book.data["pending"]
            self.assertTrue(pending["uncertain"])
            self.assertEqual(self.receipts[entry.entry_id].data[result.request_id], [
                adapter._signature(Proposal.load(pending["proposal"])), backend.key,
            ])

            await self.stop(self.service)
            await self.start(self.service)
            self.assertIsNot(entry.runtime_data.meetings, adapter)
            await self.assert_card_redrawn(*approval)
            self.assertIn(
                self.service.runtime_data.message("check", self.hass.config.language),
                self.buttons(),
            )
            await self.open_request(result.request_id)
            entry.runtime_data._verify.reset_mock()
            await self.tap(self.service.runtime_data.message("check", "en"))
            entry.runtime_data._verify.assert_awaited()
            self.assertFalse(self.book.data["pending"])
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            self.assertEqual(len(backend.writes), count + 1)
            self.assertEqual(backend.notifications, [GUEST] * (count + 1))

    async def test_removed_or_rebound_entry_cannot_receive_write_evidence(self):
        self.blue.failure = "race"  # Even an authenticated HTTP 412 is connection-specific.
        for backend in (self.blue, self.green):
            backend.existing()
            result = await self.prepare(backend, "cancel")
            entry = self.providers[backend.ref.account]

            def disconnect():
                if backend.google:
                    self.entries.pop(entry.entry_id)
                else:
                    entry.unique_id = "yandex:" + uuid4().hex
                    self.service.options["accounts"]["green"]["identity"] = entry.unique_id

            with patch.object(backend, "on_write", disconnect):
                await self.tap("Approve")
            self.assertIsNone(self.receipts[entry.entry_id].data)
            first = len(self.sent)
            await self.assert_used(VIEW + result.request_id)
            await self.tap("Pending requests")
            self.assertNotIn(VIEW + result.request_id, self.actions())
            self.assertNotIn(result.request_id, str(self.sent[first:]))
            self.assertEqual(len(backend.writes), 1)

    async def test_registration_replaced_mid_execution(self):
        self.blue.existing()
        await self.prepare(self.blue, "cancel")
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        e = self.providers["blue"]

        def swap():
            if reviews._dispatch and reviews._dispatch.key:
                _bind_adapters(self.hass, self.service, e)
                self.blue.on_read = None

        self.blue.on_read = swap
        await self.tap("Approve")
        self.assertFalse(self.blue.writes)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])

    async def test_contact_recovery_hides_details_through_restart_and_history(self):
        person = await self.resolve("Leslie Reed")
        target = await self.select(self.blue, new=True)
        result = await meetings.async_prepare(
            self.hass, self.writer.id, target, action="create", notification="all",
            title=f"Discuss {GUEST}", location="Lee's office", attendees=[person],
            start=START, minutes=60, time_zone="UTC",
        )
        review_text = self.sent[-1]["message"]
        for detail in (person.query, GUEST, "Contact", "Discuss", "office"):
            self.assertIn(detail, review_text)
        first = len(self.sent)
        self.blue.failure = "lost"
        await self.tap("Approve")
        count = len(self.blue.searches)
        self.read_only(self.blue)
        self.service.options["accounts"]["blue"]["features"] = ["calendars"]
        self.blue.row["visibility"] = "public"
        self.blue.calls.clear()
        for unresolved in (True, False):
            await self.restart()
            await self.open_pending()
            self.assertEqual(
                self.buttons()["1. Check result"], self.actions()[VIEW + result.request_id]
            )
            await self.tap("1. Check result")
            self.assertIn("only reads the calendar", self.sent[-1]["message"])
            check = self.decision("Check result")
            self.blue.row["attendeesOmitted"] = unresolved
            await self.click(*check)
            await self.click(*check)
            if unresolved:
                self.assertIn("Result unknown", self.sent[-1]["message"])
                self.decision("Check result")
                self.assertTrue(self.book.data["pending"][0]["uncertain"])
            status = await meetings.async_status(
                self.hass, self.writer.id, self.blue.ref, result.request_id
            )
            self.assertEqual(status, "uncertain" if unresolved else "applied")
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        await self.tap("Secretary")
        await self.tap("Recent decisions")
        self.assertIn("Completed", self.sent[-1]["message"])
        for detail in (person.query, GUEST, "Discuss", "office", person.fingerprint, "Approve"):
            self.assertNotIn(detail, json.dumps(self.sent[first:]))
            self.assertNotIn(detail, json.dumps(self.book.data["history"]))
        expected = self.blue.events + "/" + meeting_api.insert_id(result.request_id)
        self.assertEqual(self.blue.calls.count(("GET", expected)), 2)
        self.assertEqual(len(self.blue.searches), count)
        self.assertEqual(len(self.blue.writes), 1)
        self.assertEqual(self.blue.notifications, [GUEST])

    def enable_yandex_contacts(self):
        entry = self.providers["green"]
        entry.data["operations"].append("contacts_read")
        entry.data.update(contacts_user=digest(HOST), contacts_password=uuid4().hex)
        entry.data["token"]["scope"] = " ".join(scopes("yandex", entry.data["operations"]))
        entry.runtime_data._verify.return_value = HOST
        entry.runtime_data._check_card = AsyncMock()
        return entry

    async def test_reassigned_yandex_contact_receipt_matches_confirmed_email_privately(self):
        entry = self.enable_yandex_contacts()
        lookup = AsyncMock(return_value=[("one", ["Leslie Reed"], [GUEST])])
        with patch.dict("sys.modules", {"custom_components.secretary.yandex": NS(contacts=lookup)}):
            person = await people.async_resolve(
                self.hass, self.writer.id, self.green.ref, "Leslie Reed"
            )
            result = await self.prepare(self.green, person=person)
            self.green.read_error = (403, {})
            await self.tap("Approve")
        key = result.request_id
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(self.receipts[entry.entry_id].data[key][1], self.green.key)

        self.green.read_error = None
        self.writer = harness.user()
        owner = self.writer.id
        self.users[owner] = self.writer
        settings = self.service.runtime_data
        self.service.options["telegram_channels"][owner] = telegram_channel_options(
            settings, owner, settings.telegram_bot.bot_id, harness.private_chat()
        )
        self.service.options["accounts"]["green"].update(
            owner_id=owner, owner_nonce=uuid4().hex, features=["calendars"],
            feature_read={"calendars": [owner]}, feature_propose={"calendars": [owner]},
        )
        await self.restart()
        original = Proposal.load(self.book.data["unresolved"][key])
        adapter = entry.runtime_data.meetings
        read_access = accounts.async_read_access
        sent = len(self.sent)
        for attempt in range(2):
            with (
                patch.object(accounts, "async_read_access", wraps=read_access) as read,
                patch.object(adapter, "_confirmed", wraps=adapter._confirmed) as confirm,
                self.assertRaisesRegex(Problem, "^unavailable$"),
            ):
                # The default invitee uses a confirmed email, without the original Contacts proof.
                await self.prepare(self.green)
            if attempt == 0:
                read.assert_any_await(
                    self.hass, "green", "calendar_read", owner, calendar=self.green.ref.calendar
                )
                confirm.assert_awaited_once_with(original, self.green.key)
            else:
                confirm.assert_not_awaited()
            self.assertNotIn(key, self.book.data["unresolved"])
            self.assertIn(key, self.book.data["blocked"])
            self.assertNotIn("meeting_callers", self.book.data)
        current = telegram.get_reviews(self.hass, owner_id=owner)._book
        self.assertFalse(current.pending)
        self.assertFalse(current.history)
        self.assertEqual(len(self.sent), sent)
        self.assertEqual(len(self.green.writes), 1)

    @unittest.skipUnless(
        find_spec("aiohttp") and find_spec("defusedxml"), "Requires CardDAV dependencies"
    )
    async def test_unresolved_yandex_create_does_not_reopen_carddav(self):
        from custom_components.secretary import yandex

        entry = self.enable_yandex_contacts()
        rows = [("one", ["Leslie Reed"], [GUEST])]
        with patch.object(yandex, "contacts", return_value=rows) as lookup:
            lookup.return_value = [("owner", ["Self"], [HOST.upper()])]
            organizer = await people.async_resolve(
                self.hass, self.writer.id, self.green.ref, "Self"
            )
            with self.assertRaisesRegex(Problem, "clarify_person"):
                await self.prepare(self.green, person=organizer)
            self.assertFalse(self.sent)
            self.assertFalse(self.green.writes)
            lookup.return_value = [("one", ["Leslie Reed"], [GUEST, GUEST.lower()])]
            with self.assertRaisesRegex(Problem, "clarify_address"):
                await people.async_resolve(self.hass, self.writer.id, self.green.ref, "Leslie Reed")
            lookup.return_value = rows
            person = await people.async_resolve(
                self.hass, self.writer.id, self.green.ref, "Leslie Reed"
            )
            self.assertEqual(person.email, GUEST)
            result = await self.prepare(self.green, person=person)
            lookup.return_value = [("one", ["Leslie Reed"], [GUEST.lower()])]
            await self.tap("Approve")
            self.assertFalse(self.green.writes)
            lookup.return_value = [("different", ["Leslie Reed"], [GUEST])]
            await self.open_request(result.request_id)
            self.assert_redacted()
            lookup.return_value = rows
            await self.open_request(result.request_id)
            self.green.failure = "lost"
            await self.tap("Approve")
            lookup.reset_mock()
            entry.data.pop("contacts_password")
            self.service.options["language"] = "ru"
            await self.restart()
            first = len(self.sent)
            await self.open_request(result.request_id)
            await self.tap("Проверить результат")
            self.assertIn("Проверка результата", self.sent[-1]["message"])
            self.assertTrue(self.book.data["pending"][0]["uncertain"])
            for detail in (person.query, GUEST, person.fingerprint):
                self.assertNotIn(detail, json.dumps(self.sent[first:], ensure_ascii=False))
            lookup.assert_not_awaited()
        self.assertEqual(len(self.green.writes), 1)

    async def test_retained_directory_review_repeats_exact_query_after_restart(self):
        data = self.providers["blue"].data
        data["operations"].append("directory_read")
        data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
        person = await self.resolve("Lee", source="directory")
        self.blue.searches.clear()
        result = await self.prepare(self.blue, person=person)
        self.assertEqual(len(self.blue.searches), 2)  # Requester, then owner.
        repeated = await self.prepare(self.blue, person=person)
        self.assertEqual(repeated, result)
        self.assertEqual(len(self.blue.searches), 4)
        await self.restart()
        self.blue.search_error = (403, {})
        self.blue.searches.clear()
        await self.open_request(result.request_id)
        self.assert_redacted()
        (url, params), = self.blue.searches
        self.assertTrue(url.endswith(":searchDirectoryPeople"))
        self.assertEqual(params["query"], "Lee")
        await self.tap("Reject")
        self.assertFalse(self.blue.writes)

    async def reply_edit(self, prompt):
        await self.reply("New office", prompt)

    async def test_contact_edit_and_reopen_revalidate_identity(self):
        result = await self.prepare(self.blue, person=await self.resolve("Lee"))
        await self.tap("Edit")
        await self.tap("Location")
        prompt = self.sent[-1]["message_id"]
        self.blue.searches.clear()
        await self.reply_edit(prompt)
        self.assertIn("New office", self.sent[-1]["message"])
        self.assertEqual([p["query"] for _, p in self.blue.searches], ["", "Lee"])
        approve = self.decision("Approve")
        self.blue.contacts = [dict(CONTACT, resourceName="people/new")]
        await self.open_request(result.request_id)
        self.assert_redacted()
        self.assertNotIn("New office", self.sent[-1]["message"])
        self.blue.contacts = [CONTACT]
        await self.click(*approve)
        self.assertFalse(self.blue.writes)
        await self.tap("Reject")

    async def test_retained_directory_review_requires_current_scope(self):
        data = self.providers["blue"].data
        data["operations"].append("directory_read")
        data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
        person = await self.resolve("Lee", source="directory")
        result = await self.prepare(self.blue, person=person)
        self.assertIn("Workspace directory", self.sent[-1]["message"])
        data["token"]["scope"] = " ".join(scopes("google", data["operations"][:-1]))
        await self.restart()
        await self.open_request(result.request_id)
        self.assertIn("Unavailable", self.sent[-1]["message"])
        visible = json.dumps({
            "message": self.sent[-1]["message"],
            "buttons": sorted(self.buttons()),
        })
        for detail in ("Lee", GUEST, "Approve"):
            self.assertNotIn(detail, visible)
        self.assertFalse(self.blue.writes)

    async def test_contact_status_requires_both_readers_until_submission(self):
        result = await self.prepare(self.blue, person=await self.resolve("Lee"))
        key = status_key(result.request_id)
        reads = self.service.options["accounts"]["blue"]["feature_read"]
        expires = self.book.data["pending"][0]["expires"]

        async def status():
            return await telegram.get_reviews(self.hass, owner_id=self.owner.id).status(self.writer.id, key)

        self.assertEqual(await status(), ("pending", "calendars"))
        for revoked, remaining in (("requester", self.owner), ("owner", self.writer)):
            with self.subTest(revoked=revoked):
                reads["contacts"] = [remaining.id]
                await self.restart()
                with self.assertRaisesRegex(Problem, "no_access"):
                    await status()
                with patch.object(review, "_now", return_value=expires):
                    self.assertEqual(await status(), ("expired", "calendars"))

        reads["contacts"] = list(self.users)
        await self.restart()
        await self.open_request(result.request_id)
        self.blue.failure = "lost"
        await self.tap("Approve")
        reads["contacts"] = []
        await self.restart()
        self.assertEqual(await status(), ("uncertain", "calendars"))

    async def test_expired_contact_status_survives_cleanup_after_contacts_revocation(self):
        result = await self.prepare(self.blue, person=await self.resolve("Lee"))
        key = status_key(result.request_id)
        self.service.options["accounts"]["blue"]["feature_read"]["contacts"] = []
        await self.restart()
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        with self.assertRaisesRegex(Problem, "no_access"):
            await reviews.status(self.writer.id, key)

        expires = self.book.data["pending"][0]["expires"]
        with patch.object(review, "_now", return_value=expires):
            self.assertEqual(await reviews.status(self.writer.id, key), ("expired", "calendars"))
            await reviews.expire()
            self.assertFalse(self.book.data["pending"])
            self.assertEqual(self.book.data["history"][0]["status"], "expired")
            self.assertEqual(await reviews.status(self.writer.id, key), ("expired", "calendars"))

    async def test_uncertain_contact_needs_calendar_read_and_original_connection(self):
        result = await self.prepare(self.blue, person=await self.resolve("Lee"))
        self.blue.failure = "lost"
        await self.tap("Approve")
        first = len(self.sent)
        data = self.providers["blue"].data
        data["token"]["scope"] = " ".join(scopes("google", ["calendar_list"]))
        await self.restart()
        await self.open_pending()
        self.assertNotIn(VIEW + result.request_id, self.actions())
        await self.assert_used(VIEW + result.request_id)
        with self.assertRaisesRegex(Problem, "no_access"):
            await meetings.async_status(self.hass, self.writer.id, self.blue.ref, result.request_id)
        profiles = self.service.options["accounts"]
        profiles["renamed"] = profiles.pop("blue")
        profiles["renamed"].update(binding=uuid4().hex, features=["calendars"])
        data.update(profile="renamed", binding=profiles["renamed"]["binding"])
        data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
        self.blue.ref = CalendarRef("renamed", HOST)
        await self.restart()
        await self.open_pending()
        self.assertNotIn(VIEW + result.request_id, self.actions())
        await self.assert_used(VIEW + result.request_id)
        self.assertIn(result.request_id, self.book.data["unresolved"])
        for detail in ("Lee", GUEST, "Check result", result.request_id):
            self.assertNotIn(detail, json.dumps(self.sent[first:]))
        # A matching confirmed address can still prove the original insert by ID.
        count = len(self.blue.searches)
        with self.assertRaisesRegex(Problem, "applied"):
            await self.prepare(self.blue)
        self.assertEqual(len(self.blue.searches), count)
        self.assertFalse(self.book.data["unresolved"])
        self.assertEqual(len(self.blue.writes), 1)

    async def test_pending_saved_link_retries_identity_without_exposing_the_draft(self):
        entry = self.providers["blue"]
        runtime = entry.runtime_data
        result = await self.prepare(self.blue, person=await self.resolve("Lee"))
        approve = self.decision("Approve")
        edit = self.decision("Edit")
        await self.click(*edit)
        await self.tap("Location")
        prompt = self.sent[-1]["message_id"]
        await self.open_pending()
        link = self.decision("1. Create meeting and invite")
        self.assertEqual(link[0], self.actions()[VIEW + result.request_id])
        secret = entry.data["token"]["access_token"]
        runtime._verify.side_effect = TimeoutError(secret)
        runtime._verify.reset_mock()
        first = len(self.sent)
        await self.click(*link)
        self.assertEqual((runtime.status, runtime.granted), ("unavailable", ()))
        self.assert_redacted()
        reject = self.decision("Reject")
        await self.tap("Decide later")
        await self.assert_used(*link)
        link = self.decision("1. Create meeting and invite")
        runtime._verify.assert_awaited_once()
        # Retry on separate messages so the saved list still has its original button.
        await self.open_request(result.request_id)
        self.assert_redacted()
        self.assertEqual(runtime._verify.await_count, 2)
        for screen in self.sent[first:]:
            for detail in (HOST, GUEST, "Lee", "Room", secret):
                self.assertNotIn(detail, screen["message"])
            if "Pending requests" not in screen["message"]:
                for detail in ("blue", "Design", "Approve"):
                    self.assertNotIn(detail, screen["message"])

        runtime._verify.side_effect = None
        self.blue.search_error = (403, {})
        await self.open_request(result.request_id)
        self.assert_redacted()
        self.blue.search_error = None
        await self.click(*link)
        self.assertIn(GUEST, self.sent[-1]["message"])
        current_edit = self.decision("Edit")
        for stale in (approve, edit, reject):
            await self.click(*stale)
        current_edit = self.decision("Edit")
        await self.reply_edit(prompt)
        self.assertNotIn("New office", self.sent[-1]["message"])
        self.assertFalse(self.blue.writes)
        self.assertFalse(self.book.data["history"])

        runtime._verify.side_effect = TimeoutError(secret)
        await self.click(*current_edit)
        await self.assert_used(*link)
        link = self.decision("1. Create meeting and invite")
        self.assertNotIn("sec-", str(self.sent[-1]))
        await self.stop(self.service)
        await self.start(self.service)
        before = len(self.sent)
        await self.click(*link)
        self.assertFalse(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(len(self.sent), before + 1)
        self.assert_redacted()
        await self.open_pending()
        link = self.decision("1. Create meeting and invite")
        await self.open_request(result.request_id)
        self.assert_redacted()
        runtime._verify.side_effect = None
        await self.click(*link)
        await self.tap("Approve")
        self.assertEqual(self.blue.notifications, [GUEST])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertNotIn(secret, json.dumps(self.sent))

    async def test_outage_while_saving_reservation_requires_a_fresh_decision(self):
        entry = self.providers["blue"]
        runtime = entry.runtime_data
        result = await self.prepare(self.blue)
        approve = self.decision("Approve")
        save = self.book.async_save

        async def interrupt(data):
            await save(data)
            if data["pending"] and data["pending"][0]["uncertain"]:
                runtime._verify.side_effect = TimeoutError
                with self.assertRaisesRegex(Problem, "unavailable"):
                    await runtime.check(self.hass, entry)
                runtime._verify.side_effect = None

        with patch.object(self.book, "async_save", interrupt):
            await self.click(*approve)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        self.assertFalse(self.blue.writes)
        await self.click(self.actions()[VIEW + result.request_id])
        await self.click(*approve)
        self.assertFalse(self.blue.writes)
        await self.tap("Approve")
        self.assertEqual(self.blue.notifications, [GUEST])

    async def test_pending_rejection_needs_no_probe_but_loss_of_read_blocks_old_buttons(self):
        entry = self.providers["green"]
        verify = entry.runtime_data._verify
        result = await self.prepare(self.green)
        verify.side_effect = TimeoutError
        await self.tap("Approve")
        self.assertEqual(self.buttons()["1. Create meeting and invite"], self.actions()[VIEW + result.request_id])
        await self.restart()
        verify = entry.runtime_data._verify
        verify.side_effect = TimeoutError
        await self.open_request(result.request_id)
        self.assert_redacted()
        verify.reset_mock()
        await self.tap("Reject")
        verify.assert_not_awaited()
        self.assertEqual(self.book.data["history"][0]["status"], "rejected")

        verify.side_effect = None
        result = await self.prepare(self.green)
        link = await self.pending_link(result.request_id)
        verify.side_effect = TimeoutError
        await self.open_request(result.request_id)
        self.assert_redacted()
        reject = self.decision("Reject")
        token = entry.data["token"]
        scope = token["scope"]
        token["scope"] = " ".join(scopes("yandex", ["calendar_list"]))
        first = len(self.sent)
        await self.assert_decided_alert(*reject)
        before = len(self.sent)
        await self.click(*link)
        self.assertFalse(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(len(self.sent), before + 1)
        self.assertIn("This request was already decided or has expired", self.sent[-1]["message"])
        await self.open_pending()
        self.assertNotIn(VIEW + result.request_id, self.actions())
        self.assertNotIn(result.request_id, str(self.sent[first:]))
        token["scope"] = scope
        before = len(self.sent)
        await self.click(*reject)
        self.assertFalse(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(len(self.sent), before + 1)
        self.assertIn("Unavailable", self.sent[-1]["message"])
        self.assertIn("Reject", self.buttons())
        link = await self.pending_link(result.request_id)
        entry.async_start_reauth = Mock()
        verify.side_effect = Problem("identity_error")
        await self.click(*link)
        entry.async_start_reauth.assert_called_once_with(self.hass)
        await self.open_pending()
        self.assertNotIn(VIEW + result.request_id, self.actions())
        self.assertNotIn(result.request_id, str(self.sent[first:]))
        self.assertEqual(self.book.data["pending"][0]["id"], result.request_id)
        self.assertFalse(self.green.writes)

    async def test_malformed_identity_reply_allows_only_redacted_recovery(self):
        result = await self.prepare(self.blue, person=await self.resolve("Lee"))
        await self.tap("Pending requests")
        link = self.decision("1. Create meeting and invite")
        runtime = self.providers["blue"].runtime_data
        verify = runtime._verify
        verify.side_effect = Problem("invalid_response")
        calls = len(self.blue.calls)
        await self.click(*link)
        self.assert_redacted()
        await self.tap("Decide later")
        await self.assert_used(*link)
        link = self.decision("1. Create meeting and invite")
        with self.assertRaisesRegex(Problem, "no_access"):
            await meetings.async_status(self.hass, self.writer.id, self.blue.ref, result.request_id)
        self.assertEqual(len(self.blue.calls), calls)

        def fail_after_dispatch(*args):
            if self.blue.writes:
                raise Problem("invalid_response")

        verify.side_effect = fail_after_dispatch
        await self.click(*link)
        self.assertIn(GUEST, self.sent[-1]["message"])
        first = len(self.sent)
        await self.tap("Approve")
        self.assertEqual((runtime.status, runtime.granted), ("invalid_response", ()))
        check = self.decision("Check result")
        calls = len(self.blue.calls)
        verify.reset_mock()
        await self.click(*check)
        verify.assert_awaited_once()
        await self.tap("Pending requests")
        await self.assert_used(*link)
        await self.tap("1. Check result")
        self.decision("Check result")
        self.assertEqual(len(self.blue.calls), calls)
        for screen in self.sent[first:]:
            for detail in ("blue", "Design", "Room", HOST, GUEST, "Lee"):
                self.assertNotIn(detail, screen["message"])
            labels = {harness.plain(split_button(row)[0]) for row in screen["inline_keyboard"]}
            self.assertFalse(labels.intersection({"Approve", "Edit"}))

        verify.side_effect = None
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)
        self.assertEqual(self.blue.notifications, [GUEST])

    async def test_transient_identity_failure_keeps_only_redacted_recovery(self):
        entry = self.providers["blue"]
        runtime = entry.runtime_data
        data = entry.data
        data["operations"].append("directory_read")
        data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
        prior = await self.prepare(self.blue)
        await self.tap("Reject")
        other = await self.prepare(self.blue)
        # Keep an ordinary pending meeting on this connection during the outage.
        target = await self.select(self.blue, new=True)
        person = await self.resolve("Leslie Reed", source="directory")
        result = await meetings.async_prepare(
            self.hass, self.writer.id, target, action="create", notification="all",
            title="Planning", location="Studio", attendees=[person],
            start=START, minutes=60, time_zone="UTC",
        )
        await self.tap("Pending requests")
        view = self.decision("2. Create meeting and invite")
        self.assertEqual(view[0], self.actions()[VIEW + result.request_id])
        # Open a separate message so the original Pending link stays live.
        await self.open_request(result.request_id)

        def verify(*args):
            if self.blue.writes:
                raise TimeoutError(data["token"]["access_token"])

        runtime._verify.side_effect = verify
        first = len(self.sent)
        approve = self.decision("Approve")
        await self.click(*approve)
        self.assertEqual((runtime.status, runtime.granted), ("unavailable", ()))
        searches = len(self.blue.searches)
        calls = len(self.blue.calls)
        self.decision("Check result")
        await self.assert_used(*approve)
        await self.open_menu()
        await self.tap("Recent decisions")
        self.assertIn("Recent decisions", self.sent[-1]["message"])
        self.assertNotIn("Rejected", self.sent[-1]["message"])
        for key in (prior.request_id, other.request_id):
            with self.assertRaisesRegex(Problem, "no_access"):
                await meetings.async_status(self.hass, self.writer.id, self.blue.ref, key)
        await self.tap("Pending requests")
        self.assertEqual(self.buttons()["1. Create meeting and invite"], self.actions()[VIEW + other.request_id])
        current = self.decision("2. Check result")
        self.assertEqual(current[0], self.actions()[VIEW + result.request_id])
        self.assertNotEqual(current[0], view[0])
        self.assertNotEqual(current[1], view[1])
        pending_text = self.sent[-1]["message"]
        self.assertIn("1. Create meeting and invite · Design · blue", pending_text)
        self.assertIn("2. Create meeting and invite · Check result", pending_text)
        self.assertNotIn("Planning", pending_text)
        self.assertNotIn("Leslie Reed", pending_text)
        for link in (current, view):
            await self.click(*link)
            check = self.decision("Check result")
            self.assertEqual(check[1], link[1])
            await self.click(*check)
            self.assertNotEqual(self.decision("Check result"), check)
            await self.assert_used(*check)
            self.assertEqual(await meetings.async_status(
                self.hass, self.writer.id, self.blue.ref, result.request_id
            ), "uncertain")
            with self.assertRaisesRegex(Problem, "no_access"):
                await meetings.async_status(self.hass, self.owner.id, self.blue.ref, result.request_id)
        self.assertEqual(len(self.blue.calls), calls)
        runtime._verify.side_effect = None
        self.blue.row["attendeesOmitted"] = True
        await self.tap("Check result")
        self.assertIn("Result unknown", self.sent[-1]["message"])
        self.blue.row["attendeesOmitted"] = False
        await self.tap("Check result")
        self.assertEqual(await meetings.async_status(
            self.hass, self.writer.id, self.blue.ref, result.request_id
        ), "applied")
        for detail in (
            "Studio", HOST, GUEST, person.query, person.fingerprint,
            data["token"]["access_token"], "Approve", "Edit",
        ):
            self.assertNotIn(detail, json.dumps(self.sent[first:]))
        uncertain_only = [
            screen for screen in self.sent[first:]
            if "Result unknown" in screen["message"] or "Check result" in screen["message"]
        ]
        self.assertTrue(uncertain_only)
        self.assertNotIn("Planning", json.dumps(uncertain_only))
        self.assertIn("Create meeting and invite · Planning · blue", self.sent[-1]["message"])
        self.assertEqual(len(self.blue.searches), searches)
        self.assertEqual(len(self.blue.writes), 1)
        self.assertEqual(self.blue.notifications, [GUEST])

    async def test_read_grant_lost_during_final_user_check_keeps_acknowledgement(self):
        entry = self.providers["blue"]
        result = await self.prepare(self.blue)
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        token = entry.data["token"]
        scope = token["scope"]

        def revoke_after_readback():
            if self.blue.writes and reviews._dispatch is None:
                token["scope"] = " ".join(scopes("google", ["calendar_list"]))
            return list(self.users.values())

        with patch.object(self.hass.auth, "async_get_users", side_effect=revoke_after_readback):
            await self.tap("Approve")
        self.assertNotEqual(token["scope"], scope)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertIn(result.request_id, self.receipts[entry.entry_id].data)
        self.assertFalse(self.book.data["history"])
        token["scope"] = scope
        await self.open_request(result.request_id)
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_uncertain_check_cannot_bypass_confirmed_loss_of_read_scope(self):
        entry = self.providers["blue"]
        result = await self.prepare(self.blue)
        self.blue.failure = "lost"
        await self.tap("Approve")
        runtime = entry.runtime_data
        runtime._verify.side_effect = TimeoutError
        await self.tap("Check result")
        self.assertEqual(runtime.status, "unavailable")
        check = self.decision("Check result")
        first = len(self.sent)
        runtime._verify.side_effect = None
        entry.data["token"]["scope"] = " ".join(scopes("google", ["calendar_list"]))
        await self.click(*check)
        await self.assert_used(VIEW + result.request_id)
        await self.open_pending()
        self.assertNotIn(VIEW + result.request_id, self.actions())
        self.assertNotIn("Check result", str(self.sent[first:]))
        self.assertNotIn(result.request_id, str(self.sent[first:]))
        with self.assertRaisesRegex(Problem, "no_access"):
            await meetings.async_status(self.hass, self.writer.id, self.blue.ref, result.request_id)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(len(self.blue.writes), 1)

    async def test_recovery_stops_when_verification_requires_reauthentication(self):
        entry = self.providers["blue"]
        entry.async_start_reauth = Mock()
        result = await self.prepare(self.blue)
        self.blue.failure = "lost"
        await self.tap("Approve")
        runtime = entry.runtime_data
        runtime._verify.side_effect = TimeoutError
        await self.tap("Check result")
        self.assertEqual(runtime.status, "unavailable")
        first = len(self.sent)
        runtime._verify.side_effect = Problem("reauth_required")
        await self.tap("Check result")
        entry.async_start_reauth.assert_called_once_with(self.hass)
        await self.tap("Pending requests")
        self.assertNotIn(VIEW + result.request_id, self.actions())
        await self.assert_used(VIEW + result.request_id)
        self.assertNotIn("Check result", str(self.sent[first:]))
        self.assertNotIn(result.request_id, str(self.sent[first:]))
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(len(self.blue.writes), 1)

    async def test_reschedule_receipt_survives_identity_timeout_and_read_only_restart(self):
        self.green.existing(recurring=True)
        result = await self.prepare(self.green, "reschedule")
        entry = self.providers["green"]

        def verify(*args):
            if self.green.writes:
                raise TimeoutError
            return HOST

        entry.runtime_data._verify.side_effect = verify
        await self.tap("Approve")
        await self.tap("Check result")
        self.assertEqual(entry.runtime_data.status, "unavailable")
        self.read_only(self.green)
        await self.restart()
        entry.runtime_data._verify.return_value = None
        await self.open_request(result.request_id)
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.green.writes), 1)
        self.assertEqual(self.green.notifications, [GUEST])

    async def test_unknown_create_reconciles_by_id_without_resend(self):
        result = await self.prepare(self.blue)
        self.blue.failure = "lost"
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.restart()
        await self.open_request(result.request_id)
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_cancelled_transport_stays_uncertain_until_readback(self):
        result = await self.prepare(self.blue)
        self.blue.failure = "cancelled"
        old = self.decision("Approve")
        with self.assertRaises(asyncio.CancelledError):
            await self.click(*old)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.restart()
        await self.assert_card_redrawn(*old, "Check result")
        await self.open_request(result.request_id)
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_wrong_item_or_lost_acknowledgement_never_allows_replay(self):
        for backend in (self.blue, self.green):
            backend.existing()
            result = await self.prepare(backend, "reschedule")
            if backend.google:
                backend.failure = "wrong_item"
            else:
                entry = self.providers[backend.ref.account]
                self.receipts[entry.entry_id] = harness.MemoryStore()
                self.receipts[entry.entry_id].drop = True
            old = self.decision("Approve")
            await self.click(*old)
            await self.tap("Check result")
            await self.click(*old)
            self.assertEqual(await meetings.async_status(
                self.hass, self.writer.id, backend.ref, result.request_id
            ), "uncertain")
            self.assertEqual(len(backend.writes), 1)

    async def test_ambiguous_yandex_create_remains_blocked(self):
        await self.prepare(self.green)
        self.green.failure = "lost"
        await self.tap("Approve")
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(len(self.green.writes), 1)

    async def test_precondition_or_bad_readback_never_confirms(self):
        for backend, failure in ((self.blue, "race"), (self.green, "mismatch")):
            backend.existing()
            await self.prepare(backend, "reschedule")
            backend.failure = failure
            await self.tap("Approve")
            await self.tap("Check result")
            self.assertFalse(self.book.data["history"])
            self.assertEqual(len(backend.writes), 1)

    async def test_revised_move_after_if_match_rejection(self):
        await self.prepare(self.blue)
        await self.tap("Approve")
        self.blue.key = self.blue.row["id"]
        result = await self.prepare(self.blue, "reschedule")
        old = self.decision("Approve")
        self.blue.failure = "race"
        await self.click(*old)
        check = self.decision("Check result")
        await self.click(*check)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        await self.restart()
        self.blue.row["etag"] = '"external"'
        self.blue.failure = None
        revised = await self.prepare(self.blue, "reschedule")
        self.assertEqual(revised.request_id, result.request_id)
        await self.assert_card_redrawn(*old, "Approve")
        await self.assert_used(*check)
        self.assertEqual(self.blue.notifications, [GUEST])
        await self.tap("Approve")
        self.assertEqual([w[0] for w in self.blue.writes], ["POST", "PATCH", "PATCH"])
        self.assertEqual(self.blue.writes[-1][-1], '"external"')
        self.assertEqual(self.blue.notifications, [GUEST, GUEST])
        self.assertEqual(await meetings.async_status(
            self.hass, self.writer.id, self.blue.ref, revised.request_id
        ), "applied")
        self.assertFalse(self.book.data["pending"])

    async def test_old_negative_cannot_clear_an_ambiguous_retry(self):
        self.blue.existing()
        result = await self.prepare(self.blue, "reschedule")
        self.blue.failure = "race"
        await self.tap("Approve")
        await self.tap("Check result")
        await self.click(self.actions()[VIEW + result.request_id])
        self.blue.failure = "stale"
        await self.tap("Approve")
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(self.blue.notifications, [GUEST])
        self.assertEqual(len(self.blue.writes), 2)

    async def test_lost_insert_after_chat_change_precedes_busy_lookup(self):
        result = await self.prepare(self.blue)
        self.blue.failure = "lost"
        await self.tap("Approve")
        self.service.options["telegram_channels"][self.owner.id]["nonce"] = uuid4().hex
        await self.restart()
        self.assertIn(result.request_id, self.book.data["unresolved"])
        count = len(self.sent)
        self.blue.calls.clear()
        with self.assertRaisesRegex(Problem, "applied"):
            await self.prepare(self.blue)
        self.assertNotIn(("POST", GOOGLE + "/freeBusy"), self.blue.calls)
        self.assertFalse(self.book.data["unresolved"])
        self.assertFalse(self.book.data.get("meeting_callers"))
        self.assertFalse(self.book.data["history"])
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(len(self.sent), count)
        self.assertEqual(self.blue.notifications, [GUEST])
        with self.assertRaises(Problem):
            await meetings.async_status(self.hass, self.writer.id, self.blue.ref, result.request_id)

    async def test_approval_during_availability_is_rechecked_at_enqueue(self):
        await self.prepare(self.blue)
        approve = self.decision("Approve")
        self.blue.failure = "lost"
        adapter = self.providers["blue"].runtime_data.meetings
        availability = adapter.availability

        async def approve_after_read(user, *args, **kwargs):
            result = await availability(user, *args, **kwargs)
            if user == self.writer.id:
                await self.click(*approve)
            return result

        with patch.object(adapter, "availability", approve_after_read):
            with self.assertRaisesRegex(Problem, "uncertain"):
                await self.prepare(self.blue)
        self.assertEqual(len(self.book.data["pending"]), 1)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.blue.writes), 1)

    async def test_matching_retry_checks_contact_and_live_registration(self):
        person = await self.resolve("Lee")
        old = await self.prepare(self.blue, person=person)
        self.blue.failure = "lost"
        await self.tap("Approve")
        self.service.options["telegram_channels"][self.owner.id]["nonce"] = uuid4().hex
        await self.restart()
        self.blue.contacts = [dict(CONTACT, resourceName="people/another")]
        with self.assertRaisesRegex(Problem, "clarify_person"):
            await self.prepare(self.blue, person=person)
        self.assertIn(old.request_id, self.book.data["unresolved"])

        def replace_handler():
            self.blue.on_read = None
            _bind_adapters(self.hass, self.service, self.providers["blue"])

        self.blue.on_read = replace_handler
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.prepare(self.blue)
        self.assertIn(old.request_id, self.book.data["unresolved"])
        with self.assertRaisesRegex(Problem, "applied"):
            await self.prepare(self.blue)
        self.assertEqual(len(self.blue.writes), 1)

    async def test_another_proposer_cannot_read_the_first_decision(self):
        result = await self.prepare(self.blue)
        self.blue.failure = "lost"
        await self.tap("Approve")
        grants = self.service.options["accounts"]["blue"]["feature_propose"]
        grants["calendars"].append(self.owner.id)
        self.writer = self.owner
        await self.restart()
        for detached in (False, True):
            if detached:
                self.service.options["telegram_channels"][self.owner.id]["nonce"] = uuid4().hex
                await self.restart()
            with self.assertRaisesRegex(Problem, "unavailable"):
                await self.prepare(self.blue)
            with self.assertRaisesRegex(Problem, "no_access"):
                await meetings.async_status(
                    self.hass, self.writer.id, self.blue.ref, result.request_id
                )
        self.assertEqual(len(self.blue.writes), 1)

    def read_only(self, backend):
        data = self.providers[backend.ref.account].data
        data["token"]["scope"] = " ".join(scopes(
            data["provider"], ["calendar_list", "calendar_read"]
        ))
        backend.role = "reader"
        backend.writable = False

    async def test_reader_checks_public_insert_after_losing_write_access(self):
        result = await self.prepare(self.blue)
        self.blue.failure = "lost"
        await self.tap("Approve")
        self.read_only(self.blue)
        self.writer.is_active = False
        await self.restart()
        await self.open_request(result.request_id)
        for role, visibility, omitted in (
            ("freeBusyReader", "public", False),
            ("reader", "private", False),
            ("reader", "public", True),
        ):
            self.blue.role = role
            self.blue.row.update(visibility=visibility, attendeesOmitted=omitted)
            await self.tap("Check result")
            self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.blue.row.update(visibility="private", attendeesOmitted=False)
        agenda = await calendars.async_agenda(
            self.hass, self.owner.id, [self.blue.ref], START, END, refresh=True
        )
        self.assertEqual(agenda.events[0]["title"], "")
        self.assertIsNone(agenda.events[0]["sources"][0]["organizer"])
        self.blue.row["visibility"] = "public"
        self.blue.read_error = (429, {})
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        runtime = self.providers["blue"].runtime_data
        self.assertGreater(runtime.retry_at, 0)
        self.blue.read_error = None
        runtime.retry_at = 0
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertIn("delivery is unconfirmed", self.sent[-1]["message"])
        self.assertEqual(len(self.blue.writes), 1)

    async def test_yandex_read_only_recovery_needs_all_participants(self):
        await self.prepare(self.green)
        self.green.read_error = (403, {})
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.read_only(self.green)
        self.green.read_error = None
        guests, self.green.guests = self.green.guests, []
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.green.guests = guests
        await self.tap("Check result")
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        with self.assertRaisesRegex(Problem, "denied"):
            await self.select(self.green)
        self.assertEqual(len(self.green.writes), 1)

    async def test_ineligible_item_preserves_calendar_but_cannot_be_approved(self):
        for backend in (self.blue, self.green):
            backend.existing()
            await self.prepare(backend, "cancel")
            runtime = self.providers[backend.ref.account].runtime_data

            async def agenda(end):
                return await calendars.async_agenda(
                    self.hass, self.writer.id, [backend.ref], START, end
                )

            for end in (END, END + timedelta(days=1)):
                self.assertEqual((await agenda(end)).status, "ok")
            cached = dict(runtime.calendar_cache)
            self.assertEqual(len(cached), 2)
            restrictions = (
                {"locked": True}, {"eventType": "focusTime"}, {"attendeesOmitted": True},
                {"privateCopy": True}, {"organizer": {"email": GUEST, "self": True}},
                {"attendees": [{"email": GUEST, "denied": True}]},
            ) if backend.google else (
                {"relation_type": "VIEWER"}, {"calendars": [{"calendar_id": "other"}]},
            )
            for change in (*restrictions, {"incomplete": True}, {"denied": True}):
                with self.subTest(account=backend.ref.account, change=change):
                    backend.read_error = (200, dict(backend.row, **change))
                    with self.assertRaises(Problem):
                        await self.select(backend)
                    self.assertEqual(runtime.calendar_cache, cached)
            backend.read_error = None
            if backend.google:
                backend.existing(invited=True)
                backend.row["guestsCanSeeOtherGuests"] = False
            else:
                backend.guests[0]["denied"] = True
            with self.assertRaisesRegex(Problem, "denied"):
                await self.select(backend)
            await self.tap("Approve")
            self.assertFalse(backend.writes)
            self.assertEqual(runtime.calendar_cache, cached)
            self.assertEqual((await agenda(END)).events[0]["title"], "Design")

    async def test_obscured_item_does_not_revoke_restricted_projection(self):
        self.blue.existing()
        self.green.existing()
        for backend, role, visibility in (
            (self.blue, "writerWithoutPrivateAccess", "private"),
            (self.blue, "writer", "unknown"),
            (self.blue, "writer", None),
            (self.green, "unknown", "PRIVATE"),
        ):
            if backend.google:
                backend.role = role
                backend.row.update(visibility=visibility)
            else:
                backend.row.update(relation_type=role, rules={"visibility": visibility})
            agenda = await calendars.async_agenda(
                self.hass, self.writer.id, [backend.ref], START, END, refresh=True
            )
            self.assertEqual(agenda.events[0]["title"], "")
            self.assertIsNone(agenda.events[0]["sources"][0]["organizer"])
            with self.assertRaisesRegex(Problem, "denied"):
                await self.select(backend)
            runtime = self.providers[backend.ref.account].runtime_data
            if backend.google:
                self.assertEqual(runtime.calendar_roles[HOST].role, role)
            self.assertTrue(runtime.calendar_cache)
            self.assertFalse(backend.writes)
        self.assertFalse(self.sent)

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_published_calendar_survives_item_rejection_until_http_denial(self):
        from custom_components.secretary import calendar

        for backend in (self.blue, self.green):
            backend.existing()
            profile = self.service.options["accounts"][backend.ref.account]
            profile["published"] = [backend.ref.calendar]
        self.blue.row["locked"] = True
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        await self.restart()
        entities = []
        await calendar.async_setup_entry(self.hass, self.service, entities.extend)
        blue, green, combined = entities
        for entity in entities:
            entity.hass = self.hass
            await entity.async_update()
            self.assertTrue(entity.available)
            self.assertEqual(entity.event.summary, "Design")
        self.green.guests[0]["denied"] = True
        for backend, entity in ((self.blue, blue), (self.green, green)):
            runtime = self.providers[backend.ref.account].runtime_data

            def reset(cid=None, account=backend.ref.account):
                for published in entities:
                    published._invalidate(account, cid)

            runtime.on_calendar_reset = reset
            await calendars.async_agenda(self.hass, self.writer.id, [backend.ref], START, END)
            self.assertEqual(len(runtime.calendar_cache), 2)
            with patch.object(calendar.PublishedCalendar, "async_write_ha_state") as write:
                with self.assertRaisesRegex(Problem, "denied"):
                    await self.select(backend)
                write.assert_not_called()
                self.assertTrue(entity.available)
                self.assertEqual(entity.event.summary, "Design")
                self.assertEqual(len(runtime.calendar_cache), 2)
                backend.read_error = (403, {})
                with self.assertRaisesRegex(Problem, "denied"):
                    await self.select(backend)
                self.assertFalse(entity.available)
                self.assertFalse(combined.available)
                self.assertIsNone(entity.event)
                self.assertFalse(runtime.calendar_cache)

    async def test_single_event_quota_preserves_cache_and_stops_selection(self):
        self.blue.existing()
        runtime = self.providers["blue"].runtime_data
        warm = await calendars.async_agenda(
            self.hass, self.writer.id, [self.blue.ref], START, END
        )
        self.assertEqual(warm.status, "ok")
        for error in (
            (403, {"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}),
            (429, {}),
        ):
            self.blue.read_error = error
            with self.assertRaisesRegex(Problem, "rate_limited"):
                await self.select(self.blue)
            self.assertTrue(runtime.calendar_cache)
            self.assertGreater(runtime.retry_at, 0)
            calls = len(self.blue.calls)
            self.blue.read_error = None
            with self.assertRaisesRegex(Problem, "rate_limited"):
                await self.select(self.blue)
            self.assertEqual(len(self.blue.calls), calls)
            runtime.retry_at = 0
            self.assertEqual((await self.select(self.blue)).event.title, "Design")

    async def test_denied_or_interrupted_event_read_invalidates_projection(self):
        self.blue.existing()
        runtime = self.providers["blue"].runtime_data
        for body in ({}, OSError(), asyncio.CancelledError()):
            warm = await calendars.async_agenda(
                self.hass, self.writer.id, [self.blue.ref], START, END
            )
            self.assertEqual(warm.status, "ok")
            self.assertTrue(runtime.calendar_cache)
            self.blue.read_error = (403, body)
            if isinstance(body, asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await self.select(self.blue)
            else:
                with self.assertRaisesRegex(Problem, "denied"):
                    await self.select(self.blue)
            self.assertFalse(runtime.calendar_cache)
            self.assertFalse(runtime.calendar_roles[HOST].readable)
            self.blue.read_error = None
            self.assertEqual((await self.select(self.blue)).event.title, "Design")

    async def test_write_quota_pauses_reads_and_never_unlocks_a_resend(self):
        self.blue.failure = (403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}})
        self.green.failure = (429, {})
        for backend in (self.blue, self.green):
            await self.prepare(backend)
            await self.tap("Approve")
            runtime = self.providers[backend.ref.account].runtime_data
            self.assertTrue(self.book.data["pending"][-1]["uncertain"])
            self.assertGreater(runtime.retry_at, 0)
            count = len(backend.calls)
            await self.tap("Check result")
            with self.assertRaisesRegex(Problem, "rate_limited"):
                await self.select(backend, new=True)
            self.assertEqual(len(backend.calls), count)
            runtime.retry_at = 0
            await self.select(backend, new=True)
            await self.tap("Check result")
            self.assertTrue(self.book.data["pending"][-1]["uncertain"])
            self.assertEqual(len(backend.writes), 1)
            self.assertFalse(backend.notifications)

    async def test_language_override(self):
        self.service.options = {**self.service.options, "language": "ru"}
        await self.restart()
        await self.prepare(self.blue)
        self.assertIn("Создать встречу", self.sent[-1]["message"])
        self.assertIn("Уведомления", self.sent[-1]["message"])
        await self.tap("Отклонить")
        self.assertFalse(self.blue.writes)
