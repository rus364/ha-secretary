"""The summary a script can ask for."""

import asyncio
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from custom_components.secretary import assist, briefing, calendars, mail, tasks
from custom_components.secretary.planner import Problem

if __package__:
    from . import test_llm as base, test_mail as inbox, test_meetings as schedule
else:
    import test_llm as base
    import test_mail as inbox
    import test_meetings as schedule


class Clock(datetime):
    """The day of the synthetic meeting."""

    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(schedule.START.timestamp(), tz)


class Briefing(base.Calls):
    async def read(self, **options):
        found = await briefing.async_briefing(self.hass, NS(user_id=self.user.id), **options)
        for private in ("@", '"event"', '"task"', '"message"', '"person"', '"calendars"'):
            self.assertNotIn(private, json.dumps(found))
        return found


class Agenda(Briefing):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(schedule.MeetingsTest)
        self.user = self.f.writer
        self.enterContext(patch.object(briefing, "datetime", Clock))

    async def test_events_of_the_day_without_handles(self):
        self.f.blue.existing()
        self.f.green.existing()
        self.f.green.row.update(summary="Dentist", visibility="private")
        self.f.green.row["organizer"] = {"email": "other@example.invalid"}
        found = await self.read(sections=["agenda"])
        self.assertEqual(set(found), {"date", "days", "agenda"})
        section = found["agenda"]
        self.assertEqual((section["status"], section["more"]), ("ok", False))
        self.assertIn({
            "start": base.START, "end": base.END, "all_day": False, "title": "Design",
            "accounts": ["blue"],
        }, section["items"])
        self.assertEqual({a for row in section["items"] for a in row["accounts"]}, {"blue", "green"})

    async def test_window_starts_at_local_midnight(self):
        self.hass.config.time_zone = "Asia/Kolkata"
        with patch.object(assist, "async_call", return_value=({"status": "partial"}, True)) as call:
            await self.read(sections=["agenda"], days=3)
        args = call.await_args.args[3]
        day = Clock.now(ZoneInfo("Asia/Kolkata")).date()
        self.assertEqual(args["start"], f"{day}T00:00:00+05:30")
        self.assertEqual(args["end"], f"{day + timedelta(days=3)}T00:00:00+05:30")

    async def test_failures_stay_inside_their_section(self):
        self.f.blue.existing()
        original = calendars.async_agenda

        async def outage(hass, user, refs, *args, **kwargs):
            if refs[0].account == "green":
                raise Problem("unavailable")
            return await original(hass, user, refs, *args, **kwargs)

        with patch.object(calendars, "async_agenda", side_effect=outage):
            found = await self.read()
        self.assertEqual(found["agenda"]["not_checked"], {"green": "unavailable"})
        self.assertEqual(len(found["agenda"]["items"]), 1)
        self.assertEqual(found["tasks"], {"status": "no_access"})
        self.assertEqual(found["mail"], {"status": "no_access"})

        async def stall(hass, context, tool, args, **options):
            if args["kind"] == "mail":
                await asyncio.sleep(60)
            return {"status": "no_access"}, True

        with patch.object(briefing, "_SECONDS", 0.05), patch.object(assist, "async_call", stall):
            found = await self.read()
        self.assertEqual(found["mail"], {"status": "unavailable"})
        self.assertEqual(found["agenda"], {"status": "no_access"})

    async def test_a_stalled_account_leaves_the_rest_of_its_section(self):
        self.f.blue.existing()
        original = calendars.async_agenda

        async def stall(hass, user, refs, *args, **kwargs):
            if refs[0].account == "green":
                await asyncio.sleep(60)
            return await original(hass, user, refs, *args, **kwargs)

        self.assertLess(briefing._SOURCE_SECONDS, briefing._SECONDS)
        with (
            patch.object(calendars, "async_agenda", side_effect=stall),
            patch.object(briefing, "_SOURCE_SECONDS", 0.3),
        ):
            section = (await self.read(sections=["agenda"]))["agenda"]
        self.assertEqual(section["not_checked"], {"green": "unavailable"})
        self.assertEqual(len(section["items"]), 1)

    async def test_a_section_is_withdrawn_if_access_ends_before_the_answer(self):
        self.f.blue.existing()
        original = assist.async_call
        readers = self.f.service.options["accounts"]["blue"]["feature_read"]["calendars"]

        async def revoke(hass, context, tool, args, **options):
            result = await original(hass, context, tool, args, **options)
            if args["kind"] == "mail":
                await asyncio.sleep(0.3)
                readers.remove(self.user.id)
                await self.f.restart()
            return result

        with patch.object(assist, "async_call", revoke):
            found = await self.read()
        self.assertEqual(found["agenda"], {"status": "unavailable"})

    async def test_a_disabled_user_gets_nothing_that_was_read_before(self):
        self.f.blue.existing()
        original = assist.async_call

        async def disable(hass, context, tool, args, **options):
            result = await original(hass, context, tool, args, **options)
            if args["kind"] == "mail":
                await asyncio.sleep(0.2)
                self.user.is_active = False
            return result

        with patch.object(assist, "async_call", disable):
            found = await self.read()
        self.assertEqual({found[name]["status"] for name in briefing.SECTIONS}, {"no_access"})

    async def test_addresses_as_nicknames_are_masked_but_differ(self):
        taken = assist._preview("lee@example.com") + " 1"
        names = {
            "lee@example.com": "blue", "pat@example.com": "green", "Home": "red", taken: "pink",
        }
        with patch.object(assist, "_account_aliases", return_value=names):
            label = briefing._labels(self.hass)
        shown = [label(name) for name in names]
        self.assertEqual(len(set(shown)), 4)
        self.assertEqual(shown[2], "Home")
        self.assertNotIn("@", "".join(shown))

    async def test_only_the_callers_grants_count(self):
        self.f.blue.existing()
        for user in ("", None, "someone"):
            found = await briefing.async_briefing(self.hass, NS(user_id=user))
            self.assertEqual({found[name]["status"] for name in briefing.SECTIONS}, {"no_access"})


