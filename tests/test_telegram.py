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
from custom_components.secretary.accounts import Connection, bound, set_binding
from custom_components.secretary.approvals import (
    LIFETIME,
    MAIL_SEND,
    MAX_HISTORY,
    SECTIONS,
    Handler,
    Meeting,
    Outcome,
    Proposal,
    status_key,
)
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import scopes
from custom_components.secretary.settings import Account, account_options
from custom_components.secretary.telegram_ui import COMMAND, DECIDE, PAGE, PREFIX, VIEW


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
        if not self.drop:
            self.data = None


def user():
    return NS(id=uuid4().hex, is_active=True, system_generated=False)


def private_chat():
    return (uuid4().int >> 80) + 1


def bot_entry(*chats):
    listeners = []

    def listen(callback):
        listeners.append(callback)
        return lambda: listeners.remove(callback)

    return NS(
        domain="telegram_bot", state=NS(value="loaded"),
        entry_id=uuid4().hex, unique_id=str(private_chat()),
        subentries={
            uuid4().hex: NS(subentry_type="allowed_chat_ids", data={"chat_id": chat})
            for chat in chats
        },
        add_update_listener=listen, listeners=listeners,
    )


def channels(owner, chat):
    return {owner: {"owner_id": owner, "chat_id": chat, "nonce": uuid4().hex}}


