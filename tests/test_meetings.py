"""Synthetic provider HTTP with real account gates, private reviews and lifecycle."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary import calendars, meeting_api, meetings, people, review, telegram
from custom_components.secretary.calendar_api import GOOGLE, YANDEX, CalendarRef
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import scopes
from custom_components.secretary.telegram_ui import VIEW

if __package__:
    from . import test_tasks as harness
else:
    import test_tasks as harness

HOST = "calendar+blue@example.invalid"
GUEST = "guest@example.invalid"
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
        self.row = None
        self.calls = []
        self.writes = []
        self.writable = True
        self.read_error = None
        self.notifications = []
        self.searches = []
        self.contacts = [CONTACT]
        self.busy = False
        self.partial = False
        self.failure = None
        self.more = []
        self.key = "id/one?"
        self.guests = []
        self.original = ""
        self.on_read = None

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

    def respond(self, method, url, headers, params, body):
        self.calls.append((method, url))
        if "people.googleapis.com" in url:
            self.searches.append((url, params))
            assert method == "GET" and "readMask" in params
            if "Directory" in url:
                return 200, {"people": self.contacts}
            return 200, {"results": [{"person": c} for c in self.contacts]}
        if url == GOOGLE + "/users/me/calendarList":
            return 200, {"items": [{"id": HOST, "accessRole": self.role}]}
        if url == YANDEX + "/user-calendars":
            return 200, {"items": [{
                "calendar_id": "42", "name": "Home", "relation_type": "OWNER", "type": "USER",
                "capabilities": {
                    "can_create_events": self.writable, "can_edit_events": self.writable,
                },
            }]}
        if url == GOOGLE + "/freeBusy":
            assert body["items"] == [{"id": GUEST}]
            return 200, {
                **body, "partial": self.partial,
                "calendars": {GUEST: {"busy": [
                    {"start": START.isoformat(), "end": END.isoformat()}
                ] if self.busy else []}},
            }
        if url == YANDEX + "/free-busy/users/search":
            assert body["user_email"] == GUEST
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
        if isinstance(self.failure, tuple):
            return self.failure
        if self.failure == "race":
            return 412, {}
        if method == "POST":
            self.existing()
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


class MeetingsTest(unittest.IsolatedAsyncioTestCase):
    start = harness.TaskTest.start
    stop = harness.TaskTest.stop
    restart = harness.TaskTest.restart
    send = harness.TaskTest.send
    tap = harness.TaskTest.tap
    click = harness.TaskTest.click

    async def asyncSetUp(self):
        self.owner, self.writer = harness.user(), harness.user()
        self.users = {u.id: u for u in (self.owner, self.writer)}
        self.sent = []
        self.book = harness.MemoryStore()
        self.receipts = {}
        self.enterContext(patch.object(telegram, "_store", return_value=self.book))
        self.enterContext(patch.object(telegram, "_schedule_expiry", return_value=lambda: None))
        self.enterContext(patch.object(
            meetings, "receipt_store",
            side_effect=lambda hass, e: self.receipts.setdefault(e.entry_id, harness.MemoryStore()),
        ))
        self.chat = harness.private_chat()
        self.bot = harness.entry(domain="telegram_bot", subentries={"chat": self.chat})
        self.bot.state.value = "loaded"
        self.service = harness.entry(
            unique_id=DOMAIN, data={},
            options={"accounts": {}, "telegram": {
                "owner_id": self.owner.id, "nonce": uuid4().hex,
                "bot_entry_id": self.bot.entry_id, "chat_subentry_id": "chat",
                "chat_id": self.chat.data["chat_id"],
            }},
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
                "read_users": list(self.users), "propose_users": [self.writer.id],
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
                async_get_entry=lambda key: self.bot if key == self.bot.entry_id
                else self.entries.get(key),
                async_update_entry=lambda e, **kw: vars(e).update(kw),
            ),
            bus=NS(async_listen=lambda *args: lambda: None), services=NS(async_call=self.send),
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
                    source="email", confirmed_email=GUEST.upper(),
                )
            fields.update(title="Design", location="Room", attendees=[person])
        if action in ("create", "reschedule"):
            fields.update(start=START if action == "create" else END, minutes=60, time_zone="UTC")
        return await meetings.async_prepare(
            self.hass, self.writer.id, target, action=action, notification=backend.notify, **fields
        )

    def resolve(self, query, **kwargs):
        return people.async_resolve(self.hass, self.writer.id, self.blue.ref, query, **kwargs)

    async def test_ambiguous_unknown_directory_and_no_access(self):
        for rows, error in (
            ([], "unknown_person"),
            ([CONTACT, dict(CONTACT, resourceName="people/2")], "clarify_person"),
            ([dict(CONTACT, emailAddresses=[{"value": GUEST}, {"value": HOST}])], "clarify_address"),
            ([CONTACT] * 30, "clarify_person"),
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

    async def test_create_private_decision_and_exact_notification(self):
        for backend in (self.blue, self.green):
            result = await self.prepare(backend)
            self.assertEqual(result.status, "pending")
            self.assertEqual(await meetings.async_status(
                self.hass, self.writer.id, backend.ref, result.request_id
            ), "pending")
            self.assertFalse(backend.writes)
            for text in (GUEST, "Room", "Duration in minutes", "Notifications", "UTC"):
                self.assertIn(text, self.sent[-1]["message"])
            self.assertNotIn("Task storage", self.sent[-1]["message"])
            await asyncio.gather(self.tap("Approve"), self.tap("Approve"))
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            self.assertEqual(backend.notifications, [GUEST])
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

    async def test_one_instance_then_cancel(self):
        for backend in (self.blue, self.green):
            backend.existing(recurring=True)
            await self.prepare(backend, "reschedule")
            await self.tap("Approve")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            await self.prepare(backend, "cancel")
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

    async def test_self_only_rsvp_and_browse(self):
        for backend in (self.blue, self.green):
            backend.existing(invited=True)
            adapter = self.providers[backend.ref.account].runtime_data.meetings
            for section in ("agenda", "invitations"):
                self.assertIn("Design", await adapter.browse(section, backend.ref.calendar))
            await self.prepare(backend, "accept")
            await self.tap("Approve")
            self.assertEqual(self.book.data["history"][0]["status"], "applied")
            (_, url, _, body, _), = backend.writes
            if backend.google:
                self.assertEqual(body, {
                    "attendeesOmitted": True, "attendees": [{"email": HOST, "responseStatus": "accepted"}],
                })
            else:
                self.assertTrue(url.endswith("/participants/me"))
                self.assertEqual(body, {"decision": "ACCEPTED"})

    async def test_overlap_excludes_only_the_selected_event(self):
        self.blue.existing(invited=True)
        self.blue.more = [dict(self.blue.row, id="second")]
        result = await self.prepare(self.blue, "accept")
        self.assertEqual(result.status, "meeting_conflict")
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
        reviews = telegram.get_reviews(self.hass)
        adapter = self.providers["blue"].runtime_data.meetings
        request = reviews._book.pending[result.request_id]
        with self.assertRaises(Problem):
            await adapter.execute(request.id, request.proposal)
        e = self.providers["blue"]
        await self.stop(e)
        await self.start(e)
        await self.tap("Approve")
        self.assertFalse(self.blue.writes)
        await self.click(VIEW + request.id)
        await self.tap("Approve")
        self.assertEqual(self.blue.notifications, [GUEST])

    def decision(self, label):
        buttons = dict(row.split(":", 1) for row in self.sent[-1]["inline_keyboard"])
        return buttons[label], len(self.sent)

    async def test_busy_after_reservation_requires_new_decision(self):
        result = await self.prepare(self.blue)
        reviews = telegram.get_reviews(self.hass)
        approve = self.decision("Approve")
        respond = self.blue.respond
        checks = []

        def change_slot(method, url, *args):
            if url == GOOGLE + "/freeBusy":
                self.blue.busy = reviews.executing is not None
                checks.append(self.blue.busy)
            return respond(method, url, *args)

        with patch.object(self.blue, "respond", change_slot):
            await self.click(*approve)
        self.assertEqual(checks, [False, True])
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        self.assertFalse(self.blue.writes)
        self.blue.busy = False
        await self.restart()
        await self.click(VIEW + result.request_id)
        await self.click(*approve)
        self.assertFalse(self.blue.writes)
        await self.tap("Approve")
        self.assertEqual(self.blue.notifications, [GUEST])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")

    async def test_preflight_change_allows_rejection_or_expiry(self):
        self.blue.existing()
        for status in ("rejected", "expired"):
            result = await self.prepare(self.blue, "cancel")
            reviews = telegram.get_reviews(self.hass)

            def change_revision():
                if reviews.executing:
                    self.blue.row["etag"] = f'"{status}"'

            self.blue.on_read = change_revision
            await self.tap("Approve")
            self.assertFalse(self.book.data["pending"][0]["uncertain"])
            if status == "rejected":
                await self.click(VIEW + result.request_id)
                await self.tap("Reject")
            else:
                expires = self.book.data["pending"][0]["expires"]
                with patch.object(review, "_now", return_value=expires):
                    await reviews.expire()
            self.assertEqual(self.book.data["history"][0]["status"], status)
            self.assertFalse(self.book.data["pending"])
        self.assertFalse(self.blue.writes)

    async def test_registration_replaced_mid_execution(self):
        self.blue.existing()
        await self.prepare(self.blue, "cancel")
        reviews = telegram.get_reviews(self.hass)
        e = self.providers["blue"]

        def swap():
            if reviews.executing:
                meetings.setup_provider(self.hass, e)
                self.blue.on_read = None

        self.blue.on_read = swap
        await self.tap("Approve")
        self.assertFalse(self.blue.writes)
        self.assertFalse(self.book.data["pending"][0]["uncertain"])

    async def test_unknown_create_reconciles_by_id_without_resend(self):
        result = await self.prepare(self.blue)
        self.blue.failure = "lost"
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.restart()
        await self.click(VIEW + result.request_id)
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
        await self.click(*old)
        await self.click(VIEW + result.request_id)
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
        await self.click(*old)
        await self.click(*check)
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
        await self.click(VIEW + result.request_id)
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
        self.service.options["telegram"]["nonce"] = uuid4().hex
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
        self.service.options["telegram"]["nonce"] = uuid4().hex
        await self.restart()
        self.blue.contacts = [dict(CONTACT, resourceName="people/another")]
        with self.assertRaisesRegex(Problem, "clarify_person"):
            await self.prepare(self.blue, person=person)
        self.assertIn(old.request_id, self.book.data["unresolved"])

        def replace_handler():
            self.blue.on_read = None
            meetings.setup_provider(self.hass, self.providers["blue"])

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
        self.service.options["accounts"]["blue"]["propose_users"].append(self.owner.id)
        self.writer = self.owner
        await self.restart()
        for detached in (False, True):
            if detached:
                self.service.options["telegram"]["nonce"] = uuid4().hex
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
        await self.click(VIEW + result.request_id)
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