class Tasks(Briefing):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(base.todo.TaskTest)
        self.user = self.f.writer
        for profile in self.f.service.options["accounts"].values():
            profile["feature_read"]["tasks"].append(self.user.id)
        await self.f.restart()

    async def test_due_and_overdue_tasks(self):
        class Day(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2027, 3, 15, 8, tzinfo=tz)

        rows = [
            NS(title=title, done=done, scheduled=scheduled, deadline=deadline,
               due=deadline or scheduled, notes="", assigned=False, id=title, revision="r")
            for title, deadline, scheduled, done in (
                ("Late", "2027-03-01", "2027-03-20", False), ("Now", "", "2027-03-15", False),
                ("Next", "2027-03-16", "", False), ("Someday", "", "", False),
                ("Done", "2027-03-01", "", True),
            )
        ]

        async def items(adapter, user, target):
            return rows if target.source == "local" else []

        with patch.object(briefing, "datetime", Day), patch.object(tasks.TaskAdapter, "items", items):
            one = (await self.read(sections=["tasks"]))["tasks"]
            two = (await self.read(sections=["tasks"], days=2))["tasks"]
        self.assertEqual(
            [(row["title"], row["due"], row["overdue"]) for row in one["items"]],
            [("Late", "2027-03-01", True), ("Now", "2027-03-15", False)],
        )
        self.assertFalse(one["more"])
        self.assertEqual([row["title"] for row in two["items"]], ["Late", "Now", "Next"])

    async def test_a_stalled_list_leaves_the_tasks_of_the_others(self):
        lists = tasks.TaskAdapter.lists

        async def slow(adapter, user, source):
            if source == "google":
                # Most of the time goes to finding the lists.
                await asyncio.sleep(0.2)
            return await lists(adapter, user, source)

        async def items(adapter, user, target):
            if adapter.name == "two":
                await asyncio.sleep(60)
            return [NS(
                title="Bread", done=False, scheduled="2026-03-01", deadline="", due="2026-03-01",
                notes="", assigned=False, id="t", revision="r",
            )]

        with (
            patch.object(tasks.TaskAdapter, "lists", slow),
            patch.object(tasks.TaskAdapter, "items", items),
            patch.object(briefing, "_SOURCE_SECONDS", 1.5), patch.object(briefing, "_SECONDS", 2),
        ):
            section = (await self.read(sections=["tasks"]))["tasks"]
        self.assertEqual(section["status"], "ok")
        self.assertTrue(section["items"])
        self.assertIn("one", {row["account"] for row in section["items"]})
        self.assertEqual(section["not_checked"], {"two": "unavailable"})

    async def test_lists_that_were_not_searched_are_reported(self):
        with patch.object(assist, "async_call", return_value=({"items": [], "more": True}, False)):
            self.assertTrue((await self.read(sections=["tasks"]))["tasks"]["more"])

    async def test_live_shape(self):
        found = (await self.read(sections=["tasks"], days=7))["tasks"]
        self.assertEqual(found["status"], "ok")
        for row in found["items"]:
            self.assertEqual(set(row), {"title", "due", "overdue", "list", "account"})


