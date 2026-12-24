"""Requests without a selection, as voice agents send them."""

import asyncio
from datetime import date, timedelta
import json
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from custom_components.secretary import accounts, assist, assist_args, calendars, mail, people
from custom_components.secretary.planner import Problem

if __package__:
    from . import test_llm as base, test_mail as inbox, test_meetings as schedule
else:
    import test_llm as base
    import test_mail as inbox
    import test_meetings as schedule

START, END = base.START, base.END
SPAN = {"start": START, "end": END}
WEEK = {"start": START, "end": (schedule.START + timedelta(days=7)).isoformat()}


def refreshed(entry):
    """Replace the entry data like HA does after an hourly token refresh."""
    entry.data = {**entry.data, "token": {**entry.data["token"], "expires_at": 1}}


class Scheduling(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(schedule.MeetingsTest)
        self.user = self.f.writer

    def profile(self, name):
        return self.f.service.options["accounts"][name]

    async def agenda(self, **changes):
        return await self.call("search", **{"kind": "agenda", **SPAN, **changes})

    async def test_agenda_covers_every_account_and_merges_copies(self):
        self.f.blue.existing()
        self.f.green.existing()
        self.f.blue.row.update(iCalUID="shared", sequence=1)
        self.f.green.row.update(ical_uid="shared", sequence=2)
        self.f.green.more = [
            dict(self.f.green.row, event_id="other", ical_uid="other", summary="Dentist"),
        ]
        rows = (await self.agenda())["items"]
        found = {row["untrusted_title"]: row for row in rows}
        self.assertEqual(found["Design"]["accounts"], ["blue", "green"])
        self.assertEqual(found["Dentist"]["accounts"], ["green"])
        self.assertIn("event", found["Dentist"])
        self.assertNotIn("calendars", found["Dentist"])
        for private in (schedule.HOST, schedule.GUEST, "shared"):
            self.assertNotIn(private, json.dumps(rows))
        named = (await self.agenda(account="blue"))["items"]
        self.assertEqual([row["accounts"] for row in named], [["blue"]])

    async def test_missing_accounts_are_named_and_the_rest_is_answered(self):
        self.f.blue.existing()
        original = calendars.async_agenda

        async def outage(hass, user, refs, *args, **kwargs):
            if any(ref.account == "green" for ref in refs):
                raise Problem("unavailable")
            return await original(hass, user, refs, *args, **kwargs)

        with patch.object(calendars, "async_agenda", side_effect=outage):
            found = await self.agenda()
            free = await self.call("availability", **SPAN, minutes=30)
        self.assertEqual(found["not_checked"], {"green": "unavailable"})
        self.assertEqual(found["items"][0]["untrusted_title"], "Design")
        self.assertEqual(free["slots"], [])

        runtime = self.f.providers["green"].runtime_data
        for status in accounts.RENEW:
            with self.subTest(status=status), patch.object(runtime, "status", status):
                for found in (
                    await self.agenda(),
                    await self.call("availability", **SPAN, minutes=30),
                    await self.call("search", kind="calendars"),
                ):
                    self.assertEqual(found["not_checked"], {"green": "no_access"})

    async def test_every_account_failing_is_an_error(self):
        with patch.object(calendars, "async_agenda", side_effect=Problem("unavailable")):
            failed = await self.call("search", kind="agenda", **SPAN, error=True)
        self.assertEqual(failed["status"], "unavailable")

    async def test_reads_stay_inside_the_callers_grants(self):
        self.f.blue.existing()
        self.f.green.existing()
        self.profile("green")["feature_read"]["calendars"] = [self.f.owner.id]
        await self.f.restart()
        rows = await self.agenda()
        self.assertEqual({a for row in rows["items"] for a in row["accounts"]}, {"blue"})
        self.assertNotIn("green", json.dumps(rows))
        self.assertNotIn("green", json.dumps(await self.call("search", kind="calendars")))
        self.profile("blue")["feature_read"]["calendars"] = [self.f.owner.id]
        await self.f.restart()
        for tool, args in (("search", {"kind": "agenda"}), ("availability", {"minutes": 30})):
            denied = await self.call(tool, **SPAN, **args, error=True)
            self.assertEqual(denied["status"], "no_access")

    async def test_grant_lost_during_a_wide_read_discards_the_answer(self):
        self.f.blue.existing()
        original = calendars.async_agenda

        async def revoke(*args, **kwargs):
            result = await original(*args, **kwargs)
            if not kwargs.get("refresh", True):
                self.f.providers["blue"].runtime_data.status = "reauth_required"
            return result

        with patch.object(calendars, "async_agenda", side_effect=revoke):
            failed = await self.call("search", kind="agenda", **SPAN, error=True)
        self.assertEqual(failed["status"], "no_access")

    async def test_availability_covers_every_account(self):
        free = await self.call("availability", **SPAN, minutes=30)
        self.assertEqual((free["slots"], free["accounts"]), ([[START, END]], ["blue", "green"]))
        self.f.green.existing()
        busy = await self.call("availability", **SPAN, minutes=30)
        self.assertEqual(busy["slots"], [])
        blue = await self.call("availability", **SPAN, minutes=30, account="blue")
        self.assertEqual((blue["slots"], blue["accounts"]), ([[START, END]], ["blue"]))

    async def test_colleague_needs_only_a_name(self):
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual((found["email"], found["account"]), (schedule.GUEST, "blue"))
        free = await self.call(
            "availability", **SPAN, minutes=30, people=[found["person"]],
        )
        self.assertEqual(free["slots"], [[START, END]])
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])
        pending = await self.call(
            "prepare", action="create", title="Review", start=START, minutes=30,
            people=[found["person"]],
        )
        self.assertEqual(pending["status"], "pending")
        self.assertIn(schedule.GUEST, self.f.sent[-1]["message"])
        self.assertFalse(self.f.blue.writes)

    async def test_unknown_name_offers_similar_people_only(self):
        unknown = await self.call("search", kind="contact", query="Leslie")
        self.assertEqual(
            (unknown["status"], unknown["suggestions"]), ("unknown_person", ["Leslie Reed"]),
        )
        self.assertNotIn(schedule.GUEST, json.dumps(unknown))
        self.assertNotIn("person", unknown)
        self.f.blue.contacts = []
        nobody = await self.call("search", kind="contact", query="Nobody")
        self.assertEqual(set(nobody), {"status", "message"})
        literal = await self.call(
            "search", kind="contact", query="someone@example.invalid", error=True,
        )
        self.assertEqual(literal["status"], "clarify_address")

    async def test_event_handle_carries_its_account_calendar_and_scope(self):
        for backend in (self.f.blue, self.f.green):
            for recurring in (False, True):
                with self.subTest(account=backend.ref.account, recurring=recurring):
                    backend.original = ""
                    backend.existing(recurring=recurring)
                    row, = (await self.agenda())["items"]
                    pending = await self.call("prepare", action="cancel", event=row["event"])
                    self.assertEqual(pending["status"], "pending")
                    await self.f.tap("Reject")
                    other = "green" if backend.google else "blue"
                    wrong = await self.call(
                        "prepare", action="cancel", event=row["event"], account=other, error=True,
                    )
                    self.assertEqual(wrong["status"], "select_again")
                    backend.row = None
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_new_event_asks_only_when_several_targets_fit(self):
        fields = {"action": "create", "title": "Dentist", "start": START, "minutes": 30}
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        self.assertEqual([c["account"] for c in choice["choices"]], ["blue", "green"])
        self.assertFalse(self.f.sent)
        for account in ("blue", "green"):
            named = await self.call("prepare", **fields, account=account)
            self.assertEqual(named["status"], "pending")
            await self.f.tap("Reject")
        self.profile("green")["feature_propose"]["calendars"] = []
        await self.f.restart()
        self.assertEqual((await self.call("prepare", **fields))["status"], "pending")
        await self.f.tap("Reject")
        denied = await self.call("prepare", **fields, account="green", error=True)
        self.assertEqual(denied["status"], "no_access")

    async def test_several_calendars_need_a_choice_or_the_configured_default(self):
        self.profile("blue")["calendars"].append("team@example.invalid")
        await self.f.restart()
        fields = {
            "action": "create", "title": "Dentist", "start": START, "minutes": 30, "account": "blue",
        }
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_calendar")
        self.assertEqual([c["position"] for c in choice["choices"]], [1, 2])
        self.assertNotIn("@", json.dumps(choice))
        self.profile("blue")["default_calendar"] = schedule.HOST
        await self.f.restart()
        self.assertEqual((await self.call("prepare", **fields))["status"], "pending")

    async def test_only_own_ordinary_yandex_events_are_not_secret(self):
        for backend, level, relation, shown in (
            (self.f.blue, "private", None, False),
            (self.f.blue, "confidential", None, False),
            (self.f.green, "PRIVATE", "ORGANIZER", True),
            (self.f.green, "PRIVATE", "ATTENDEE", True),
            (self.f.green, "PRIVATE", "NONE", False),
            (self.f.green, "CONFIDENTIAL", "ORGANIZER", False),
            (self.f.green, "CONFIDENTIAL", "NONE", False),
        ):
            with self.subTest(account=backend.ref.account, level=level, relation=relation):
                backend.existing()
                if backend.google:
                    backend.row["visibility"] = level
                else:
                    backend.row.update(rules={"visibility": level}, relation_type=relation)
                row, = (await self.agenda(account=backend.ref.account))["items"]
                self.assertEqual("untrusted_title" in row, shown)
                self.assertEqual("event" in row, shown)
                self.assertEqual("Design" in json.dumps(row), shown)

    async def test_token_refresh_between_queued_reads_is_not_a_lost_grant(self):
        self.f.blue.existing()
        self.f.green.existing()
        entry = self.f.providers["blue"]
        original = accounts.async_read_access

        async def rotate(*args, **kwargs):
            refreshed(entry)
            return await original(*args, **kwargs)

        with patch.object(accounts, "async_read_access", side_effect=rotate):
            for found in await asyncio.gather(*(self.agenda() for _ in range(4))):
                self.assertNotIn("not_checked", found)
                self.assertEqual(
                    {a for row in found["items"] for a in row["accounts"]}, {"blue", "green"},
                )

    def test_same_grant_accepts_only_a_new_token(self):
        data = self.f.providers["blue"].data
        token = data["token"]
        self.assertTrue(accounts.same_grant(data, {**data, "token": {**token, "access_token": "x"}}))
        self.assertTrue(accounts.same_grant(data, {
            **data, "token": {**token, "scope": " ".join(reversed(token["scope"].split()))},
        }))
        for change in (
            {"binding": "x"}, {"operations": []}, {"profile": "x"}, {"token": None}, {"token": {}},
            {"token": {**token, "scope": token["scope"].split()[0]}},
        ):
            with self.subTest(change=change):
                self.assertFalse(accounts.same_grant(data, {**data, **change}))


