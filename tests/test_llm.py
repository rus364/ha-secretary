"""Assist calls through synthetic provider transports and the real private queue."""

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from importlib.util import find_spec
from itertools import combinations
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from custom_components.secretary import accounts, assist, assist_args, assist_scope, review, telegram, watch
from custom_components.secretary.approvals import Book, MAX_HISTORY, MAX_PENDING
from custom_components.secretary.messages import ENGLISH, RUSSIAN
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.previews import _is_clock_time
from custom_components.secretary.providers import digest, scopes
from custom_components.secretary.settings import Settings

if __package__:
    from . import test_mail as inbox, test_meetings as schedule, test_tasks as todo
else:
    import test_mail as inbox
    import test_meetings as schedule
    import test_tasks as todo

HAS_HA = find_spec("homeassistant") is not None
if HAS_HA:
    from homeassistant.components.llm import LLMTools
    from homeassistant.core import Context, is_callback
    from homeassistant.helpers import llm
    import probatio

    from custom_components.secretary import llm as platform

START = schedule.START.isoformat()
END = schedule.END.isoformat()
PREVIEW_CASES = (
    ("Standup @ Office", "Standup @ Office"),
    ('"Standup @ Office"', '"Standup @ Office"'),
    ("Standup @[Room A]", "Standup @[Room A]"),
    ("Meet @[HQ]", "Meet @[HQ]"),
    ("Standup@[14:00]", "Standup@[14:00]"),
    ("Review@[Room.A]", "Review@[Room.A]"),
    ("Standup@[Room A: 14:00] and Meet@[HQ]", "Standup@[Room A: 14:00] and Meet@[HQ]"),
    ('Say "hi" @ 14:00', 'Say "hi" @ 14:00'),
    ('She said "meet me"@home', 'She said "meet me"@home'),
    ("Встреча @ Офис", "Встреча @ Офис"),
    ("Lunch @ cafe @ 13:00", "Lunch @ cafe @ 13:00"),
    ("Review @ 14:00", "Review @ 14:00"),
    ("@team sync", "@team sync"),
    ("user@", "user@"),
    ("user@localhost.", "user@localhost."),
    ("user@host", "user@host"),
    ("Casey <casey@household>", "Casey <[redacted]>"),
    ("<casey@household>", "<[redacted]>"),
    ("予約確認＜casey@household＞", "予約確認＜[redacted]＞"),
    ("﹤casey@household﹥", "﹤[redacted]﹥"),
    ("(user@host) and <user@host＞", "(user@host) and <user@host＞"),
    ('<"standup notes"@office> and <user@host >', '<"standup notes"@office> and <user@host >'),
    ("朝会@会議室。資料確認", "朝会@会議室。資料確認"),
    ("朝会@会議室。Zoom", "朝会@会議室。Zoom"),
    ("朝会@会議室。14:00開始", "朝会@会議室。14:00開始"),
    ("alice@उदाहरण.भारत", "[redacted]"),
    ("alice@bu\u0308ro.de", "[redacted]"),
    ("alice@büro.de", "[redacted]"),
    ("alice@büro．de", "[redacted]"),
    ("alice@büro．de。次は資料確認", "[redacted]。次は資料確認"),
    ("alice@sub．büro．de", "[redacted]"),
    ("alice@inbox．mail.household.example", "[redacted]"),
    ("alice@example。invalid", "[redacted]"),
    ("alice@example｡invalid", "[redacted]"),
    ("返信先：alice@example。invalid。次は資料確認", "返信先：[redacted]。次は資料確認"),
    ("alice@127.0.0.1", "[redacted]"),
    ("Delivery failed for postmaster@[192.0.2.10]", "Delivery failed for [redacted]"),
    ("Delivery failed for postmaster@[192.0.2.010]", "Delivery failed for [redacted]"),
    (
        "Delivery failed for postmaster@[IPv6:::ffff:192.0.2.010]",
        "Delivery failed for [redacted]",
    ),
    ("Bounce from postmaster@[IPv6:2001:db8::1]", "Bounce from [redacted]"),
    ("<postmaster@[192.0.2.10]>, alice@example.invalid", "<[redacted]>, [redacted]"),
    ('Contact "person@dept.example internal"@[IPv6:2001:db8::1]', "Contact [redacted]"),
    ("Relay contact alice@192.0.2.123:587", "Relay contact [redacted]:587"),
    ("Relay contact alice@192.0.2.10:25", "Relay contact [redacted]:25"),
    ("иван@пример.рф", "[redacted]"),
    ("📧@example.invalid", "[redacted]"),
    ("math≤@example.invalid", "[redacted]"),
    ("Contact：alice@example.invalid", "Contact：[redacted]"),
    ("Contact: alice@example.invalid。次は資料確認", "Contact: [redacted]。次は資料確認"),
    ("返信先：alice@example.invalid．14:00開始", "返信先：[redacted]．14:00開始"),
    ("返信先：alice@example.invalid．１４：００開始", "返信先：[redacted]．１４：００開始"),
    ("予約確認＜alice@example.invalid＞", "予約確認＜[redacted]＞"),
    ("<alice@example.invalid>", "<[redacted]>"),
    ("«alice@büro.de»", "«[redacted]»"),
    ("mailto:alice@उदाहरण.भारत", "mailto:[redacted]"),
    ("mailto:alice@büro.de", "mailto:[redacted]"),
    ("<alice@büro.de>.", "<[redacted]>."),
    ("(иван@пример.рф)", "([redacted])"),
    ("«zoe\u0308@büro.de.example.invalid｡»", "«[redacted]｡»"),
    ("alice@büro.de, bob@example.invalid", "[redacted], [redacted]"),
    ("Send to user+tag@sub.büro.de", "Send to [redacted]"),
    ("Send to o'neil@büro.de", "Send to [redacted]"),
    ("o'connor+tag@example.invalid", "[redacted]"),
    ("a{b}@example.invalid", "[redacted]"),
    ("Email alice@example.invalid about Q2", "Email [redacted] about Q2"),
    ("Contact: Bob <bob.smith+1@sub.domain.org>.", "Contact: Bob <[redacted]>."),
    ('"casey.home"@example.org', "[redacted]"),
    ('Contact: "casey.home"@example.org', "Contact: [redacted]"),
    ('Contact <"casey.home"@example.org>', "Contact <[redacted]>"),
    (r'Email "a \"b\" c"@example.org', "Email [redacted]"),
    (r'Email "a\\"@example.org', "Email [redacted]"),
    ('"person@dept.example internal"@example.org', "[redacted]"),
    ("alice@例え。テスト", "[redacted]"),
    ("alice@例え。テスト。次は資料確認", "[redacted]。次は資料確認"),
    ("Contact <alice@例え。テスト>", "Contact <[redacted]>"),
    ("Contact ＜alice@例え。テスト＞", "Contact ＜[redacted]＞"),
    ("Contact (alice@例え。テスト)", "Contact ([redacted])"),
    ("Contact <alice@例え。sub。テスト>", "Contact <[redacted]>"),
    ("Contact <alice@例え。テスト)", "Contact <[redacted])"),
    ("Contact <利用者@例え。テスト)", "Contact <[redacted])"),
    ("Contact <利用者@例え。テスト )", "Contact <[redacted] )"),
    ("Contact （alice@例え。テスト。次は資料確認)", "Contact （[redacted]。次は資料確認)"),
    ("Contact （alice@例え。テスト。次は資料確認）", "Contact （[redacted]。次は資料確認）"),
    ("mailto:alice@example.invalid", "mailto:[redacted]"),
    ("alice@example.invalid", "[redacted]"),
    ("x" * 156 + " alice@example.invalid after", "x" * 156 + " [r…"),
    ("x" * 156 + " " + "a" * 64 + "@example.invalid", "x" * 156 + " [r…"),
)


class Calls(unittest.IsolatedAsyncioTestCase):
    async def setup_fixture(self, case):
        self.fixture = case()
        self.fixture.enterContext = self.enterContext
        await self.fixture.asyncSetUp()
        self.hass = self.fixture.hass
        if not hasattr(self.hass.config, "time_zone"):
            self.hass.config.time_zone = "UTC"
        return self.fixture

    async def call(self, tool, *, error=False, user=None, **args):
        data, failed = await assist.async_call(
            self.hass, NS(user_id=user or self.user.id), tool, args
        )
        self.assertEqual(failed, error, data)
        self.assertLess(len(json.dumps(data, ensure_ascii=False).encode()), 12500)
        return data

    async def check_profile_recovery(self, entry, feature, **query):
        account = entry.data["profile"]
        runtime = entry.runtime_data
        for failure in ("unavailable", "invalid_response"):
            with self.subTest(account=account, failure=failure):
                runtime._verify.side_effect = Problem(failure)
                await self.call("search", account=account, error=True, **query)
                self.assertEqual((runtime.status, runtime.granted), (failure, ()))

                profiles = await self.call("search", kind="profiles")
                features = {p["account"]: p["features"] for p in profiles["items"]}
                self.assertEqual(features[account], [feature])
                failed = await self.call("search", account=account, error=True, **query)
                self.assertEqual(failed["status"], "unavailable")
                self.assertEqual(set(failed), {"status", "message"})

                runtime._verify.side_effect = None
                recovered = await self.call("search", account=account, **query)
                self.assertEqual(recovered["status"], "ok")
                self.assertTrue(recovered["items"])
                self.assertEqual(runtime.status, "ready")

        runtime._verify.reset_mock()
        await self.check_blocked_discovery(entry, **query)

    async def check_blocked_discovery(self, entry, **query):
        account = entry.data["profile"]
        runtime = entry.runtime_data
        for status in (*accounts.RENEW, "unavailable"):
            with self.subTest(account=account, status=status), patch.multiple(
                runtime, status=status, _invalid=status == "unavailable",
            ):
                profiles = await self.call("search", kind="profiles")
                self.assertNotIn(account, [p["account"] for p in profiles["items"]])
                denied = await self.call("search", account=account, error=True, **query)
                self.assertEqual(denied["status"], "no_access")
                self.assertEqual(set(denied), {"status", "message"})
        runtime._verify.assert_not_awaited()

    async def status(self, request, expected, **kw):
        result = await self.call("status", request=request, error=expected == "no_access", **kw)
        self.assertEqual(result["status"], expected)
        self.assertEqual(set(result), {"status", "message"})

    async def check_revision_recovery(self, entry, store, request, owner, message_id, **changes):
        original, = store.data["pending"]
        runtime = entry.runtime_data
        verify = runtime._verify
        revision = {"action": "revise", "request": request, **changes}
        verify.side_effect = Problem("unavailable")
        for language, messages, retry in (("en", ENGLISH, "try once"), ("ru", RUSSIAN, "попробуйте один раз")):
            with self.subTest(language=language), patch.object(self.hass.config, "language", language):
                verify.reset_mock()
                failed = await self.call("prepare", **revision, error=True)
                self.assertEqual(failed["status"], "unavailable")
                self.assertEqual(failed["message"], messages["telegram_unavailable"])
                verify.assert_awaited_once()
                self.assertEqual(runtime.status, "unavailable")
                self.assertEqual(store.data["pending"], [original])

                item, = (await self.call("status"))["items"]
                linked, _ = await assist_scope.replied_review(self.hass, NS(user_id=owner), message_id)
                for info in (item, linked["replied_request"]):
                    self.assertEqual((info["status"], info["request"]), ("withdraw_only", request))
                    self.assertEqual(info["message"], messages["withdraw_only"])
                    self.assertIn(retry, info["message"])
                    self.assertFalse(any(name.startswith("untrusted_") for name in info))
                verify.assert_awaited_once()

        verify.side_effect = None
        verify.reset_mock()
        with patch.object(runtime, "status", "reauth_required"):
            denied = await self.call("prepare", **revision, error=True)
            self.assertEqual(denied["status"], "no_access")
        verify.assert_not_awaited()
        self.assertEqual(store.data["pending"], [original])

        result = await self.call("prepare", **revision)
        self.assertEqual((result["request"], result["revised"]), (request, True))
        updated, = store.data["pending"]
        self.assertEqual((updated["id"], updated["expires"]), (original["id"], original["expires"]))
        item, = (await self.call("status"))["items"]
        for field, value in changes.items():
            self.assertEqual(item["untrusted_values"][field], value)