class Mail(Briefing):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(inbox.MailTest)
        self.user = self.f.t.proposer
        await self.f.grant_read()

    async def test_yesterday_is_counted_in_utc_like_every_mail_search(self):
        class Night(datetime):
            @classmethod
            def now(cls, tz=None):
                # Wednesday, 02:00 in Kolkata, is still Tuesday in UTC.
                return datetime(2027, 3, 17, 2, tzinfo=ZoneInfo("Asia/Kolkata")).astimezone(tz)

        self.hass.config.time_zone = "Asia/Kolkata"
        with (
            patch.object(briefing, "datetime", Night),
            patch.object(assist, "async_call", return_value=({"status": "partial"}, True)) as call,
        ):
            await self.read(sections=["mail"])
        self.assertEqual(call.await_args.args[3]["since"], "2027-03-15")

    async def test_recent_unread_mail(self):
        class Day(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 1, 1, 12, tzinfo=UTC).astimezone(tz)

        search = mail.async_search
        with (
            patch.object(briefing, "datetime", Day),
            patch.object(mail, "async_search", side_effect=search) as call,
        ):
            found = (await self.read(sections=["mail"]))["mail"]
        query = call.await_args.kwargs
        self.assertTrue(query["unread"])
        self.assertEqual(found["status"], "ok")
        self.assertEqual(found["unread"], {"blue": 1})
        self.assertEqual(len(found["items"]), 1)
        for row in found["items"]:
            self.assertEqual(set(row), {"sender", "subject", "received", "account"})


@unittest.skipUnless(find_spec("homeassistant"), "requires Home Assistant")
class Action(unittest.IsolatedAsyncioTestCase):
    async def test_registration_validation_and_refusal(self):
        import probatio as vol
        from homeassistant.core import SupportsResponse
        from homeassistant.exceptions import ServiceValidationError

        hass = Mock()
        hass.config.language = "en"
        hass.config_entries.async_entries.return_value = []
        briefing.async_register(hass)
        (domain, name, handler), options = hass.services.async_register.call_args
        self.assertEqual((domain, name), ("secretary", "briefing"))
        self.assertIs(options["supports_response"], SupportsResponse.ONLY)
        schema = options["schema"]
        self.assertEqual(schema({}), {"days": 1, "sections": list(briefing.SECTIONS)})
        self.assertEqual(schema({"days": 2, "sections": "mail"}), {"days": 2, "sections": ["mail"]})
        for bad in ({"days": 0}, {"days": 8}, {"sections": ["contacts"]}, {"user": "x"}):
            with self.subTest(bad=bad), self.assertRaises(vol.Invalid):
                schema(bad)
        with patch.object(briefing, "async_briefing", return_value={"days": 1}) as read:
            context = NS(user_id="someone")
            self.assertEqual(await handler(NS(context=context, data=schema({}))), {"days": 1})
            read.assert_awaited_once_with(hass, context, days=1, sections=list(briefing.SECTIONS))
            with self.assertRaises(ServiceValidationError) as refused:
                await handler(NS(context=NS(user_id=None), data=schema({})))
            self.assertIn("automation trigger", str(refused.exception))
            # The language chosen in Secretary wins over the one of Home Assistant.
            service = NS(runtime_data=NS(language="ru"))
            with (
                patch.object(assist, "current_service", return_value=service),
                self.assertRaises(ServiceValidationError) as refused,
            ):
                await handler(NS(context=NS(user_id=None), data=schema({})))
        self.assertIn("Секретарю", str(refused.exception))


if __name__ == "__main__":
    unittest.main()