class TaskCalls(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(base.todo.TaskTest)
        self.user = self.f.writer
        for profile in self.f.service.options["accounts"].values():
            profile["feature_read"]["tasks"].append(self.user.id)
        await self.f.restart()

    async def test_tasks_and_lists_cover_every_account_and_source(self):
        found = await self.call("search", kind="tasks", limit=10)
        self.assertEqual({row["account"] for row in found["items"]}, {"one", "two"})
        self.assertIn("Second account", [row["untrusted_title"] for row in found["items"]])
        lists = await self.call("search", kind="lists")
        self.assertEqual(
            {(row["account"], row["source"]) for row in lists["items"]},
            {("one", "google"), ("two", "google"), ("home", "local")},
        )
        due = await self.call("search", kind="tasks", view="overdue")
        self.assertEqual(due["status"], "ok")
        paged = await self.call("search", kind="tasks", offset=5, error=True)
        self.assertIn("task_list", paged["hint"])

    async def test_missing_task_account_is_named(self):
        runtime = self.f.providers["two"].runtime_data
        with patch.object(runtime, "status", "reauth_required"):
            found = await self.call("search", kind="tasks", limit=10)
        self.assertEqual(found["not_checked"], {"two": "no_access"})
        self.assertEqual({row["account"] for row in found["items"]}, {"one"})

    async def test_task_handle_is_enough_and_contradictions_are_refused(self):
        found = await self.call("search", kind="tasks", account="one")
        task = found["items"][0]["task"]
        pending = await self.call("prepare", action="complete_task", task=task)
        self.assertEqual(pending["status"], "pending")
        await self.f.tap("Reject")
        for change in ({"account": "two"}, {"source": "local"}):
            wrong = await self.call(
                "prepare", action="complete_task", task=task, **change, error=True,
            )
            self.assertEqual(wrong["status"], "select_again")
        self.assertFalse(self.f.google.writes)

    async def test_new_task_uses_the_only_or_the_default_list(self):
        fields = {"action": "create_task", "title": "Buy milk"}
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        local = await self.call("prepare", **fields, account="home")
        self.assertEqual(local["status"], "pending")
        await self.f.tap("Reject")
        choice = await self.call("prepare", **fields, account="one")
        self.assertEqual(choice["status"], "choose_list")
        self.assertEqual(len(choice["choices"]), 2)
        value = self.f.providers["one"].runtime_data.assist_choices[
            choice["choices"][1]["task_list"]
        ].value
        self.f.service.options["accounts"]["one"]["default_task_list"] = value.list_id
        await self.f.restart()
        chosen = await self.call("prepare", **fields, account="one")
        self.assertEqual(chosen["status"], "pending")


class MailCalls(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(inbox.MailTest)
        await self.f.grant_read()
        self.t = self.f.t
        self.user = self.t.proposer
        await self.f.connect("red")

    async def test_mail_counts_per_account_and_names_senders_without_addresses(self):
        self.f.google.inbox = inbox.received(From="Pat Lee <pat@example.invalid>")
        found = await self.call("search", kind="mail", details=True)
        self.assertEqual((found["count"], found["counts"]), (2, {"blue": 1, "red": 1}))
        self.assertEqual({row["account"] for row in found["items"]}, {"blue", "red"})
        self.assertEqual({row["untrusted_sender"] for row in found["items"]}, {"Pat Lee"})
        self.assertNotIn("pat@", json.dumps(found))
        self.f.google.inbox = inbox.received(From="pat@example.invalid")
        found = await self.call("search", kind="mail", details=True, account="blue")
        self.assertEqual(found["items"][0]["untrusted_sender"], "example.invalid")

    async def test_failed_mailbox_is_named(self):
        original = mail.async_search

        async def outage(hass, name, *args, **kwargs):
            if name == "red":
                raise RuntimeError("private details")
            return await original(hass, name, *args, **kwargs)

        with patch.object(assist.mail, "async_search", side_effect=outage):
            found = await self.call("search", kind="mail")
        self.assertEqual((found["count"], found["not_checked"]), (1, {"red": "unavailable"}))
        self.assertNotIn("private", json.dumps(found))

    async def test_account_lost_while_a_slower_one_is_read_discards_the_answer(self):
        original = mail.async_search
        first = asyncio.Event()

        async def slow(hass, name, *args, **kwargs):
            if name == "red":
                await first.wait()
                # Let the finished account pass its own check before it is lost.
                for _ in range(20):
                    await asyncio.sleep(0)
                self.f.primary.runtime_data.status = "reauth_required"
                return await original(hass, name, *args, **kwargs)
            result = await original(hass, name, *args, **kwargs)
            first.set()
            return result

        with patch.object(assist.mail, "async_search", side_effect=slow):
            failed = await self.call("search", kind="mail", error=True)
        self.assertEqual(failed["status"], "no_access")

    async def test_new_mail_asks_for_the_sender_account_and_reply_does_not(self):
        fields = {"action": "send", "to": [inbox.BILLING], "subject": "Hi", "body": "Hello"}
        self.assertEqual((await self.call("prepare", **fields))["status"], "choose_account")
        found = await self.call("search", kind="mail", details=True, account="blue")
        pending = await self.call(
            "prepare", action="reply", message=found["items"][0]["message"],
            recipient=inbox.AUTHOR, body="Thanks",
        )
        self.assertEqual(pending["status"], "pending")
        self.assertFalse(self.f.google.posts)


class Arguments(unittest.TestCase):
    ZONE = ZoneInfo("Europe/Berlin")

    def normal(self, tool, **args):
        return assist_args.normalize_arguments(tool, args, self.ZONE, date(2027, 3, 10))

    def test_blank_and_paging_fields_are_dropped(self):
        found = self.normal(
            "search", kind="mail", account="", sender=None, limit=50, offset=0, unread=False,
        )
        self.assertEqual(found, {"kind": "mail", "limit": 10, "unread": False})
        self.assertEqual(self.normal("search", kind="calendars", limit=10)["limit"], 3)
        self.assertEqual(
            self.normal("prepare", action="edit_task", task="x", notes="", title=" "),
            {"action": "edit_task", "task": "x", "notes": ""},
        )
        for args in (
            {"kind": "contact", "query": "Lee", "topic": "x"}, {"kind": "agenda", "approve": True},
        ):
            with self.assertRaises(Problem):
                assist_args.validate("search", self.normal("search", **args))

    def test_local_dates_and_times_get_the_home_zone(self):
        for start, end, expected in (
            ("2027-03-15", "2027-03-16", ("2027-03-15T00:00:00+01:00", "2027-03-16T00:00:00+01:00")),
            ("2027-03-28", "2027-03-28", ("2027-03-28T00:00:00+01:00", "2027-03-29T00:00:00+02:00")),
            ("2027-03-15T09:00", "2027-03-15T10:00Z", ("2027-03-15T09:00:00+01:00", "2027-03-15T10:00Z")),
        ):
            with self.subTest(start=start):
                found = self.normal("search", kind="agenda", start=start, end=end)
                self.assertEqual((found["start"], found["end"]), expected)
                assist_args.validate("search", found)
        found = self.normal(
            "search", kind="agenda", start="2027-03-15T09:00", end="2027-03-15T10:00",
            time_zone="Asia/Tokyo",
        )
        self.assertEqual(found["start"], "2027-03-15T09:00:00+09:00")
        self.assertNotIn("time_zone", found)
        self.assertEqual(self.normal("search", kind="tasks", view="due")["on"], "2027-03-10")

    def test_hints_name_fields_and_never_values(self):
        for tool, args, hint in (
            ("search", {"kind": "agenda"}, "Missing: end, start"),
            ("search", {"kind": "mail", "query": "secret"}, "Not used here: query"),
            ("search", {"kind": "mail", "secret": 1}, "Not used here: unknown field"),
            ("search", {"kind": "tasks", "view": "secret"}, "Invalid value: view"),
            ("prepare", {"action": "edit_task", "task": "0" * 32}, "Missing: title, notes"),
        ):
            with self.subTest(args=args), self.assertRaises(assist_args.InvalidArguments) as caught:
                assist_args.validate(tool, args)
            self.assertTrue(caught.exception.hint.startswith(hint), caught.exception.hint)
            self.assertNotIn("secret", caught.exception.hint)

    def test_similar_names_share_a_whole_word_and_stay_few(self):
        book = [("Pat Lee",), ("Pat Reed", "Patty"), ("Lee Wong",)]
        self.assertEqual(people._similar("pat reed", book), ("Pat Reed",))
        self.assertEqual(people._similar("Pat", book), ("Pat Lee", "Pat Reed"))
        self.assertEqual(people._similar("Pa", book), ())
        self.assertEqual(people._similar("Pat", [(f"Pat {n}",) for n in "ABCDEF"]), ())


if __name__ == "__main__":
    unittest.main()