def telegram_options(bot, owner, chat):
    return {
        "telegram_bot": {
            "bot_id": int(bot.unique_id), "username": "test_bot", "token": uuid4().hex,
        },
        "telegram_channels": channels(owner, chat),
    }


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.proposer = user(), user()
        self.listeners = {}
        self.unload = []
        self.settings_updated = None
        self.reload_started = asyncio.Event()
        self.pending_updates = []
        self.sent = {}
        self.answered = []
        self.writes = []
        self.calls = []
        self.store = MemoryStore()
        self.enterContext(patch.object(telegram, "_store", return_value=self.store))
        self.enterContext(
            patch.object(telegram, "_schedule_expiry", return_value=lambda: None)
        )
        self.chat, self.other = private_chat(), private_chat()
        self.bot = bot_entry(self.chat, self.other)
        options = telegram_options(self.bot, self.owner.id, self.chat)
        self.channel = options["telegram_channels"][self.owner.id]
        features = ["calendars", "mail", "tasks"]
        self.profile = {
            "provider": "google",
            "binding": uuid4().hex,
            "identity": "google:" + uuid4().hex,
            "features": features,
            "calendars": ["team"],
            "owner_id": self.owner.id,
            "owner_nonce": uuid4().hex,
            "feature_read": {key: [self.owner.id] for key in features},
            "feature_propose": {key: [self.proposer.id] for key in features},
        }
        self.binding = {
            **self.channel, "bot_id": int(self.bot.unique_id),
            "owner_nonce": self.profile["owner_nonce"],
        }
        self.entry = NS(
            domain=DOMAIN,
            unique_id=DOMAIN,
            state=NS(value="not_loaded"),
            entry_id=uuid4().hex,
            data={},
            add_update_listener=self.watch_settings,
            options={"accounts": {"blue": self.profile}, **options},
            async_on_unload=self.unload.append,
        )
        self.entries = {e.entry_id: e for e in (self.bot, self.entry)}
        self.hass = NS(
            data={},
            config=NS(language="en"),
            config_entries=NS(
                async_entries=lambda domain: [
                    e for e in self.entries.values() if e.domain == domain
                ],
                async_get_entry=self.entries.get,
                async_reload=AsyncMock(side_effect=self.reload_service),
                async_remove=self.delete_entry,
                async_update_entry=self.update_entry,
            ),
            auth=NS(
                async_get_users=AsyncMock(return_value=[self.owner, self.proposer])
            ),
            bus=NS(async_listen=self.listen),
            services=NS(async_call=self.service),
        )
        self.proposal = Proposal(
            account="blue",
            provider="google",
            binding=self.profile["binding"],
            identity=self.profile["identity"],
            feature="calendars",
            action="create invitation",
            source="organizer@example.invalid",
            destination="team",
            content="Discuss <b>budget</b> & costs\nApprove:/forged",
            revision="v1",
            title="Planning",
            attendees=("guest@example.invalid", "other@example.invalid"),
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
            f: self.register(self.profile, self.handler, feature=f)
            for f in self.profile["features"]
        }
        await self.start()

    def selection(self, chat):
        return channels(self.owner.id, chat)

    def update_entry(self, entry, *, options):
        self.assertIs(entry, self.entry)
        entry.options = options
        if self.settings_updated:
            self.pending_updates.append(self.settings_updated)
        return True

    def register(self, profile, handler, account="blue", feature="calendars"):
        return telegram.register_handler(
            self.hass, account, feature, handler, profile=Account.from_options(profile)
        )

    def listen(self, event, callback):
        self.assertNotIn(event, self.listeners)
        self.listeners[event] = callback
        return lambda: self.listeners.pop(event)

    def watch_settings(self, callback):
        self.assertIsNone(self.settings_updated)
        self.settings_updated = callback
        return lambda: setattr(self, "settings_updated", None)

    async def flush_updates(self):
        callbacks, self.pending_updates = self.pending_updates, []
        await asyncio.gather(*(cb(self.hass, self.entry) for cb in callbacks))

    async def reload_service(self, entry_id):
        self.assertEqual(entry_id, self.entry.entry_id)
        self.reload_started.set()
        await self.stop()
        await self.start()
        return True

    async def load_provider(self, name):
        profile = self.entry.options["accounts"][name]
        entry = NS(
            domain=DOMAIN,
            unique_id=profile["identity"],
            entry_id=uuid4().hex,
            data={
                "service_id": self.entry.entry_id,
                "profile": name,
                "provider": profile["provider"],
                "binding": profile["binding"],
            },
        )
        self.entries[entry.entry_id] = entry
        self.assertTrue(await async_setup_entry(self.hass, entry))
        self.assertIsInstance(entry.runtime_data, Connection)
        self.assertTrue(bound(self.entry, entry))
        return entry

    async def delete_entry(self, entry_id):
        entry = self.entries.pop(entry_id)
        if entry is self.entry:
            await self.stop()
        else:
            self.assertTrue(await async_unload_entry(self.hass, entry))
        await async_remove_entry(self.hass, entry)

    async def start(self):
        self.entry.state.value = "setup_in_progress"
        self.assertTrue(await async_setup_entry(self.hass, self.entry))
        self.entry.state.value = "loaded"
        self.reviews = telegram.get_reviews(self.hass)

    async def stop(self):
        self.entry.state.value = "unload_in_progress"
        self.assertTrue(await async_unload_entry(self.hass, self.entry))
        while self.unload:
            self.unload.pop()()
        self.assertFalse(self.listeners)
        self.assertIsNone(self.settings_updated)
        self.entry.state.value = "not_loaded"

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
        return {"chats": [{"chat_id": data["chat_id"], "message_id": mid}]}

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

    async def assert_menu(self):
        before = self.mid
        await self.emit(self.event("telegram_command", command=COMMAND))
        self.assertEqual(self.mid, before + 1)
        self.assertEqual(self.sent[self.mid]["chat_id"], self.chat)
        self.assertIn(PREFIX + "pending", self.buttons().values())

    async def pair_owners(self):
        other = user()
        self.hass.auth.async_get_users.return_value.append(other)
        readers = {**self.profile["feature_read"], "calendars": [self.owner.id, other.id]}
        blue = {**self.profile, "feature_read": readers}
        connection = {"binding": uuid4().hex, "identity": "google:" + uuid4().hex}
        green = {**blue, **connection, "owner_id": other.id, "owner_nonce": uuid4().hex}
        self.register(green, self.handler, "green")
        paired = {self.owner.id: self.channel, **channels(other.id, self.other)}
        await self.reload(accounts={"blue": blue, "green": green}, telegram_channels=paired)
        return paired, connection

    async def test_owners_with_shared_read_grants_cannot_review_each_others_requests(self):
        paired, connection = await self.pair_owners()
        blue_key = await self.propose()
        self.assertEqual(self.sent[self.mid]["chat_id"], self.chat)
        blue_mid, approve = self.mid, self.buttons()["Approve"]
        green_key = await self.propose(replace(self.proposal, account="green", **connection))
        self.assertEqual(self.sent[self.mid]["chat_id"], self.other)
        self.assertNotIn(self.entry.options["telegram_bot"]["token"], json.dumps(self.store.data))

        original = self.chat
        self.chat = self.other
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertIn(VIEW + green_key, self.buttons().values())
        self.assertNotIn(VIEW + blue_key, self.buttons().values())
        before = self.mid
        await self.emit(self.callback(VIEW + blue_key))
        await self.emit(self.callback(approve, blue_mid))
        self.assertEqual(self.mid, before)
        self.execute.assert_not_awaited()
        await self.emit(self.callback(PREFIX + "agenda"))
        self.assertIn("green", self.text)
        self.assertNotIn("Next", self.buttons())

        self.chat = original
        await self.emit(self.callback(approve, blue_mid))
        self.execute.assert_awaited_once_with(blue_key, self.proposal)
        self.chat = self.other
        await self.emit(self.callback(PREFIX + "recent"))
        self.assertNotIn("Completed", self.text)
        await self.reload(telegram_channels={**paired, **self.selection(original)})
        self.assertFalse(self.store.data["history"])
        await self.open_request(green_key)
        await self.tap("Reject")
        self.assertFalse(self.store.data["pending"])

    async def test_removed_private_chat_revokes_only_its_owner(self):
        paired, connection = await self.pair_owners()
        green = replace(self.proposal, account="green", **connection)
        original = self.chat
        self.chat = self.other
        await self.propose(replace(green, title="Green history"))
        await self.tap("Reject")
        retained = await self.propose(green)
        self.chat = original
        await self.propose(replace(self.proposal, title="Blue history"))
        await self.tap("Reject")
        self.execute.side_effect = TimeoutError
        uncertain = await self.propose()
        await self.tap("Approve")
        check = self.callback(self.buttons()["Check result"])

        # Assist status requires a built-in request on a connected profile.
        provider = await self.load_provider("blue")
        provider.state = NS(value="loaded")
        operations = ["mail_read", "mail_send"]
        provider.data.update(
            operations=operations, token={"scope": " ".join(scopes("google", operations))}
        )
        provider.runtime_data.unregister_mail = telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        pending = await self.propose(Proposal(
            account="blue", provider="google", binding=self.profile["binding"],
            identity=self.profile["identity"], feature="mail", builtin=True,
            source="sender@example.invalid",
            destination="To: recipient@example.invalid | Cc: - | Bcc: -",
            action=MAIL_SEND, title="Synthetic", content="Private", revision="1", conflicts=(),
        ))
        approve = self.callback(self.buttons()["Approve"])
        key = status_key(pending)
        self.assertEqual(await self.reviews.status(self.proposer.id, key), ("pending", "mail"))

        allowed = self.bot.subentries
        self.bot.subentries = {
            ref: row for ref, row in allowed.items() if row.data["chat_id"] != original
        }
        # Status must fail closed even before HA delivers the update notification.
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.reviews.status(self.proposer.id, key)
        self.bot.subentries = allowed
        await self.emit(approve)
        await self.emit(check)
        await self.flush_updates()
        self.assertEqual(
            self.entry.options["telegram_channels"],
            {owner: row for owner, row in paired.items() if owner != self.owner.id},
        )
        self.assertEqual([r["id"] for r in self.store.data["pending"]], [retained])
        self.assertEqual([d["account"] for d in self.store.data["history"]], ["green"])
        self.assertEqual(set(self.store.data["unresolved"]), {uncertain})
        self.assertEqual(set(self.store.data["binding"]), {"green"})

        await self.emit(approve)
        await self.emit(check)
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.reviews.status(self.proposer.id, key)
        self.check.assert_not_awaited()
        self.execute.assert_awaited_once_with(uncertain, self.proposal)
        self.execute.side_effect = self.write
        self.chat = self.other
        await self.open_request(retained)
        await self.tap("Approve")
        self.assertEqual(self.writes[0][:2], (retained, green))

    async def test_allowlist_removal_during_reservation_stops_dispatch(self):
        await self.propose()
        save = self.store.async_save
        listener, = self.bot.listeners

        async def remove_chat(data):
            await save(data)
            if any(row["uncertain"] for row in data["pending"]):
                self.bot.subentries.clear()
                await listener(self.hass, self.bot)

        self.store.async_save = remove_chat
        await self.tap("Approve")
        self.execute.assert_not_awaited()
        self.assertEqual(self.entry.options["telegram_channels"], {})
        await self.flush_updates()
        self.assertIsNone(self.reviews)
        self.assertIsNone(self.store.data)

    async def test_startup_revokes_chat_removed_while_offline(self):
        await self.propose()
        await self.stop()
        self.bot.state.value = "not_loaded"
        for row in self.bot.subentries.values():
            row.subentry_type = "unrelated"
        await self.start()
        self.assertEqual(self.entry.options["telegram_channels"], {})
        self.assertIsNone(self.reviews)
        self.assertIsNone(self.store.data)

    async def test_recreated_bot_cannot_deliver_or_approve_until_reload(self):
        key = await self.propose()
        approve = self.buttons()["Approve"]
        mid = self.mid
        calls = len(self.calls)
        original = self.entries.pop(self.bot.entry_id)
        self.bot = bot_entry(self.chat, self.other)
        self.bot.unique_id = original.unique_id
        self.entries[self.bot.entry_id] = self.bot

        await self.emit(self.event("telegram_command", command=COMMAND))
        await self.emit(self.callback(approve, mid))
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose()
        self.assertEqual(len(self.calls), calls)
        self.assertFalse(self.bot.listeners)
        self.execute.assert_not_awaited()

        await self.reload()
        self.assertFalse(original.listeners)
        self.assertEqual(len(self.bot.listeners), 1)
        await self.open_request(key)
        self.assertEqual(self.sent[self.mid]["config_entry_id"], self.bot.entry_id)
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def test_bot_missing_during_startup_cleanup_stays_disabled(self):
        await self.propose()
        save = self.store.async_save

        async def remove_bot(data):
            await save(data)
            self.entries.pop(self.bot.entry_id)

        with patch.object(self.store, "async_save", side_effect=remove_bot):
            await self.reload(telegram_channels=self.selection(self.chat))
        self.assertFalse(self.bot.listeners)
        self.entries[self.bot.entry_id] = self.bot
        before = self.mid
        await self.emit(self.event("telegram_command", command=COMMAND))
        self.assertEqual(self.mid, before)
        await self.reload()
        await self.assert_menu()

    async def test_bot_listener_revokes_disallowed_chat_even_while_unloaded(self):
        paired, _ = await self.pair_owners()
        await self.propose()
        old = self.callback(self.buttons()["Approve"])
        self.bot.state.value = "not_loaded"
        listener, = self.bot.listeners
        await listener(self.hass, self.bot)
        self.assertEqual(self.entry.options["telegram_channels"], paired)
        for row in self.bot.subentries.values():
            if row.data["chat_id"] == self.chat:
                row.data["chat_id"] = float(self.chat)
        await listener(self.hass, self.bot)
        self.assertNotIn(self.owner.id, self.entry.options["telegram_channels"])
        await self.flush_updates()
        self.assertNotIn(listener, self.bot.listeners)
        self.assertFalse(self.store.data["pending"])
        self.bot.state.value = "loaded"
        await self.emit(old)
        self.execute.assert_not_awaited()
        self.chat = self.other
        await self.assert_menu()

    async def test_reassigning_a_profile_revokes_reviews_even_if_both_chats_stay_paired(self):
        other = user()
        self.hass.auth.async_get_users.return_value.append(other)
        profile = {
            **self.profile, "feature_read": {"calendars": [self.owner.id, other.id]},
        }
        paired = {self.owner.id: self.channel, **channels(other.id, self.other)}
        await self.reload(accounts={"blue": profile}, telegram_channels=paired)
        self.execute.side_effect = TimeoutError
        uncertain = await self.propose()
        await self.tap("Approve")
        pending = await self.propose(replace(self.proposal, title="Another meeting"))
        old = self.callback(self.buttons()["Approve"])
        await self.reload(accounts={"blue": {**profile, "owner_id": other.id}})
        self.assertFalse(self.store.data["pending"])
        self.assertIn(uncertain, self.store.data["unresolved"])
        await self.emit(old)
        self.chat = self.other
        before = self.mid
        for key in (pending, uncertain):
            await self.emit(self.callback(VIEW + key))
        self.assertEqual(self.mid, before)
        self.execute.assert_awaited_once()

    async def test_returning_owner_cannot_revive_reviews_after_failed_cleanup(self):
        users = {self.owner.id: "First", self.proposer.id: "Second"}
        paired = {self.owner.id: self.channel, **channels(self.proposer.id, self.other)}

        async def assign(owner):
            previous = self.entry.options["accounts"]["blue"]
            form = {
                "owner_id": owner, "features": ["calendars"], "calendars": "team",
                "feature_read": {"calendars": list(users)},
                "feature_propose": {"calendars": [self.proposer.id]},
            }
            profile = account_options(previous, form, users)
            await self.reload(accounts={"blue": profile}, telegram_channels=paired)

        await assign(self.owner.id)
        await self.propose(replace(self.proposal, title="Past decision"))
        await self.tap("Reject")
        self.execute.side_effect = TimeoutError
        uncertain = await self.propose()
        await self.tap("Approve")
        pending = await self.propose(replace(self.proposal, title="Another meeting"))
        self.assertEqual(self.store.data["binding"]["blue"], self.binding)

        self.store.drop = True
        await assign(self.proposer.id)
        self.assertIsNone(self.reviews)
        self.assertEqual(len(self.store.data["pending"]), 2)
        self.assertTrue(self.store.data["history"])

        self.store.drop = False
        await assign(self.owner.id)
        self.assertNotEqual(
            self.store.data["binding"]["blue"]["owner_nonce"], self.binding["owner_nonce"]
        )
        self.assertFalse(self.store.data["pending"])
        self.assertFalse(self.store.data["history"])
        self.assertEqual(set(self.store.data["unresolved"]), {uncertain})
        before = self.mid
        for key in (pending, uncertain):
            await self.emit(self.callback(VIEW + key))
        self.assertEqual(self.mid, before)
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose()
        self.check.assert_awaited_once_with(uncertain, self.proposal)
        self.execute.assert_awaited_once()

    async def test_unassigned_or_unpaired_owner_cannot_borrow_another_channel(self):
        for owner in (None, uuid4().hex):
            await self.reload(accounts={"blue": {**self.profile, "owner_id": owner}})
            self.assertFalse(self.reviews.serving("blue", "calendars"))
            with self.assertRaisesRegex(Problem, "no_access"):
                await self.propose()
        self.assertFalse(self.sent)
        self.refresh.assert_not_awaited()

    async def test_connect_and_delete_one_account_preserves_other_reviews(self):
        local = dict(self.profile)
        del local["identity"], local["binding"]
        await self.reload(accounts={"blue": self.profile, "green": local})
        blue = await self.load_provider("blue")
        await self.assert_menu()
        await self.propose(replace(self.proposal, action="blue history"))
        await self.tap("Reject")
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        previous = self.reviews

        connection = {"identity": "google:" + uuid4().hex, "binding": uuid4().hex}
        set_binding(self.hass, self.entry, "green", **connection)
        green = await self.load_provider("green")
        self.assertIsNot(blue.runtime_data, green.runtime_data)
        self.assertIs(telegram.get_reviews(self.hass), previous)
        await self.emit(old)
        await self.flush_updates()
        self.assertIsNot(self.reviews, previous)
        await self.assert_menu()
        await self.emit(old)
        self.execute.assert_not_awaited()

        current = self.entry.runtime_data
        self.assertEqual(current.accounts["blue"], Account.from_options(self.profile))
        self.assertFalse(current.can_propose("blue", self.owner.id, "mail"))
        self.assertFalse(current.can_read("blue", self.proposer.id, "mail"))
        self.assertEqual(current.accounts["green"].readers(), ())
        self.assertEqual(current.accounts["green"].proposers(), ())
        profile = self.entry.options["accounts"]["green"]
        unregister = self.register(profile, self.handler, "green")
        other = replace(self.proposal, account="green", **connection)
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose(other)

        # Regrant only after connection, through an ordinary options update.
        accounts = {"blue": self.profile, "green": {**local, **connection}}
        self.update_entry(
            self.entry, options={**self.entry.options, "accounts": accounts}
        )
        await self.flush_updates()
        await self.propose(replace(other, action="green history"))
        await self.tap("Reject")
        await self.propose(other)
        removed = self.callback(self.buttons()["Approve"])
        previous = self.reviews
        async with green.runtime_data.lock:
            deletion = asyncio.create_task(self.delete_entry(green.entry_id))
            await asyncio.sleep(0)
            self.assertFalse(deletion.done())
        await deletion
        unregister()
        self.assertIs(telegram.get_reviews(self.hass), previous)
        self.assertEqual(len(self.store.data["pending"]), 2)
        await self.emit(removed)
        await self.flush_updates()
        await self.assert_menu()
        await self.reload()
        await self.assert_menu()
        await self.emit(removed)
        await self.emit(old)
        self.execute.assert_not_awaited()
        self.assertTrue(bound(self.entry, blue))
        self.assertFalse(bound(self.entry, green))
        detached = self.entry.runtime_data.accounts["green"]
        self.assertIsNone(detached.connection)
        self.assertEqual((detached.readers(), detached.proposers()), ((), ()))
        self.assertEqual([r["id"] for r in self.store.data["pending"]], [key])
        self.assertEqual(
            [d["action"] for d in self.store.data["history"]], ["blue history"]
        )
        await self.open_request(key)
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, self.proposal)
        self.assertEqual(len(self.writes), 1)

        await self.delete_entry(self.entry.entry_id)
        self.assertNotIn(blue.entry_id, self.entries)
        self.assertIsNone(telegram.get_reviews(self.hass))
        self.assertIsNone(self.store.data)
        self.assertIn(self.bot.entry_id, self.entries)

    async def test_deletion_during_reservation_drains_before_reloading(self):
        provider = await self.load_provider("blue")
        await self.propose()
        old = self.callback(self.buttons()["Approve"])
        save = self.store.async_save
        reserved = asyncio.Event()
        finish = asyncio.Event()

        async def pause_reservation(data):
            await save(data)
            if data["pending"] and data["pending"][0]["uncertain"]:
                reserved.set()
                await finish.wait()

        self.store.async_save = pause_reservation
        approval = asyncio.create_task(self.emit(old))
        try:
            await asyncio.wait_for(reserved.wait(), timeout=2)
            await self.delete_entry(provider.entry_id)
            reloading = asyncio.create_task(self.flush_updates())
            await asyncio.wait_for(self.reload_started.wait(), timeout=2)
            self.assertIsNone(telegram.get_reviews(self.hass))
            self.assertFalse(reloading.done())
        finally:
            finish.set()
        await asyncio.gather(approval, reloading)
        await self.emit(old)
        await self.assert_menu()
        self.execute.assert_not_awaited()
        self.assertFalse(self.store.data["pending"])
        self.assertFalse(self.store.data["unresolved"])

    def mock_calendar_platform(self):
        entries = self.hass.config_entries
        entries.async_forward_entry_setups = AsyncMock()
        entries.async_unload_platforms = AsyncMock(return_value=True)
        return entries

    async def test_binding_change_during_forward_keeps_one_current_chat(self):
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        green = {
            **self.profile, "identity": "google:" + uuid4().hex,
            "binding": uuid4().hex, "published": ["team"],
        }
        entries = self.mock_calendar_platform()

        async def disconnect(entry, platforms):
            self.assertFalse(self.listeners)
            self.assertIsNone(telegram.get_reviews(self.hass))
            set_binding(self.hass, entry, "green")

        entries.async_forward_entry_setups.side_effect = disconnect
        await self.reload(accounts={"blue": self.profile, "green": green})
        entries.async_forward_entry_setups.assert_awaited_once_with(self.entry, ["calendar"])
        entries.async_unload_platforms.assert_awaited_once_with(self.entry, ["calendar"])
        self.assertFalse(self.entry.runtime_data.accounts["green"].published)
        self.assertIsNone(self.entry.runtime_data.accounts["green"].connection)
        self.assertEqual([r["id"] for r in self.store.data["pending"]], [key])
        await self.emit(old)
        self.execute.assert_not_awaited()
        await self.assert_menu()
        await self.open_request(key)
        await self.stop()
        entries.async_unload_platforms.assert_awaited_once()
        self.assertIsNone(telegram.get_reviews(self.hass))

    async def test_unbinding_published_account_reloads_service_once(self):
        entries = self.mock_calendar_platform()
        published = {**self.profile, "published": ["team"]}
        await self.reload(accounts={"blue": published})
        entries.async_forward_entry_setups.assert_awaited_once_with(self.entry, ["calendar"])
        await self.propose()

        # An unrelated notification with unchanged options must not reload.
        await self.settings_updated(self.hass, self.entry)
        entries.async_reload.assert_not_awaited()
        set_binding(self.hass, self.entry, "blue")
        profile = self.entry.runtime_data.accounts["blue"]
        self.assertEqual(
            (profile.published, profile.readers(), profile.proposers()), ((), (), ())
        )
        self.assertEqual(profile.calendars, ("team",))
        self.assertNotIn("published", self.entry.options["accounts"]["blue"])
        await self.flush_updates()
        entries.async_reload.assert_awaited_once_with(self.entry.entry_id)
        self.assertFalse(self.store.data["pending"])
        await self.assert_menu()
        await self.stop()
        entries.async_forward_entry_setups.assert_awaited_once()
        entries.async_unload_platforms.assert_awaited_once_with(self.entry, ["calendar"])

    async def test_failed_reload_allows_a_later_options_update(self):
        entries = self.hass.config_entries
        entries.async_reload.side_effect = None
        entries.async_reload.return_value = False
        self.update_entry(self.entry, options={**self.entry.options, "language": "ru"})
        await self.flush_updates()
        self.assertIsNotNone(self.settings_updated)
        entries.async_reload.side_effect = self.reload_service
        self.update_entry(self.entry, options={**self.entry.options, "language": "en"})
        await self.flush_updates()
        self.assertEqual(entries.async_reload.await_count, 2)
        self.assertEqual(self.entry.runtime_data.language, "en")
        await self.assert_menu()

    async def test_store_error_rolls_back_forwarded_platform(self):
        entries = self.mock_calendar_platform()
        published = {**self.profile, "published": ["team"]}
        with patch.object(self.store, "async_load", side_effect=OSError):
            with self.assertRaises(OSError):
                await self.reload(accounts={"blue": published})
        entries.async_unload_platforms.assert_awaited_once_with(self.entry, ["calendar"])
        self.assertFalse(self.listeners)
        self.assertIsNone(self.settings_updated)
        self.assertIsNone(telegram.get_reviews(self.hass))
        await self.start()
        await self.assert_menu()
        await self.stop()
        self.assertEqual(entries.async_unload_platforms.await_count, 2)

    async def test_rapid_binding_changes_during_reload_use_last_snapshot(self):
        await self.propose()
        old = self.callback(self.buttons()["Approve"])
        stale = self.listeners["telegram_callback"]
        set_binding(self.hass, self.entry, "blue")
        set_binding(
            self.hass, self.entry, "blue",
            identity=self.profile["identity"], binding=uuid4().hex,
        )
        load = self.store.async_load
        final = {"identity": "google:" + uuid4().hex, "binding": uuid4().hex}

        async def change_during_load():
            self.store.async_load = load
            set_binding(self.hass, self.entry, "blue", **final)
            return await load()

        self.store.async_load = change_during_load
        await self.flush_updates()
        self.hass.config_entries.async_reload.assert_awaited_once_with(
            self.entry.entry_id
        )
        await self.assert_menu()
        await stale(old)
        await self.emit(old)
        self.execute.assert_not_awaited()
        self.assertFalse(self.store.data["pending"])
        current = self.entry.runtime_data.accounts["blue"]
        self.assertEqual(
            current.connection, ("google", final["binding"], final["identity"])
        )
        self.assertEqual((current.readers(), current.proposers()), ((), ()))
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose(replace(self.proposal, **final))

        # A queued notification must not recreate a removed service.
        set_binding(self.hass, self.entry, "blue")
        await self.delete_entry(self.entry.entry_id)
        await self.flush_updates()
        self.hass.config_entries.async_reload.assert_awaited_once()
        self.assertFalse(self.listeners)
        self.assertIsNone(self.store.data)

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
        view = self.callback(VIEW + key)
        await self.emit(old)
        await self.emit(view)
        second = self.callback(self.buttons()["Approve"])
        await self.reload()
        await self.emit(second)
        await self.emit(view)
        self.assertNotEqual(self.buttons()["Approve"], second.data["data"])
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

    async def test_profile_scope_is_required_at_registration_and_submission(self):
        for field in ("binding", "identity"):
            for invalid in ("", " ", {}, None):
                profile = {**self.profile, field: invalid}
                with self.assertRaisesRegex(ValueError, "connected"):
                    self.register(profile, self.handler)
                await self.reload(accounts={"blue": profile})
                await self.emit(self.event("telegram_command", command=COMMAND))
                await self.tap("Agenda")
                self.assertIn("Unavailable", self.text)
                with self.assertRaisesRegex(Problem, "no_access"):
                    await self.propose()
        await self.reload(accounts={"blue": self.profile})
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose(replace(self.proposal, binding=""))
        self.refresh.assert_not_awaited()
        self.browse.assert_not_awaited()
        self.execute.assert_not_awaited()

    async def test_reused_profile_name_cannot_restore_adapter_reviews_or_history(self):
        for change in (
            {"provider": "yandex"},
            {"identity": "google:" + uuid4().hex},
            {"binding": uuid4().hex},
            {"binding": uuid4().hex, "identity": "google:" + uuid4().hex},
        ):
            with self.subTest(change=change):
                await self.reload(accounts={"blue": self.profile})
                await self.propose(replace(self.proposal, action="old decision"))
                await self.tap("Reject")
                key = await self.propose()
                old = self.callback(self.buttons()["Approve"])
                profile = {**self.profile, **change}
                await self.reload(accounts={"blue": profile})
                await self.reload()
                await self.emit(old)
                await self.emit(self.callback(PREFIX + "pending"))
                self.assertNotIn(VIEW + key, self.buttons().values())
                before = self.mid
                await self.emit(self.callback(VIEW + key))
                self.assertEqual(self.mid, before)
                await self.emit(self.callback(PREFIX + "recent"))
                self.assertNotIn("old decision", self.text)
                await self.emit(self.callback(PREFIX + "agenda"))
                self.assertIn("Unavailable", self.text)
                self.assertNotIn("Planning", str(self.store.data))
                with self.assertRaisesRegex(Problem, "no_access"):
                    await self.propose()
                with self.assertRaisesRegex(Problem, "unavailable"):
                    await self.propose(replace(self.proposal, **change))
        self.browse.assert_not_awaited()
        self.execute.assert_not_awaited()

    async def test_new_adapter_survives_old_unload_and_unrelated_profile_removal(self):
        new = {
            "provider": "yandex",
            "binding": uuid4().hex,
            "identity": "yandex:" + uuid4().hex,
        }
        profile = {**self.profile, **new, "adapter": {"private": uuid4().hex}}
        await self.reload(accounts={"blue": profile, "green": self.profile})
        handler = Handler(
            AsyncMock(side_effect=lambda p: p),
            AsyncMock(side_effect=self.write),
            AsyncMock(),
            AsyncMock(return_value="New agenda"),
        )
        release = self.register(profile, handler)
        self.unregister["calendars"]()
        release()
        self.register(profile, handler)
        release()
        await self.emit(self.event("telegram_command", command=COMMAND))
        await self.tap("Agenda")
        self.assertIn("New agenda", self.text)
        self.browse.assert_not_awaited()
        proposal = replace(self.proposal, **new)
        key = await self.propose(proposal)
        self.assertNotIn(profile["adapter"]["private"], str(self.store.data))
        self.assertNotIn(new["identity"], self.text)
        await self.tap("Edit content")
        code = re.search(r"<code>(sec-[^<]+)</code>", self.text)[1]
        await self.emit(self.event("telegram_text", text=code + " Revised"))
        await self.reload(accounts={"blue": profile})
        await self.open_request(key)
        await self.tap("Approve")
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(
            self.writes[0][:2], (key, replace(proposal, content="Revised"))
        )
        self.execute.assert_not_awaited()
        handler.execute.assert_awaited_once()

    async def test_custom_calendar_create_is_never_labeled_as_an_invitation(self):
        for language, reject, meeting in (
            ("en", "Reject", "Create meeting and invite"),
            ("ru", "Отклонить", "Создать встречу и пригласить"),
        ):
            await self.reload(language=language)
            key = await self.propose(replace(self.proposal, action="create"))
            saved = self.store.data["pending"][0]["proposal"]
            self.assertIs(saved.pop("builtin"), False)
            self.assertIsNone(saved.pop("meeting"))
            await self.reload()
            for value in (PREFIX + "pending", VIEW + key):
                await self.emit(self.callback(value))
                self.assertIn('<code>"create"</code>', self.text)
                self.assertNotIn(meeting, self.text)
            await self.tap(reject)
            await self.emit(self.callback(PREFIX + "recent"))
            self.assertIn('<code>"create"</code>', self.text)
            self.assertNotIn(meeting, self.text)
        self.execute.assert_not_awaited()

    async def test_reused_handler_needs_new_approval_and_keeps_callback_identity(self):
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        release = self.unregister["calendars"]
        release()
        self.register(self.profile, self.handler)
        release()
        self.assertTrue(self.reviews.serving("blue", "calendars", self.handler))
        self.assertFalse(self.reviews.serving("blue", "calendars", replace(self.handler)))
        await self.emit(old)
        self.execute.assert_not_awaited()
        await self.open_request(key)
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def test_reusing_handler_cannot_reuse_registration_or_edit_code(self):
        key = await self.propose()
        await self.tap("Edit content")
        code = re.search(r"<code>(sec-[^<]+)</code>", self.text)[1]
        self.unregister["calendars"]()
        self.register(self.profile, self.handler)
        await self.emit(self.event("telegram_text", text=code + " Replaced"))
        self.refresh.assert_awaited_once()
        await self.open_request(key)
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def test_mixed_proposal_fields_denied_at_intake_and_refresh(self):
        meeting = Meeting(scope="single", original="", notification="all", organizer="team")
        for proposal in (
            replace(self.proposal, builtin=True),
            replace(self.proposal, meeting=meeting),
            replace(self.task_proposal(), meeting=meeting),
            replace(self.task_proposal(), feature="mail", meeting=meeting),
            replace(self.proposal, list_title="Inbox"),
            replace(self.proposal, scheduled="2026-06-09"),
            replace(self.proposal, feature="tasks"),
            replace(
                self.proposal, feature="mail", attendees=(), start="", end="",
                time_zone="", deadline="2026-06-09",
            ),
        ):
            with self.assertRaisesRegex(Problem, "no_access"):
                await self.propose(proposal)
        self.refresh.assert_not_awaited()
        await self.propose()
        self.refresh.side_effect = lambda p: replace(p, deadline="2026-06-09")
        await self.tap("Approve")
        self.execute.assert_not_awaited()

    async def test_mixed_stored_attempt_stays_private_and_blocks_retries(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        self.store.data["pending"][0]["proposal"]["list_title"] = "Private task list"
        await self.reload()
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertNotIn(VIEW + key, self.buttons().values())
        before = self.mid
        await self.emit(self.callback(VIEW + key))
        self.assertEqual(self.mid, before)
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose()
        await self.reload(telegram_channels=self.selection(self.other))
        self.chat = self.other
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(replace(self.proposal, attendees=self.proposal.attendees[::-1]))
        self.assertIn(key, self.store.data["unresolved"])
        self.check.assert_not_awaited()
        self.execute.assert_awaited_once()

    async def test_refresh_cannot_switch_the_bound_connection(self):
        await self.propose()
        self.refresh.side_effect = lambda p: replace(p, binding=uuid4().hex)
        await self.tap("Approve")
        self.assertIn("Unavailable", self.text)
        self.execute.assert_not_awaited()

    async def test_uncertain_attempt_follows_only_the_same_provider_identity(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        other = {"binding": uuid4().hex, "identity": "google:" + uuid4().hex}
        profile = {**self.profile, **other}
        await self.reload(accounts={"blue": profile})
        check = AsyncMock(return_value=Outcome.UNKNOWN)
        self.register(profile, replace(self.handler, reconcile=check))
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertNotIn(VIEW + key, self.buttons().values())
        await self.propose(replace(self.proposal, **other))
        await self.tap("Reject")
        check.assert_not_awaited()
        self.check.assert_not_awaited()
        self.assertIn(key, self.store.data["unresolved"])

        # A fresh connection to the same provider identity cannot bypass a lookup.
        binding = uuid4().hex
        restored = {**self.profile, "binding": binding}
        await self.reload(accounts={"renamed": restored})
        self.register(restored, replace(self.handler, reconcile=check), "renamed")
        current = replace(
            self.proposal, binding=binding, account="renamed", revision="next",
            conflicts=("Rechecked",),
        )
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(current)
        check.assert_awaited_once_with(key, current)
        self.check.assert_not_awaited()
        self.execute.assert_awaited_once()

    async def test_legacy_attempt_without_profile_proof_is_never_forwarded(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        row = self.store.data["pending"][0]["proposal"]
        del row["binding"], row["identity"]
        await self.reload()
        retry = replace(self.proposal, end="2026-06-09T09:45:00Z")
        for proof in (
            {},
            {"binding": " ", "identity": self.proposal.identity},
            {"binding": self.proposal.binding, "identity": ["invalid"]},
        ):
            self.store.data["unresolved"][key].update(proof)
            await self.reload()
            with self.assertRaisesRegex(Problem, "uncertain"):
                await self.propose(retry)
        self.check.assert_not_awaited()
        self.execute.assert_awaited_once()

    async def test_config_change_while_refreshing_and_revocation(self):
        key = await self.propose()
        revoked = {"blue": {**self.profile, "feature_propose": {}}}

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
        config = self.entry.options["telegram_bot"]
        self.bot.unique_id = str(private_chat())
        await self.emit(original)
        self.assertFalse(self.writes)
        await self.reload(telegram_bot={**config, "bot_id": int(self.bot.unique_id)})
        self.assertFalse(self.store.data["pending"])
        await self.emit(original)
        await self.propose()
        previous = self.callback(self.buttons()["Approve"])
        await self.reload(telegram_channels=self.selection(self.other))
        self.chat = self.other
        await self.emit(previous)
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertIn("Nothing here", self.text)
        await self.propose()
        stale_listener = self.listeners["telegram_callback"]
        stale = self.callback(self.buttons()["Approve"])
        await self.reload(telegram_channels={})
        self.assertIsNone(self.reviews)
        self.assertIsNone(self.store.data)
        await stale_listener(stale)
        await self.reload(telegram_channels=self.selection(self.other))
        await self.emit(stale)
        self.assertFalse(self.writes)
        await self.propose()
        await self.stop()
        await async_remove_entry(self.hass, self.entry)
        self.assertIsNone(self.store.data)

    async def test_changed_destination_while_offline_requires_verified_cleanup(self):
        await self.propose()
        old = self.callback(self.buttons()["Approve"])
        listener = self.listeners["telegram_callback"]
        await self.stop()
        self.store.drop = True
        self.entry.options = {
            **self.entry.options,
            "telegram_channels": {self.owner.id: {**self.channel, "chat_id": self.other}},
        }
        await self.start()
        self.assertIsNone(self.reviews)
        self.assertFalse(self.listeners)
        await listener(old)
        self.assertEqual(self.mid, 1)
        self.assertTrue(self.store.data["pending"])
        self.store.drop = False
        await self.reload()
        await self.emit(old)
        self.chat = self.other
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertIn("Nothing here", self.text)
        self.assertEqual(self.sent[self.mid]["chat_id"], self.other)
        self.execute.assert_not_awaited()

    async def test_incomplete_channel_never_infers_the_recipient(self):
        await self.propose()
        for missing in ("chat_id", "nonce"):
            incomplete = dict(self.channel)
            del incomplete[missing]
            await self.reload(telegram_channels={self.owner.id: incomplete})
            self.assertIsNone(self.reviews)
            self.assertFalse(self.listeners)
        self.assertIsNone(self.store.data)
        self.assertEqual(self.mid, 1)
        self.execute.assert_not_awaited()

    async def test_dropped_removal_and_same_recipient_reselection_do_not_revive(self):
        for disconnect in (True, False):
            with self.subTest(disconnect=disconnect):
                key = await self.propose()
                old = self.callback(self.buttons()["Approve"])
                listener = self.listeners["telegram_callback"]
                self.store.drop = True
                if disconnect:
                    await self.reload(telegram_channels={})
                await self.reload(telegram_channels=self.selection(self.chat))
                self.assertIsNone(self.reviews)
                self.assertTrue(self.store.data["pending"])
                self.store.drop = False
                await self.reload()
                await listener(old)
                await self.emit(old)
                await self.emit(self.callback(PREFIX + "pending"))
                self.assertNotIn(VIEW + key, self.buttons().values())
                self.assertIn("Nothing here", self.text)
        self.execute.assert_not_awaited()

    async def test_dropped_invalidation_keeps_only_uncertain_attempt_on_recovery(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        await self.propose(replace(self.proposal, action="another action"))
        old = self.callback(self.buttons()["Approve"])
        self.store.drop = True
        self.entry.options = {**self.entry.options, "telegram_channels": {}}
        self.assertEqual(len(self.store.data["pending"]), 2)
        await self.emit(old)
        await self.reload(telegram_channels=self.selection(self.other))
        self.assertIsNone(self.reviews)
        self.chat = self.other
        self.store.drop = False
        await self.reload()
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertIn("Nothing here", self.text)
        self.assertEqual(self.store.data["pending"], [])
        self.assertIn(key, self.store.data["unresolved"])
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose()
        self.check.assert_awaited_once_with(key, self.proposal)
        self.execute.assert_awaited_once()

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

    async def test_failed_release_keeps_the_durable_reservation(self):
        async def stop_before_submission(key, proposal):
            self.store.drop = True
            return Outcome.NOT_SUBMITTED

        self.execute.side_effect = stop_before_submission
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        with self.assertRaisesRegex(RuntimeError, "not persisted"):
            await self.emit(old)
        self.assertTrue(self.store.data["pending"][0]["uncertain"])
        self.store.drop = False
        await self.reload()
        await self.emit(old)
        await self.open_request(key)
        self.assertIn("Check result", self.buttons())
        self.assertNotIn("Approve", self.buttons())
        self.execute.assert_awaited_once()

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

    def test_retry_identity_preserves_dates_wall_times_and_exact_fields(self):
        def at(start):
            return replace(self.proposal, start=start)

        local = at("2026-06-09T09:00")
        self.assertTrue(local.same_write(at("2026-06-09T09:00:00.000")))
        self.assertFalse(local.same_write(self.proposal))
        self.assertFalse(at("2026-06-09").same_write(at("2026-06-09T00:00")))
        self.assertFalse(at("2026-06-09").same_write(at("2026-06-09T00:00Z")))
        self.assertFalse(at("legacy start").same_write(at("legacy end")))
        self.assertTrue(at("legacy start").same_write(at("legacy start")))
        self.assertFalse(at("2026-06-09T10:00+00:60").same_write(self.proposal))
        first = replace(
            self.proposal, time_zone="America/New_York",
            start="2026-11-01T01:30:00-04:00", end="2026-11-01T02:30:00-05:00",
        )
        second = replace(first, start="2026-11-01T01:30-05:00")
        self.assertFalse(first.same_write(second))
        for change in (
            {"start": "2026-06-09T09:00:00.0000001Z"},
            {"end": "2026-06-09T09:45:01Z"},
            {"action": "delete"}, {"destination": "other"}, {"resource": "item"},
            {"source": self.proposal.source.upper()}, {"title": "planning"},
            {"provider": "yandex"}, {"attendees": self.proposal.attendees[:1]},
            {"identity": "google:" + uuid4().hex}, {"time_zone": "Europe/London"},
            {"content": self.proposal.content + " "},
        ):
            with self.subTest(change=change):
                other = replace(self.proposal, **change)
                self.assertFalse(self.proposal.same_write(other))

    def test_calendar_retry_keeps_opaque_identifiers_and_other_features_exact(self):
        guest, other = self.proposal.attendees
        opaque = "Room@Local"
        mixed = replace(self.proposal, attendees=(guest, opaque))
        retry = replace(mixed, attendees=(opaque, guest.upper(), guest))
        self.assertTrue(mixed.same_write(retry))
        for value in (opaque.lower(), opaque + " ", other):
            with self.subTest(value=value):
                changed = replace(mixed, attendees=(value, guest))
                self.assertFalse(mixed.same_write(changed))
        for feature in ("mail", "tasks"):
            proposal = replace(self.proposal, feature=feature)
            for attendees in (
                (other, guest), (guest.upper(), other), (guest, other, guest)
            ):
                with self.subTest(feature=feature, attendees=attendees):
                    changed = replace(proposal, attendees=attendees)
                    self.assertFalse(proposal.same_write(changed))

    async def test_equivalent_intervals_stay_blocked_after_reload_and_rebinding(self):
        guest, other = self.proposal.attendees
        retries = (
            replace(self.proposal, attendees=(other, guest)),
            replace(self.proposal, attendees=(guest, other, guest)),
            replace(self.proposal, attendees=(guest.upper(), other)),
            replace(self.proposal, start="2026-06-09T09:00:00.000+00:00"),
            replace(self.proposal, end="2026-06-09T09:45:00Z"),
            replace(
                self.proposal, start="2026-06-09T14:30:00+05:30",
                end="2026-06-09T05:45:00-04:00",
            ),
        )
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        self.refresh.reset_mock()
        for detached in (False, True):
            if detached:
                await self.reload(telegram_channels=self.selection(self.other))
                self.chat = self.other
            for retry in retries:
                with self.assertRaisesRegex(Problem, "uncertain"):
                    await self.propose(retry)
                await self.reload()
            self.assertEqual(self.check.await_count, len(retries) if detached else 0)
        for call in self.check.await_args_list:
            self.assertEqual(call.args, (key, self.proposal))
        self.refresh.assert_not_awaited()
        self.execute.assert_awaited_once_with(key, self.proposal)
        self.execute.side_effect = self.write
        later = replace(retries[-1], end="2026-06-09T05:45:01-04:00")
        new = await self.propose(later)
        await self.tap("Approve")
        self.assertEqual(self.execute.await_count, 2)
        self.execute.assert_awaited_with(new, later)
        changed = replace(self.proposal, attendees=(other, "third@example.invalid"))
        distinct = await self.propose(changed)
        await self.tap("Approve")
        self.assertEqual(self.execute.await_count, 3)
        self.execute.assert_awaited_with(distinct, changed)
        self.assertIn(key, self.store.data["unresolved"])

    async def test_reordered_retry_after_confirmed_absence_needs_exact_review(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        await self.reload(telegram_channels=self.selection(self.other))
        self.chat = self.other
        self.check.return_value = Outcome.NOT_APPLIED
        guest, other = self.proposal.attendees
        retry = replace(self.proposal, attendees=(other, guest))
        new = await self.propose(retry)
        self.assertNotEqual(new, key)
        self.check.assert_awaited_once_with(key, self.proposal)
        self.assertFalse(self.store.data["unresolved"])
        self.assertIn(json.dumps([other, guest]), self.text)
        stale = self.callback(self.buttons()["Approve"])
        self.assertEqual(await self.propose(), new)
        await self.emit(stale)
        self.assertIn(json.dumps([guest, other]), self.text)

        # An equivalent attendee set cannot authorize a refreshed snapshot.
        attendees = (other.upper(), guest, other)
        revised = replace(retry, attendees=attendees)
        self.refresh.side_effect = lambda p: revised
        old = self.callback(self.buttons()["Approve"])
        await self.emit(old)
        await self.emit(old)
        self.execute.assert_awaited_once_with(key, self.proposal)
        self.assertIn(json.dumps(attendees), self.text)
        saved = self.store.data["pending"][0]["proposal"]
        self.assertEqual(saved["attendees"], list(attendees))
        self.assertEqual(Proposal.load(saved), revised)

        await self.reload()
        await self.open_request(new)
        self.assertIn(json.dumps(attendees), self.text)
        self.execute.side_effect = self.write
        await self.tap("Approve")
        self.assertEqual(self.execute.await_count, 2)
        self.execute.assert_awaited_with(new, revised)
        self.assertEqual(self.writes[0][:2], (new, revised))

    async def test_equivalent_refresh_still_needs_exact_review(self):
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        revised = replace(self.proposal, end="2026-06-09T09:45:00.000Z")
        self.refresh.side_effect = lambda p: revised
        await self.emit(old)
        await self.emit(old)
        self.execute.assert_not_awaited()
        self.assertIn(revised.end, self.text)
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, revised)

    async def test_edits_and_refresh_cannot_converge_on_an_uncertain_interval(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        retry = replace(
            self.proposal, start="2026-06-09T09:00:00Z",
            attendees=self.proposal.attendees[::-1],
        )
        for detached in (False, True):
            if detached:
                await self.reload(telegram_channels=self.selection(self.other))
                self.chat = self.other
            other = await self.propose(replace(retry, content="Different"))
            await self.tap("Edit content")
            code = re.search(r"<code>(sec-[^<]+)</code>", self.text)[1]
            edit = self.event("telegram_text", text=code + " " + retry.content)
            await self.emit(edit)
            self.assertIn("Unavailable", self.text)
            await self.open_request(other)
            self.assertIn("Different", self.text)
            self.refresh.side_effect = lambda p: retry
            await self.tap("Approve")
            self.assertIn("Unavailable", self.text)
            with self.assertRaisesRegex(Problem, "uncertain"):
                await self.propose(replace(retry, content="Before refresh"))
            self.refresh.side_effect = lambda p: p
            await self.open_request(other)
            self.assertIn("Different", self.text)
            await self.tap("Reject")
        self.execute.assert_awaited_once_with(key, self.proposal)
        self.check.assert_awaited_once_with(key, self.proposal)

    async def test_saved_retry_cannot_execute_or_survive_a_positive_receipt(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        retry = await self.propose(replace(self.proposal, start="2026-06-09T09:01Z"))
        # An older release could already have saved both representations.
        saved = self.store.data["pending"][1]["proposal"]
        saved["start"] = "2026-06-09T09:00Z"
        saved["attendees"].reverse()
        await self.reload()
        await self.open_request(retry)
        await self.tap("Approve")
        self.assertIn("Unavailable", self.text)
        await self.open_request(retry)
        stale = self.callback(self.buttons()["Approve"])
        await self.open_request(key)
        self.check.return_value = Outcome.APPLIED
        await self.tap("Check result")
        await self.emit(stale)
        self.assertFalse(self.store.data["pending"])
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def uncertain_deletion(self, *, detached=True):
        deletion = replace(self.proposal, action="delete event", resource="event-1")
        self.execute.side_effect = TimeoutError
        key = await self.propose(deletion)
        await self.tap("Approve")
        if detached:
            await self.reload(telegram_channels=self.selection(self.other))
            self.chat = self.other
        self.refresh.reset_mock()
        self.refresh.side_effect = lambda p: None
        return key, deletion

    async def test_detached_deletion_receipt_precedes_missing_target_refresh(self):
        key, deletion = await self.uncertain_deletion()
        self.check.side_effect = [TimeoutError, None, Outcome.APPLIED]
        before = self.mid
        for status in ("uncertain", "uncertain", "applied"):
            await self.reload()
            with self.assertRaisesRegex(Problem, status):
                await self.propose(replace(deletion, revision="gone"))
            self.check.assert_awaited_with(key, deletion)
            unresolved = self.store.data["unresolved"]
            self.assertEqual(key in unresolved, status == "uncertain")
        await self.reload()
        self.assertEqual(self.check.await_count, 3)
        self.assertEqual(self.mid, before)
        self.assertFalse(self.store.data["unresolved"])
        self.assertFalse(self.store.data["pending"])
        self.assertFalse(self.store.data["history"])
        self.refresh.assert_not_awaited()
        self.execute.assert_awaited_once_with(key, deletion)

    async def test_detached_absence_needs_fresh_snapshot_and_manual_approval(self):
        key, deletion = await self.uncertain_deletion()
        self.check.return_value = Outcome.NOT_APPLIED
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose(deletion)
        self.refresh.assert_awaited_once_with(deletion)
        await self.reload()
        self.assertFalse(self.store.data["unresolved"])
        self.assertFalse(self.store.data["pending"])
        self.refresh.side_effect = lambda p: p
        new = await self.propose(deletion)
        self.assertNotEqual(key, new)
        self.check.assert_awaited_once_with(key, deletion)
        self.execute.assert_awaited_once_with(key, deletion)
        self.execute.side_effect = self.write
        await self.tap("Approve")
        self.execute.assert_awaited_with(new, deletion)
        self.assertEqual(self.execute.await_count, 2)

    async def test_detached_lookup_requires_current_grants_binding_and_handler(self):
        key, deletion = await self.uncertain_deletion()
        for caller in (self.owner, self.proposer):
            caller.is_active = False
            with self.assertRaisesRegex(Problem, "no_access"):
                await self.propose(deletion)
            caller.is_active = True
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose(replace(deletion, binding=uuid4().hex))
        self.check.assert_not_awaited()
        before = self.mid

        async def revoke(*args):
            self.proposer.is_active = False
            return Outcome.APPLIED

        self.check.side_effect = revoke
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose(deletion)
        self.proposer.is_active = True

        async def swap(*args):
            self.unregister["calendars"]()
            self.register(self.profile, replace(self.handler))
            return Outcome.NOT_APPLIED

        self.check.side_effect = swap
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(deletion)
        await self.reload()
        self.assertIn(key, self.store.data["unresolved"])
        self.assertEqual(self.mid, before)
        self.assertEqual(self.check.await_count, 2)
        self.refresh.assert_not_awaited()
        self.execute.assert_awaited_once_with(key, deletion)

    async def test_active_lookup_losing_owner_cannot_clear_uncertainty(self):
        key, deletion = await self.uncertain_deletion(detached=False)

        async def revoke(*args):
            self.owner.is_active = False
            return Outcome.APPLIED

        self.check.side_effect = revoke
        before = self.mid
        await self.tap("Check result")
        self.assertEqual(self.mid, before)
        self.owner.is_active = True
        await self.reload()
        await self.open_request(key)
        self.check.side_effect = [TimeoutError, Outcome.APPLIED]
        await self.tap("Check result")
        await self.tap("Check result")
        self.assertEqual(self.check.await_count, 3)
        self.assertFalse(self.store.data["pending"])
        self.refresh.assert_not_awaited()
        self.execute.assert_awaited_once_with(key, deletion)

    async def test_detached_absence_must_be_durable_before_refresh(self):
        key, deletion = await self.uncertain_deletion()
        self.check.return_value = Outcome.NOT_APPLIED
        self.store.drop = True
        with self.assertRaisesRegex(RuntimeError, "not persisted"):
            await self.propose(deletion)
        self.store.drop = False
        await self.reload()
        self.assertIn(key, self.store.data["unresolved"])
        self.refresh.assert_not_awaited()
        self.execute.assert_awaited_once_with(key, deletion)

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
        await self.reload(telegram_channels={})
        await self.reload(telegram_channels=self.selection(self.other))
        self.chat = self.other
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertNotIn(VIEW + key, self.buttons().values())
        changed = replace(
            self.proposal, revision="v2", attendees=self.proposal.attendees[::-1]
        )
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(changed)
        self.check.assert_awaited_once_with(key, self.proposal)
        self.check.return_value = Outcome.APPLIED
        with self.assertRaisesRegex(Problem, "applied"):
            await self.propose(changed)
        self.assertEqual(self.execute.await_count, 1)
        self.assertFalse(self.store.data["pending"])
        self.assertFalse(self.store.data["unresolved"])

    async def test_revoked_proposer_allows_only_owner_lookup_after_restart(self):
        key = await self.propose()
        self.execute.side_effect = TimeoutError
        original = self.callback(self.buttons()["Approve"])
        await self.emit(original)
        revoked = {**self.profile, "feature_propose": {}}
        await self.reload(accounts={"blue": revoked})
        await self.emit(original)
        await self.open_request(key)
        self.assertEqual(
            set(self.buttons()), {"Check result", "Pending requests", "Secretary"}
        )
        await self.tap("Check result")
        self.check.assert_awaited_once_with(key, self.proposal)
        self.assertIn("Check result", self.buttons())
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose()

        self.hass.auth.async_get_users.return_value = [self.owner]
        await self.reload(accounts={"blue": self.profile})
        await self.open_request(key)
        self.check.return_value = Outcome.NOT_APPLIED
        await self.tap("Check result")
        self.assertEqual(self.check.await_count, 2)
        self.assertIn("No change confirmed", self.text)
        self.assertNotIn("Approve", self.buttons())
        self.assertFalse(self.store.data["pending"])
        await self.emit(original)
        self.execute.assert_awaited_once()

    async def test_lookup_needs_active_owner_and_current_read_rights(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        check = self.callback(self.buttons()["Check result"])
        self.owner.is_active = False
        await self.emit(check)
        self.owner.is_active = True
        self.proposer.is_active = False
        await self.reload(accounts={"blue": {**self.profile, "feature_read": {}}})
        await self.emit(self.callback(PREFIX + "pending"))
        self.assertNotIn(VIEW + key, self.buttons().values())
        before = self.mid
        await self.emit(self.callback(VIEW + key))
        await self.emit(check)
        self.assertEqual(self.mid, before)
        self.check.assert_not_awaited()

        await self.reload(accounts={"blue": self.profile})
        await self.open_request(key)
        self.check.return_value = Outcome.APPLIED
        await self.tap("Check result")
        self.check.assert_awaited_once_with(key, self.proposal)
        self.assertFalse(self.store.data["pending"])
        self.execute.assert_awaited_once()

    async def test_proposer_revoked_during_reservation_cannot_write(self):
        await self.propose()
        save = self.store.async_save

        async def revoke(data):
            await save(data)
            self.proposer.is_active = False

        self.store.async_save = revoke
        await self.tap("Approve")
        self.execute.assert_not_awaited()
        self.assertNotIn("Check result", self.buttons())
        self.assertFalse(self.store.data["pending"][0]["uncertain"])

    async def test_execution_and_reconciliation_absence_are_not_interchangeable(self):
        self.execute.side_effect = [Outcome.NOT_APPLIED]
        await self.propose()
        await self.tap("Approve")
        self.assertIn("Check result", self.buttons())
        self.check.return_value = Outcome.NOT_SUBMITTED
        await self.tap("Check result")
        self.assertTrue(self.store.data["pending"][0]["uncertain"])
        self.assertNotIn("Approve", self.buttons())
        self.check.return_value = Outcome.NOT_APPLIED
        await self.tap("Check result")
        self.assertFalse(self.store.data["pending"][0]["uncertain"])
        self.execute.assert_awaited_once()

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

    async def test_eleven_calendar_pages_fit_and_navigate_in_both_languages(self):
        calendars = [f"calendar-{n}" for n in range(11)]
        accounts = {"blue": {**self.profile, "calendars": calendars}}
        self.browse.side_effect = lambda section, cal: f"<{cal}>" + "x" * 400
        for language, title, forward, back in (
            ("en", "Agenda", "Next", "Previous"),
            ("ru", "Расписание", "Далее", "Назад"),
        ):
            await self.reload(accounts=accounts, language=language)
            await self.emit(self.event("telegram_command", command=COMMAND))
            await self.tap(title)
            self.assertNotIn(back, self.buttons())
            for index, calendar in enumerate(calendars, 1):
                if index > 1:
                    await self.tap(forward)
                self.assertIn(f"{title} · {index}/11", self.text)
                self.assertIn(f"&lt;{calendar}&gt;" + "x" * 400, self.text)
                self.assertLessEqual(len(self.text.encode("utf-16-le")), 4096 * 2)
                for token in self.buttons().values():
                    self.assertLessEqual(len(token.encode()), 64)
                    self.assertNotIn(calendar, token)
                self.browse.assert_awaited_with("agenda", calendar)
            self.assertNotIn(forward, self.buttons())
            await self.tap(back)
            self.assertIn("&lt;calendar-9&gt;", self.text)
        self.assertEqual(self.browse.await_count, 24)
        self.execute.assert_not_awaited()

    async def test_browse_rejects_stale_forged_or_unauthorized_navigation(self):
        profile = {**self.profile, "calendars": ["team", "other"]}
        await self.reload(accounts={"blue": profile})
        await self.emit(self.event("telegram_command", command=COMMAND))
        await self.tap("Invitations")
        token = self.buttons()["Next"]
        next_page = self.callback(token)
        await self.emit(self.callback(token, mid=self.mid + 1))
        await self.emit(self.callback(PAGE + uuid4().hex))
        await self.emit(self.callback(token, user_id=self.other))
        self.owner.is_active = False
        await self.emit(next_page)
        self.owner.is_active = True
        self.assertEqual(self.browse.await_count, 1)
        await asyncio.gather(self.emit(next_page), self.emit(next_page))
        self.assertEqual(self.browse.await_count, 2)
        self.browse.assert_awaited_with("invitations", "other")
        back = self.callback(self.buttons()["Previous"])
        await self.reload()
        await self.emit(back)
        self.assertEqual(self.browse.await_count, 2)

        # The selected target loses access while the read is in flight.
        async def revoke(section, calendar):
            self.entry.options = {**self.entry.options, "accounts": {}}
            return "private result"

        self.browse.side_effect = revoke
        before = self.mid
        await self.emit(self.callback(PREFIX + "agenda"))
        self.assertEqual(self.browse.await_count, 3)
        self.assertEqual(self.mid, before)
        self.execute.assert_not_awaited()

    async def test_navigation_cannot_follow_a_reinstalled_handler(self):
        profile = {**self.profile, "calendars": ["team", "other"]}
        await self.reload(accounts={"blue": profile})
        await self.emit(self.event("telegram_command", command=COMMAND))
        await self.tap("Agenda")
        stale = self.callback(self.buttons()["Next"])
        self.unregister["calendars"]()
        self.register(profile, self.handler)
        await self.emit(stale)
        self.browse.assert_awaited_once_with("agenda", "team")
        await self.emit(self.callback(PREFIX + "agenda"))
        await self.tap("Next")
        self.browse.assert_awaited_with("agenda", "other")

    async def test_mixed_accounts_and_one_oversized_summary_leave_navigation(self):
        green = {
            **self.profile,
            "provider": "yandex",
            "binding": uuid4().hex,
            "identity": "yandex:" + uuid4().hex,
        }
        hidden = {**self.profile, "feature_read": {}}
        other = AsyncMock(return_value="Other summary")
        self.register(green, replace(self.handler, browse=other), "green", "mail")
        self.browse.side_effect = lambda *_: "😀" * 3000
        await self.reload(
            accounts={"blue": self.profile, "hidden": hidden, "green": green},
            language="ru",
        )
        await self.emit(self.event("telegram_command", command=COMMAND))
        await self.tap("Почта")
        self.assertIn("1/2", self.text)
        self.assertIn("Сводка слишком длинная", self.text)
        self.assertNotIn("hidden", self.text)
        other.assert_not_awaited()
        await self.tap("Далее")
        other.assert_awaited_once_with("mail", None)
        self.assertIn("green", self.text)
        self.assertIn("Other summary", self.text)
        self.assertNotIn("blue", self.text)
        self.assertNotIn("Далее", self.buttons())
        self.browse.assert_awaited_once_with("mail", None)
        self.execute.assert_not_awaited()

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

    def task_proposal(self):
        return replace(
            self.proposal, feature="tasks", action="create", source="mock",
            destination="list", title="Private title", content="Private notes",
            attendees=(), start="", end="", time_zone="", conflicts=(),
        )

    async def test_unmarked_custom_tasks_keep_common_actions_and_exact_edits(self):
        for action in ("create", "edit", "complete"):
            custom = replace(self.task_proposal(), action=action)
            key = await self.propose(custom)
            stale = self.callback(self.buttons()["Approve"])
            self.assertIs(self.store.data["pending"][0]["proposal"].pop("builtin"), False)
            await self.reload()
            await self.emit(stale)
            await self.open_request(key)
            self.assertIn(custom.title, self.text)
            await self.tap("Edit content")
            code = re.search(r"<code>(sec-[^<]+)</code>", self.text)[1]
            content = "First\r\nSecond"
            await self.emit(self.event("telegram_text", text=code + " " + content))
            self.assertIn(r"First\r\nSecond", self.text)
            self.assertIs(self.store.data["pending"][0]["proposal"]["builtin"], False)
            await self.tap("Approve")
            self.execute.assert_awaited_with(key, replace(custom, content=content))
        self.assertEqual(self.execute.await_count, 3)

    async def test_unmarked_custom_task_receipt_stays_with_the_custom_handler(self):
        custom = self.task_proposal()
        self.execute.side_effect = TimeoutError
        key = await self.propose(custom)
        await self.tap("Approve")
        row, = self.store.data["pending"]
        row["proposal"].pop("builtin")
        await self.reload()
        self.check.return_value = Outcome.APPLIED
        await self.open_request(key)
        await self.tap("Check result")
        self.check.assert_awaited_once_with(key, custom)
        self.execute.assert_awaited_once_with(key, custom)
        self.assertFalse(self.store.data["pending"])

    async def test_legacy_task_shape_never_proves_ownership_to_custom_handler(self):
        lookalike = replace(
            self.task_proposal(), source="google", revision="new", list_title="Private list"
        )
        key = await self.propose(lookalike)
        old = self.callback(self.buttons()["Approve"])
        await self.tap("Edit content")
        code = re.search(r"<code>(sec-[^<]+)</code>", self.text)[1]
        row, = self.store.data["pending"]
        self.assertIs(row["proposal"].pop("builtin"), False)
        for changes in (
            {"source": "mock"}, {"revision": "v1"}, {"resource": "unexpected"},
            {"conflicts": ["custom"]}, {"provider": "yandex"}, {"title": ""},
            {"action": "edit"}, {"action": "complete"}, {"action": "other"},
        ):
            self.assertIs(Proposal.load({**row["proposal"], **changes}).builtin, False)
        for action in ("edit", "complete"):
            self.assertIsNone(Proposal.load({
                **row["proposal"], "action": action, "resource": "item", "revision": "v1",
            }).builtin)

        self.refresh.reset_mock()
        await self.reload()
        await self.emit(old)
        await self.emit(self.event("telegram_text", text=code + " changed"))
        await self.open_request(key)
        self.assertNotIn("Private", self.text)
        self.assertNotIn("Approve", self.buttons())
        self.assertNotIn("Edit content", self.buttons())
        stale = self.callback(self.buttons()["Reject"])
        await self.tap("Decide later")
        await self.emit(stale)
        # Saving unrelated work must not turn unknown ownership into a boolean.
        await self.propose()
        self.assertIsNone(self.store.data["pending"][0]["proposal"]["builtin"])
        self.refresh.assert_awaited_once_with(self.proposal)
        await self.reload()
        await self.open_request(key)
        stale = self.callback(self.buttons()["Reject"])
        self.unregister["tasks"]()
        self.register(self.profile, self.handler, feature="tasks")
        await self.emit(stale)
        await self.open_request(key)
        await self.tap("Reject")
        self.assertEqual(self.store.data["history"][0]["status"], "rejected")
        self.execute.assert_not_awaited()
        self.check.assert_not_awaited()

    async def test_unmarked_task_attempt_blocks_custom_retry_after_detachment(self):
        custom = replace(self.task_proposal(), source="google", revision="new")
        key = await self.propose(custom)
        self.execute.side_effect = TimeoutError
        await self.tap("Approve")
        row, = self.store.data["pending"]
        row["proposal"].pop("builtin")
        self.refresh.reset_mock()
        self.check.return_value = Outcome.APPLIED
        await self.reload()
        await self.open_request(key)
        self.assertNotIn("Private", self.text)
        self.assertNotIn("Reject", self.buttons())
        await self.tap("Check result")
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(custom)
        profile = {**self.profile, "binding": uuid4().hex}
        await self.reload(accounts={"blue": profile})
        self.register(profile, self.handler, feature="tasks")
        await self.reload()
        self.assertIsNone(self.store.data["unresolved"][key]["builtin"])
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(replace(custom, binding=profile["binding"]))
        self.check.assert_not_awaited()
        self.refresh.assert_not_awaited()
        self.execute.assert_awaited_once_with(key, custom)

    async def test_mail_and_task_routes_receive_only_reviewed_payload(self):
        for feature, destination in (
            ("mail", "guest@example.invalid"),
            ("tasks", "queue"),
        ):
            proposal = Proposal(
                account="blue",
                provider="google",
                binding=self.profile["binding"],
                identity=self.profile["identity"],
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