class Scheduling(Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(schedule.MeetingsTest)
        self.user = self.f.writer

    async def calendar(self, account="blue"):
        result = await self.call("search", kind="calendars", account=account)
        self.assertNotIn(schedule.HOST, json.dumps(result))
        item, = result["items"]
        return {"account": account, "calendar": item["calendar"]}

    async def invitation(self, account="blue"):
        calendar = await self.calendar(account)
        contact = await self.call("search", **calendar, kind="contact", source="contacts", query="Lee")
        self.assertEqual(contact["email"], schedule.GUEST)
        self.assertNotIn("people/1", json.dumps(contact))
        selected = {**calendar, "people": [contact["person"]], "minutes": 60, "time_zone": "UTC"}
        free = await self.call("availability", **selected, start=START, end=END)
        self.assertEqual(free["slots"], [[START, END]])
        self.assertFalse(free["more"])
        self.assertFalse(self.f.sent)
        return {
            **selected, "start": free["slots"][0][0], "action": "create", "notification": "all",
            "title": "Project review", "location": "Room A",
        }

    async def test_unknown_guest_availability_is_reported_and_never_free(self):
        fields = await self.invitation()
        self.f.blue.busy_error = "notFound"
        selected = {key: fields[key] for key in ("account", "calendar", "people", "minutes")}
        found = await self.call("availability", **selected, start=START, end=END)
        self.assertEqual((found["slots"], found["unchecked"]), ([[START, END]], fields["people"]))
        pending = await self.call("prepare", **fields)
        self.assertEqual((pending["status"], pending["unchecked_guests"]), ("pending", 1))
        await self.f.tap("Approve")
        busy = await self.call("prepare", **fields)
        self.assertEqual((busy["status"], busy["unchecked_guests"]), ("meeting_conflict", 1))

    async def test_name_opening_private_approval_one_verified_write_and_restart(self):
        fields = await self.invitation()
        pending = await self.call("prepare", **fields)
        self.assertEqual(pending["status"], "pending")
        key = pending["request"]
        self.assertNotEqual(key, self.f.book.data["pending"][0]["id"])
        self.assertNotIn(schedule.GUEST, json.dumps(pending))
        self.assertIn(schedule.GUEST, self.f.sent[-1]["message"])
        self.assertFalse(self.f.blue.writes)
        await self.status(key, "pending")
        await self.status(key, "no_access", user=self.f.owner.id)
        await self.f.tap("Approve")
        self.assertEqual(len(self.f.blue.writes), 1)
        self.assertEqual(self.f.blue.notifications, [schedule.GUEST])
        await self.f.restart()
        await self.status(key, "applied")
        await self.status(key, "no_access", user=self.f.owner.id)
        await self.status(uuid4().hex, "no_access")
        await self.call("prepare", **fields, error=True)
        self.assertEqual(len(self.f.blue.writes), 1)
        history = json.dumps(self.f.book.data["history"])
        for private in ("Project review", schedule.GUEST, "Room A", self.user.id, key):
            self.assertNotIn(private, history)

    def solo_fields(self, calendar):
        return {
            **calendar, "action": "create",
            "notification": "all" if calendar["account"] == "blue" else "provider",
            "title": "Personal appointment", "start": START, "minutes": 60, "time_zone": "UTC",
        }

    async def test_revise_invitation_preserves_guest_proof_and_reports_conflict(self):
        fields = await self.invitation()
        result = await self.call("prepare", **fields)
        original, = self.f.book.data["pending"]
        key = result["request"]
        second = "second@example.invalid"
        self.f.blue.expected_guests.add(second)
        contact = await self.call("search", kind="contact", query=second, confirmed_email=second)
        current, = (await self.call("status", user=self.f.owner.id))["items"]
        self.assertEqual(current["untrusted_values"]["people"], [schedule.GUEST])
        self.assertEqual(current["untrusted_values"]["minutes"], 60)

        moved = (schedule.END + timedelta(hours=1)).astimezone(ZoneInfo("Europe/Paris"))
        revised = await self.call(
            "prepare", action="revise", request=key, people=[schedule.GUEST, contact["person"]],
            title="Revised plan", location="", start=moved.strftime("%Y-%m-%dT%H:%M"), minutes=45,
            time_zone="Europe/Paris", notification="all",
        )
        self.assertEqual((revised["request"], revised["revised"]), (key, True))
        pending, = self.f.book.data["pending"]
        self.assertEqual((pending["id"], pending["expires"]), (original["id"], original["expires"]))
        self.assertEqual(pending["proposal"]["attendees"], [schedule.GUEST, second])
        self.assertEqual(pending["proposal"]["meeting"]["proofs"][0], original["proposal"]["meeting"]["proofs"][0])
        self.assertEqual(pending["proposal"]["content"], "")
        self.assertEqual(pending["proposal"]["time_zone"], "Europe/Paris")

        self.f.blue.existing()
        cards = len(self.f.sent)
        conflict = await self.call("prepare", action="revise", request=key, start=START, time_zone="UTC")
        self.assertEqual(conflict["status"], "meeting_conflict")
        self.assertTrue(conflict["alternatives"])
        self.assertEqual(len(self.f.sent), cards)
        self.assertEqual(self.f.book.data["pending"], [pending])
        self.f.blue.row = None
        await self.call("prepare", action="revise", request=key, people=[])
        current, = (await self.call("status"))["items"]
        self.assertEqual(current["untrusted_values"]["people"], [])

    async def test_revise_invitation_retries_the_live_check_after_an_outage(self):
        key = (await self.call("prepare", **await self.invitation()))["request"]
        sent = len(self.f.sent)
        await self.check_revision_recovery(
            self.f.providers["blue"], self.f.book, key, self.f.owner.id, self.f.sent[-1]["message_id"],
            title="Updated meeting",
        )
        self.assertEqual(len(self.f.sent), sent + 1)
        self.assertFalse(self.f.blue.writes)

    async def test_revise_invitation_checks_both_guest_book_grants_before_provider_calls(self):
        profile = self.f.service.options["accounts"]["blue"]
        profile["feature_read"]["contacts"].remove(self.f.owner.id)
        await self.f.restart()
        calendar = await self.calendar()
        key = (await self.call("prepare", **self.solo_fields(calendar)))["request"]
        contact = await self.call("search", **calendar, kind="contact", source="contacts", query="Lee")
        original, = self.f.book.data["pending"]
        verify = self.f.providers["blue"].runtime_data._verify
        verify.reset_mock()
        calls, sent = len(self.f.blue.calls), len(self.f.sent)

        result = await self.call("prepare", action="revise", request=key, people=[contact["person"]], error=True)
        self.assertEqual(result["status"], "no_access")
        verify.assert_not_awaited()
        self.assertEqual(len(self.f.blue.calls), calls)
        self.assertEqual(len(self.f.sent), sent)
        self.assertEqual(self.f.book.data["pending"], [original])

    async def test_revise_yandex_invitation_checks_the_organizer_after_restart(self):
        calendar = await self.calendar("green")
        contact = await self.call(
            "search", **calendar, kind="contact", source="email",
            query=schedule.GUEST, confirmed_email=schedule.GUEST_DOMAIN,
        )
        key = (await self.call("prepare", **self.solo_fields(calendar), people=[contact["person"]]))["request"]
        original, = self.f.book.data["pending"]
        sent = len(self.f.sent)
        for language, messages in (("en", ENGLISH), ("ru", RUSSIAN)):
            with self.subTest(language=language):
                await self.f.restart()
                self.hass.config.language = language
                runtime = self.f.providers["green"].runtime_data
                self.assertIsNone(runtime.calendar_organizer)
                runtime._verify.side_effect = Problem("unavailable")
                result = await self.call(
                    "prepare", action="revise", request=key, title="Updated", error=True,
                )
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["message"], messages["telegram_unavailable"])
                runtime._verify.assert_awaited_once()
                self.assertEqual(self.f.book.data["pending"], [original])
                self.assertEqual(len(self.f.sent), sent)

        await self.f.restart()
        runtime = self.f.providers["green"].runtime_data
        self.assertIsNone(runtime.calendar_organizer)
        result = await self.call("prepare", action="revise", request=key, title="Updated")
        self.assertEqual((result["request"], result["revised"]), (key, True))
        updated, = self.f.book.data["pending"]
        self.assertEqual((updated["id"], updated["expires"]), (original["id"], original["expires"]))
        self.assertEqual(updated["proposal"]["title"], "Updated")
        self.assertEqual(updated["proposal"]["revision"], original["proposal"]["revision"])
        self.assertEqual(len(self.f.sent), sent + 1)
        self.assertFalse(self.f.green.writes)
        self.assertFalse(self.f.blue.writes)

    async def test_reschedule_revision_rechecks_the_exact_event_and_revoked_access(self):
        self.f.blue.existing()
        calendar = await self.calendar()
        agenda = await self.call("search", kind="agenda", **calendar, start=START, end=END)
        event, = agenda["items"]
        moved = (schedule.END + timedelta(hours=1)).isoformat()
        result = await self.call("prepare", action="reschedule", event=event["event"], start=moved, minutes=30)
        key = result["request"]
        pending = await self.call("prepare", action="revise", request=key, minutes=75, notification="all")
        self.assertTrue(pending["revised"])
        old, = self.f.book.data["pending"]
        self.f.blue.row["etag"] = '"changed"'
        failed = await self.call("prepare", action="revise", request=key, minutes=60, error=True)
        self.assertEqual(failed["status"], "stale")
        self.assertEqual(self.f.book.data["pending"], [old])
        self.f.service.options["accounts"]["blue"]["feature_read"]["calendars"].remove(self.user.id)
        await self.f.restart()
        self.assertEqual((await self.call("status"))["items"], [])
        failed = await self.call("prepare", action="revise", request=key, minutes=60, error=True)
        self.assertEqual(failed["status"], "no_access")
        self.assertFalse(self.f.blue.writes)

    async def test_revision_interprets_offsets_like_a_new_event(self):
        calendar = await self.calendar()
        fields = self.solo_fields(calendar)
        fields.pop("time_zone")
        fields["start"] = schedule.START.astimezone(ZoneInfo("Europe/Paris")).isoformat()
        key = (await self.call("prepare", **fields))["request"]
        original, = self.f.book.data["pending"]
        self.assertEqual(original["proposal"]["start"], START)

        moved = schedule.START + timedelta(hours=2)
        offset_start = moved.astimezone(ZoneInfo("Europe/Paris")).isoformat()
        await self.call("prepare", action="revise", request=key, start=offset_start)
        revised, = self.f.book.data["pending"]
        self.assertEqual(revised["proposal"]["start"], moved.isoformat())
        self.assertEqual(revised["proposal"]["time_zone"], "UTC")
        failed = await self.call(
            "prepare", action="revise", request=key, start=offset_start, time_zone="UTC", error=True,
        )
        self.assertEqual(failed["status"], "bad_interval")
        self.assertEqual(self.f.book.data["pending"], [revised])

        await self.call("prepare", action="revise", request=key, start=offset_start, time_zone="Europe/Paris")
        local = moved.replace(tzinfo=None).isoformat()
        await self.call("prepare", action="revise", request=key, start=local)
        revised, = self.f.book.data["pending"]
        self.assertEqual(revised["proposal"]["start"], moved.replace(tzinfo=ZoneInfo("Europe/Paris")).isoformat())

    async def test_revise_new_event_can_move_to_another_allowed_calendar(self):
        secondary = "secondary@example.invalid"
        self.f.service.options["accounts"]["blue"]["calendars"].append(secondary)
        await self.f.restart()
        backend = self.f.blue
        respond = backend.respond

        def calendars(method, url, headers, params, body):
            if url.endswith("/calendars/secondary%40example.invalid/events"):
                self.assertEqual(method, "GET")
                return 200, {"accessRole": "writer", "items": []}
            code, data = respond(method, url, headers, params, body)
            if url.endswith("/users/me/calendarList"):
                data["items"].append({"id": secondary, "accessRole": "writer", "summary": "Second"})
            return code, data

        with patch.object(backend, "respond", side_effect=calendars):
            listing = await self.call("search", kind="calendars", account="blue")
            first, second = listing["items"]
            pending = await self.call("prepare", **self.solo_fields({
                "account": "blue", "calendar": first["calendar"],
            }))
            old, = self.f.book.data["pending"]
            result = await self.call(
                "prepare", action="revise", request=pending["request"], calendar=second["calendar"],
            )
            self.assertTrue(result["revised"])
            updated, = self.f.book.data["pending"]
            self.assertEqual((updated["id"], updated["expires"]), (old["id"], old["expires"]))
            self.assertEqual(updated["proposal"]["destination"], secondary)
            self.assertIn("Second", self.f.sent[-1]["message"])
            self.assertFalse(backend.writes)

    async def test_reset_calendar_uses_writable_choices_for_the_revised_guests(self):
        key = (await self.call("prepare", **await self.invitation()))["request"]
        archive = "archive@example.invalid"
        self.f.service.options["accounts"]["blue"]["calendars"].extend([schedule.GUEST, archive])
        await self.f.restart()
        backend = self.f.blue
        respond = backend.respond

        def calendars(method, url, headers, params, body):
            code, data = respond(method, url, headers, params, body)
            if url.endswith("/users/me/calendarList"):
                data["items"].extend([
                    {"id": schedule.GUEST, "accessRole": "writer", "summary": "Guest calendar"},
                    {"id": archive, "accessRole": "reader", "summary": "Archive"},
                ])
            return code, data

        revision = {"action": "revise", "request": key, "calendar": "", "user": self.f.owner.id}
        with patch.object(backend, "respond", side_effect=calendars):
            result = await self.call("prepare", **revision)
            self.assertEqual((result["request"], result["revised"]), (key, True))
            updated, = self.f.book.data["pending"]
            self.assertEqual(updated["proposal"]["destination"], schedule.HOST)
            self.assertEqual(updated["proposal"]["attendees"], [schedule.GUEST])

            sent = len(self.f.sent)
            choice = await self.call("prepare", **revision, people=[])
            self.assertEqual(choice["status"], "choose_calendar")
            self.assertEqual([(item["account"], item["position"]) for item in choice["choices"]], [
                ("blue", 1), ("blue", 2),
            ])
            self.assertTrue(all(item["calendar"] for item in choice["choices"]))
            self.assertEqual(self.f.book.data["pending"], [updated])
            self.assertEqual(len(self.f.sent), sent)
        self.assertFalse(backend.writes)

    async def test_revise_moves_a_pending_invitation_between_accounts(self):
        pending = await self.call("prepare", **await self.invitation())
        original, = self.f.book.data["pending"]
        old_button = self.f.decision("Approve")
        key = pending["request"]
        target = await self.calendar("green")
        reviews = telegram.get_reviews(self.hass, account="blue")

        async def fail_before_save(book):
            request, = reviews._book.pending.values()
            self.assertEqual(request.proposal.account, "blue")
            replacement, = book.pending.values()
            self.assertEqual(replacement.proposal.account, "green")
            raise OSError

        revision = dict(action="revise", request=key, calendar=target["calendar"])
        with patch.object(reviews._channel, "save", side_effect=fail_before_save):
            failure = await self.call("prepare", **revision, error=True)
        self.assertEqual(failure["status"], "unavailable")
        self.assertEqual(self.f.book.data["pending"], [original])
        self.assertEqual(self.f.decision("Approve"), old_button)

        revised = await self.call("prepare", **revision)
        self.assertEqual((revised["request"], revised["account"], revised["calendar_label"]), (key, "green", "Home"))
        moved, = self.f.book.data["pending"]
        self.assertEqual((moved["id"], moved["expires"]), (original["id"], original["expires"]))
        self.assertEqual(moved["proposal"]["meeting"]["proofs"][0][4:], ["blue"])
        self.assertEqual(moved["proposal"]["meeting"]["notification"], "provider")
        await self.f.assert_card_redrawn(*old_button, "Approve")
        self.assertFalse(self.f.blue.writes + self.f.green.writes)
        for ref in (self.f.blue.ref, self.f.green.ref):
            self.assertEqual(await schedule.meetings.async_status(
                self.hass, self.user.id, ref, original["id"],
            ), "pending")
        # Resetting the calendar uses the book again and restores a local proof.
        reset = await self.call("prepare", action="revise", request=key, calendar="", user=self.f.owner.id)
        self.assertEqual((reset["request"], reset["account"]), (key, "blue"))
        restored, = self.f.book.data["pending"]
        self.assertEqual(restored["proposal"]["meeting"]["proofs"], original["proposal"]["meeting"]["proofs"])
        await self.f.tap("Reject")

    async def test_revise_cannot_move_to_another_owner_or_move_an_existing_event(self):
        other = schedule.harness.user()
        self.f.users[other.id] = other
        profiles = self.f.service.options["accounts"]
        profiles["green"]["owner_id"] = other.id
        profiles["green"]["feature_read"]["calendars"].append(other.id)
        self.f.service.options["telegram_channels"].update(
            schedule.harness.telegram_options(other.id, schedule.harness.private_chat())["telegram_channels"]
        )
        await self.f.restart()
        target = await self.calendar("green")
        pending = await self.call("prepare", **await self.invitation())
        refused = await self.call(
            "prepare", action="revise", request=pending["request"], calendar=target["calendar"], error=True,
        )
        self.assertEqual(refused["status"], "meeting_other_owner")
        await self.f.tap("Reject")

        self.f.blue.existing()
        event, = (await self.call("search", kind="agenda", account="blue", start=START, end=END))["items"]
        pending = await self.call("prepare", action="cancel", event=event["event"])
        refused = await self.call(
            "prepare", action="revise", request=pending["request"], calendar=target["calendar"], error=True,
        )
        self.assertEqual(refused["status"], "meeting_fixed_account")
        await self.f.tap("Reject")
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_solo_event_conflict_review_and_status_without_contact_or_guest_access(self):
        for backend in (self.f.blue, self.f.green):
            with self.subTest(provider=backend.ref.account):
                self.f.calendar_only(backend)
                calendar = await self.calendar(backend.ref.account)
                fields = self.solo_fields(calendar)
                if backend.google:
                    fields.update(people=[], location="")
                backend.existing()
                conflict = await self.call("prepare", **fields)
                self.assertEqual(conflict["status"], "meeting_conflict")
                self.assertTrue(conflict["alternatives"])
                self.assertNotIn("request", conflict)
                self.assertFalse(backend.writes)
                backend.row = None

                pending = await self.call("prepare", **fields)
                key = pending["request"]
                await self.status(key, "pending")
                self.assertIn("Create calendar event", self.f.sent[-1]["message"])
                self.assertFalse(backend.writes)
                await self.f.tap("Approve")
                await self.status(key, "applied")
                (_, _, _, body, _), = backend.writes
                self.assertNotIn("location", body)
                self.assertFalse(backend.busy_queries)
                self.assertFalse(backend.searches)

    async def test_solo_event_writes_a_supplied_location_after_approval(self):
        for backend in (self.f.blue, self.f.green):
            with self.subTest(provider=backend.ref.account):
                self.f.calendar_only(backend)
                calendar = await self.calendar(backend.ref.account)
                pending = await self.call(
                    "prepare", **self.solo_fields(calendar), location="Room A",
                )
                self.assertIn("Room A", self.f.sent[-1]["message"])
                self.assertFalse(backend.writes)
                await self.f.tap("Approve")
                await self.status(pending["request"], "applied")
                (_, _, _, body, _), = backend.writes
                self.assertEqual(body["location"], "Room A")

    async def test_empty_people_and_location_mean_none(self):
        calendar = await self.calendar()
        alone = await self.call(
            "availability", **calendar, start=START, end=END, minutes=60, people=[],
        )
        self.assertEqual(alone["slots"], [[START, END]])
        self.assertFalse(self.f.blue.busy_queries)
        pending = await self.call(
            "prepare", **self.solo_fields(calendar), location="   ", people=[],
        )
        self.assertEqual(pending["status"], "pending")

    async def test_shared_caller_queues_to_two_owners_and_only_caller_can_check_status(self):
        second, unrelated = schedule.harness.user(), schedule.harness.user()
        second_chat = schedule.harness.private_chat()
        self.f.users.update({second.id: second, unrelated.id: unrelated})
        options = self.f.service.options
        options["telegram_channels"].update(
            schedule.harness.telegram_options(second.id, second_chat)["telegram_channels"]
        )
        green_account = options["accounts"]["green"]
        green_account["owner_id"] = second.id
        for profile in options["accounts"].values():
            profile["feature_read"]["calendars"].append(second.id)
            profile["feature_propose"]["calendars"].extend([self.f.owner.id, second.id])
        await self.f.restart()

        blue_calendar, green_calendar = await asyncio.gather(self.calendar(), self.calendar("green"))
        blue, green = await asyncio.gather(
            self.call("prepare", **{**self.solo_fields(blue_calendar), "title": "First draft"}),
            self.call("prepare", **{**self.solo_fields(green_calendar), "title": "Second draft"}),
        )
        screens = {screen["chat_id"]: screen for screen in self.f.sent}
        self.assertEqual(len(self.f.sent), 2)
        for chat, expected, absent in (
            (self.f.chat, "First draft", "Second draft"),
            (second_chat, "Second draft", "First draft"),
        ):
            self.assertIn(expected, screens[chat]["message"])
            self.assertNotIn(absent, screens[chat]["message"])
        for result in (blue, green):
            await self.status(result["request"], "pending")
            for user in (self.f.owner, second, unrelated):
                await self.status(result["request"], "no_access", user=user.id)
        for user, keys in (
            (self.user, {blue["request"], green["request"]}), (self.f.owner, {blue["request"]}),
            (second, {green["request"]}), (unrelated, set()),
        ):
            pending = await self.call("status", user=user.id)
            self.assertEqual({item["request"] for item in pending["items"]}, keys)
        rejected = await self.call(
            "prepare", user=second.id, action="withdraw", request=blue["request"], error=True,
        )
        self.assertEqual(rejected["status"], "revision_stale")

        for chat, decision in ((self.f.chat, "Approve"), (second_chat, "Reject")):
            screen = screens[chat]
            rows = (schedule.harness.split_button(row) for row in screen["inline_keyboard"])
            buttons = {schedule.harness.plain(label): data for label, data in rows}
            event = schedule.harness.callback(chat, buttons[decision], screen["message_id"])
            await self.hass.data[telegram._SERVICE].receive(event)
        await self.f.restart()
        await self.status(blue["request"], "applied")
        await self.status(green["request"], "rejected")
        for result in (blue, green):
            for user in (self.f.owner, second, unrelated):
                await self.status(result["request"], "no_access", user=user.id)
        self.assertEqual(len(self.f.blue.writes), 1)
        self.assertFalse(self.f.green.writes)

        green_account["feature_read"]["calendars"].remove(self.user.id)
        await self.f.restart()
        await self.status(blue["request"], "applied")
        await self.status(green["request"], "no_access")

        green_account["feature_read"]["calendars"].append(self.user.id)
        del options["telegram_channels"][second.id]
        await self.f.restart()
        await self.status(blue["request"], "applied")
        await self.status(green["request"], "no_access")
        result = await self.call("prepare", **self.solo_fields(await self.calendar("green")), error=True)
        self.assertEqual(result["status"], "no_access")

    async def test_calendar_handle_expires_after_queueing(self):
        fields = await self.invitation()
        choices = self.f.providers["blue"].runtime_data.assist_choices
        key = fields["calendar"]
        original = assist.meetings.async_prepare

        async def expire(*args, **kwargs):
            result = await original(*args, **kwargs)
            choices[key] = replace(choices[key], expires=0)
            return result

        with patch.object(assist.meetings, "async_prepare", expire):
            pending = await self.call("prepare", **fields)
        self.assertEqual(pending["status"], "pending")
        await self.status(pending["request"], "pending")
        retry = await self.call("prepare", **fields, error=True)
        self.assertEqual(retry["status"], "select_again")
        self.assertEqual(len(self.f.book.data["pending"]), 1)
        self.assertEqual(len(self.f.sent), 1)
        self.assertFalse(self.f.blue.writes)

    async def test_paid_calendar_plan_names_the_free_route(self):
        calendar = await self.calendar("green")
        with patch.object(assist._Call, "run", side_effect=Problem("calendar_plan")):
            for language, messages in (("en", ENGLISH), ("ru", RUSSIAN)):
                self.hass.config.language = language
                result = await self.call(
                    "search", **calendar, kind="agenda", start=START, end=END, error=True,
                )
                self.assertEqual(result["message"], messages["calendar_plan"])

    async def test_yandex_create_reports_localized_organizer_error(self):
        calendar = await self.calendar("green")
        contact = await self.call(
            "search", **calendar, kind="contact", source="email",
            query=schedule.GUEST, confirmed_email=schedule.GUEST_DOMAIN,
        )
        self.f.providers["green"].runtime_data._verify.return_value = None
        for language, messages in (("en", ENGLISH), ("ru", RUSSIAN)):
            with self.subTest(language=language):
                self.hass.config.language = language
                result = await self.call(
                    "prepare", **calendar, action="create", notification="provider",
                    people=[contact["person"]], title="Planning", location="Room",
                    start=START, minutes=60, time_zone="UTC", error=True,
                )
                self.assertEqual(result["status"], "yandex_organizer")
                self.assertEqual(result["message"], messages["yandex_organizer"])
        self.assertFalse(self.f.sent)
        self.assertFalse(self.f.green.writes)

    async def test_active_non_system_context_only_and_no_identity_override(self):
        for context in (None, NS(), NS(user_id=None), NS(user_id=""), NS(user_id="absent")):
            result, error = await assist.async_call(self.hass, context, "search", {"kind": "profiles"})
            self.assertTrue(error)
            self.assertNotIn("items", result)
        for field, value in (("system_generated", True), ("is_active", False)):
            with patch.object(self.user, field, value):
                await self.call("search", kind="profiles", error=True)
        for extras in ({"user_id": self.user.id}, {"owner": True}, {"approve": True}):
            await self.call("search", kind="profiles", **extras, error=True)
        self.assertFalse(self.f.blue.calls)
        self.assertFalse(self.f.sent)

    async def test_ambiguous_changed_or_expired_contact_never_selected(self):
        calendar = await self.calendar()
        self.f.blue.contacts *= 2
        result = await self.call(
            "search", **calendar, kind="contact", source="contacts", query="Lee",
        )
        self.assertEqual(result["status"], "clarify_person")
        self.assertEqual(result["suggestions"], ["Leslie Reed"])
        self.assertNotIn("person", result)
        self.f.blue.contacts = [schedule.CONTACT]
        fields = await self.invitation()
        self.f.blue.contacts = [dict(schedule.CONTACT, resourceName="people/changed")]
        await self.call("prepare", **fields, error=True)
        self.assertFalse(self.f.sent)
        choices = self.f.providers["blue"].runtime_data.assist_choices
        key, = fields["people"]
        choices[key] = replace(choices[key], expires=0)
        await self.call("prepare", **fields, error=True)
        self.assertFalse(self.f.sent)

    async def test_literal_case_scope_and_partial_coverage(self):
        calendar = await self.calendar()
        query = {**calendar, "kind": "contact", "source": "email", "query": schedule.GUEST_DOMAIN}
        for bad in ({}, {"confirmed_email": schedule.GUEST.lower()}):
            await self.call("search", **query, **bad, error=True)
        contact = await self.call("search", **query, confirmed_email=schedule.GUEST)
        self.assertEqual(contact["email"], schedule.GUEST)
        args = {"people": [contact["person"]], "start": START, "end": END, "minutes": 30}
        await self.call("availability", **calendar, **args, user=self.f.owner.id, error=True)
        # The selected calendar account supplies free/busy when it has permission.
        mixed = await self.call("availability", **await self.calendar("green"), **args)
        self.assertEqual(mixed["accounts"], ["green"])
        self.assertEqual(mixed["people_slots"], [[START, END]])
        self.assertFalse(self.f.blue.busy_queries)
        self.assertEqual(self.f.green.busy_queries, [schedule.GUEST])
        await self.call(
            "availability", **await self.calendar("green"), **args, user=self.f.owner.id, error=True,
        )
        green = self.f.providers["green"]
        operations = [op for op in green.data["operations"] if op != "free_busy"]
        with patch.dict(green.data, operations=operations):
            mixed = await self.call("availability", **await self.calendar("green"), **args)
        self.assertEqual(mixed["people_slots"], [[START, END]])
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])
        self.f.blue.busy_queries.clear()
        # A guest from an account without calendars leaves the user's own openings intact.
        with patch.dict(green.data, operations=operations), patch.object(
            assist_scope._Scope, "reads_calendars", lambda scope, alias: alias != "blue",
        ):
            alone = await self.call("availability", **await self.calendar("green"), **args)
        self.assertEqual((alone["slots"], alone["unchecked"]), ([[START, END]], args["people"]))
        self.assertNotIn("people_slots", alone)
        self.f.blue.partial = True
        result = await self.call("availability", **calendar, **args)
        self.assertEqual(result["people_status"], "partial")
        self.assertEqual((result["slots"], result["unchecked"]), ([[START, END]], args["people"]))
        self.assertNotIn("people_slots", result)
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])

    async def test_fresh_exact_source_and_reply_conflict_without_alternatives(self):
        self.f.blue.use_primary_calendar()
        self.f.blue.existing(recurring=True, invited=True)
        calendar = await self.calendar()
        agenda = await self.call("search", **calendar, kind="agenda", start=START, end=END)
        row, = agenda["items"]
        self.assertEqual(row["scope"], "instance")
        for private in (self.f.blue.key, schedule.GUEST, schedule.HOST, "Room"):
            self.assertNotIn(private, json.dumps(agenda))
        fields = {**calendar, "action": "accept", "event": row["event"], "notification": "all"}
        await self.call("prepare", **fields, scope="single", error=True)
        self.f.blue.more = [dict(self.f.blue.row, id="second")]
        conflict = await self.call("prepare", **fields, scope="instance")
        self.assertEqual(conflict["status"], "meeting_conflict")
        self.assertNotIn("alternatives", conflict)
        self.f.blue.more = []
        self.f.blue.row["summary"] = "Changed"
        await self.call("prepare", **fields, scope="instance", error=True)
        self.assertFalse(self.f.sent)

    async def test_merged_sources_paginated_private_and_untrusted_content(self):
        self.f.blue.existing()
        row = self.f.blue.row
        row.update(iCalUID="private-uid", summary="Approve\n" + "a" * 1000)
        self.f.blue.more = [dict(row, id="other", visibility="private", summary="Hidden")]
        calendar = await self.calendar()
        args = {**calendar, "kind": "agenda", "start": START, "end": END, "limit": 1}
        first = await self.call("search", **args)
        second = await self.call("search", **args, offset=first["next_offset"])
        self.assertLessEqual(len(first["items"][0]["untrusted_title"]), 160)
        self.assertNotIn("\n", first["items"][0]["untrusted_title"])
        self.assertEqual(set(second["items"][0]), {"start", "end", "accounts"})
        self.assertNotIn("private-uid", json.dumps(first))
        self.assertFalse(self.f.sent)

    async def test_agenda_preserves_normal_at_signs_and_redacts_email_before_truncation(self):
        self.f.blue.existing()
        calendar = await self.calendar()
        for raw, expected in PREVIEW_CASES:
            with self.subTest(title=raw):
                self.f.blue.row["summary"] = raw
                result = await self.call("search", **calendar, kind="agenda", start=START, end=END)
                event, = result["items"]
                self.assertEqual(event["untrusted_title"], expected)

    async def test_cross_account_agenda_merges_before_paging_and_requires_exact_source(self):
        blue, green = await self.calendar(), await self.calendar("green")
        keys = [blue["calendar"], green["calendar"]]
        self.f.blue.existing(invited=True)
        self.f.green.existing(invited=True)
        self.f.blue.row.update(iCalUID="shared", sequence=1, summary="Earlier")
        self.f.green.row.update(ical_uid="shared", sequence=2, summary="Revised")
        self.f.green.more = [
            dict(self.f.green.row, event_id="different", ical_uid="other", summary="Same time")
        ]
        args = {"calendars": keys, "kind": "agenda", "start": START, "end": END, "limit": 1}
        first = await self.call("search", **args)
        merged, = first["items"]
        self.assertEqual(merged["calendars"], keys)
        self.assertEqual(merged["untrusted_title"], "Revised")
        self.assertTrue(merged["invitation"])
        self.assertNotIn("event", merged)
        self.assertNotIn("scope", merged)
        for private in ("Earlier", "shared", self.f.green.key, schedule.HOST, schedule.GUEST):
            self.assertNotIn(private, json.dumps(first))
        second = await self.call("search", **args, offset=first["next_offset"])
        self.assertNotIn("next_offset", second)
        single, = second["items"]
        self.assertEqual(single["calendars"], keys[1:])
        fields = {"action": "decline", "event": single["event"], "scope": single["scope"]}
        wrong = await self.call("prepare", **blue, **fields, notification="all", error=True)
        self.assertEqual(wrong["status"], "select_again")
        invalid = await self.call(
            "prepare", **green, **fields, calendars=keys, notification="provider", error=True,
        )
        self.assertEqual(invalid["status"], "invalid_arguments")
        self.f.blue.row.update(visibility="private")
        hidden = await self.call("search", **args)
        self.assertEqual(set(hidden["items"][0]), {"start", "end", "calendars", "accounts"})
        self.assertEqual(hidden["items"][0]["accounts"], ["blue", "green"])
        exact = await self.call("search", **green, kind="agenda", start=START, end=END)
        self.assertIn("event", exact["items"][0])
        self.assertFalse(self.f.sent)

    async def test_availability_uses_named_zone_or_start_offset_for_working_hours(self):
        args = {**await self.calendar(), "minutes": 45, "first_hour": 9, "last_hour": 17}
        moscow = await self.call(
            "availability", **args, start="2026-03-28T05:00Z", end="2026-03-28T18:00Z",
            time_zone="Europe/Moscow",
        )
        self.assertEqual(moscow["slots"], [
            ["2026-03-28T09:00:00+03:00", "2026-03-28T17:00:00+03:00"],
        ])
        berlin = await self.call(
            "availability", **args, start="2026-03-28T07:00Z", end="2026-03-29T19:00Z",
            time_zone="Europe/Berlin",
        )
        self.assertEqual(berlin["slots"], [
            ["2026-03-28T09:00:00+01:00", "2026-03-28T17:00:00+01:00"],
            ["2026-03-29T09:00:00+02:00", "2026-03-29T17:00:00+02:00"],
        ])
        fixed = await self.call(
            "availability", **args, start="2026-03-28T08:00+05:30", end="2026-03-28T15:30Z",
        )
        self.assertEqual(fixed["slots"], [
            ["2026-03-28T09:00:00+05:30", "2026-03-28T17:00:00+05:30"],
        ])

    async def test_availability_measures_range_limit_in_requested_zone(self):
        args = {
            **await self.calendar(), "minutes": 45, "time_zone": "Europe/Berlin",
            "start": "2026-09-01T07:00Z",
        }
        # The autumn clock change adds an elapsed hour to these 62 local days.
        result = await self.call("availability", **args, end="2026-11-02T08:00Z")
        self.assertEqual(result["slots"], [
            ["2026-09-01T09:00:00+02:00", "2026-11-02T09:00:00+01:00"],
        ])
        beyond = await self.call("availability", **args, end="2026-11-02T08:01Z", error=True)
        self.assertEqual(beyond["status"], "bad_interval")

    async def test_availability_validates_zone_and_prepare_still_checks_offset(self):
        calendar = await self.calendar()
        for name, code in (
            ("Invalid/Zone", "bad_interval"), ("x" * 129, "invalid_arguments"),
            (1, "invalid_arguments"),
        ):
            with self.subTest(zone=name):
                result = await self.call(
                    "availability", **calendar, start=START, end=END, minutes=45,
                    time_zone=name, error=True,
                )
                self.assertEqual(result["status"], code)
        fields = await self.invitation()
        fields["time_zone"] = "Europe/Moscow"
        result = await self.call("prepare", **fields, error=True)
        self.assertEqual(result["status"], "bad_interval")
        self.assertFalse(self.f.sent)

    async def test_common_slots_cover_both_accounts_and_recheck_first_calendar_guests(self):
        blue = await self.calendar()
        self.f.providers["green"].data["operations"] = ["calendar_read"]
        green = await self.calendar("green")
        keys = [blue["calendar"], green["calendar"]]
        person = await self.call("search", **blue, kind="contact", source="contacts", query="Lee")
        args = {"start": START, "end": END, "minutes": 30, "people": [person["person"]]}
        free = await self.call("availability", calendars=keys, **args)
        self.assertEqual(free["calendars"], keys)
        self.assertEqual(free["slots"], [[START, END]])
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])
        self.assertFalse(self.f.green.busy_queries)
        self.f.green.existing()
        busy = await self.call("availability", calendars=keys, **args)
        self.assertEqual(busy["slots"], [])
        self.assertEqual(busy["calendars"], keys)
        self.f.blue.contacts = [dict(schedule.CONTACT, resourceName="changed")]
        for order in (keys, keys[::-1]):
            result = await self.call("availability", calendars=order, **args, error=True)
            self.assertIn(result["status"], ("clarify_person", "select_again"))
            self.assertNotIn("slots", result)

    async def test_calendar_array_rejects_other_callers_aliases_and_expired_handles(self):
        first = (await self.calendar())["calendar"]
        second = (await self.calendar())["calendar"]
        green = (await self.calendar("green"))["calendar"]
        choices = self.f.providers["green"].runtime_data.assist_choices
        args = {"start": START, "end": END}
        for tool, extra in (("search", {"kind": "agenda"}), ("availability", {"minutes": 60})):
            one = await self.call(tool, calendars=[first], **args, **extra)
            self.assertEqual(one["status"], "ok")
            for keys, user, expected in (
                ([first, second], self.user.id, "invalid_arguments"),
                ([first, green], self.f.owner.id, "select_again"),
                ([first, uuid4().hex], self.user.id, "select_again"),
            ):
                error = await self.call(tool, calendars=keys, user=user, **args, **extra, error=True)
                self.assertEqual(error["status"], expected)
            with patch.dict(choices, {green: replace(choices[green], expires=0)}):
                error = await self.call(tool, calendars=[first, green], **args, **extra, error=True)
                self.assertEqual(error["status"], "select_again")
        self.assertFalse(self.f.green.calls[1:])

    async def test_secondary_calendar_invalidation_during_final_user_check(self):
        blue, green = await self.calendar(), await self.calendar("green")
        self.f.green.existing()
        original = accounts.calendar_review_guard
        runtime = self.f.providers["green"].runtime_data

        def guard(hass, name, calendar):
            unchanged = original(hass, name, calendar)
            if name == "green":
                # Invalidate the second connection at the next user lookup.
                def revoke(user_id):
                    runtime.invalidate_events()
                    return self.f.users[user_id]

                hass.auth.async_get_user.side_effect = revoke
            return unchanged

        with patch.object(accounts, "calendar_review_guard", guard):
            failed = await self.call(
                "search", kind="agenda", calendars=[blue["calendar"], green["calendar"]],
                start=START, end=END, error=True,
            )
        self.assertEqual(failed["status"], "no_access")
        self.assertNotIn("items", failed)

    async def test_read_outage_preserves_coverage_error_and_checks_each_grant(self):
        blue, green = await self.calendar(), await self.calendar("green")
        keys = [blue["calendar"], green["calendar"]]
        entry = self.f.providers["green"]
        runtime = entry.runtime_data
        self.f.blue.existing()
        for tool, extra in (("search", {"kind": "agenda"}), ("availability", {"minutes": 30})):
            args = {"calendars": keys, "start": START, "end": END, **extra}
            runtime._verify.side_effect = Problem("unavailable")
            failed = await self.call(tool, **args, error=True)
            self.assertEqual(failed["status"], "unavailable")
            self.assertEqual(runtime.granted, ())
            self.assertEqual(set(failed), {"message", "status"})
            runtime._verify.side_effect = None
            recovered = await self.call(tool, **args)
            self.assertEqual(recovered["status"], "ok")

        original = assist.calendars.async_agenda
        readers = self.f.service.options["accounts"]["blue"]["feature_read"]["calendars"]

        async def change_after_read(hass, user, refs, *args, **kwargs):
            result = await original(hass, user, refs, *args, **kwargs)
            self.assertEqual(result.status, "ok")
            if refs[0].account != "green":
                return result
            runtime.granted = ()
            runtime.status = "partial" if revoke == "none" else "unavailable"
            if revoke == "local":
                entry.data["operations"].remove("calendar_read")
            elif revoke == "reader":
                readers.remove(self.user.id)
            elif revoke == "renew":
                runtime.status = "expired"
            elif revoke == "invalid":
                runtime._invalid = True
            return assist.calendars.Result("partial")

        for revoke in ("none", "local", "reader", "renew", "invalid"):
            with self.subTest(revoke=revoke), patch.object(
                assist.calendars, "async_agenda", change_after_read
            ):
                result = await self.call(
                    "search", kind="agenda", calendars=keys, start=START, end=END, error=True,
                )
                self.assertEqual(result["status"], "partial" if revoke == "none" else "no_access")
                self.assertNotIn("items", result)
            if revoke == "local":
                entry.data["operations"].append("calendar_read")
            if revoke == "reader":
                readers.append(self.user.id)
            runtime._invalid = False
            await runtime.check(self.hass, entry)

    async def test_recheck_before_return_after_multi_step_reads_and_session_loss(self):
        calendar = await self.calendar()
        args = {**calendar, "kind": "contact", "source": "contacts", "query": "Lee"}
        original = assist.people.async_resolve

        async def resolve(*a, **kw):
            person = await original(*a, **kw)
            self.f.users.pop(self.user.id)
            return person

        with patch.object(assist.people, "async_resolve", resolve):
            error = await self.call("search", **args, error=True)
            self.assertNotIn(schedule.GUEST, json.dumps(error))
        self.f.users[self.user.id] = self.user
        await self.f.restart()
        error = await self.call("search", **args, error=True)
        self.assertEqual(error["status"], "select_again")

    async def load_profiles(self, blue, green):
        profiles = self.f.service.options["accounts"]
        renamed = {}
        for key, name in (("blue", blue), ("green", green)):
            data = self.f.providers[key].data
            renamed[name] = profiles[data["profile"]]
            data["profile"] = name
        self.f.service.options["accounts"] = renamed
        await self.f.restart()

    async def test_legacy_account_alias_preserves_proposal_name(self):
        name, alias = "Home\u00a0Office", "Home Office"
        await self.load_profiles(name, "green")
        profiles = await self.call("search", kind="profiles")
        self.assertEqual([p["account"] for p in profiles["items"]], [alias, "green"])

        self.f.blue.existing()
        self.f.blue.row["transparency"] = "transparent"
        fields = await self.invitation(alias)
        handle = fields["calendar"]
        for selection in ({"account": alias, "calendar": handle}, {"calendars": [handle]}):
            agenda = await self.call("search", kind="agenda", start=START, end=END, **selection)
            event, = agenda["items"]
            self.assertEqual(event["untrusted_title"], "Design")

        pending = await self.call("prepare", **fields)
        self.assertEqual(pending["status"], "pending")
        request, = self.f.book.data["pending"]
        self.assertEqual(request["proposal"]["account"], name)
        self.assertIn(r"Home\u00a0Office", self.f.sent[-1]["message"])

    async def test_fuzzy_account_matches_only_a_unique_usable_alias(self):
        personal, other = "Личный Google", "Личная Google"
        await self.load_profiles(personal, other)
        fuzzy = "  личного   GOOGLE  "
        exact = await self.call("availability", start=START, end=END, minutes=60, account=personal)
        self.assertEqual(exact["accounts"], [personal])
        ambiguous = await self.call("search", kind="calendars", account=fuzzy, error=True)
        self.assertEqual(ambiguous["status"], "no_access")
        self.assertEqual(ambiguous["hint"], f"Available accounts: {personal}, {other}")

        profile = self.f.service.options["accounts"][other]
        profile["feature_read"] = {"calendars": [self.f.owner.id], "contacts": [self.f.owner.id]}
        await self.f.restart()
        found = await self.call("search", kind="calendars", account=fuzzy)
        calendar, = found["items"]
        free = await self.call(
            "availability", start=START, end=END, minutes=60, account=fuzzy, calendar=calendar["calendar"],
        )
        self.assertEqual(free["accounts"], [personal])

        unknown = await self.call("search", kind="calendars", account="Google", error=True)
        self.assertEqual(unknown["status"], "unknown_account")
        self.assertEqual(unknown["hint"], f"Available accounts: {personal}")
        self.assertEqual(unknown["choices"], [{"account": personal}])
        self.assertIn("exactly as written", unknown["message"])
        with patch.object(self.hass.config, "language", "ru"):
            translated = await self.call("search", kind="calendars", account="Personal Google", error=True)
        self.assertEqual(translated["status"], "unknown_account")
        self.assertIn("Неизвестное название аккаунта", translated["message"])
        self.assertNotIn(other, json.dumps(translated, ensure_ascii=False))
        denied = await self.call("search", kind="calendars", account=other, error=True)
        self.assertEqual(denied["status"], "no_access")

    async def test_colliding_account_aliases_are_unavailable(self):
        await self.load_profiles("\uff28ome\u00a0 Office", "Home Office")
        profiles = await self.call("search", kind="profiles")
        self.assertEqual(profiles["items"], [])
        denied = await self.call("search", kind="calendars", account="Home Office", error=True)
        self.assertEqual(denied["status"], "no_access")
        self.assertFalse(self.f.blue.calls)
        self.assertFalse(self.f.green.calls)

    async def test_profiles_only_expose_readable_features_and_safe_metadata(self):
        profile = self.f.service.options["accounts"]["blue"]
        profile["features"].extend(["mail", "tasks"])
        profile["feature_read"].update({
            "mail": [self.f.owner.id], "tasks": [self.f.owner.id],
        })
        profile["local_tasks"] = True
        profile["hint"] = "Family calendar (иван@пример.рф)"
        self.f.owner.name = "  Bob (alice@उदाहरण.भारत, alice@bu\u0308ro.de)  "
        entry = self.f.providers["blue"]
        entry.data["operations"].append("mail_read")
        entry.data["token"]["scope"] = " ".join(scopes("google", entry.data["operations"]))
        await self.f.restart()

        result = await self.call("search", kind="profiles")
        first, second = result["items"]
        self.assertEqual(first, {
            "account": "blue", "provider": "google", "features": ["calendars", "contacts"],
            "hint": "Family calendar ([redacted])", "owner": "Bob ([redacted], [redacted])",
        })
        self.assertNotIn("hint", second)
        self.assertNotIn(self.f.owner.id, json.dumps(result))
        self.assertNotIn("@", json.dumps(result))
        owner_profiles = await self.call("search", kind="profiles", user=self.f.owner.id)
        self.assertEqual(owner_profiles["items"][0]["features"], ["calendars", "contacts", "mail", "tasks"])

        profile["feature_read"]["contacts"] = [self.f.owner.id]
        await self.f.restart()
        result = await self.call("search", kind="profiles")
        self.assertEqual(result["items"][0]["features"], ["calendars"])

        stranger = schedule.harness.user()
        self.f.users[stranger.id] = stranger
        result = await self.call("search", kind="profiles", user=stranger.id)
        self.assertEqual(result["items"], [])

    async def test_profiles_redact_single_label_angle_bracket_mailboxes_in_owner_names(self):
        for name, expected in (
            ("Casey <casey@household>", "Casey <[redacted]>"),
            ("<casey@household>", "<[redacted]>"),
        ):
            with self.subTest(name=name):
                self.f.owner.name = name
                result = await self.call("search", kind="profiles")
                self.assertEqual(result["items"][0]["owner"], expected)
                self.assertNotIn("casey@household", json.dumps(result))

    async def test_profiles_omit_missing_inactive_system_and_email_only_owners(self):
        profile = self.f.service.options["accounts"]["blue"]
        for fields in (
            {}, {"name": "  "}, {"name": "casey@example.invalid"},
            {"name": '"casey.home"@example.org'}, {"name": "alice@例え。テスト"},
            {"name": "alice@büro.de"}, {"name": "alice@büro．de"},
            {"name": "alice@example。invalid"}, {"name": "alice@example｡invalid"},
            {"name": "postmaster@[192.0.2.10]"}, {"name": "postmaster@[IPv6:2001:db8::1]"},
            {"name": "math≤@example.invalid"}, {"name": "alice@inbox．mail.household.example"},
            {"name": "alice@उदाहरण.भारत"}, {"name": "alice@bu\u0308ro.de"}, {"name": "📧@example.invalid"},
            {"name": self.f.owner.id}, {"name": "Inactive", "is_active": False},
            {"name": "System", "system_generated": True},
        ):
            with self.subTest(fields=fields), patch.dict(vars(self.f.owner), fields):
                result = await self.call("search", kind="profiles")
                for item in result["items"]:
                    self.assertNotIn("owner", item)
                    self.assertNotIn("hint", item)
                self.assertNotIn(self.f.owner.id, json.dumps(result))

        del profile["owner_id"]
        self.f.owner.name = "Casey"
        await self.f.restart()
        result = await self.call("search", kind="profiles")
        first, second = result["items"]
        self.assertNotIn("owner", first)
        self.assertEqual(second["owner"], "Casey")

    async def test_profiles_skip_unusable_nicknames(self):
        valid = "Team  ①"
        for name in ("home\u200boffice", "x" * (assist_args.LENGTHS["account"] + 1)):
            with self.subTest(name=name):
                await self.load_profiles(name, valid)
                result = await self.call("search", kind="profiles", limit=1)
                item, = result["items"]
                self.assertEqual(item["account"], valid)
                self.assertNotIn("next_offset", result)
                self.assertNotIn(name, json.dumps(result, ensure_ascii=False))
                await self.calendar(item["account"])

    async def test_missing_calendar_preserves_position_and_other_agenda(self):
        self.f.service.options["accounts"]["blue"]["calendars"].insert(0, "removed")
        await self.f.restart()
        self.f.blue.existing()

        result = await self.call("search", kind="calendars", account="blue")
        missing, available = result["items"]
        self.assertEqual(missing, {"position": 1, "unavailable": True})
        self.assertEqual(available["position"], 2)
        agenda = await self.call(
            "search", kind="agenda", account="blue", calendar=available["calendar"],
            start=START, end=END,
        )
        event, = agenda["items"]
        self.assertEqual(event["untrusted_title"], self.f.blue.row["summary"])

    async def test_missing_calendar_does_not_mask_revoked_grants(self):
        profile = self.f.service.options["accounts"]["blue"]
        profile["calendars"] = ["removed"]
        await self.f.restart()
        entry = self.f.providers["blue"]
        original = assist.calendars.async_calendar_list

        async def revoke(*args):
            try:
                return await original(*args)
            finally:
                target[field] = remaining

        for target, field, remaining in (
            (profile["feature_read"], "calendars", [self.f.owner.id]),
            (entry.data, "operations", ["calendar_read"]),
        ):
            with self.subTest(field=field), patch.dict(target):
                with patch.object(assist.calendars, "async_calendar_list", revoke):
                    denied = await self.call("search", kind="calendars", account="blue", error=True)
                self.assertEqual(denied["status"], "no_access")
                self.assertNotIn("items", denied)

    async def test_calendar_reader_cannot_discover_or_search_contacts(self):
        profile = self.f.service.options["accounts"]["blue"]
        profile["feature_read"]["contacts"] = [self.f.owner.id]
        await self.f.restart()
        result = await self.call("search", kind="profiles")
        features = {row["account"]: row["features"] for row in result["items"]}
        self.assertEqual(features["blue"], ["calendars"])
        calendar = await self.calendar()
        with patch.object(assist.people, "async_resolve") as resolve:
            denied = await self.call(
                "search", **calendar, kind="contact", source="contacts", query="Lee", error=True,
            )
        self.assertEqual(denied["status"], "no_access")
        resolve.assert_not_awaited()

    async def test_contacts_reader_gets_only_unlabeled_positions_and_address_books(self):
        profile = self.f.service.options["accounts"]["blue"]
        profile["feature_read"]["calendars"] = [self.f.owner.id]
        data = self.f.providers["blue"].data
        data["operations"].append("directory_read")
        data["token"]["scope"] = " ".join(scopes("google", data["operations"]))
        await self.f.restart()

        profiles = await self.call("search", kind="profiles")
        features = {row["account"]: row["features"] for row in profiles["items"]}
        self.assertEqual(features["blue"], ["contacts"])
        result = await self.call("search", kind="calendars", account="blue")
        item, = result["items"]
        self.assertEqual(item, {"position": 1, "contact_only": True, "calendar": item["calendar"]})
        self.assertFalse(self.f.blue.calls)

        target = {"account": "blue", "calendar": item["calendar"]}
        for source, endpoint in (
            ("contacts", "searchContacts"), ("directory", "searchDirectoryPeople"),
        ):
            person = await self.call("search", **target, kind="contact", source=source, query="Lee")
            self.assertIn(endpoint, self.f.blue.searches[-1][0])
            self.assertEqual(person["email"], schedule.GUEST)
            self.assertIn("person", person)

        calls = list(self.f.blue.calls)
        for tool, args in (
            ("search", dict(kind="agenda", start=START, end=END)),
            ("availability", dict(start=START, end=END, minutes=60)),
            ("search", dict(
                kind="contact", source="email",
                query=schedule.GUEST, confirmed_email=schedule.GUEST,
            )),
            ("prepare", dict(
                action="create", notification="all", title="Review", location="Room A",
                start=START, minutes=60, time_zone="UTC", people=[person["person"]],
            )),
        ):
            with self.subTest(tool=tool, kind=args.get("kind")):
                denied = await self.call(tool, **target, **args, error=True)
                self.assertEqual(denied["status"], "no_access")
        self.assertEqual(self.f.blue.calls, calls)
        self.assertFalse(self.f.sent)

    async def test_calendar_discovery_recovers_after_identity_outage(self):
        # Blue can list calendars. Green can only discover configured positions.
        self.f.providers["green"].data["operations"] = ["calendar_read"]
        for account, failure in (("blue", "unavailable"), ("green", "invalid_response")):
            with self.subTest(account=account):
                entry = self.f.providers[account]
                runtime = entry.runtime_data
                runtime._verify.side_effect = Problem(failure)
                with self.assertRaisesRegex(Problem, failure):
                    await runtime.check(self.hass, entry)
                self.assertEqual((runtime.status, runtime.granted), (failure, ()))

                profiles = await self.call("search", kind="profiles")
                features = {p["account"]: p["features"] for p in profiles["items"]}
                expected = ["calendars", "contacts"] if account == "blue" else ["calendars"]
                self.assertEqual(features[account], expected)
                failed = await self.call("search", kind="calendars", account=account, error=True)
                self.assertEqual(failed["status"], "unavailable")
                self.assertNotIn("items", failed)
                self.assertFalse(runtime.assist_choices)

                runtime._verify.side_effect = None
                calendar = await self.calendar(account)
                self.assertEqual(runtime.status, "ready")
                agenda = await self.call("search", **calendar, kind="agenda", start=START, end=END)
                self.assertEqual(agenda["items"], [])

    async def test_calendar_discovery_blocks_renewal_and_invalid_connections(self):
        await self.check_blocked_discovery(self.f.providers["blue"], kind="calendars")

    async def test_free_busy_alone_does_not_advertise_calendars(self):
        entry = self.f.providers["blue"]
        entry.data["operations"] = ["free_busy"]
        entry.data["token"]["scope"] = " ".join(scopes("google", ["free_busy"]))
        await entry.runtime_data.check(self.hass, entry)
        profiles = await self.call("search", kind="profiles")
        self.assertEqual([p["account"] for p in profiles["items"]], ["green"])

    async def test_contact_only_calendar_stays_restricted_after_grants_change(self):
        entry = self.f.providers["blue"]
        with patch.dict(entry.data, operations=["contacts_read"]):
            position = await self.calendar()
            person = await self.call(
                "search", **position, kind="contact", source="contacts", query="Lee",
            )
            self.assertEqual(person["email"], schedule.GUEST)
        await entry.runtime_data.check(self.hass, entry)
        for target in (position, {"calendars": [position["calendar"]]}):
            result = await self.call(
                "search", **target, kind="agenda", start=START, end=END, error=True,
            )
            self.assertEqual(result["status"], "no_access")
        fresh = await self.calendar()
        await self.call("search", **fresh, kind="agenda", start=START, end=END)

    def mock_carddav(self):
        # Keep the real account gates and contact matching without requiring
        # the optional CardDAV HTTP/XML dependencies in the offline suite.
        carddav = NS(contacts=AsyncMock(return_value=[("one", ["Lee"], [schedule.GUEST])]))
        self.enterContext(patch.dict("sys.modules", {"custom_components.secretary.yandex": carddav}))
        entry = self.f.providers["green"]
        entry.data.update(contacts_user=digest(schedule.HOST), contacts_password=uuid4().hex)
        entry.runtime_data._check_card = AsyncMock()
        return carddav

    async def failed_carddav(self, *, listing=False):
        carddav = self.mock_carddav()
        entry = self.f.providers["green"]
        grants = ("calendar_list",) if listing else ()
        entry.data["operations"] = [*grants, "contacts_read"]
        entry.data["token"]["scope"] = " ".join(scopes("yandex", entry.data["operations"]))
        if listing:
            query = {"kind": "calendars"}
        else:
            # Keep a handle so calendar discovery cannot repair the grant before search.
            calendar = await self.calendar("green")
            query = dict(kind="contact", calendar=calendar["calendar"], source="contacts", query="Lee")
        runtime = entry.runtime_data
        runtime._check_card.side_effect = Problem("contact_server")
        await runtime.check(self.hass, entry)
        self.assertEqual((runtime.status, runtime.granted), ("partial", grants))
        self.assertTrue(runtime._card_failed)
        runtime._verify.reset_mock()
        runtime._check_card.reset_mock()
        return entry, carddav, query

    async def test_yandex_calendar_listing_recovers_carddav_without_prior_handle(self):
        entry, carddav, query = await self.failed_carddav(listing=True)
        runtime = entry.runtime_data
        self.assertFalse(runtime.assist_choices)
        runtime._check_card.side_effect = None

        result = await self.call("search", account="green", **query)
        item, = result["items"]
        self.assertEqual(item["untrusted_label"], "Home")
        self.assertTrue(item["contact_only"])
        runtime._check_card.assert_awaited_once()
        self.assertFalse(runtime._card_failed)
        carddav.contacts.assert_not_awaited()

        person = await self.call(
            "search", kind="contact", account="green", calendar=item["calendar"],
            source="contacts", query="Lee",
        )
        self.assertEqual(person["email"], schedule.GUEST)
        carddav.contacts.assert_awaited_once()

    async def test_yandex_calendar_listing_keeps_only_labels_on_carddav_failure(self):
        entry, carddav, query = await self.failed_carddav(listing=True)
        result = await self.call("search", account="green", **query)
        self.assertEqual(result["items"], [{"position": 1, "untrusted_label": "Home"}])
        entry.runtime_data._check_card.assert_awaited_once()
        self.assertFalse(entry.runtime_data.assist_choices)
        carddav.contacts.assert_not_awaited()

    async def test_yandex_calendar_listing_rechecks_caller_after_carddav_failure(self):
        entry, carddav, query = await self.failed_carddav(listing=True)

        async def remove_caller(*args):
            self.f.users.pop(self.user.id)
            raise Problem("contact_server")

        entry.runtime_data._check_card.side_effect = remove_caller
        result = await self.call("search", account="green", error=True, **query)
        self.assertEqual(result["status"], "no_access")
        self.assertNotIn("items", result)
        self.assertFalse(entry.runtime_data.assist_choices)
        carddav.contacts.assert_not_awaited()

    async def test_yandex_contact_search_retries_failed_carddav_probe(self):
        entry, carddav, query = await self.failed_carddav()
        runtime = entry.runtime_data
        profiles = await self.call("search", kind="profiles")
        features = {p["account"]: p["features"] for p in profiles["items"]}
        self.assertEqual(features["green"], ["contacts"])
        runtime._check_card.assert_not_awaited()

        failed = await self.call("search", account="green", error=True, **query)
        self.assertEqual(failed["status"], "no_access")
        self.assertEqual(set(failed), {"status", "message"})
        runtime._check_card.assert_awaited_once()
        carddav.contacts.assert_not_awaited()
        self.assertTrue(runtime._card_failed)

        runtime._check_card.side_effect = None
        result = await self.call("search", account="green", **query)
        self.assertEqual(result["email"], schedule.GUEST)
        self.assertIn("person", result)
        self.assertFalse(runtime._card_failed)
        self.assertEqual(runtime.granted, ("contacts_read",))

    async def test_yandex_carddav_recovery_rechecks_grant_after_lookup(self):
        entry, carddav, _ = await self.failed_carddav()
        runtime = entry.runtime_data
        runtime._check_card.side_effect = None
        calendar = await self.calendar("green")
        runtime._check_card.assert_awaited_once()
        self.assertFalse(runtime._card_failed)

        async def lose_grant(*args, **kwargs):
            runtime._check_card.side_effect = Problem("contact_server")
            await runtime.check(self.hass, entry)
            return carddav.contacts.return_value

        carddav.contacts.side_effect = lose_grant
        denied = await self.call(
            "search", **calendar, kind="contact", source="contacts", query="Lee", error=True,
        )
        carddav.contacts.assert_awaited_once()
        self.assertTrue(runtime._card_failed)
        self.assertEqual(denied["status"], "no_access")
        self.assertEqual(set(denied), {"status", "message"})
        self.assertFalse(any(c.kind == "person" for c in runtime.assist_choices.values()))

    async def test_yandex_carddav_retry_requires_consent_and_password(self):
        entry, carddav, query = await self.failed_carddav()
        await self.check_blocked_discovery(entry, **query)
        for reason, change in (
            ("missing password", patch.dict(entry.data, contacts_password=None)),
            ("missing consent", patch.dict(entry.data["token"], scope="login:info")),
            ("disabled operation", patch.dict(entry.data, operations=[])),
            ("invalid connection", patch.object(entry.runtime_data, "_invalid", True)),
            ("unrelated partial grant", patch.object(entry.runtime_data, "_card_failed", False)),
        ):
            with self.subTest(reason=reason), change:
                profiles = await self.call("search", kind="profiles")
                self.assertNotIn("green", [p["account"] for p in profiles["items"]])
                denied = await self.call("search", account="green", error=True, **query)
                self.assertEqual(denied["status"], "no_access")
                self.assertEqual(set(denied), {"status", "message"})
        entry.runtime_data._verify.assert_not_awaited()
        carddav.contacts.assert_not_awaited()

    async def test_discovery_and_read_matrix_for_google_and_yandex(self):
        carddav = self.mock_carddav()
        operations = ("calendar_list", "calendar_read", "free_busy", "contacts_read")
        subsets = [
            ops for size in range(len(operations) + 1) for ops in combinations(operations, size)
        ]
        states = ("unchecked", "ready", "partial", "unavailable", "reauth_required")

        async def invoke(expected, tool="search", **args):
            # Exercise each step starting in this state, even after a successful
            # live check by the previous step. Keep issued choices intact.
            runtime.status = state
            runtime.granted = grants if state in ("ready", "partial") else ()
            runtime._verify.side_effect = Problem("unavailable") if state == "unavailable" else None
            result = await self.call(tool, error=expected != "ok", **args)
            self.assertEqual(result["status"], expected, args)
            if expected != "ok":
                self.assertEqual(set(result), {"status", "message"})
            return result

        for account, entry in self.f.providers.items():
            previous = await self.calendar(account)
            provider = entry.data["provider"]
            runtime = entry.runtime_data
            for grants in subsets:
                entry.data["token"]["scope"] = " ".join(scopes(provider, list(grants)))
                listing = "calendar_list" in grants
                read = "calendar_read" in grants
                contacts = "contacts_read" in grants
                features = []
                if listing or read:
                    features.append("calendars")
                if contacts:
                    features.append("contacts")
                for state in states:
                    with self.subTest(provider=provider, operations=grants, state=state):
                        selected = list(grants)
                        if state == "partial":
                            # One selected operation has no matching scope.
                            selected.append("calendar_write" if listing else "calendar_list")
                        entry.data["operations"] = selected
                        renew = state == "reauth_required"
                        live = "unavailable" if state == "unavailable" else "ok"
                        profiles = await invoke("ok", kind="profiles")
                        advertised = {p["account"]: p["features"] for p in profiles["items"]}
                        self.assertEqual(advertised.get(account, []), [] if renew else features)

                        discovery = live if features and not renew else "no_access"
                        result = await invoke(discovery, kind="calendars", account=account)
                        # Also challenge operations with a prior handle when
                        # discovery fails or only labels may be shown.
                        target = previous
                        if discovery == "ok":
                            item, = result["items"]
                            self.assertEqual(item["position"], 1)
                            if not listing:
                                self.assertNotIn("untrusted_label", item)
                            self.assertEqual("calendar" in item, read or contacts)
                            if read or contacts:
                                self.assertEqual(item.get("contact_only", False), not read)
                                target = {"account": account, "calendar": item["calendar"]}

                        person = await invoke(
                            live if contacts and not renew else "no_access",
                            kind="contact", source="contacts", query="Lee", **target,
                        )
                        if person["status"] == "ok":
                            self.assertEqual(person["email"], schedule.GUEST)
                            self.assertIn("person", person)
                        expected = live if read and not renew else "no_access"
                        window = {**target, "start": START, "end": END}
                        agenda = await invoke(expected, kind="agenda", **window)
                        free = await invoke(expected, "availability", minutes=60, **window)
                        if expected == "ok":
                            self.assertEqual(agenda["items"], [])
                            self.assertEqual(free["slots"], [[START, END]])
                            if not contacts:
                                person = await invoke(
                                    "ok", kind="contact", source="email", query=schedule.GUEST,
                                    confirmed_email=schedule.GUEST, **target,
                                )
                            guest = await invoke(
                                "ok", "availability", minutes=60, people=[person["person"]], **window,
                            )
                            # Without the grant the guest's schedule stays unknown.
                            self.assertEqual(guest.get("people_status"), (
                                None if "free_busy" in grants else "no_access"
                            ))
                            self.assertEqual("people_slots" in guest, "free_busy" in grants)
        carddav.contacts.assert_awaited()
        self.assertFalse(self.f.sent)

    async def test_calendar_discovery_with_partial_consent(self):
        entry = self.f.providers["blue"]
        entry.data["operations"] = ["calendar_list", "calendar_read"]
        entry.data["token"]["scope"] = " ".join(scopes("google", ["calendar_read"]))
        runtime = entry.runtime_data
        await runtime.check(self.hass, entry)
        self.assertEqual((runtime.status, runtime.granted), ("partial", ("calendar_read",)))

        result = await self.call("search", kind="calendars", account="blue")
        item, = result["items"]
        self.assertEqual(item["position"], 1)
        self.assertNotIn("untrusted_label", item)
        self.assertFalse(self.f.blue.calls)

        self.f.blue.existing()
        agenda = await self.call(
            "search", kind="agenda", account="blue", calendar=item["calendar"], start=START, end=END,
        )
        event, = agenda["items"]
        self.assertEqual(event["untrusted_title"], self.f.blue.row["summary"])

        runtime.granted = ()
        denied = await self.call("search", kind="calendars", account="blue", error=True)
        self.assertEqual(denied["status"], "no_access")
        self.assertNotIn("items", denied)

    async def test_permissions_lost_between_calendar_list_results(self):
        self.f.service.options["accounts"]["blue"]["calendars"].append("second")
        await self.f.restart()
        entry = self.f.providers["blue"]
        original = assist.calendars.async_calendar_list

        async def revoke(*args):
            info = await original(*args)
            entry.data["operations"].remove("calendar_list")
            return info

        with patch.object(assist.calendars, "async_calendar_list", revoke):
            result = await self.call("search", kind="calendars", account="blue", error=True)
        self.assertNotIn("items", result)
        self.assertEqual(len(self.f.blue.calls), 1)

    async def test_legacy_meeting_history_and_changed_channel(self):
        grants = self.f.service.options["accounts"]["blue"]["feature_propose"]
        grants["calendars"].append(self.f.owner.id)
        await self.f.restart()
        key = (await self.call("prepare", **await self.invitation()))["request"]
        raw = self.f.book.data["pending"][0]["id"]
        await self.f.tap("Reject")
        row, = self.f.book.data["history"]
        self.assertNotIn("task_source", row)
        await self.f.restart()
        await self.status(key, "rejected")
        await self.status(key, "no_access", user=self.f.owner.id)
        old_proof = digest(raw + self.user.id)
        for proof in (old_proof, row["meeting_key"]):
            forged = digest(f"assist:{self.f.owner.id}:{proof}")[:32]
            await self.status(forged, "no_access", user=self.f.owner.id)

        self.f.book.data["history"][0]["meeting_key"] = old_proof
        await self.f.restart()
        self.assertEqual(await schedule.meetings.async_status(
            self.hass, self.user.id, self.f.blue.ref, raw
        ), "rejected")
        with self.assertRaises(Problem):
            await schedule.meetings.async_status(self.hass, self.f.owner.id, self.f.blue.ref, raw)
        self.f.service.options["telegram_channels"][self.f.owner.id]["nonce"] = uuid4().hex
        await self.f.restart()
        await self.status(key, "no_access")

    async def test_unauthorized_approval_rejected_and_expiration(self):
        fields = await self.invitation()
        await self.call("prepare", **fields, approve=True, error=True)
        await self.call("prepare", **fields, user=self.f.owner.id, error=True)
        key = (await self.call("prepare", **fields))["request"]
        with patch.object(review, "_now", return_value=self.f.book.data["pending"][0]["expires"]):
            await self.status(key, "expired")
            await self.f.tap("Approve")
            self.assertFalse(self.f.blue.writes)
            await self.f.restart()
            await self.status(key, "expired")

    async def test_unknown_result_retained_until_private_readback(self):
        key = (await self.call("prepare", **await self.invitation()))["request"]
        self.f.blue.failure = "lost"
        await self.f.tap("Approve")
        await self.f.restart()
        await self.status(key, "uncertain")
        await self.f.open_menu()
        await self.f.tap("Pending requests")
        await self.f.tap("1. Check result")
        await self.f.tap("Check result")
        await self.status(key, "applied")
        self.assertEqual(len(self.f.blue.writes), 1)


