"""Verify private notebook storage, scheduling and Assist authorization."""

import asyncio
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from custom_components.secretary import assist, schedule, telegram, watch
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import digest
from custom_components.secretary.settings import Settings


def paired_options(*owners):
    return {
        "telegram_bot": {"token": "synthetic", "bot_id": 1, "username": "demo_bot"},
        "telegram_channels": {
            owner: {"owner_id": owner, "chat_id": index + 1, "nonce": "pairing"}
            for index, owner in enumerate(owners)
        },
    }


class ScheduleTest(unittest.TestCase):
    def test_interval_and_local_moment_across_clock_change(self):
        home = ZoneInfo("America/New_York")
        after = datetime(2027, 3, 14, 6, 45, tzinfo=UTC)
        self.assertEqual(schedule.parse(" Every 0030 Minutes "), "every 30m")
        self.assertEqual(schedule.upcoming("every 30m", after, home), after + timedelta(minutes=30))
        local = schedule.parse("2027-03-14 02:30")
        self.assertEqual(local, "2027-03-14T02:30")
        future = datetime(2027, 3, 14, 7, 30, tzinfo=UTC)
        self.assertEqual(schedule.upcoming(local, after, home), future)
        self.assertIsNone(schedule.upcoming(local, future, home))
        local = "2027-11-07T01:30"
        first = datetime(2027, 11, 7, 5, 30, tzinfo=UTC)
        self.assertEqual(schedule.upcoming(local, first - timedelta(minutes=15), home), first)
        self.assertIsNone(schedule.upcoming(local, first + timedelta(minutes=30), home))

    def test_invalid_intervals_and_moments_have_hints(self):
        for text in ("every 14m", "every 32 days", "every 9999999999d", "2027-02-30T18:00",
                     "2027-03-15T18:00Z", "every\n2h", "every morning"):
            with self.subTest(text=text), self.assertRaisesRegex(Problem, "^invalid_schedule$") as err:
                schedule.parse(text)
            self.assertTrue(err.exception.hint)

    def test_schedule_words_use_interface_language_and_keep_other_crons(self):
        english = {
            "every 15m": "every 15 minutes",
            "every 1h": "every hour",
            "every 2h": "every 2 hours",
            "every 5h": "every 5 hours",
            "every 2d": "every 2 days",
            "2027-03-15T18:00": "15 March 2027, 18:00",
            "30 8 * * *": "every day at 8:30",
            "0 9 * * 1-5": "on weekdays at 9:00",
            "0 9 * * 1,3": "on Mondays and Wednesdays at 9:00",
            "0 9 * * 1,3,5": "on Mondays, Wednesdays and Fridays at 9:00",
            "0 9 * * 0": "on Sundays at 9:00",
            "0 8 * * MON-FRI": "on weekdays at 8:00",
            "0 9 * * 1-3": "on Mondays, Tuesdays and Wednesdays at 9:00",
            "0 9 * * SAT,SUN": "on Saturdays and Sundays at 9:00",
            "0 9 * * 0-6": "every day at 9:00",
        }
        russian = {
            "every 15m": "каждые 15 минут",
            "every 30m": "каждые 30 минут",
            "every 1h": "каждый час",
            "every 2h": "каждые 2 часа",
            "every 5h": "каждые 5 часов",
            "every 1d": "каждый день",
            "every 2d": "каждые 2 дня",
            "every 5d": "каждые 5 дней",
            "every 21m": "раз в 21 минуту",
            "every 31d": "раз в 31 день",
            "2027-03-15T18:00": "15 марта 2027, 18:00",
            "30 8 * * *": "каждый день в 8:30",
            "0 9 * * 1-5": "по будням в 9:00",
            "0 9 * * 1,3": "по понедельникам и средам в 9:00",
            "0 9 * * 1,3,5": "по понедельникам, средам и пятницам в 9:00",
            "0 9 * * 0": "по воскресеньям в 9:00",
            "0 8 * * MON-FRI": "по будням в 8:00",
        }
        for spec, words in english.items():
            with self.subTest(language="en", spec=spec):
                self.assertEqual(schedule.describe(spec, "en", "ru"), words)
        for spec, words in russian.items():
            with self.subTest(language="ru", spec=spec):
                self.assertEqual(schedule.describe(spec, "ru", "en"), words)
        self.assertEqual(
            schedule.describe("0 9 * * 1-5", "follow", "ru-RU"), "по будням в 9:00"
        )
        self.assertEqual(
            schedule.describe("0 9 * * 1-5", "follow", "en-US"), "on weekdays at 9:00"
        )
        for spec in (
            "*/5 * * * *", "0,30 8 * * *", "0 9 * * 5-1", "0 9 * * MON#1",
            "0 9 1 * *", "0 9 * * */2", "0 9 * * L",
        ):
            with self.subTest(spec=spec):
                self.assertEqual(schedule.describe(spec, "en", "en"), spec)
                self.assertEqual(schedule.describe(spec, "ru", "ru"), spec)

    @unittest.skipUnless(find_spec("cronsim"), "Requires cronsim")
    def test_cron_minimum_gap_and_clock_changes(self):
        home = ZoneInfo("America/New_York")
        canonical = schedule.parse("0 8 * * mon-FRI")
        self.assertEqual(canonical, "0 8 * * MON-FRI")
        overnight = datetime(2027, 3, 14, 6, 59, tzinfo=UTC)
        self.assertEqual(schedule.upcoming("30 2 * * *", overnight, home), overnight + timedelta(minutes=1))
        repeats = datetime(2027, 11, 7, 6, tzinfo=UTC)
        self.assertEqual(schedule.upcoming("30 1 * * *", repeats, home), repeats + timedelta(days=1, minutes=30))
        compressed = schedule.parse("5,50 2,3 * * *")
        first = schedule.upcoming(compressed, overnight, home)
        self.assertEqual(first, overnight + timedelta(minutes=1))
        self.assertEqual(schedule.upcoming(compressed, first, home), first + timedelta(minutes=50))
        for text in ("*/5 * * * *", "0,59 * * * *", "0 0 8 * * *", "0 3 31 FEB *", "0 3 LW FEB */7"):
            with self.subTest(text=text), self.assertRaisesRegex(Problem, "^invalid_schedule$"):
                schedule.parse(text)

    @unittest.skipUnless(find_spec("cronsim"), "Requires cronsim")
    def test_cron_minimum_gap_across_matching_dates(self):
        for text in ("0,55 0,23 1,8,15,22,28 * *", "0,55 0,23 1,L DEC,JAN *"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(Problem, "^invalid_schedule$") as err:
                    schedule.parse(text)
                self.assertIn("15 minutes", err.exception.hint)
        for text in ("0,15 0,23 1,8,15,22,28 * *", "0,45 0,23 * * *", "0,55 0,23 * * MON", "0 8 * * *"):
            with self.subTest(text=text):
                self.assertEqual(schedule.parse(text), text)


class NotebookTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.directory = Path(folder, ".storage")
        self.directory.mkdir()
        self.users = {
            uid: NS(id=uid, is_active=True, system_generated=False)
            for uid in ("owner", "friend", "manager", "stranger")
        }
        options = paired_options("owner", "friend")
        options["watch"] = {"owner": {"enabled": True, "managers": ["manager"]}, "friend": {}}
        self.entry = NS(entry_id="demo", unique_id=DOMAIN, options=options, state=NS(value="loaded"))
        self.hass = NS(
            data={}, config=NS(time_zone="Europe/Istanbul", language="en", path=lambda name: str(Path(folder, name))),
            config_entries=NS(
                async_entries=lambda domain: [self.entry],
                async_get_entry=lambda eid: self.entry if eid == self.entry.entry_id else None,
            ),
            auth=NS(async_get_users=AsyncMock(side_effect=lambda: list(self.users.values())),
                    async_get_user=AsyncMock(side_effect=self.users.get)),
            async_add_executor_job=asyncio.to_thread,
        )
        self._real_store = watch._store
        self.enterContext(patch.object(watch, "_store", side_effect=self.fake_store))
        await self.restart()

    def fake_store(self, hass, key):
        path = self.directory / key

        async def load():
            await asyncio.sleep(0)
            return json.loads(path.read_text()) if path.exists() else None

        async def save(data):
            await asyncio.sleep(0)
            path.write_text(json.dumps(data))

        async def remove():
            path.unlink(missing_ok=True)

        return NS(async_load=load, async_save=save, async_remove=remove)

    async def restart(self):
        await watch.async_stop(self.hass)
        self.entry.runtime_data = Settings.from_options(self.entry.options)
        await watch.async_start(self.hass, self.entry)
        self.runtime = watch.get_runtime(self.hass)
        self.book = self.runtime.notebook("owner") if self.runtime.paired("owner") else None

    async def test_parallel_edits_round_trip_and_undo_latest_only(self):
        changes = await asyncio.gather(*(
            self.book.async_edit("add", text=title, schedule="every 30m")
            for title in ("Check the workshop", "Check the garden")
        ))
        before = await self.book.async_read()
        self.assertEqual(len(before["tasks"]), 3)
        self.assertEqual({task["text"] for task in before["tasks"][1:]}, {"Check the workshop", "Check the garden"})
        for task in before["tasks"]:
            self.assertRegex(task["id"], r"^[0-9a-f]{32}$")
            self.assertEqual(datetime.fromisoformat(task["next_run"]).tzinfo, UTC)
        await self.book.async_update_checks(lambda state, tasks: state.update(checks=1) or {})
        await self.restart()
        self.assertEqual((await self.book.async_read())["tasks"], before["tasks"])
        with self.assertRaisesRegex(Problem, "^watch_no_undo$"):
            await self.book.async_edit("undo", change_id=changes[0]["change_id"])
        await self.book.async_edit("undo", change_id=changes[1]["change_id"])
        await self.book.async_edit("undo")
        remaining = await self.book.async_read()
        self.assertEqual(remaining["tasks"], before["tasks"][:1])
        self.assertEqual(remaining["state"]["checks"], 1)
        with self.assertRaisesRegex(Problem, "^watch_no_undo$"):
            await self.book.async_edit("undo")

    async def test_text_only_edit_preserves_the_next_interval_run(self):
        added = await self.book.async_edit("add", text="Check the garden", schedule="every 30m")
        task_id = added["task"]["id"]
        next_run = datetime(2027, 3, 15, 12, tzinfo=UTC)
        await self.book.async_update_checks(lambda state, tasks: {task_id: next_run})

        changed = await self.book.async_edit(
            "change", task=task_id, text="Check the workshop", schedule="Every 30 Minutes", paused=False,
        )
        self.assertEqual(changed["task"]["text"], "Check the workshop")
        self.assertEqual(changed["task"]["next_run"], next_run.isoformat())
        self.assertEqual((await self.book.async_read())["tasks"][1], changed["task"])

    async def test_undo_wishes_preserves_a_completed_one_shot(self):
        await self.book.async_edit("set_wishes", wishes="Check the garden")
        added = await self.book.async_edit("add", text="Check the workshop", schedule="2099-03-15T18:00")
        task = added["task"]
        self.assertIsNotNone(task["next_run"])
        change = await self.book.async_edit("set_wishes", wishes="Check the porch")
        await self.book.async_update_checks(lambda state, tasks: {task["id"]: None})

        await self.book.async_edit("undo", change_id=change["change_id"])
        restored = await self.book.async_read()
        self.assertEqual(restored["wishes"], "Check the garden")
        self.assertEqual(restored["tasks"][1], {**task, "next_run": None, "completed": True})

    async def test_pause_resume_distinguishes_pending_and_completed_moments(self):
        task = (await self.book.async_edit(
            "add", text="Check the workshop", schedule="2027-03-15T18:00", paused=True, notify=False,
        ))["task"]
        key = task["id"]
        resumed = await self.book.async_edit("change", task=key, paused=False, notify=False)
        self.assertIsNotNone(resumed["task"]["next_run"])
        await self.book.async_update_checks(lambda state, tasks: {key: None})
        await self.book.async_edit("change", task=key, paused=True, notify=False)
        await self.restart()
        resumed = await self.book.async_edit("change", task=key, paused=False, notify=False)
        self.assertIsNone(resumed["task"]["next_run"])
        self.assertTrue(resumed["task"]["completed"])
        unchanged = await self.book.async_edit("change", task=key, schedule="2027-03-15 18:00", notify=False)
        self.assertEqual(unchanged["task"], resumed["task"])
        self.assertIsNone(unchanged["change_id"])
        rescheduled = await self.book.async_edit("change", task=key, schedule="2027-03-15T19:00", notify=False)
        self.assertEqual(rescheduled["task"]["next_run"], "2027-03-15T16:00:00+00:00")
        self.assertFalse(rescheduled["task"]["completed"])

    async def test_legacy_null_one_time_run_distinguishes_paused_and_completed_tasks(self):
        await self.book.async_read()
        path = self.directory / self.book.key
        data = json.loads(path.read_text())
        for key, paused in (("pending", True), ("finished", False)):
            data["tasks"].append({
                "id": key, "text": "Check the workshop", "schedule": "2000-01-01T12:00",
                "paused": paused, "builtin": False, "next_run": None,
            })
        path.write_text(json.dumps(data))

        await self.restart()
        tasks = {task["id"]: task for task in (await self.book.async_read())["tasks"]}
        self.assertFalse(tasks["pending"]["completed"])
        self.assertTrue(tasks["finished"]["completed"])
        pending = (await self.book.async_edit("change", task="pending", paused=False, notify=False))["task"]
        due = schedule.moment(tasks["pending"]["schedule"], self.runtime.runner.zone)
        self.assertEqual(pending["next_run"], due.isoformat())
        for paused in (True, False):
            finished = (await self.book.async_edit("change", task="finished", paused=paused, notify=False))["task"]
            self.assertIsNone(finished["next_run"])
            self.assertTrue(finished["completed"])

    async def test_notice_capacity_preserves_edits_that_can_become_undoable(self):
        original = await self.book.async_edit("set_wishes", wishes="Original preference.")
        for index in range(11):
            await self.book.async_edit("set_wishes", wishes=f"New preference {index}.")
            await self.book.async_edit("undo")
        data = await self.book.async_read()
        self.assertEqual(data["change_id"], original["change_id"])
        pending = data["state"]["pending_notices"]
        self.assertEqual(len(pending), 10)
        self.assertIn(original["change_id"], {notice["change_id"] for notice in pending})

    async def test_limits_pause_and_protection_of_builtin(self):
        with self.assertRaisesRegex(Problem, "^invalid_wishes$"):
            await self.book.async_edit("set_wishes", wishes="a" * 4001)
        with self.assertRaisesRegex(Problem, "^invalid_wishes$"):
            await self.book.async_edit("set_wishes", wishes="bad\x00text")
        with self.assertRaisesRegex(Problem, "^invalid_watch_text$"):
            await self.book.async_edit("add", text="a" * 501, schedule="every 30m")
        with self.assertRaisesRegex(Problem, "^watch_builtin_task$"):
            await self.book.async_edit("remove", task=watch.BUILTIN_TASK)
        with self.assertRaisesRegex(Problem, "^watch_builtin_task$"):
            await self.book.async_edit("change", task=watch.BUILTIN_TASK, text="Other check")
        for paused in (True, False):
            change = await self.book.async_edit("change", task=watch.BUILTIN_TASK, paused=paused)
            self.assertEqual(change["task"]["next_run"] is None, paused)
        for _ in range(watch.MAX_TASKS - 1):
            await self.book.async_edit("add", text="Weekly check", schedule="every 7d")
        with self.assertRaisesRegex(Problem, "^watch_task_limit$"):
            await self.book.async_edit("add", text="One too many", schedule="every 7d")

    async def test_assist_authorizes_before_validation_and_returns_the_whole_notebook(self):
        async def call(user, **args):
            return await assist.async_call(self.hass, NS(user_id=user), "watch", args)

        for caller in ("stranger", "friend", None):
            for args in ({"operation": "list"}, {"operation": {"untrusted": True}}):
                result, error = await call(caller, **args)
                self.assertTrue(error)
                self.assertEqual(result["status"], "no_access")
                self.assertEqual(set(result), {"status", "message"})
        wishes = "🙂" * watch.MAX_WISHES
        self.assertFalse((await call("manager", operation="set_wishes", wishes=wishes))[1])
        self.assertEqual((await call("owner", operation="list"))[0]["wishes"], wishes)
        self.assertFalse((await call("owner", operation="set_wishes", wishes=""))[1])
        self.assertEqual((await call("manager", operation="list"))[0]["wishes"], "")
        _, error = await call("manager", operation="change", task=watch.BUILTIN_TASK)
        self.assertTrue(error)
        self.users["manager"].is_active = False
        self.assertEqual((await call("manager", operation="list"))[0]["status"], "no_access")

    async def test_handoff_requires_assist_dispatch_and_a_reply_capable_channel(self):
        chat = self.runtime.runner.chat
        send = AsyncMock(return_value=None)
        edit = AsyncMock()
        text = "Draft <address> & details."
        with patch.object(self.runtime.runner, "channel", return_value=NS(send=send)):
            result, error = await assist.async_call(
                self.hass, NS(user_id="owner"), "watch", {"operation": "handoff", "text": text},
                watch_edit=edit,
            )
            self.assertTrue(error)
            self.assertEqual(result["status"], "no_access")
            edit.assert_not_awaited()
            with self.assertRaisesRegex(Problem, "^no_access$"):
                await chat.handoff("owner", text, caller="stranger")
            self.users["manager"].is_active = False
            with self.assertRaisesRegex(Problem, "^no_access$"):
                await chat.handoff("owner", text, caller="manager")
            with self.assertRaisesRegex(Problem, "^no_access$"):
                await chat.handoff("friend", text, caller="friend")
            with self.assertRaisesRegex(Problem, "^unavailable$"):
                await chat.handoff("owner", text, caller="owner")
            send.assert_not_awaited()
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await chat.handoff("owner", text, caller="owner")
        self.assertFalse(chat.turns)

    async def test_handoff_header_uses_integration_language(self):
        self.entry.options = {**self.entry.options, "language": "ru"}
        await self.restart()
        send = AsyncMock(return_value=1)
        chat = self.runtime.runner.chat
        with (
            patch.object(telegram, "get_reviews", return_value=NS()),
            patch.object(self.runtime.runner, "channel", return_value=NS(send=send)),
        ):
            await chat.handoff("owner", "Draft <address> & details.", caller="manager")
        self.assertEqual(send.await_args.args[0].text, "Продолжим в Telegram:\nDraft &lt;address&gt; &amp; details.")

    async def test_off_preserves_store_and_removed_pair_or_user_cleans_up(self):
        await self.book.async_edit("set_wishes", wishes="Check the garden\r\nWeekly")
        self.entry.options = {**self.entry.options, "watch": {"owner": {}, "friend": {}}}
        orphan = self.directory / f"secretary.watch.older.{digest('owner')}"
        orphan.write_text("{}")
        await self.restart()
        self.assertFalse(orphan.exists())
        self.assertIsNone(self.runtime.owner_for("owner"))
        self.assertEqual((await self.book.async_read())["wishes"], "Check the garden\nWeekly")
        friend = self.runtime.notebook("friend")
        await friend.async_read()
        await self.runtime.user_removed(NS(data={"user_id": "friend"}))
        self.assertTrue((self.directory / friend.key).exists())
        del self.users["friend"]
        await self.runtime.user_removed(NS(data={"user_id": "friend"}))
        self.assertFalse((self.directory / friend.key).exists())
        book = self.book
        settings = {**self.entry.options["telegram_channels"]}
        del settings["owner"]
        self.entry.options = {**self.entry.options, "telegram_channels": settings}
        await self.restart()
        self.assertFalse((self.directory / book.key).exists())
        with self.assertRaisesRegex(Problem, "^no_access$"):
            await book.async_read()

    async def test_old_store_and_unknown_last_check_are_ignored(self):
        await self.book.async_read()
        path = self.directory / self.book.key
        data = json.loads(path.read_text())
        data["state"]["last_check"] = {
            "at": datetime(2027, 3, 12, 8, tzinfo=UTC).isoformat(),
            "outcome": watch.OUTCOME_NOTHING_NEW,
        }
        path.write_text(json.dumps(data))
        await self.restart()
        self.assertEqual(
            (await self.book.async_read())["state"]["last_check"],
            {"at": "2027-03-12T08:00:00+00:00", "outcome": "nothing_new"},
        )
        for outcome in ("unknown", ["failed"]):
            data["state"]["last_check"] = {"at": "2027-03-12T08:00:00+00:00", "outcome": outcome}
            path.write_text(json.dumps(data))
            await self.restart()
            self.assertNotIn("last_check", (await self.book.async_read())["state"])
        del data["state"]["last_check"]
        data["wishes"] = "Old wishes"
        path.write_text(json.dumps(data))
        await self.restart()
        restored = await self.book.async_read()
        self.assertNotIn("last_check", restored["state"])
        self.assertEqual(restored["wishes"], "Old wishes")

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_core_store_private_file_restart_and_removal(self):
        from homeassistant.core import HomeAssistant

        hass = HomeAssistant(str(self.directory.parent))
        hass.config.time_zone = "Europe/Istanbul"
        hass.config_entries, hass.auth = self.hass.config_entries, self.hass.auth
        with patch.object(watch, "_store", wraps=self._real_store):
            await watch.async_start(hass, self.entry)
            book = watch.get_runtime(hass).notebook("owner")
            await book.async_edit("add", text="Check the garden", schedule="0 8 * * *")
            expected = await book.async_read()
            path = self.directory / book.key
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            await watch.async_stop(hass)
            await watch.async_start(hass, self.entry)
            self.assertEqual(await watch.get_runtime(hass).notebook("owner").async_read(), expected)
            await watch.async_stop(hass)
            await watch.async_remove(hass, self.entry.entry_id)
            self.assertFalse(path.exists())
