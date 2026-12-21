"""Exercise the real listeners and service lifecycle with synthetic HA boundaries."""

import asyncio
from dataclasses import replace
import json
import re
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary import (
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
    review,
    telegram,
)
from custom_components.secretary.approvals import (
    LIFETIME,
    MAX_HISTORY,
    SECTIONS,
    Handler,
    Outcome,
    Proposal,
)
from custom_components.secretary.planner import Problem
from custom_components.secretary.telegram_ui import COMMAND, DECIDE, PREFIX, VIEW


class MemoryStore:
    """Round trip through JSON, including tuple to list conversion."""

    data = None
    drop = False

    async def async_load(self):
        return json.loads(json.dumps(self.data))

    async def async_save(self, data):
        if not self.drop:
            self.data = json.loads(json.dumps(data))

    async def async_remove(self):
        self.data = None


def user():
    return NS(id=uuid4().hex, is_active=True, system_generated=False)


def private_chat():
    return NS(
        subentry_type="allowed_chat_ids", data={"chat_id": (uuid4().int >> 80) + 1}
    )


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.proposer = user(), user()
        self.first, self.selected = uuid4().hex, uuid4().hex
        self.listeners = {}
        self.unload = []
        self.sent = {}
        self.answered = []
        self.writes = []
        self.calls = []
        self.store = MemoryStore()
        self.enterContext(patch.object(telegram, "_store", return_value=self.store))
        self.enterContext(
            patch.object(telegram, "_schedule_expiry", return_value=lambda: None)
        )
        self.bot = NS(
            domain="telegram_bot",
            state=NS(value="loaded"),
            entry_id=uuid4().hex,
            subentries={self.first: private_chat(), self.selected: private_chat()},
            add_update_listener=self.watch,
        )
        self.chat = self.bot.subentries[self.selected].data["chat_id"]
        self.other = self.bot.subentries[self.first].data["chat_id"]
        self.binding = {
            "owner_id": self.owner.id,
            "bot_entry_id": self.bot.entry_id,
            "chat_subentry_id": self.selected,
        }
        self.profile = {
            "provider": "google",
            "features": ["calendars", "mail", "tasks"],
            "calendars": ["team"],
            "read_users": [self.owner.id],
            "propose_users": [self.proposer.id],
        }
        self.entry = NS(
            entry_id=uuid4().hex,
            options={"accounts": {"blue": self.profile}, "telegram": self.binding},
            async_on_unload=self.unload.append,
        )
        entries = {e.entry_id: e for e in (self.bot, self.entry)}
        self.hass = NS(
            data={},
            config=NS(language="en"),
            config_entries=NS(async_get_entry=entries.get),
            auth=NS(
                async_get_users=AsyncMock(return_value=[self.owner, self.proposer])
            ),
            bus=NS(async_listen=self.listen),
            services=NS(async_call=self.service),
        )
        self.proposal = Proposal(
            account="blue",
            provider="google",
            feature="calendars",
            action="create invitation",
            source="organizer@example.invalid",
            destination="team",
            content="Discuss <b>budget</b> & costs\nApprove:/forged",
            revision="v1",
            title="Planning",
            attendees=("guest@example.invalid",),
            start="2026-06-09T09:00:00+00:00",
            end="2026-06-09T09:45:00+00:00",
            time_zone="Etc/UTC",
            conflicts=("Room occupied",),
        )
        self.refresh = AsyncMock(side_effect=lambda p: p)
        self.execute = AsyncMock(side_effect=self.write)
        self.check = AsyncMock(return_value=Outcome.UNKNOWN)
        self.browse = AsyncMock(side_effect=lambda section, cal: f"<{section}>")
        self.handler = Handler(self.refresh, self.execute, self.check, self.browse)
        self.unregister = {
            f: telegram.register_handler(self.hass, "blue", f, self.handler)
            for f in self.profile["features"]
        }
        await self.start()

    def listen(self, event, callback):
        self.assertNotIn(event, self.listeners)
        self.listeners[event] = callback
        return lambda: self.listeners.pop(event)

    def watch(self, callback):
        self.bot_updated = callback
        return lambda: None

    async def start(self):
        self.assertTrue(await async_setup_entry(self.hass, self.entry))
        self.reviews = telegram.get_reviews(self.hass)

    async def stop(self):
        self.assertTrue(await async_unload_entry(self.hass, self.entry))
        while self.unload:
            self.unload.pop()()
        self.assertFalse(self.listeners)

    async def reload(self, **updates):
        self.entry.options = {**self.entry.options, **updates}
        await self.stop()
        await self.start()

    async def service(self, domain, name, data, *, blocking, return_response=False):
        self.calls.append((domain, name, data, blocking, return_response))
        if name == "answer_callback_query":
            self.answered.append(data)
            return
        if name != "send_message":
            raise AssertionError(name)
        mid = len(self.sent) + 1
        self.sent[mid] = data
        return {"chats": [{"chat_id": self.chat, "message_id": mid}]}

    async def write(self, key, proposal):
        saved = await self.store.async_load()
        self.writes.append((key, proposal, saved))
        await asyncio.sleep(0)
        return Outcome.APPLIED

    async def propose(self, proposal=None):
        return await self.reviews.propose(self.proposer.id, proposal or self.proposal)

    def event(self, name, **data):
        return NS(
            event_type=name,
            data={
                "bot": {"config_entry_id": self.bot.entry_id},
                "user_id": self.chat,
                "chat_id": self.chat,
                **data,
            },
            origin=NS(value="LOCAL"),
            context=NS(user_id=None, parent_id=None),
        )

    def callback(self, value, mid=None, **data):
        return self.event(
            "telegram_callback",
            id=uuid4().hex,
            data=value,
            message={
                "message_id": self.mid if mid is None else mid,
                "chat": {"id": self.chat, "type": "private"},
            },
            **data,
        )

    async def emit(self, event):
        await self.listeners[event.event_type](event)

    @property
    def mid(self):
        return len(self.sent)

    @property
    def text(self):
        return self.sent[self.mid]["message"]

    def buttons(self, mid=None):
        return dict(
            row.split(":", 1)
            for row in self.sent[mid or self.mid]["inline_keyboard"]
        )

    def tap(self, label, mid=None):
        return self.emit(self.callback(self.buttons(mid)[label], mid))

    async def open_request(self, key):
        await self.emit(self.event("telegram_command", command=COMMAND))
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertIn(VIEW + key, self.buttons().values())
        await self.emit(self.callback(VIEW + key))

    async def test_exact_private_delivery_and_one_durable_write(self):
        key = await self.propose()
        self.assertFalse(self.writes)
        self.assertEqual(self.mid, 1)
        domain, name, data, blocking, response = self.calls[0]
        self.assertEqual((domain, name), ("telegram_bot", "send_message"))
        self.assertTrue(blocking and response)
        self.assertEqual(data["config_entry_id"], self.bot.entry_id)
        self.assertEqual(data["chat_id"], self.chat)
        self.assertNotEqual(data["chat_id"], self.other)
        self.assertEqual(data["parse_mode"], "html")
        for value in (
            "blue", "google", "team", "organizer@example.invalid",
            "guest@example.invalid", "create invitation", "Planning",
            self.proposal.start, self.proposal.end, "Etc/UTC", "Room occupied",
            "&lt;b&gt;budget&lt;/b&gt; &amp; costs", "v1",
        ):
            self.assertIn(value, self.text)
        self.assertNotIn("<b>", self.text)
        for value in self.buttons().values():
            self.assertLessEqual(len(value.encode()), 64)
            self.assertNotIn("forged", value)
        approve = self.buttons()["Approve"]
        event = self.callback(approve)
        await asyncio.gather(self.emit(event), self.emit(self.callback(approve)))
        await self.emit(event)
        self.assertEqual(self.execute.await_count, 1)
        self.assertEqual(len(self.writes), 1)
        request_id, proposal, saved = self.writes[0]
        self.assertEqual((request_id, proposal), (key, self.proposal))
        self.assertTrue(saved["pending"][0]["uncertain"])
        self.assertEqual(self.store.data["pending"], [])
        self.assertNotIn(self.proposal.content, str(self.store.data))
        await self.reload()
        await self.emit(event)
        await self.emit(self.callback(PREFIX + "recent"))
        self.assertIn("Completed", self.text)
        self.assertEqual(len(self.writes), 1)

    async def test_forged_and_mismatched_callbacks_have_zero_writes(self):
        await self.propose()
        data = self.buttons()["Approve"]
        remote, manual, automated = [self.callback(data) for _ in range(3)]
        remote.origin.value = "REMOTE"
        manual.context.user_id = self.owner.id
        automated.context.parent_id = uuid4().hex
        group = self.callback(data)
        group.data["message"]["chat"]["type"] = "group"
        wrong_message_chat = self.callback(data)
        wrong_message_chat.data["message"]["chat"]["id"] = self.other
        missing = self.callback(data)
        del missing.data["id"]
        for event in (
            manual, remote, automated, group, wrong_message_chat, missing,
            self.callback(data, bot={"config_entry_id": uuid4().hex}),
            self.callback(data, user_id=self.other),
            self.callback(data, user_id=self.other, chat_id=self.other),
            self.callback(data, chat_id=-self.chat),
            self.callback(data, mid=self.mid + 1),
            self.callback(DECIDE + uuid4().hex),
            self.event("telegram_command", command=data),
            self.event("telegram_text", text=data),
        ):
            await self.emit(event)
        self.assertEqual(self.execute.await_count, 0)
        self.assertEqual(self.mid, 1)
        self.owner.is_active = False
        await self.tap("Approve")
        self.assertFalse(self.writes)
        self.owner.is_active = True
        self.proposer.is_active = False
        await self.tap("Approve")
        self.assertFalse(self.writes)

    async def test_defer_restart_new_message_and_reject(self):
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        await self.tap("Decide later")
        self.assertIn("Pending requests", self.text)
        self.assertIn(VIEW + key, self.buttons().values())
        await self.emit(old)
        await self.emit(self.callback(VIEW + key))
        second = self.callback(self.buttons()["Approve"])
        await self.reload()
        await self.emit(second)
        await self.open_request(key)
        third = self.callback(self.buttons()["Approve"])
        await self.open_request(key)
        await self.emit(third)
        await self.tap("Reject")
        self.assertFalse(self.writes)
        self.assertEqual(self.store.data["pending"], [])
        self.assertEqual(self.store.data["history"][0]["status"], "rejected")

    async def test_expiry_and_bounded_history(self):
        with patch.object(review, "_now", return_value=100):
            await self.propose()
            approve = self.callback(self.buttons()["Approve"])
        with patch.object(review, "_now", return_value=100 + LIFETIME):
            await self.reload()
            await self.emit(approve)
            self.assertEqual(self.store.data["history"][0]["status"], "expired")
            for i in range(MAX_HISTORY + 1):
                await self.propose(replace(self.proposal, action=f"proposal {i}"))
                await self.tap("Reject")
        history = self.store.data["history"]
        self.assertEqual(len(history), MAX_HISTORY)
        self.assertEqual(history[-1]["action"], "proposal 1")
        self.assertFalse(self.writes)

    async def test_edit_and_conflict_or_revision_change_need_fresh_decisions(self):
        key = await self.propose()
        original = self.callback(self.buttons()["Approve"])
        await self.tap("Edit content")
        code = re.search(r"<code>(sec-[^<]+)</code>", self.text)[1]
        content = "Revised <description>\nSecond line"
        await self.emit(self.event("telegram_text", text=code + " " + content))
        self.assertIn("Revised &lt;description&gt;", self.text)
        self.assertIn("Second line", self.text)
        edited = self.callback(self.buttons()["Approve"])
        await self.emit(self.event("telegram_text", text=code + " overwritten"))
        await self.emit(original)
        self.refresh.side_effect = lambda p: replace(p, conflicts=("New conflict",))
        await self.emit(edited)
        self.assertIn("New conflict", self.text)
        await self.emit(edited)
        self.refresh.side_effect = lambda p: replace(p, revision="v2")
        await self.tap("Approve")
        self.assertIn("v2", self.text)
        self.assertFalse(self.writes)
        await self.tap("Approve")
        self.assertEqual(len(self.writes), 1)
        expected = replace(
            self.proposal, conflicts=("New conflict",), revision="v2", content=content
        )
        self.assertEqual(self.writes[0][:2], (key, expected))

    async def test_missing_checks_executor_and_oversized_text(self):
        with self.assertRaises(ValueError):
            replace(self.proposal, conflicts=None)
        with self.assertRaises(Problem):
            await self.propose(replace(self.proposal, content="x" * 5000))
        with self.assertRaises(Problem):
            await self.propose(replace(self.proposal, destination="unlisted"))
        with self.assertRaises(Problem):
            await self.reviews.propose(self.owner.id, self.proposal)
        self.assertEqual(self.mid, 0)
        key = await self.propose()
        self.refresh.side_effect = lambda p: None
        await self.tap("Approve")
        await self.open_request(key)
        self.unregister["calendars"]()
        await self.tap("Approve")
        self.assertFalse(self.writes)
        with self.assertRaises(Problem):
            await self.propose()

    async def test_config_change_while_refreshing_and_revocation(self):
        key = await self.propose()
        revoked = {"blue": {**self.profile, "propose_users": []}}

        async def revoke(proposal):
            self.entry.options = {**self.entry.options, "accounts": revoked}
            return proposal

        self.refresh.side_effect = revoke
        await self.tap("Approve")
        await self.reload()
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertNotIn(VIEW + key, self.buttons().values())
        await self.emit(self.callback(VIEW + key))
        self.assertNotIn("Approve", self.buttons())
        self.assertFalse(self.writes)

    async def test_bot_change_and_disconnect_discard_old_queue_and_callbacks(self):
        await self.propose()
        original = self.callback(self.buttons()["Approve"])
        self.bot.state.value = "not_loaded"
        await self.emit(original)
        self.bot.state.value = "loaded"
        self.bot.subentries[self.selected] = private_chat()
        await self.emit(original)
        await self.bot_updated(self.hass, self.bot)
        self.assertFalse(self.store.data["pending"])
        self.bot.subentries[self.selected].data["chat_id"] = self.chat
        await self.reload()
        await self.propose()
        previous = self.callback(self.buttons()["Approve"])
        other_binding = {**self.binding, "chat_subentry_id": self.first}
        await self.reload(telegram=other_binding)
        self.chat = self.other
        await self.emit(previous)
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertIn("Nothing here", self.text)
        await self.propose()
        stale_listener = self.listeners["telegram_callback"]
        stale = self.callback(self.buttons()["Approve"])
        await self.reload(telegram=None)
        self.assertIsNone(self.reviews)
        self.assertIsNone(self.store.data)
        await stale_listener(stale)
        await self.reload(telegram=other_binding)
        await self.emit(stale)
        self.assertFalse(self.writes)
        await self.propose()
        await self.stop()
        await async_remove_entry(self.hass, self.entry)
        self.assertIsNone(self.store.data)

    async def test_missing_or_mismatched_response_never_arms_buttons(self):
        async def wrong(*args, **kwargs):
            await self.service(*args, **kwargs)
            return {"chats": [{"chat_id": self.other, "message_id": self.mid}]}

        self.hass.services.async_call = wrong
        key = await self.propose()
        await self.tap("Approve")
        self.assertFalse(self.writes)
        self.hass.services.async_call = self.service
        await self.open_request(key)
        await self.tap("Approve")
        self.assertEqual(len(self.writes), 1)

    async def test_failed_reservation_prevents_execution(self):
        await self.propose()
        self.store.drop = True
        with self.assertRaisesRegex(RuntimeError, "not persisted"):
            await self.tap("Approve")
        self.assertFalse(self.writes)

    async def test_interrupted_execution_recovers_only_a_result_check(self):
        key = await self.propose()
        self.execute.side_effect = asyncio.CancelledError
        old = self.callback(self.buttons()["Approve"])
        with self.assertRaises(asyncio.CancelledError):
            await self.emit(old)
        self.assertTrue(self.store.data["pending"][0]["uncertain"])
        await self.reload()
        await self.emit(old)
        await self.open_request(key)
        self.assertIn("Check result", self.buttons())
        self.assertNotIn("Approve", self.buttons())
        self.check.return_value = Outcome.APPLIED
        await self.tap("Check result")
        self.assertEqual(self.execute.await_count, 1)
        self.assertFalse(self.store.data["pending"])

    async def test_expiry_during_reservation_blocks_the_write(self):
        with patch.object(review, "_now", return_value=100) as clock:
            await self.propose()
            save = self.store.async_save

            async def expire_on_save(data):
                await save(data)
                clock.return_value = 100 + LIFETIME

            self.store.async_save = expire_on_save
            await self.tap("Approve")
            self.assertEqual(self.execute.await_count, 0)
            self.assertEqual(self.store.data["history"][0]["status"], "expired")
            self.assertFalse(self.store.data["pending"])

    async def test_uncertain_restart_reconcile_without_resend(self):
        key = await self.propose()
        self.execute.side_effect = TimeoutError
        original = self.callback(self.buttons()["Approve"])
        await self.emit(original)
        self.assertTrue(self.store.data["pending"][0]["uncertain"])
        self.assertIn("Check result", self.buttons())
        self.assertNotIn("Approve", self.buttons())
        await self.reload()
        await self.emit(original)
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose()
        await self.open_request(key)
        await self.tap("Check result")
        self.assertIn("Check result", self.buttons())
        self.check.return_value = Outcome.APPLIED
        await self.tap("Check result")
        self.assertEqual(self.execute.await_count, 1)
        self.check.assert_awaited_with(key, self.proposal)
        self.assertFalse(self.store.data["pending"])
        self.assertEqual(self.store.data["history"][0]["status"], "applied")

    async def test_rebinding_does_not_reoffer_or_silently_retry_unknown_write(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        await self.reload(telegram=None)
        await self.reload(telegram={**self.binding, "chat_subentry_id": self.first})
        self.chat = self.other
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertNotIn(VIEW + key, self.buttons().values())
        changed = replace(self.proposal, revision="v2")
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(changed)
        self.check.assert_awaited_once_with(key, self.proposal)
        self.check.return_value = Outcome.APPLIED
        with self.assertRaisesRegex(Problem, "applied"):
            await self.propose(changed)
        self.assertEqual(self.execute.await_count, 1)
        self.assertFalse(self.store.data["pending"])
        self.assertFalse(self.store.data["unresolved"])

    async def test_only_confirmed_absence_allows_a_new_manual_attempt(self):
        self.execute.side_effect = [Outcome.UNKNOWN, Outcome.APPLIED]
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        await self.emit(old)
        self.check.return_value = Outcome.NOT_APPLIED
        await self.tap("Check result")
        await self.emit(old)
        self.assertEqual(self.execute.await_count, 1)
        await self.open_request(key)
        await self.tap("Approve")
        self.assertEqual(self.execute.await_count, 2)
        self.assertEqual(
            self.execute.await_args_list[0], self.execute.await_args_list[1]
        )

    async def test_both_languages_and_existing_menu_coexist(self):
        await self.emit(self.callback("/lighting", mid=1))
        await self.emit(self.event("telegram_command", command="/start"))
        self.assertFalse(self.calls)
        await self.emit(self.event("telegram_command", command=COMMAND))
        self.assertEqual(self.text, "Secretary")
        self.assertIn("Pending requests", self.buttons())
        self.assertIn("Recent decisions", self.buttons())
        for section in SECTIONS:
            self.assertIn(PREFIX + section, self.buttons().values())
            await self.emit(self.callback(PREFIX + section))
            self.assertIn(f"&lt;{section}&gt;", self.text)
            await self.tap("Secretary")
        await self.reload(language="ru")
        await self.emit(self.callback(COMMAND))
        self.assertEqual(self.text, "Секретарь")
        self.assertIn("Ожидают решения", self.buttons())
        self.assertIn("Недавние решения", self.buttons())
        for label in ("Расписание", "Приглашения", "Черновики", "Почта", "Задачи"):
            await self.tap(label)
            self.assertIn(label, self.text)
            await self.tap("Секретарь")
        key = await self.propose()
        await self.tap("Отложить")
        self.assertIn(VIEW + key, self.buttons().values())
        await self.tap("Секретарь")
        await self.tap("Задачи")
        self.assertNotIn(VIEW + key, self.buttons().values())
        self.assertFalse(self.writes)
        self.assertTrue(
            all(
                name in ("send_message", "answer_callback_query")
                for _, name, *_ in self.calls
            )
        )
        await self.reload(accounts={"blue": {**self.profile, "features": ["mail"]}})
        await self.emit(self.event("telegram_command", command=COMMAND))
        self.assertNotIn("Задачи", self.buttons())
        self.assertNotIn("Расписание", self.buttons())
        self.assertIn("Почта", self.buttons())

    async def test_mail_and_task_routes_receive_only_reviewed_payload(self):
        for feature, destination in (
            ("mail", "guest@example.invalid"),
            ("tasks", "queue"),
        ):
            proposal = Proposal(
                account="blue",
                provider="google",
                feature=feature,
                source="organizer@example.invalid",
                destination=destination,
                action="send" if feature == "mail" else "create task",
                title="Planning",
                content="Synthetic content",
                revision="initial",
                conflicts=(),
            )
            key = await self.propose(proposal)
            self.assertIn(destination, self.text)
            await self.tap("Approve")
            self.assertEqual(self.writes[-1][:2], (key, proposal))
        self.assertEqual(len(self.writes), 2)