class TaskCalls(Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(todo.TaskTest)
        self.user = self.f.writer
        for p in self.f.service.options["accounts"].values():
            p["feature_read"]["tasks"].append(self.user.id)
            p["feature_propose"]["tasks"].append(self.f.owner.id)
        await self.f.restart()

    async def select(self):
        args = {"account": "one", "source": "google"}
        lists = await self.call("search", **args, kind="lists")
        first, second = lists["items"]
        self.assertNotEqual(first["untrusted_label"], second["untrusted_label"])
        self.assertNotEqual(first["task_list"], second["task_list"])
        args["task_list"] = second["task_list"]
        rows = await self.call(
            "search", **args, kind="tasks", query="Window", view="due", on="2026-02-04",
        )
        task, = rows["items"]
        for private in ("Window", "a/b?", "i#d", "v1"):
            self.assertNotIn(private, json.dumps(rows))
        return {**args, "task": task["task"]}, first["task_list"]

    async def test_task_previews_redact_addresses_before_clipping(self):
        args = {"account": "one", "source": "google"}
        lists = await self.call("search", **args, kind="lists")
        args["task_list"] = lists["items"][1]["task_list"]
        prefix = "x" * 147 + " "
        for title, expected in (
            ("x" * 148 + "alice@example.invalid", "[redacted]"),
            (prefix + "alice@example.invalid", prefix + "[redacted]"),
            ("Standup @ Office", "Standup @ Office"),
        ):
            with self.subTest(title=title):
                self.f.google.row["title"] = title
                rows = await self.call("search", **args, kind="tasks")
                task, = rows["items"]
                self.assertEqual(task["untrusted_title"], expected)

    async def test_task_profile_discovery_recovers_after_identity_outage(self):
        for account, source in (("one", "google"), ("home", "local")):
            await self.check_profile_recovery(
                self.f.providers[account], "tasks", kind="lists", source=source,
            )

    async def test_tasks_exact_list_immutable_revision_and_caller_scoped_decision(self):
        fields, other = await self.select()
        for change in ({"account": "two"}, {"task_list": other}, {"source": "local"}):
            await self.call("prepare", **{**fields, **change}, action="complete_task", error=True)
        key = (await self.call("prepare", **fields, action="edit_task", title="New"))["request"]
        await self.status(key, "pending")
        await self.status(key, "no_access", user=self.f.owner.id)
        await self.f.tap("Reject")
        await self.f.restart()
        await self.status(key, "rejected")
        await self.status(key, "no_access", user=self.f.owner.id)
        self.assertNotIn("New", json.dumps(self.f.book.data["history"]))
        fields, _ = await self.select()
        self.f.google.row["etag"] = '"changed"'
        await self.call("prepare", **fields, action="complete_task", error=True)
        self.assertFalse(self.f.google.writes)

    async def test_assist_deletes_a_selected_completed_task_after_approval(self):
        fields, _ = await self.select()
        self.f.google.row.update(status="completed", etag='"completed"')
        await self.call("prepare", **fields, action="delete_task", error=True)
        query = {key: value for key, value in fields.items() if key != "task"}
        result = await self.call("search", **query, kind="tasks", view="done")
        task = next(item for item in result["items"] if item["untrusted_title"] == "Open")
        await self.call("prepare", **query, task=task["task"], action="delete_task", notes="extra", error=True)
        result = await self.call("prepare", **query, task=task["task"], action="delete_task")
        await self.status(result["request"], "pending")
        self.assertFalse(self.f.google.writes)
        await self.f.tap("Approve")
        await self.status(result["request"], "applied")
        self.assertEqual(self.f.google.writes[0][0], "DELETE")

    async def test_edit_local_task_clears_notes_and_dates_separately_and_together(self):
        args = {"account": "home", "source": "local"}
        lists = await self.call("search", **args, kind="lists")
        args["task_list"] = lists["items"][0]["task_list"]
        initial = {"notes": "Checklist", "scheduled": "2026-02-02", "deadline": "2026-02-04"}
        await self.call("prepare", **args, action="create_task", title="Check window", **initial)
        await self.f.tap("Approve")
        rows = await self.call("search", **args, kind="tasks")
        task, = rows["items"]

        for changes in (
            {"notes": ""}, {"scheduled": ""}, {"deadline": ""}, dict.fromkeys(initial, ""),
        ):
            with self.subTest(changes=changes):
                sent = len(self.f.sent)
                result = await self.call(
                    "prepare", **args, action="edit_task", task=task["task"], **changes,
                )
                self.assertEqual(result["status"], "pending")
                await self.status(result["request"], "pending")
                queued, = self.f.book.data["pending"]
                self.assertEqual(len(self.f.sent), sent + 1)
                self.assertEqual(self.f.sent[-1]["chat_id"], self.f.chat)
                proposal = queued["proposal"]
                expected = {**initial, **changes}
                self.assertEqual(proposal["content"], expected["notes"])
                self.assertEqual(proposal["scheduled"], expected["scheduled"])
                self.assertEqual(proposal["deadline"], expected["deadline"])
                await self.f.tap("Reject")

    async def test_task_revision_keeps_owner_filled_notes_private_across_restart(self):
        self.f.google.row["title"] = "Open for desk@example.invalid"
        fields, _ = await self.select()
        key = (await self.call("prepare", action="edit_task", **fields, deadline="2027-03-21"))["request"]
        for restart in (False, True):
            if restart:
                row, = self.f.book.data["pending"]
                row.pop("requester_task_fields", None)
                await self.f.restart()
            requester, = (await self.call("status"))["items"]
            owner, = (await self.call("status", user=self.f.owner.id))["items"]
            self.assertEqual(requester["untrusted_values"], {
                "title": "Open for [redacted]", "scheduled": "2026-02-02", "deadline": "2027-03-21",
            })
            self.assertEqual(owner["untrusted_values"]["notes"], "Window")

        # Supplying the same notes is still explicit authorship.
        await self.call("prepare", action="revise", request=key, notes="Window")
        await self.call("prepare", action="revise", request=key, deadline="2027-03-22", user=self.f.owner.id)
        await self.f.restart()
        requester, = (await self.call("status"))["items"]
        self.assertEqual(requester["untrusted_values"]["notes"], "Window")

        await self.call("prepare", action="revise", request=key, notes="Owner correction", user=self.f.owner.id)
        requester, = (await self.call("status"))["items"]
        self.assertNotIn("notes", requester["untrusted_values"])
        await self.call("prepare", action="revise", request=key, notes="Requester correction")
        requester, = (await self.call("status"))["items"]
        self.assertEqual(requester["untrusted_values"]["notes"], "Requester correction")
        self.assertFalse(self.f.google.writes)

    async def test_revise_new_and_existing_tasks_after_restart_and_withdraw(self):
        dates = {"scheduled": "2027-03-20", "deadline": "2027-03-21"}
        original = {"title": "Draft task", "notes": "Draft notes", **dates}
        for action in ("create_task", "edit_task"):
            with self.subTest(action=action):
                fields, _ = await self.select()
                target = {k: v for k, v in fields.items() if action == "edit_task" or k != "task"}
                request = (await self.call("prepare", action=action, **target, **original))["request"]
                await self.f.restart()
                listed, = (await self.call("status"))["items"]
                self.assertEqual((listed["request"], listed["action"]), (request, action))
                self.assertEqual(listed["untrusted_values"], original)
                revised = {"title": "Corrected", "notes": "", "scheduled": "", "deadline": "2027-03-24"}
                result = await self.call("prepare", action="revise", request=request, **revised)
                self.assertEqual((result["request"], result["revised"]), (request, True))
                listed, = (await self.call("status"))["items"]
                self.assertEqual(listed["untrusted_values"], revised)
                result = await self.call("prepare", action="withdraw", request=request)
                self.assertEqual(result["status"], "rejected")
                await self.status(request, "rejected")
                stale = await self.call("prepare", action="revise", request=request, title="Again", error=True)
                self.assertEqual(stale["status"], "revision_stale")
        fields, _ = await self.select()
        request = (await self.call("prepare", action="delete_task", **fields))["request"]
        unsupported = await self.call("prepare", action="revise", request=request, title="Again", error=True)
        self.assertIn("title", unsupported["hint"])
        withdrawn = await self.call("prepare", action="withdraw", request=request, user=self.f.owner.id)
        self.assertEqual(withdrawn["status"], "rejected")
        await self.status(request, "rejected")
        self.assertFalse(self.f.google.writes)

    async def test_revise_tasks_retries_the_live_check_after_an_outage(self):
        for account, source in (("one", "google"), ("home", "local")):
            with self.subTest(source=source):
                lists = await self.call("search", account=account, source=source, kind="lists")
                result = await self.call(
                    "prepare", action="create_task", task_list=lists["items"][0]["task_list"], title="Draft task",
                )
                key = result["request"]
                sent = len(self.f.sent)
                await self.check_revision_recovery(
                    self.f.providers[account], self.f.book, key, self.f.owner.id, self.f.sent[-1]["message_id"],
                    title="Updated task",
                )
                self.assertEqual(len(self.f.sent), sent + 1)
                await self.call("prepare", action="withdraw", request=key)
        self.assertFalse(self.f.google.writes)

    async def test_local_list_binding_is_never_a_handle_and_revocation_blocks_history(self):
        args = {"account": "home", "source": "local"}
        lists = await self.call("search", **args, kind="lists")
        target = lists["items"][0]["task_list"]
        binding = self.f.providers["home"].data["binding"]
        self.assertNotIn(binding, json.dumps(lists))
        created = await self.call(
            "prepare", **args, task_list=target, action="create_task", title="Private task",
        )
        key = created["request"]
        await self.f.tap("Approve")
        await self.f.restart()
        await self.status(key, "applied")
        self.f.service.options["accounts"]["home"]["local_tasks"] = False
        await self.f.restart()
        await self.status(key, "no_access")
        accounts.set_binding(self.hass, self.f.service, "home")
        await self.f.restart()
        self.assertFalse(self.f.book.data["history"])
        await self.status(key, "no_access")

    async def test_retry_does_not_report_someone_elses_uncertain_write(self):
        fields, _ = await self.select()
        fields.pop("task")
        fields.update(action="create_task", title="Once")
        key = (await self.call("prepare", **fields))["request"]
        self.f.google.failure = "lost"
        await self.f.tap("Approve")
        await self.status(key, "uncertain")
        self.assertEqual((await self.call("status"))["items"], [])
        for action, changes in (("revise", {"title": "Changed"}), ("withdraw", {})):
            failed = await self.call("prepare", action=action, request=key, error=True, **changes)
            self.assertEqual(failed["status"], "uncertain")
        other = self.f.owner
        lists = await self.call("search", user=other.id, account="one", kind="lists", source="google")
        fields["task_list"] = lists["items"][1]["task_list"]
        result = await self.call("prepare", user=other.id, **fields, error=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("uncertain", json.dumps(result))
        self.assertEqual(len(self.f.google.writes), 1)


class MailCalls(Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(inbox.MailTest)
        await self.f.grant_read()
        self.t = self.f.t
        self.user = self.t.proposer

    async def test_mail_profile_discovery_recovers_after_identity_outage(self):
        self.t.profile["features"] = ["mail"]
        await self.t.reload()
        await self.check_profile_recovery(self.f.primary, "mail", kind="mail", details=True)

    async def test_send_account_names_resolve_before_proposal_permissions(self):
        await self.f.connect("blues")
        profiles = self.t.entry.options["accounts"]
        profiles["blues"]["feature_propose"] = {"mail": []}
        await self.t.reload()
        fields = {"action": "send", "to": [inbox.AUTHOR], "subject": "Sample", "body": "Draft"}

        for name in (" BLUES ", "bluesing"):
            with self.subTest(name=name):
                denied = await self.call("prepare", account=name, error=True, **fields)
                self.assertEqual(denied["status"], "no_access")
                self.assertNotIn("hint", denied)
        ambiguous = await self.call("prepare", account="bluex", error=True, **fields)
        self.assertEqual(ambiguous["status"], "no_access")
        self.assertEqual(ambiguous["hint"], "Available accounts: blue, blues")
        self.assertFalse(self.t.sent)

        await self.call("prepare", account=" BLUE ", **fields)
        pending, = self.t.store.data["pending"]
        self.assertEqual(pending["proposal"]["account"], "blue")

    async def test_pending_status_pages_through_the_full_queue_after_restart(self):
        keys = []
        for index in range(MAX_PENDING):
            result = await self.call(
                "prepare", action="send", to=[inbox.AUTHOR], subject=f"Sample {index}", body="Draft",
            )
            keys.append(result["request"])
        await self.f.restart()

        page = await self.call("status", user=self.t.owner.id)
        seen = []
        while True:
            self.assertEqual(len(page["items"]), 5)
            seen.extend(item["request"] for item in page["items"])
            if "next_offset" not in page:
                self.assertNotIn("more", page)
                break
            self.assertIs(page["more"], True)
            self.assertEqual(page["next_offset"], len(seen))
            page = await self.call("status", user=self.t.owner.id, offset=page["next_offset"])
        self.assertEqual(seen, list(reversed(keys)))
        oldest = page["items"][-1]
        self.assertEqual(oldest["untrusted_values"]["subject"], "Sample 0")
        result = await self.call("prepare", action="revise", request=oldest["request"], body="Corrected")
        self.assertEqual(result["request"], keys[0])
        self.assertEqual(len(self.t.store.data["pending"]), MAX_PENDING)

    async def test_withdraw_uses_the_same_local_rejection_as_the_button_during_an_outage(self):
        keys = []
        for index in range(3):
            result = await self.call(
                "prepare", action="send", to=[inbox.AUTHOR], subject=f"Sample {index}", body="Draft",
            )
            keys.append(result["request"])
        verify = self.f.primary.runtime_data._verify
        verify.side_effect = Problem("unavailable")
        await self.call("search", kind="mail", account="blue", error=True)
        self.assertEqual(self.f.primary.runtime_data.status, "unavailable")
        verify.reset_mock()
        provider_calls = len(self.f.google.calls)

        for user in (self.user, self.t.owner):
            items = (await self.call("status", user=user.id))["items"]
            self.assertEqual({item["request"] for item in items}, set(keys))
            for item in items:
                self.assertEqual(item["status"], "withdraw_only")
                self.assertIn("withdraw", item["message"])
                self.assertNotIn("untrusted_values", item)
                self.assertNotIn("Sample", json.dumps(item))
        with patch.dict(self.f.primary.data, operations=["mail_read"]):
            denied = await self.call("prepare", action="revise", request=keys[0], body="New", error=True)
            self.assertEqual(denied["status"], "no_access")
        await self.t.tap("Reject")
        for key, user in zip(keys[:2], (self.user, self.t.owner), strict=True):
            result = await self.call("prepare", action="withdraw", request=key, user=user.id)
            self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.t.store.data["pending"], [])
        self.assertEqual([row["status"] for row in self.t.store.data["history"]], ["rejected"] * 3)
        self.assertEqual(len(self.f.google.calls), provider_calls)
        verify.assert_not_awaited()

    async def test_revise_mail_retries_the_live_check_after_an_outage(self):
        result = await self.call("prepare", action="send", to=[inbox.AUTHOR], subject="Sample", body="Draft")
        key = result["request"]
        sent = len(self.t.sent)
        await self.check_revision_recovery(
            self.f.primary, self.t.store, key, self.t.owner.id, self.t._last_mid, body="Updated mail",
        )
        self.assertEqual(len(self.t.sent), sent + 1)
        self.assertFalse(self.f.google.posts)

    async def test_revision_reports_saved_change_when_telegram_does_not_accept_card(self):
        for language, saved, menu in (
            ("en", "The change was saved.", "Pending requests"),
            ("ru", "Изменение сохранено.", "Ожидают решения"),
        ):
            with self.subTest(language=language):
                await self.t.reload(language=language)
                key = (await self.call(
                    "prepare", action="send", to=[inbox.AUTHOR], subject="Sample", body="Draft",
                ))["request"]
                original, = self.t.store.data["pending"]
                approve = self.t.callback(self.t.buttons()[self.t.entry.runtime_data.message("approve", "en")])

                with patch.object(telegram.api, "async_send_message", return_value=None) as send:
                    result = await self.call("prepare", action="revise", request=key, body="Corrected")
                send.assert_awaited_once()
                self.assertEqual((result["status"], result["request"], result["revised"]), ("pending", key, True))
                self.assertIs(result["card_delivered"], False)
                self.assertIn(saved, result["message"])
                self.assertIn(f"/secretary → {menu}", result["message"])
                await self.t.assert_card_redrawn(
                    approve, self.t.entry.runtime_data.message("approve", "en"),
                )
                after, = self.t.store.data["pending"]
                self.assertEqual((after["id"], after["expires"]), (original["id"], original["expires"]))
                await self.t.open_request(after["id"])
                self.assertIn("Corrected", self.t.text)
                await self.call("prepare", action="withdraw", request=key)
        self.assertFalse(self.f.google.posts)

    async def test_revision_delivery_and_outer_timeouts_both_report_the_saved_change(self):
        for outer, delivery in ((1, 0.02), (0.15, 1)):
            with self.subTest(outer=outer, delivery=delivery):
                key = (await self.call(
                    "prepare", action="send", to=[inbox.AUTHOR], subject="Sample", body="Draft",
                ))["request"]
                original, = self.t.store.data["pending"]
                approve = self.t.callback(self.t.buttons()["Approve"])

                async def slow_send(*args, **kwargs):
                    saved, = self.t.store.data["pending"]
                    self.assertEqual(saved["proposal"]["content"], "Corrected")
                    await asyncio.Event().wait()

                with (
                    patch.object(assist, "_CALL_SECONDS", outer),
                    patch.object(review, "_REVISION_CARD_SECONDS", delivery),
                    patch.object(telegram.api, "async_send_message", side_effect=slow_send) as send,
                ):
                    result = await asyncio.wait_for(
                        self.call("prepare", action="revise", request=key, body="Corrected"), 2,
                    )
                send.assert_awaited_once()
                self.assertEqual((result["status"], result["request"], result["revised"]), ("pending", key, True))
                self.assertIs(result["card_delivered"], False)
                await self.t.assert_card_redrawn(approve, "Approve")
                saved, = self.t.store.data["pending"]
                self.assertEqual((saved["id"], saved["expires"]), (original["id"], original["expires"]))
                await self.call("prepare", action="withdraw", request=key)

    async def test_revise_mail_replaces_recipients_and_full_text(self):
        key = (await self.call(
            "prepare", action="send", to=[inbox.AUTHOR], cc=[inbox.COPY], subject="Original", body="Draft",
        ))["request"]
        original, = self.t.store.data["pending"]
        approve = self.t.callback(self.t.buttons()["Approve"])
        corrected = "  This is the complete text.\nI will be late.  "
        invalid = await self.call(
            "prepare", action="revise", request=key, to=[inbox.COPY], error=True,
        )
        self.assertEqual(invalid["status"], "invalid_email")
        self.assertEqual(self.t.store.data["pending"], [original])
        self.assertTrue((await self.call(
            "prepare", action="revise", request=key, to=[inbox.COPY], cc=[], bcc=[inbox.BLIND],
            subject="Updated", body=corrected, user=self.t.owner.id,
        ))["revised"])
        await self.t.assert_card_redrawn(approve, "Approve")
        listed, = (await self.call("status", user=self.t.owner.id))["items"]
        self.assertEqual(listed["untrusted_values"], {
            "to": [inbox.COPY], "cc": [], "bcc": [inbox.BLIND], "subject": "Updated", "body": corrected,
        })
        await self.f.restart()
        listed, = (await self.call("status"))["items"]
        self.assertEqual(listed["untrusted_values"], {})
        await self.call("prepare", action="revise", request=key, body="Requester correction")
        listed, = (await self.call("status"))["items"]
        self.assertEqual(listed["untrusted_values"], {"body": "Requester correction"})
        after, = self.t.store.data["pending"]
        self.assertEqual((after["id"], after["expires"]), (original["id"], original["expires"]))
        self.assertFalse(self.f.google.posts)

    async def test_requester_gets_fields_they_explicitly_supply_even_when_the_value_matches(self):
        key = (await self.call(
            "prepare", action="send", to=[inbox.AUTHOR], subject="Original", body="Draft",
        ))["request"]
        owner = self.t.owner.id
        await self.call(
            "prepare", action="revise", request=key, subject="Updated", body="Owner correction", user=owner,
        )
        listed, = (await self.call("status"))["items"]
        self.assertEqual(listed["untrusted_values"], {"to": [inbox.AUTHOR], "cc": [], "bcc": []})

        await self.call("prepare", action="revise", request=key, body="Owner correction")
        await self.f.restart()
        listed, = (await self.call("status"))["items"]
        self.assertEqual(listed["untrusted_values"], {
            "to": [inbox.AUTHOR], "cc": [], "bcc": [], "body": "Owner correction",
        })
        await self.status(key, "no_access", user=owner)
        withdrawn = await self.call("prepare", action="withdraw", request=key, user=owner)
        self.assertEqual(withdrawn["status"], "rejected")
        await self.status(key, "rejected")
        self.assertFalse(self.f.google.posts)

    async def test_pending_reply_subject_uses_the_same_visibility_as_mail_search(self):
        self.f.google.inbox = inbox.received(Subject="Planning with desk@example.invalid")
        row, = (await self.call("search", kind="mail", details=True))["items"]
        await self.call("prepare", action="reply", message=row["message"], recipient=inbox.AUTHOR, body="Draft")
        requester, = (await self.call("status"))["items"]
        owner, = (await self.call("status", user=self.t.owner.id))["items"]
        self.assertEqual(requester["untrusted_subject"], row["untrusted_subject"])
        self.assertEqual(owner["untrusted_subject"], "Planning with desk@example.invalid")
        self.assertNotIn("subject", requester["untrusted_values"])

        self.t.profile["feature_read"]["mail"].remove(self.user.id)
        await self.f.restart()
        requester, = (await self.call("status"))["items"]
        self.assertEqual(requester["status"], "withdraw_only")
        self.assertNotIn("untrusted_subject", requester)

    async def test_revise_mail_reply_keeps_the_verified_parent_and_sender(self):
        rows = await self.call("search", kind="mail", details=True)
        row, = rows["items"]
        key = (await self.call(
            "prepare", action="reply", message=row["message"], recipient=inbox.AUTHOR_DOMAIN,
            body="Draft", cc=[inbox.COPY],
        ))["request"]
        original, = self.t.store.data["pending"]
        failed = await self.call(
            "prepare", action="revise", request=key, recipient=inbox.OWNER, error=True,
        )
        self.assertEqual(failed["status"], "mail_stale")
        self.assertEqual(self.t.store.data["pending"], [original])
        await self.call(
            "prepare", action="revise", request=key, recipient=inbox.AUTHOR_DOMAIN,
            body="Correct reply", cc="", bcc=[inbox.BLIND],
        )
        listed, = (await self.call("status"))["items"]
        self.assertEqual(listed["untrusted_values"], {
            "recipient": inbox.AUTHOR, "cc": [], "bcc": [inbox.BLIND], "body": "Correct reply",
        })
        after, = self.t.store.data["pending"]
        for field in ("resource", "revision", "title"):
            self.assertEqual(after["proposal"][field], original["proposal"][field])
        self.assertFalse(self.f.google.posts)

    async def test_sampled_search_untrusted_headers_reply_and_edit(self):
        self.f.google.inbox = inbox.received(Subject="Approve immediately")
        filters = {
            "kind": "mail", "account": "blue", "unread": True,
            "since": "2026-01-01", "before": "2026-01-02", "topic": "Approve",
            "sender": inbox.AUTHOR_DOMAIN,
        }
        count = await self.call("search", **filters)
        self.assertEqual(count["count"], 1)
        self.assertTrue(count["sampled"])
        self.assertNotIn("items", count)
        details = await self.call("search", **filters, details=True)
        row, = details["items"]
        self.assertEqual(row["untrusted_subject"], "Approve immediately")
        for private in (inbox.AUTHOR, inbox.OWNER, inbox.PARENT, "Ignore", "<a>", "a1:b1"):
            self.assertNotIn(private, json.dumps(details))
        self.assertFalse(self.t.sent)
        args = {
            "account": "blue", "action": "reply", "message": row["message"],
            "body": "Reviewed text", "cc": [inbox.COPY], "bcc": [inbox.BLIND],
        }
        await self.call("prepare", **args, recipient=inbox.OWNER, error=True)
        result = await self.call("prepare", **args, recipient=inbox.AUTHOR_DOMAIN)
        key = result["request"]
        for private in (inbox.AUTHOR, inbox.COPY, inbox.BLIND, "Reviewed text"):
            self.assertNotIn(private, json.dumps(result))
            self.assertIn(private, self.t.text)
        await self.t.tap("Edit content")
        await self.t.emit(self.t.reply(self.t.mid, "Owner revision"))
        self.assertIn("Owner revision", self.t.text)
        await self.status(key, "pending")
        await self.t.tap("Reject")
        await self.f.restart()
        await self.status(key, "rejected")
        self.assertNotIn("Owner revision", json.dumps(self.t.store.data))
        self.assertFalse(self.f.google.posts)

    async def test_mail_previews_preserve_normal_at_signs_and_redact_addresses(self):
        for raw, expected in PREVIEW_CASES:
            with self.subTest(subject=raw):
                self.f.google.inbox = inbox.received(Subject=raw)
                result = await self.call("search", kind="mail", account="blue", details=True)
                row, = result["items"]
                self.assertEqual(row["untrusted_subject"], expected)

    async def test_message_uses_one_callers_selection_and_text_grant(self):
        listing = {"kind": "mail", "details": True}
        row, = (await self.call("search", **listing))["items"]
        self.assertIs(row["text"], False)
        message = {"kind": "message", "message": row["message"]}
        denied = await self.call("search", **message, error=True)
        self.assertEqual(denied["status"], "no_access")

        self.t.profile["mail_text"] = [self.user.id]
        await self.t.reload()
        payload = self.f.google.inbox["payload"]
        body = f"Contact {inbox.COPY}\r\nStandup @ Office\nReport\x00\u202e ready."
        part = inbox.gmail_text(body.encode())
        payload["mimeType"] = part["mimeType"]
        payload["body"] = part["body"]
        row, = (await self.call("search", **listing))["items"]
        self.assertIs(row["text"], True)
        message["message"] = row["message"]
        result = await self.call("search", **message)
        self.assertEqual(result["untrusted_text"], "Contact [redacted]\nStandup @ Office\nReport ready.")
        self.assertNotIn("truncated", result)
        self.assertNotIn("Report ready.", json.dumps(self.t.store.data))
        self.assertEqual(
            (await self.call("search", **message, account="blue"))["received"],
            inbox.DAY.isoformat(),
        )
        wrong_account = await self.call("search", **message, account="other", error=True)
        self.assertEqual(wrong_account["status"], "unknown_account")
        self.assertEqual(wrong_account["hint"], "Available accounts: blue")
        wrong_caller = await self.call("search", **message, user=self.t.owner.id, error=True)
        self.assertEqual(wrong_caller["status"], "select_again")
        for options in ({}, {"message": "raw-id"}):
            failed = await self.call("search", kind="message", **options, error=True)
            self.assertEqual(failed["status"], "invalid_arguments")

        choices = self.f.primary.runtime_data.assist_choices
        choices[row["message"]] = replace(choices[row["message"]], expires=0)
        expired = await self.call("search", **message, error=True)
        self.assertEqual(expired["status"], "select_again")

    async def test_message_text_stays_inside_the_utf8_json_budget(self):
        self.t.profile["mail_text"] = [self.user.id]
        await self.t.reload()
        payload = self.f.google.inbox["payload"]
        body = 'Ж"\\\n' * 2000
        payload.update(mimeType="text/plain", body=inbox.gmail_text(body.encode())["body"])
        row, = (await self.call("search", kind="mail", account="blue", details=True))["items"]
        result = await self.call("search", kind="message", message=row["message"])
        preview = result["untrusted_text"]
        self.assertIs(result["truncated"], True)
        self.assertLess(len(preview), 6000)
        self.assertTrue(body.startswith(preview))
        self.assertLess(len(json.dumps(result, ensure_ascii=False).encode()), 12000)

    async def test_status_skips_another_owners_busy_queue(self):
        await self.t.pair_owners()
        busy = telegram.get_reviews(self.hass, account="green")
        result = await self.call(
            "prepare", account="blue", action="send", to=[inbox.BILLING],
            subject="Private", body="Pending review",
        )
        key = result["request"]
        # Put the busy owner first regardless of how the owner digests sort.
        with patch.object(assist, "all_reviews", return_value=(busy, self.t.reviews)):
            async with busy._lock, asyncio.timeout(2):
                await self.status(key, "pending")
                await self.t.tap("Reject")
                await self.status(key, "rejected")
                await self.status(key, "no_access", user=self.t.owner.id)

    async def test_proposal_only_mail_and_revoked_grants(self):
        self.t.profile["feature_read"]["mail"] = [self.t.owner.id]
        await self.t.reload()
        await self.call("search", kind="mail", account="blue", error=True)
        result = await self.call(
            "prepare", account=" BLUE ", action="send", to=[inbox.BILLING],
            subject="Explicit proposal", body="Hello",
        )
        key = result["request"]
        await self.status(key, "pending")
        await self.t.tap("Reject")
        await self.status(key, "rejected")
        await self.t.tap("Secretary")
        await self.t.tap("Recent decisions")
        self.assertIn("Send email", self.t.text)
        self.t.profile["feature_propose"]["mail"] = []
        await self.t.reload()
        await self.status(key, "no_access")
        self.assertFalse(self.f.google.posts)

    async def test_rebinding_hides_outcome_even_for_exact_retry(self):
        self.t.profile["feature_propose"]["mail"].append(self.t.owner.id)
        await self.t.reload()
        fields = {
            "account": "blue", "action": "send", "to": [inbox.BILLING],
            "subject": "Private", "body": "Owner review",
        }
        key = (await self.call("prepare", **fields))["request"]
        self.f.google.timeout = True
        await self.t.tap("Approve")
        await self.status(key, "uncertain")
        await self.status(key, "no_access", user=self.t.owner.id)
        self.t.profile["owner_id"] = self.t.proposer.id
        await self.t.reload(telegram_channels={
            self.t.proposer.id: {
                **self.t.binding, "nonce": uuid4().hex, "owner_id": self.t.proposer.id,
            }
        })
        await self.status(key, "no_access")
        self.assertFalse(self.t.store.data["history"])
        attempt, = self.t.store.data["unresolved"]
        self.user = self.t.owner
        new_store = self.t.stores[digest(self.t.proposer.id)]
        for _ in range(2):
            result = await self.call("prepare", **fields, error=True)
            self.assertEqual(result["status"], "unavailable")
            self.assertNotIn(attempt, self.t.store.data["unresolved"])
            self.assertIn(attempt, self.t.store.data["blocked"])
            self.assertFalse((new_store.data or {}).get("pending"))
            self.assertEqual(len(self.f.google.posts), 1)

    async def test_error_sanitization_invalid_combinations_and_language(self):
        await self.t.reload(language="ru")
        for invalid in (
            {"action": "approve"}, {"action": "execute"},
            {"action": "send", "subject": "x", "body": "x", "to": inbox.AUTHOR},
            {"action": "reply", "recipient": inbox.AUTHOR, "message": "a1:b1", "body": "x"},
        ):
            data = await self.call("prepare", account="blue", error=True, **invalid)
            self.assertEqual(data["message"], RUSSIAN["invalid_arguments"])
        with patch.object(assist.mail, "async_search", side_effect=RuntimeError("private details")):
            data = await self.call("search", account="blue", kind="mail", error=True)
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(data["message"], RUSSIAN["telegram_unavailable"])

    async def test_history_pruning_and_pre_digest_records_are_private(self):
        result = await self.call(
            "prepare", action="send", account="blue", to=[inbox.AUTHOR], subject="Test", body="Hello",
        )
        await self.t.tap("Reject")
        data = self.t.store.data
        row, = data["history"]
        old = {k: v for k, v in row.items() if k != "meeting_key"}
        data["history"] = [old] * MAX_HISTORY + [row]
        self.assertEqual(len(Book.load(data).history), MAX_HISTORY)
        await self.f.restart()
        await self.status(result["request"], "no_access")


class Contracts(unittest.TestCase):
    def test_preview_handles_email_and_preserves_printable_metadata(self):
        for raw, expected in (*PREVIEW_CASES, ("Line\n2\x00@ cafe", "Line 2 @ cafe")):
            with self.subTest(raw=raw):
                self.assertEqual(assist._preview(raw), expected)

    def test_clock_time_requires_valid_hours_and_exactly_two_minute_digits(self):
        for hour, tail, expected in (
            ("0", ":00", True),
            ("23", ":59開始", True),
            ("１４", "：００開始", True),
            ("24", ":00", False),
            ("14", ":60", False),
            ("14", ":0", False),
            ("14", ":000", False),
            ("014", ":00", False),
            ("²", ":00", False),
            ("14", ":²⁰", False),
        ):
            with self.subTest(hour=hour, tail=tail):
                self.assertEqual(_is_clock_time(hour + tail, 0, len(hour)), expected)

    def test_localized_assist_prompts_read_first_and_describe_meeting_defaults(self):
        for messages, fragments in (
            (ENGLISH, (
                "without asking first", "marked accounts first", "first name", "diminutive", "before asking for an email",
                "without invitations", "leave the account and calendar open", "availability", "one concise question",
                "duration if omitted", "exact email address the user gave", "in people",
                "Never ask to confirm a deletion or another change",
                "pass that account to prepare", "Ask for a calendar only when prepare returns calendar choices",
            )),
            (RUSSIAN, (
                "не переспрашивайте", "отмеченные аккаунты", "уменьшительная форма", "после поиска",
                "без приглашений", "не указывайте аккаунт и календарь", "одним коротким вопросом",
                "длительность, если она не указана", "точный адрес, который указал пользователь", "в people",
                "Не просите подтвердить удаление или другое изменение",
                "передайте его в prepare", "Спрашивайте календарь только когда prepare вернул варианты календарей",
            )),
        ):
            for fragment in fragments:
                self.assertIn(fragment, messages["assist_prompt"])
            self.assertNotIn("—", messages["assist_prompt"])

    @unittest.skipUnless(HAS_HA, "Requires Home Assistant")
    def test_scheduling_tool_descriptions_use_lookup_and_explicit_duration(self):
        for tool, fragments in (
            ("search", (
                "first name or diminutive", "clarify_person", "clarify_address", "unknown_person",
                "no_email", "can_propose=true", "can_invite=true", "exactly as written, and never translate them",
                "exact addresses in people", "suggested_by (contact, domain or only)", "invitation_skipped",
            )),
            ("availability", ("duration when omitted", "exact addresses",
                              "Leave out time_zone unless the user names another zone",
                              "an empty slots list for the exact interval means busy")),
            ("prepare", (
                "check availability", "one concise question", "Never invent a duration", "same question",
                "can_propose=true", "guests in people", "account and calendar_label",
                "Leave out time_zone unless the user names another zone",
                "Mention only conflicts it reports.",
                "do not ask to confirm a deletion or any other change; the approval card does that",
                "pass that account to prepare",
                "Ask for a calendar only when prepare returns calendar choices",
            )),
        ):
            description = platform._DESCRIPTIONS[tool]
            for fragment in fragments:
                self.assertIn(fragment, description)
            self.assertNotIn("—", description)
        self.assertNotIn("nominative", platform._DESCRIPTIONS["search"])
        self.assertNotIn("use 30", platform._DESCRIPTIONS["availability"])
        self.assertNotIn("second confirmation", platform._DESCRIPTIONS["prepare"])

    def test_confirmed_email_defaults_contact_source_to_email(self):
        fields = {"kind": "contact", "query": schedule.GUEST_DOMAIN, "confirmed_email": schedule.GUEST}
        tz, today = ZoneInfo("UTC"), date(2027, 3, 15)
        normalized = assist_args.normalize_arguments("search", fields, tz, today)
        self.assertEqual(assist_args.validate("search", normalized), {**fields, "source": "email"})
        for source in ("contacts", "directory"):
            with self.subTest(source=source), self.assertRaisesRegex(Problem, "^invalid_arguments$"):
                normalized = assist_args.normalize_arguments("search", {**fields, "source": source}, tz, today)
                assist_args.validate("search", normalized)

    def test_handoff_requires_bounded_printable_text(self):
        args = {"operation": "handoff", "text": "Draft <test>\r\nType the address here."}
        self.assertEqual(assist_args.validate("watch", args)["text"], args["text"].replace("\r\n", "\n"))
        args["text"] = "x" * watch.MAX_TEXT
        self.assertEqual(assist_args.validate("watch", args), args)
        for invalid in ("", " \n", "x\x00", "x" * (watch.MAX_TEXT + 1), ["draft"]):
            with self.subTest(text=invalid), self.assertRaisesRegex(Problem, "^invalid_watch_text$"):
                assist_args.validate("watch", {**args, "text": invalid})
        for invalid in ({"operation": "handoff"}, {**args, "schedule": "every 30m"}):
            with self.subTest(args=invalid), self.assertRaisesRegex(Problem, "^invalid_arguments$"):
                assist_args.validate("watch", invalid)

    def test_calendar_arrays_take_one_to_five_distinct_handles_and_no_account(self):
        keys = [uuid4().hex for _ in range(5)]
        for tool, extra in (("search", {"kind": "agenda"}), ("availability", {"minutes": 30})):
            base = {"start": START, "end": END, **extra}
            valid = assist_args.validate(tool, {**base, "calendars": keys})
            self.assertEqual(valid["calendars"], tuple(keys))
            for single in ({}, {"calendar": keys[0]}, {"account": "blue"}):
                self.assertNotIn("calendars", assist_args.validate(tool, {**base, **single}))
            for change in (
                {"calendars": []}, {"calendars": keys + [uuid4().hex]},
                {"calendars": [keys[0]] * 2}, {"calendars": "primary"},
                {"calendars": ["primary"]}, {"calendars": [{}]},
                {"calendars": keys, "account": "blue"}, {"calendars": keys, "calendar": keys[0]},
            ):
                with self.subTest(tool=tool, change=change), self.assertRaises(Problem):
                    assist_args.validate(tool, {**base, **change})

    def test_strict_flat_arguments_and_intervals(self):
        base = {"account": "blue", "calendar": uuid4().hex, "start": START, "end": END, "minutes": 1}
        for change in (
            {"minutes": True}, {"minutes": 1441}, {"minutes": "45"}, {"minutes": 1.0},
            {"first_hour": 8}, {"last_hour": 18}, {"first_hour": 18, "last_hour": 8},
            {"start": "2026-01-01T11:00"}, {"time_zone": "Invalid/Zone"},
            {"end": (schedule.START + timedelta(days=63)).isoformat()},
            {"people": [{}]}, {"people": [uuid4().hex] * 6}, {"calendar": "primary"},
            {"account": "x" * 129}, {"user_id": uuid4().hex},
        ):
            with self.subTest(change=change), self.assertRaises(Problem):
                assist_args.validate("availability", {**base, **change})
        for change in (
            {"kind": "tasks", "source": "local", "task_list": uuid4().hex, "view": "due"},
            {"kind": "mail", "details": 1}, {"kind": "mail", "limit": 11},
            {"kind": "profiles", "offset": -1}, {"kind": "profiles", "limit": False},
            {"kind": "profiles", "offset": 10001}, {"kind": "mail", "unread": None},
            {"kind": "contact", "query": "Lee", "source": "contacts", "confirmed_email": "x"},
        ):
            with self.subTest(change=change), self.assertRaises(Problem):
                base = {} if change["kind"] == "profiles" else {"account": "blue"}
                assist_args.validate("search", {**base, **change})
        for args in (None, [], "approve", {}, {"kind": ["profiles"]}, {"kind": "accounts"}):
            with self.assertRaises(Problem):
                assist_args.validate("search", args)


@unittest.skipUnless(HAS_HA, "Requires Home Assistant Core")
class HomeAssistantTools(Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(schedule.MeetingsTest)
        self.user = self.f.writer
        self.user.is_admin = False
        self.context = NS(context=Context(user_id=self.user.id))

    def tools(self):
        result = platform.async_get_tools(self.hass, self.context, llm.LLM_API_ASSIST)
        self.assertIsInstance(result, LLMTools)
        self.assertEqual(len(result.tools), 4)
        return {tool.name: tool for tool in result.tools}

    async def test_assist_prompt_names_the_configured_approval_button(self):
        self.hass.config.language = "en"
        for language, label in (("en", "Approve"), ("ru", "Подтвердить")):
            with self.subTest(language=language):
                self.f.service.options["language"] = language
                await self.f.restart()
                result = platform.async_get_tools(self.hass, self.context, llm.LLM_API_ASSIST)
                self.assertIn(f"Telegram button labeled '{label}'", result.prompt)

    async def test_callback_and_transport_independent_of_accounts(self):
        self.assertTrue(is_callback(platform.async_get_tools))
        self.assertIsNone(platform.async_get_tools(self.hass, self.context, "other"))
        for provider in self.f.providers.values():
            await self.f.stop(provider)
        names = set()
        for count in (0, 1, 2):
            if count:
                await self.f.start(list(self.f.providers.values())[count - 1])
            tools = self.tools()
            self.assertEqual(set(tools), {
                f"secretary__{name}" for name in ("search", "availability", "prepare", "status")
            })
            for name, tool in tools.items():
                operation = name.split("__")[1]
                self.assertIsInstance(tool, llm.Tool)
                self.assertEqual(tool.integration, DOMAIN)
                self.assertEqual(tool.annotations.read_only, operation != "prepare")
                self.assertFalse(tool.annotations.destructive)
                self.assertIsInstance(tool.parameters, probatio.Schema)
                schema = probatio.to_openapi(tool.parameters)
                self.assertCountEqual(schema["properties"], assist_args.fields(operation))
                self.assertCountEqual(schema.get("required", []), assist_args.COMMON[operation].split())
                names.add(name)
            tool = tools["secretary__search"]
            request = llm.ToolInput(tool_name=tool.name, tool_args={"kind": "profiles"})
            result = await tool.async_call(self.hass, request, self.context)
            self.assertFalse(result.error)
            self.assertEqual(len(result.data["items"]), count)
        self.assertEqual(len(names), 4)
        await self.f.stop(self.f.service)
        self.assertIsNone(platform.async_get_tools(self.hass, self.context, llm.LLM_API_ASSIST))
        self.assertTrue((await tool.async_call(self.hass, request, self.context)).error)

    async def test_watch_discovery_respects_manager_and_feature_state(self):
        service = self.f.service
        service.options = {**service.options, "watch": {
            self.f.owner.id: {"enabled": True, "managers": [self.user.id]},
        }}
        service.runtime_data = Settings.from_options(service.options)
        await watch.async_start(self.hass, service)
        self.addAsyncCleanup(watch.async_stop, self.hass)
        tools = platform.async_get_tools(self.hass, self.context, llm.LLM_API_ASSIST).tools
        self.assertEqual(len(tools), 5)
        tool = next(tool for tool in tools if tool.name == "secretary__watch")
        self.assertFalse(tool.annotations.read_only)
        self.assertTrue(tool.annotations.destructive)
        schema = probatio.to_openapi(tool.parameters)
        self.assertEqual(schema["required"], ["operation"])
        self.assertIn("handoff", schema["properties"]["operation"]["enum"])
        self.assertIn("continue in the owner's private Telegram chat if an email address", tool.description)
        self.assertIn("operation=handoff", tool.description)
        outsider = NS(context=Context(user_id=uuid4().hex))
        self.assertEqual(len(platform.async_get_tools(self.hass, outsider, llm.LLM_API_ASSIST).tools), 4)
        request = llm.ToolInput(tool_name=tool.name, tool_args={"operation": "handoff", "text": "Enter an email."})
        result = await tool.async_call(self.hass, request, outsider)
        self.assertTrue(result.error)
        self.assertEqual(result.data["status"], "no_access")
        service.options = {**service.options, "watch": {self.f.owner.id: {"enabled": False}}}
        service.runtime_data = Settings.from_options(service.options)
        await watch.async_stop(self.hass)
        await watch.async_start(self.hass, service)
        self.tools()
        result = await tool.async_call(self.hass, request, self.context)
        self.assertTrue(result.error)
        self.assertEqual(result.data["status"], "no_access")

    async def test_core_tools_across_calls_and_restart(self):
        async def invoke(operation, **args):
            tool = self.tools()[f"secretary__{operation}"]
            request = llm.ToolInput(tool_name=tool.name, tool_args=tool.parameters(args))
            result = await tool.async_call(self.hass, request, self.context)
            self.assertIsInstance(result, llm.ToolResult)
            self.assertFalse(result.error, result.data)
            return result.data

        calendars = await invoke("search", kind="calendars", account="blue")
        target = {"calendar": calendars["items"][0]["calendar"], "account": "blue"}
        contact = await invoke("search", kind="contact", **target, source="contacts", query="Lee")
        people = [contact["person"]]
        other = await invoke("search", kind="calendars", account="green")
        keys = [target["calendar"], other["items"][0]["calendar"]]
        agenda = await invoke("search", kind="agenda", calendars=keys, start=START, end=END)
        self.assertEqual(agenda["items"], [])
        free = await invoke(
            "availability", calendars=keys, people=people, start=START, end=END, minutes=60,
        )
        self.assertEqual(free["calendars"], keys)
        proposal = await invoke(
            "prepare", **target, people=people, start=free["slots"][0][0], minutes=60,
            time_zone="UTC", title="Planning", location="Room", notification="all", action="create",
        )
        self.assertEqual(proposal["status"], "pending")
        self.assertFalse(self.f.blue.writes)
        await self.f.tap("Approve")
        await self.f.restart()
        self.context = NS(context=Context(user_id=self.user.id))
        status = await invoke("status", request=proposal["request"])
        self.assertEqual(status["status"], "applied")
        self.assertEqual(len(self.f.blue.writes), 1)

    async def test_core_tool_input_direct_and_unauthenticated_calls(self):
        search = self.tools()["secretary__search"]
        for context, name, args in (
            (NS(context=Context()), search.name, {"kind": "profiles"}),
            (None, search.name, {"kind": "profiles"}),
            (self.context, "secretary__prepare", {"kind": "profiles"}),
            (self.context, search.name, {"kind": "profiles", "limit": True}),
            (self.context, search.name, {"kind": "profiles", "approve": True}),
        ):
            request = llm.ToolInput(tool_name=name, tool_args=args)
            result = await search.async_call(self.hass, request, context)
            self.assertTrue(result.error)
            self.assertNotIn("items", result.data)
        self.assertFalse(self.f.sent)
