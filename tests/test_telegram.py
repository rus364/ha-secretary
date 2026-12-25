"""Exercise Bot API updates and the service lifecycle with synthetic HA boundaries."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import DEFAULT, AsyncMock, patch
from uuid import uuid4

from custom_components.secretary import (
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
    mail,
    mail_google,
    review,
    telegram,
    telegram_bot_api as api,
    watch,
)
from custom_components.secretary.accounts import Connection, bound, set_binding
from custom_components.secretary.approvals import (
    LIFETIME,
    MAIL_SEND,
    MAX_HISTORY,
    MAX_PENDING,
    SECTIONS,
    Book,
    Handler,
    Meeting,
    Outcome,
    Proposal,
    status_key,
)
from custom_components.secretary.flow_helpers import apply_telegram_bot
from custom_components.secretary.mail_model import MAIL_REPLY
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import digest, scopes
from custom_components.secretary.settings import (
    Account,
    TelegramBotConfig,
    account_options,
    telegram_channel_options,
)
from custom_components.secretary.telegram_ui import (
    COMMAND, DECIDE, NAV, PAGE, PREFIX, VIEW, Listing, MenuAction, Row,
)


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


def plain(label):
    """A button label without its icon."""
    return label if label[0].isalnum() else label.partition(" ")[2]


def private_chat():
    return (uuid4().int >> 80) + 1


def mock_channels(test, book):
    stores = {digest(test.owner.id): book}
    notebooks = {}

    def store(hass, entry_id, suffix="owners"):
        return stores.setdefault(suffix, MemoryStore())

    def notebook(hass, key):
        return notebooks.setdefault(key, MemoryStore())

    test.enterContext(patch.object(telegram, "_store", side_effect=store))
    test.enterContext(patch.object(watch, "_store", side_effect=notebook))
    test.enterContext(patch.object(telegram, "_schedule_expiry", return_value=lambda: None))
    test.enterContext(patch.object(api.BotPoller, "start"))
    return stores


def message(chat, text, *, reply_to=None, **sender):
    update = {"message": {
        "chat": {"id": chat, "type": "private"}, "from": {"id": chat, **sender}, "text": text,
    }}
    if reply_to is not None:
        update["message"]["reply_to_message"] = {"message_id": reply_to}
    return update


def callback(chat, value, mid, *, user_id=None, kind="private"):
    return {"callback_query": {
        "id": uuid4().hex, "data": value, "from": {"id": chat if user_id is None else user_id},
        "message": {"message_id": mid, "chat": {"id": chat, "type": kind}},
    }}


def rendered_actions(hass, chat, mid, buttons):
    """Find rendered tokens by action when labels depend on language or list position."""
    runtime = hass.data[telegram._SERVICE]
    screen = runtime.reviews[runtime.owners[chat]]._screens[mid]
    return {screen[token]: token for token in buttons.values()}


def channels(owner, chat):
    return {owner: {"owner_id": owner, "chat_id": chat, "nonce": uuid4().hex}}


def telegram_options(owner, chat):
    return {
        "telegram_bot": {
            "bot_id": private_chat(), "username": "test_bot", "token": uuid4().hex,
        },
        "telegram_channels": channels(owner, chat),
    }


class BotApiTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = NS(
            data={}, async_create_background_task=lambda coro, name: asyncio.create_task(coro, name=name)
        )
        self.bot = TelegramBotConfig(uuid4().hex, private_chat(), "test_bot")
        self.owner, self.chat = uuid4().hex, private_chat()
        self.status, self.result = 200, True
        self.requests = []
        self.enterContext(patch.object(api, "_session", return_value=NS(post=self.post)))
        self.enterContext(patch.object(api, "_timeout", side_effect=lambda wait: wait + 10))

    @asynccontextmanager
    async def post(self, url, *, json, timeout, allow_redirects):
        self.requests.append((url, json, timeout, allow_redirects))

        async def chunks(_size):
            if isinstance(self.result, Exception):
                raise self.result
            yield self.encode()

        yield NS(status=self.status, content=NS(iter_chunked=chunks))

    def encode(self):
        return json.dumps({"ok": True, "result": self.result}).encode()

    def test_command_ignores_surrounding_whitespace_and_preserves_edit_text(self):
        for value in ("/secretary ", " /secretary\n"):
            for reply_to in (None, 7):
                self.assertEqual(
                    api.parse_update(message(self.chat, value, reply_to=reply_to)),
                    api.Incoming(self.chat, COMMAND),
                )
        self.assertIsNone(api.parse_update(message(self.chat, "/secretary extra")))
        edit = " body with trailing space "
        self.assertEqual(
            api.parse_update(message(self.chat, edit, reply_to=7)),
            api.Incoming(self.chat, edit, reply_to=7),
        )
        for reply_to in (None, False, "7", -1):
            self.assertIsNone(api.parse_update(message(self.chat, edit, reply_to=reply_to)))
        self.assertIsNone(api.parse_update(message(self.chat, "sec-code replacement")))

    def test_slash_text_and_bot_commands_are_distinct(self):
        for text in ("/srv/reports is the new location", "/" + "a" * 33, "/doc.txt", "/"):
            with self.subTest(text=text):
                incoming = api.parse_update(message(self.chat, text), allow_text=True)
                self.assertEqual(incoming, api.Incoming(self.chat, text))
        for command in ("/unknown", " /Other_2@demo_bot next", "/" + "a" * 32):
            with self.subTest(command=command):
                self.assertIsNone(api.parse_update(message(self.chat, command), allow_text=True))

    def test_start_help_and_unsupported_messages(self):
        for text in ("/start", " /start\n", "/start@test_bot", "/help", "/help@test_bot"):
            for allow_text in (False, True):
                with self.subTest(text=text, allow_text=allow_text):
                    self.assertEqual(
                        api.parse_update(message(self.chat, text), allow_text=allow_text),
                        api.Incoming(self.chat, COMMAND),
                    )
        for text in (
            "/start code", "/start  code", "/start@test_bot code",
            "/help extra", "/help@test_bot extra", "/other",
        ):
            with self.subTest(text=text):
                self.assertIsNone(api.parse_update(message(self.chat, text), allow_text=True))

        code = api.start_pairing(self.hass, self.owner, self.bot.bot_id)
        pairing = message(self.chat, "/start " + code)
        self.assertIsNone(api.parse_update(pairing, allow_text=True))
        self.assertTrue(api._manager(self.hass).receive(self.bot.bot_id, pairing))

        def raw(message_id, **fields):
            return {"message": {
                "chat": {"id": self.chat, "type": "private"},
                "from": {"id": self.chat}, "message_id": message_id,
                "date": 1800000000, **fields,
            }}

        for field in (
            "photo", "document", "sticker", "video", "video_note", "animation",
            "audio", "location", "venue", "contact", "poll", "dice",
        ):
            update = raw(7, **{field: {"file_id": "private-file"}})
            with self.subTest(field=field):
                self.assertEqual(
                    api.parse_update(update, allow_text=True),
                    api.Incoming(self.chat, "", unsupported=True, date=1800000000),
                )
                self.assertIsNone(api.parse_update(update, allow_text=False))
        caption = raw(8, photo=[{"file_id": "private-file"}], caption="private words")
        incoming = api.parse_update(caption, allow_text=True)
        self.assertTrue(incoming.unsupported)
        self.assertNotIn("private", repr(incoming))
        album = raw(9, photo=[], media_group_id="album-1")
        self.assertEqual(
            api.parse_update(album, allow_text=True),
            api.Incoming(
                self.chat, "", unsupported=True, media_group_id="album-1", date=1800000000,
            ),
        )
        invalid_voice = raw(10, voice={"file_id": "", "duration": 0})
        self.assertTrue(api.parse_update(invalid_voice, allow_text=True).unsupported)
        self.assertIsNone(api.parse_update(invalid_voice, allow_text=False))
        for field in ("pinned_message", "new_chat_members", "new_chat_title"):
            with self.subTest(service=field):
                self.assertIsNone(api.parse_update(raw(11, **{field: {}}), allow_text=True))
        group = raw(12, photo=[])
        group["message"]["chat"]["type"] = "group"
        self.assertIsNone(api.parse_update(group, allow_text=True))
        self.assertIsNone(api.parse_update(raw(13), allow_text=True))

    def test_forward_provenance_and_quote_are_parsed_separately(self):
        for field in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name",
                      "forward_date", "is_automatic_forward"):
            with self.subTest(field=field):
                update = message(self.chat, "Third-party text", reply_to=7)
                update["message"][field] = True
                update["message"]["reply_to_message"]["text"] = "Quoted text"
                self.assertEqual(
                    api.parse_update(update, allow_text=True),
                    api.Incoming(self.chat, "Third-party text", reply_to=7, reply_text="Quoted text", forwarded=True),
                )
                update["message"]["text"] = COMMAND
                self.assertNotEqual(api.parse_update(update, allow_text=True), api.Incoming(self.chat, COMMAND))
        update = message(self.chat, "Owner text", reply_to=7)
        update["message"]["reply_to_message"]["forward_origin"] = {"type": "user"}
        self.assertFalse(api.parse_update(update).forwarded)

    def test_message_date_is_a_positive_integer_from_the_incoming_message(self):
        timestamp = 1800000000
        reply = message(self.chat, "Sample reply", reply_to=7)
        reply["message"].update(date=timestamp, forward_date=timestamp - 60)
        reply["message"]["reply_to_message"]["date"] = timestamp - 120
        self.assertEqual(api.parse_update(reply).date, timestamp)

        update = message(self.chat, "Sample chat")
        self.assertIsNone(api.parse_update(update, allow_text=True).date)
        for value, expected in ((timestamp, timestamp), (True, None), (0, None),
                                (-1, None), (str(timestamp), None), (float(timestamp), None)):
            with self.subTest(value=value):
                update["message"]["date"] = value
                self.assertEqual(api.parse_update(update, allow_text=True).date, expected)

    async def test_transport_groups_number_buttons_and_sends_a_separate_forced_reply(self):
        self.result = {"chat": {"id": self.chat}, "message_id": 7}
        args = self.hass, self.bot.token, self.chat
        rows = [("1:sec:p1", "2:sec:p2"), "Team: design, planning:sec:n3"]
        self.assertEqual(await api.async_send_message(*args, "Page", rows), 7)
        self.assertEqual(self.requests[-1][1]["reply_markup"]["inline_keyboard"], [[
            {"text": "1", "callback_data": "sec:p1"},
            {"text": "2", "callback_data": "sec:p2"},
        ], [{"text": "Team: design, planning", "callback_data": "sec:n3"}]])
        self.assertEqual(await api.async_send_message(*args, "Reply", [], force_reply=True), 7)
        self.assertTrue(self.requests[-1][0].endswith("/sendMessage"))
        self.assertEqual(self.requests[-1][1]["reply_markup"], {"force_reply": True})
        total = len(self.requests)
        self.assertIsNone(await api.async_send_message(*args, "Page", ["X:" + "x" * 65]))
        self.assertEqual(len(self.requests), total)

    async def test_chat_action_validates_the_destination_and_returns_a_boolean(self):
        args = self.hass, self.bot.token, self.chat
        self.assertTrue(await api.async_send_chat_action(*args))
        self.assertTrue(self.requests[-1][0].endswith("/sendChatAction"))
        self.assertEqual(self.requests[-1][1], {"chat_id": self.chat, "action": "typing"})
        self.assertTrue(await api.async_send_chat_action(*args, "upload_photo"))
        self.assertEqual(self.requests[-1][1]["action"], "upload_photo")
        total = len(self.requests)
        for invalid in (0, -1, True, str(self.chat)):
            self.assertFalse(await api.async_send_chat_action(self.hass, self.bot.token, invalid))
        self.assertEqual(len(self.requests), total)
        self.result = {"ok": True}
        self.assertFalse(await api.async_send_chat_action(*args))
        self.status = 429
        self.assertFalse(await api.async_send_chat_action(*args))

    async def test_identity_commands_and_strict_delivery(self):
        token = self.bot.token
        self.result = {"id": self.bot.bot_id, "username": self.bot.username}
        self.assertEqual(await api.async_get_me(self.hass, token), (self.bot.bot_id, "test_bot"))
        self.assertEqual(self.requests[-1], (
            f"https://api.telegram.org/bot{token}/getMe", {}, 10, False,
        ))
        for bot, username in ((True, "valid"), (0, "test"), (1, "á"), (1, "bad/name"), (1, "")):
            self.result = {"id": bot, "username": username}
            with self.assertRaisesRegex(Problem, "invalid_token"):
                await api.async_get_me(self.hass, token)

        commands = [{"command": "secretary", "description": "Secretary"}]
        self.result = True
        self.assertTrue(await api.async_set_my_commands(self.hass, token, commands))
        self.assertTrue(self.requests[-1][0].endswith("/setMyCommands"))
        self.assertEqual(self.requests[-1][1], {"commands": commands})

        rows = ["Label: with colon:" + COMMAND]
        args = self.hass, token, self.chat
        self.result = {"chat": {"id": self.chat}, "message_id": 7}
        self.assertEqual(await api.async_send_message(*args, "Body", rows), 7)
        payload = {
            "chat_id": self.chat, "text": "Body", "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": [[{
                "text": "Label: with colon", "callback_data": COMMAND,
            }]]},
        }
        self.assertEqual(self.requests[-1][1], payload)
        self.assertTrue(self.requests[-1][0].endswith("/sendMessage"))
        self.assertEqual(await api.async_edit_message_text(*args, 7, "Body", rows), 7)
        self.assertEqual(self.requests[-1][1], {**payload, "message_id": 7})
        self.assertTrue(self.requests[-1][0].endswith("/editMessageText"))
        self.assertIsNone(await api.async_edit_message_text(*args, 8, "Body", rows))
        for result in (
            True, {}, {"chat": {"id": self.chat}, "message_id": True},
            {"chat": {"id": private_chat()}, "message_id": 7},
        ):
            self.result = result
            self.assertIsNone(await api.async_send_message(*args, "Body", rows))
            self.assertIsNone(await api.async_edit_message_text(*args, 7, "Body", rows))

    async def test_send_can_surface_telegram_rejection_without_treating_lost_replies_as_rejection(self):
        args = self.hass, self.bot.token, self.chat, "Body", []
        for status in (200, 400, 429, 503):
            with self.subTest(status=status):
                self.status = status
                with patch.object(self, "encode", return_value=b'{"ok": false}'):
                    self.assertIsNone(await api.async_send_message(*args))
                    with self.assertRaises(api.MessageRejected) as caught:
                        await api.async_send_message(*args, raise_rejected=True)
                    self.assertIsNone(caught.exception.__context__)
        for status, failure in ((200, TimeoutError()), (200, OSError()), (503, ValueError())):
            with self.subTest(status=status, failure=type(failure)):
                self.status = status
                self.result = failure
                self.assertIsNone(await api.async_send_message(*args, raise_rejected=True))

    async def test_errors_never_expose_request_url_or_chain(self):
        token = self.bot.token
        for status, code in ((401, "invalid_token"), (409, "conflict"), (302, "unavailable"),
                             (500, "unavailable"), (200, "unavailable")):
            self.status = status
            self.result = ValueError(f"https://api.telegram.org/bot{token}/getUpdates")
            with self.assertRaises(Problem) as caught:
                await api.async_get_updates(self.hass, token)
            self.assertEqual(str(caught.exception), code)
            self.assertIsNone(caught.exception.__context__)
            self.assertNotIn(token, repr(caught.exception))
        self.assertIsNone(await api.async_edit_message_text(self.hass, token, self.chat, 1, "x", []))
        self.assertFalse(await api.async_answer_callback_query(self.hass, token, "id", "x"))
        self.result = [{"update_id": 7}]
        self.assertEqual(await api.async_get_updates(self.hass, token, offset=4), self.result)
        self.assertEqual(self.requests[-1][1:], ({
            "allowed_updates": ["message", "callback_query"], "offset": 4, "timeout": 25,
        }, 35, False))
        await api.async_get_updates(self.hass, token, offset=8, limit=1)
        self.assertEqual(self.requests[-1][1]["limit"], 1)
        self.result = [{"update_id": 8}, {"update_id": 9}]
        with self.assertRaisesRegex(Problem, "unavailable"):
            await api.async_get_updates(self.hass, token, offset=8, limit=1)

    async def test_oversized_response_has_a_safe_error_without_a_chain(self):
        token = self.bot.token
        self.result = [{"update_id": 1, "text": token + "x" * (2 * 1024 * 1024)}]
        with self.assertRaisesRegex(Problem, "^too_large$") as caught:
            await api.async_get_updates(self.hass, token, limit=100)
        self.assertEqual(self.requests[-1][1]["limit"], 100)
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn(token, repr(caught.exception))

    async def test_pairing_replacement_private_sender_bot_expiry_and_replay(self):
        bot, owner, chat = self.bot.bot_id, self.owner, self.chat
        first = api.start_pairing(self.hass, owner, bot)
        code = api.start_pairing(self.hass, owner, bot)
        self.assertNotEqual(first, code)
        manager = api._manager(self.hass)
        text = "/start " + code
        valid = message(chat, "  " + text + "\n", username="tester")
        manager.receive(bot + 1, valid)
        group = message(chat, text)
        group["message"]["chat"]["type"] = "group"
        for update in (
            group, message(chat, text, id=chat + 1), message(-chat, text),
            message(True, text), message(chat, "/start " + first),
            message(chat, text + " extra"), message(chat, "/start  " + code),
        ):
            manager.receive(bot, update)
        self.assertIsNone(api.check_pairing(self.hass, owner, bot, code))
        api.clear_pairing(self.hass, owner, first)
        self.assertTrue(api.has_pairing(self.hass, owner, bot, code))
        self.assertTrue(manager.receive(bot, valid))
        self.assertFalse(manager.receive(bot, message(chat + 1, text, username="replay")))
        self.assertIsNone(api.check_pairing(self.hass, owner, bot, first))
        self.assertIsNone(await api.poll_pairing(self.hass, self.bot.token, bot, owner, first))
        self.assertEqual(self.requests, [])
        api.clear_pairing(self.hass, owner, first)
        self.assertEqual(api.check_pairing(self.hass, owner, bot, code), (chat, "@tester"))
        self.assertIsNone(api.check_pairing(self.hass, uuid4().hex, bot))
        self.assertIsNone(api.check_pairing(self.hass, owner, bot + 1))
        api.clear_pairing(self.hass, owner, code)
        self.assertFalse(api.has_pairing(self.hass, owner, bot, code))
        with patch.object(api, "monotonic", return_value=10) as clock:
            code = api.start_pairing(self.hass, owner, bot)
            clock.return_value += 600
            manager.receive(bot, message(chat, "/start " + code))
            self.assertIsNone(api.check_pairing(self.hass, owner, bot))

    async def test_pairing_probe_leaves_updates_for_replacement_challenge(self):
        bot, owner = self.bot, self.owner
        original = api.start_pairing(self.hass, owner, bot.bot_id)
        replacements = []

        async def replace_during_fetch(*args, **kwargs):
            code = api.start_pairing(self.hass, owner, bot.bot_id)
            replacements.append(code)
            self.result = [{"update_id": 5, **message(self.chat, "/start " + code)}]
            return self.result

        with patch.object(api, "async_get_updates", side_effect=replace_during_fetch) as fetch:
            match = await api.poll_pairing(self.hass, bot.token, bot.bot_id, owner, original)
            self.assertIsNone(match)
            fetch.assert_awaited_once()
        replacement, = replacements
        self.assertTrue(api.has_pairing(self.hass, owner, bot.bot_id, replacement))
        self.assertIsNone(api.check_pairing(self.hass, owner, bot.bot_id, replacement))
        self.assertEqual(
            await api.poll_pairing(self.hass, bot.token, bot.bot_id, owner, replacement),
            (self.chat, ""),
        )
        self.assertNotIn("offset", self.requests[-1][1])

    async def test_first_setup_probe_and_cached_match(self):
        bot = self.bot.bot_id
        code = api.start_pairing(self.hass, self.owner, bot)
        self.result = [{"update_id": 5, **message(
            self.chat, "/start " + code, first_name=" A\n", last_name="B" * 150,
        )}]
        for _ in range(2):
            self.assertEqual(
                await api.poll_pairing(self.hass, self.bot.token, bot, self.owner),
                (self.chat, "A " + "B" * 126),
            )
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0][1], {
            "timeout": 0, "allowed_updates": ["message", "callback_query"],
        })

    async def test_pairing_drops_idle_offset_even_after_an_empty_probe(self):
        bot = self.bot
        manager = api._manager(self.hass)
        manager.probe_offset[bot.bot_id] = 501, 0
        with patch.object(api, "monotonic", return_value=api._OFFSET_TTL - 1) as clock:
            code = api.start_pairing(self.hass, self.owner, bot.bot_id)
            self.result = []
            self.assertIsNone(await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner))
            self.assertEqual(self.requests[-1][1]["offset"], 501)
            clock.return_value += 1
            self.result = [{"update_id": 1, **message(self.chat, "/start " + code)}]
            self.assertEqual(
                await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner),
                (self.chat, ""),
            )
            self.assertNotIn("offset", self.requests[-1][1])
            self.assertEqual(manager.probe_offset[bot.bot_id], (2, clock.return_value))

    async def test_pairing_pages_past_backlog_and_replays_unhandled_updates(self):
        bot = self.bot
        code = api.start_pairing(self.hass, self.owner, bot.bot_id)
        backlog = [
            {"update_id": index, **message(self.chat, COMMAND)} for index in range(1, 101)
        ]
        pairing = {"update_id": 101, **message(self.chat, "/start " + code)}
        latest = {"update_id": 102, **message(self.chat, COMMAND)}
        polls = []
        waiting = asyncio.Event()

        async def poll(hass, token, *, offset, timeout=25, limit=100):
            polls.append((offset, timeout))
            if timeout == 0:
                return backlog if offset is None else [pairing, latest]
            waiting.set()
            await asyncio.Event().wait()

        replayed = asyncio.Event()

        async def record(update):
            if update == latest:
                replayed.set()

        dispatch = AsyncMock(side_effect=record)
        poller = api.BotPoller(self.hass, bot, dispatch)
        with patch.object(api, "_watch_stop"), patch.object(api, "async_get_updates", poll):
            self.assertEqual(
                await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner),
                (self.chat, ""),
            )
            self.assertEqual(polls, [(None, 0), (101, 0)])
            manager = api._manager(self.hass)
            self.assertEqual(manager.buffered[bot.bot_id], [*backlog, latest])
            poller.start("Secretary")
            try:
                await asyncio.wait_for(asyncio.gather(waiting.wait(), replayed.wait()), 2)
                self.assertEqual(
                    [call.args[0] for call in dispatch.await_args_list], [*backlog, latest],
                )
                self.assertEqual(polls[-1], (103, 25))
                self.assertNotIn(bot.bot_id, manager.buffered)
                self.assertNotIn(bot.bot_id, manager.probe_offset)
            finally:
                await poller.async_stop()

    async def test_pairing_skips_noise_and_buffers_only_private_secretary_updates(self):
        bot = self.bot
        code = api.start_pairing(self.hass, self.owner, bot.bot_id)
        group = message(self.chat, COMMAND)
        group["message"]["chat"]["type"] = "group"
        no_id = callback(self.chat, COMMAND, 1)
        no_id["callback_query"]["id"] = ""
        noise = (
            group, message(self.chat, "unrelated"), message(self.chat, COMMAND, id=self.chat + 1),
            {"edited_message": message(self.chat, COMMAND)["message"]},
            callback(self.chat, COMMAND, 0), no_id, callback(self.chat, "/other", 1),
            callback(self.chat, PREFIX + "pending", 1, kind="group"),
        )
        updates = [{"update_id": i, **noise[i % len(noise)]} for i in range(1, 251)]
        expected = [
            {"update_id": 15, **message(self.chat, COMMAND)},
            {"update_id": 120, **callback(self.chat, PREFIX + "pending", 1)},
            {"update_id": 220, **message(self.chat, "Replacement", reply_to=7)},
            {"update_id": 240, **callback(self.chat, COMMAND, 2)},
        ]
        for row in expected:
            updates[row["update_id"] - 1] = row
        updates.append({"update_id": 251, **message(self.chat, "/start " + code)})

        pages = [updates[:100], updates[100:200], updates[200:]]
        with (
            patch.object(api, "_MAX_BUFFERED", len(expected)),
            patch.object(api, "async_get_updates", side_effect=pages) as poll,
        ):
            self.assertEqual(
                await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner),
                (self.chat, ""),
            )
        self.assertEqual([call.kwargs["offset"] for call in poll.await_args_list], [None, 101, 201])
        manager = api._manager(self.hass)
        self.assertEqual(manager.probe_offset[bot.bot_id][0], 252)
        self.assertEqual(manager.buffered[bot.bot_id], expected)

    async def test_pairing_retries_oversized_page_then_resumes_default_limit(self):
        bot = self.bot
        code = api.start_pairing(self.hass, self.owner, bot.bot_id)
        manager = api._manager(self.hass)
        manager.probe_offset[bot.bot_id] = 51, api.monotonic()
        backlog = [{"update_id": n, **message(self.chat, COMMAND)} for n in range(51, 76)]
        pairing = {"update_id": 76, **message(self.chat, "/start " + code)}
        oversized = b" " * (2 * 1024 * 1024 + 1)
        self.result = backlog
        full_page = self.encode()
        self.result = [pairing]
        pages = [oversized, oversized, full_page, self.encode()]
        with patch.object(api, "_PROBE_PAGES", 2), patch.object(self, "encode", side_effect=pages):
            self.assertEqual(
                await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner),
                (self.chat, ""),
            )
        self.assertEqual(
            [(p["offset"], p.get("limit"), p["timeout"]) for _, p, _, _ in self.requests],
            [(51, None, 0), (51, 50, 0), (51, 25, 0), (76, None, 0)],
        )
        self.assertEqual(manager.buffered[bot.bot_id], backlog)
        self.assertEqual(manager.probe_offset[bot.bot_id][0], 77)

    async def test_pairing_leaves_unmatched_short_page_on_telegram(self):
        bot = self.bot
        api.start_pairing(self.hass, self.owner, bot.bot_id)
        self.result = [{"update_id": 1, **message(self.chat, COMMAND)}]
        for _ in range(2):
            self.assertIsNone(await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner))
            self.assertNotIn("offset", self.requests[-1][1])
        manager = api._manager(self.hass)
        self.assertNotIn(bot.bot_id, manager.buffered)
        self.assertNotIn(bot.bot_id, manager.probe_offset)

    async def test_probe_never_evicts_backlog_on_overflow_or_interrupted_replay(self):
        bot = self.bot
        api.start_pairing(self.hass, self.owner, bot.bot_id)
        first = [{"update_id": n, **message(self.chat, COMMAND)} for n in (1, 2, 3)]
        second = [{"update_id": n, **message(self.chat, COMMAND)} for n in (4, 5, 6)]
        with (
            patch.object(api, "_UPDATE_LIMIT", 3),
            patch.object(api, "_MAX_BUFFERED", 3),
            patch.object(api, "async_get_updates", side_effect=[first, second]),
        ):
            self.assertIsNone(await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner))
        manager = api._manager(self.hass)
        self.assertEqual(manager.buffered[bot.bot_id], first)
        self.assertEqual(manager.probe_offset[bot.bot_id][0], 4)

        started, finish = asyncio.Event(), asyncio.Event()
        handled = []

        async def dispatch(update):
            started.set()
            await finish.wait()
            handled.append(update)

        poller = api.BotPoller(self.hass, bot, dispatch)
        with (
            patch.object(api, "_watch_stop"),
            patch.object(api, "_UPDATE_LIMIT", 2),
            patch.object(api, "async_get_updates", side_effect=AssertionError) as poll,
        ):
            poller.start("Secretary")
            try:
                await asyncio.wait_for(started.wait(), 2)
                # One active, one queued, one still in the probe buffer.
                self.assertEqual(manager.buffered[bot.bot_id], first[2:])
            finally:
                asyncio.get_running_loop().call_soon(finish.set)
                await poller.async_stop()
            poll.assert_not_awaited()
        self.assertEqual(handled, first[:1])
        self.assertEqual(manager.buffered[bot.bot_id], first[1:])
        self.assertEqual(manager.probe_offset[bot.bot_id][0], 4)

    async def test_refused_update_during_startup_waits_for_replacement(self):
        manager = api._manager(self.hass)
        updates = [{"update_id": n, **message(self.chat, COMMAND)} for n in (1, 2)]
        manager.buffered[self.bot.bot_id] = updates.copy()
        dispatch = AsyncMock(return_value=False)
        poller = api.BotPoller(self.hass, self.bot, dispatch)
        with (
            patch.object(api, "_watch_stop"),
            patch.object(api, "_UPDATE_LIMIT", 1),
            patch.object(api, "async_get_updates") as poll,
        ):
            poller.start("Secretary")
            try:
                await asyncio.wait_for(poller._poll_task, 2)
            finally:
                await poller.async_stop()
        dispatch.assert_awaited_once_with(updates[0])
        self.assertEqual(manager.buffered[self.bot.bot_id], updates)
        poll.assert_not_awaited()

    async def test_polling_backoff_offset_pairing_and_shutdown(self):
        bot = self.bot
        code = api.start_pairing(self.hass, self.owner, bot.bot_id)
        updates = [
            {"update_id": 17, **message(self.chat, "/start " + code)},
            {"update_id": 13, **message(self.chat, COMMAND)},
            {"update_id": 14, **message(self.chat, COMMAND)},
        ]
        offsets, delays = [], []
        waiting = asyncio.Event()

        async def poll(hass, token, *, offset, limit):
            offsets.append(offset)
            if len(offsets) < 3:
                raise Problem("unavailable")
            if len(offsets) < 5:
                raise Problem("conflict")
            if len(offsets) == 5:
                return updates
            waiting.set()
            await asyncio.Event().wait()

        dispatch = AsyncMock(side_effect=[ValueError(bot.token), asyncio.CancelledError(), None])
        poller = api.BotPoller(self.hass, bot, dispatch)
        with (
            patch.object(api, "async_get_updates", side_effect=poll),
            patch.object(api, "async_set_my_commands", side_effect=Problem("unavailable")) as register,
            patch.object(api, "_watch_stop") as watch,
            patch.object(api.asyncio, "sleep", side_effect=delays.append),
            self.assertLogs(api.__name__, level="WARNING") as logs,
        ):
            poller.start("Secretary")
            poller.start("Secretary")
            self.assertIsNone(await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner))
            await asyncio.wait_for(waiting.wait(), 2)
            self.assertEqual(
                await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner), (self.chat, ""),
            )
            task = poller._poll_task
            await watch.call_args.args[1](None)
            self.assertTrue(task.cancelled())
            await poller.async_stop()
        register.assert_awaited_once_with(self.hass, bot.token, [
            {"command": "secretary", "description": "Secretary"},
        ])
        self.assertEqual(offsets, [None] * 5 + [18])
        self.assertEqual(delays, [1, 2, 30, 60])
        self.assertEqual([call.args[0] for call in dispatch.await_args_list], updates)
        self.assertEqual(sum("Another consumer" in line for line in logs.output), 1)
        self.assertNotIn(bot.token, str(logs.output))
        self.assertNotIn(bot.bot_id, api._manager(self.hass).running)

    async def test_empty_polls_do_not_prevent_update_id_reset(self):
        high = {"update_id": 500, **message(self.chat, COMMAND)}
        low = {"update_id": 1, **message(self.chat, COMMAND)}
        requests = []
        dispatch = AsyncMock()
        poller = api.BotPoller(self.hass, self.bot, dispatch)

        async def post(hass, token, method, payload, *, wait):
            requests.append(payload)
            if len(requests) == 1:
                return [high]
            if len(requests) in (2, 3):
                clock.return_value += api._OFFSET_TTL // 2
                return []
            if len(requests) == 4:
                return [low]
            raise asyncio.CancelledError

        with (
            patch.object(api, "monotonic", return_value=0) as clock,
            patch.object(api, "_post", post),
            self.assertRaises(asyncio.CancelledError),
        ):
            await poller._poll(api._manager(self.hass))
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        self.assertEqual([p.get("offset") for p in requests], [None, 501, 501, None, 2])
        self.assertNotIn("offset", requests[3])
        self.assertEqual([call.args[0] for call in dispatch.await_args_list], [high, low])
        self.assertEqual(poller.offset, 2)

    async def test_offset_handoff_preserves_age_and_discards_expired_values(self):
        manager = api._manager(self.hass)
        bot_id = self.bot.bot_id
        offsets = []
        started = asyncio.Event()

        async def poll(hass, token, *, offset, limit):
            offsets.append(offset)
            started.set()
            await asyncio.Event().wait()

        async def run_until(stop_at):
            started.clear()
            poller = api.BotPoller(self.hass, self.bot, AsyncMock())
            poller.start("Secretary")
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                clock.return_value = stop_at
                await poller.async_stop()

        with (
            patch.object(api, "monotonic", return_value=1) as clock,
            patch.object(api, "_watch_stop"),
            patch.object(api, "async_get_updates", poll),
        ):
            manager.probe_offset[bot_id] = 501, 0
            await run_until(api._OFFSET_TTL - 1)
            self.assertEqual(manager.probe_offset[bot_id], (501, 0))
            await run_until(api._OFFSET_TTL)
            self.assertNotIn(bot_id, manager.probe_offset)
            manager.probe_offset[bot_id] = 501, 0
            await run_until(api._OFFSET_TTL)
            self.assertNotIn(bot_id, manager.probe_offset)
        self.assertEqual(offsets, [501, 501, None])

    async def test_poller_retries_oversized_page_at_same_offset_and_restores_capacity(self):
        update = {"update_id": 41, **message(self.chat, COMMAND)}
        handled, waiting = asyncio.Event(), asyncio.Event()
        polls = []

        async def poll(hass, token, *, offset, limit):
            polls.append((offset, limit))
            if len(polls) <= 2:
                raise Problem("too_large")
            if len(polls) == 3:
                return [update]
            if len(polls) == 4:
                await handled.wait()
                return []
            waiting.set()
            await asyncio.Event().wait()

        dispatch = AsyncMock(side_effect=lambda _: handled.set())
        poller = api.BotPoller(self.hass, self.bot, dispatch)
        poller.offset, poller._offset_at = 41, api.monotonic()
        with (
            patch.object(api, "_watch_stop"),
            patch.object(api, "async_get_updates", poll),
            patch.object(api.asyncio, "sleep") as sleep,
        ):
            poller.start("Secretary")
            try:
                await asyncio.wait_for(waiting.wait(), 2)
            finally:
                await poller.async_stop()
        sleep.assert_not_awaited()
        dispatch.assert_awaited_once_with(update)
        self.assertEqual(polls, [(41, None), (41, 50), (41, 25), (42, 99), (42, None)])

    async def test_single_oversized_update_backs_off_without_acknowledging_or_spamming(self):
        bot = self.bot
        api.start_pairing(self.hass, self.owner, bot.bot_id)
        manager = api._manager(self.hass)
        manager.probe_offset[bot.bot_id] = 9, api.monotonic()
        poller = api.BotPoller(self.hass, bot, AsyncMock())
        poller.offset, poller._offset_at = manager.probe_offset[bot.bot_id]
        limits = [None, 50, 25, 12, 6, 3, 1]
        expected = limits * 2 + [1]
        failures = [Problem("too_large") for _ in expected]
        delays = [None, None, asyncio.CancelledError]
        with (
            patch.object(api, "async_get_updates", side_effect=failures) as poll,
            patch.object(api.asyncio, "sleep", side_effect=delays) as sleep,
            self.assertLogs(api.__name__, level="WARNING") as logs,
        ):
            self.assertIsNone(await api.poll_pairing(self.hass, bot.token, bot.bot_id, self.owner))
            with self.assertRaises(asyncio.CancelledError):
                await poller._poll(manager)
        self.assertEqual([c.kwargs["limit"] for c in poll.await_args_list], expected)
        self.assertTrue(all(c.kwargs["offset"] == 9 for c in poll.await_args_list))
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [1, 1, 2])
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn(bot.token, logs.output[0])
        poller.dispatch.assert_not_awaited()

    async def test_cross_batch_chats_drain_active_and_replay_only_queued_updates(self):
        first = {"update_id": 1, **message(self.chat, COMMAND)}
        other = {"update_id": 2, **message(self.chat + 1, COMMAND)}
        queued = {"update_id": 3, **callback(self.chat, PREFIX + "pending", 1)}
        slow, release, fast = asyncio.Event(), asyncio.Event(), asyncio.Event()
        polling, cancelled = asyncio.Event(), asyncio.Event()
        started, finished, offsets = [], [], []

        async def dispatch(update):
            started.append(update)
            if update == first:
                slow.set()
                await release.wait()
            elif update == other:
                fast.set()
            finished.append(update)

        async def poll(hass, token, *, offset, limit):
            offsets.append((offset, limit))
            if offset is None:
                return [first]
            if offset == 2:
                await slow.wait()
                return [other, queued]
            polling.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        manager = api._manager(self.hass)
        stopping = None
        poller = api.BotPoller(self.hass, self.bot, dispatch)
        with patch.object(api, "_watch_stop"), patch.object(api, "async_get_updates", poll):
            poller.start("Secretary")
            try:
                await asyncio.wait_for(asyncio.gather(fast.wait(), polling.wait()), 2)
                self.assertEqual(offsets[:2], [(None, None), (2, 99)])
                self.assertEqual(poller.offset, 4)
                self.assertEqual(started, [first, other])
                self.assertEqual(finished, [other])
                stopping = asyncio.create_task(poller.async_stop())
                await asyncio.wait_for(cancelled.wait(), 2)
                self.assertFalse(stopping.done())
                self.assertIn(self.bot.bot_id, manager.running)
                self.assertEqual(manager.buffered[self.bot.bot_id], [queued])
            finally:
                release.set()
                await asyncio.wait_for(stopping or poller.async_stop(), 2)
            self.assertEqual(finished, [other, first])
            self.assertNotIn(self.bot.bot_id, manager.running)

            polling.clear()
            replayed = asyncio.Event()
            replay = AsyncMock(side_effect=lambda _: replayed.set())
            restarted = api.BotPoller(self.hass, self.bot, replay)
            restarted.start("Secretary")
            try:
                await asyncio.wait_for(asyncio.gather(replayed.wait(), polling.wait()), 2)
                self.assertEqual([offset for offset, _ in offsets], [None, 2, 4, 4])
                replay.assert_awaited_once_with(queued)
                self.assertNotIn(self.bot.bot_id, manager.buffered)
            finally:
                await restarted.async_stop()

    async def test_same_chat_fifo_and_backpressure_resume_after_dispatch(self):
        first, second, third = [
            {"update_id": n, **message(self.chat, COMMAND)} for n in (1, 2, 3)
        ]
        slow, release, complete = asyncio.Event(), asyncio.Event(), asyncio.Event()
        handled, polls = [], []

        async def dispatch(update):
            if update == first:
                slow.set()
                await release.wait()
            handled.append(update)
            if update == third:
                complete.set()

        async def poll(hass, token, *, offset, limit):
            polls.append((offset, limit))
            if offset is None:
                return [first, second]
            if offset == 3:
                return [third]
            await asyncio.Event().wait()

        poller = api.BotPoller(self.hass, self.bot, dispatch)
        with (
            patch.object(api, "_watch_stop"),
            patch.object(api, "_UPDATE_LIMIT", 2),
            patch.object(api, "async_get_updates", poll),
        ):
            poller.start("Secretary")
            try:
                await asyncio.wait_for(slow.wait(), 2)
                self.assertEqual(polls, [(None, None)])
                self.assertFalse(handled)
                release.set()
                await asyncio.wait_for(complete.wait(), 2)
                self.assertEqual(handled, [first, second, third])
            finally:
                release.set()
                await poller.async_stop()

    async def test_refused_fast_callback_rejoins_paused_queue_without_freeing_capacity(self):
        tap = {"update_id": 1, **callback(self.chat, PREFIX + "expired", 1)}
        release = asyncio.Event()

        async def stale(update):
            await release.wait()
            return False

        dispatch = AsyncMock()
        poller = api.BotPoller(self.hass, self.bot, dispatch, fast_stale=stale)
        poller._enqueue([tap])
        poller.pause()
        release.set()
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        dispatch.assert_not_awaited()
        self.assertEqual(poller._pending, 1)
        self.assertEqual(list(poller._queues[self.chat]), [tap])
        resumed = AsyncMock(return_value=None)
        poller.resume(resumed)
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        resumed.assert_awaited_once_with(tap)
        self.assertEqual(poller._pending, 0)

    async def test_stop_buffers_refused_fast_callback_before_later_commands(self):
        tap = {"update_id": 1, **callback(self.chat, PREFIX + "expired", 1)}
        command = {"update_id": 2, **message(self.chat, COMMAND)}
        active, release = asyncio.Event(), asyncio.Event()

        async def stale():
            active.set()
            await release.wait()
            return False

        async def poll(hass, token, *, offset, limit):
            if offset is None:
                return [tap]
            try:
                await asyncio.Event().wait()
            finally:
                release.set()

        dispatch = AsyncMock()
        poller = api.BotPoller(self.hass, self.bot, dispatch, fast_stale=lambda _: stale())
        with patch.object(api, "_watch_stop"), patch.object(api, "async_get_updates", poll):
            poller.start("Secretary")
            try:
                await asyncio.wait_for(active.wait(), 2)
                poller.pause()
                poller._enqueue([command])
            finally:
                await asyncio.wait_for(poller.async_stop(), 2)
        dispatch.assert_not_awaited()
        self.assertEqual(api._manager(self.hass).buffered[self.bot.bot_id], [tap, command])
        self.assertEqual(poller._pending, 0)

    async def test_shutdown_drains_probe_buffer_during_startup(self):
        manager = api._manager(self.hass)
        command = {"update_id": 3, **message(self.chat, COMMAND)}
        manager.buffered[self.bot.bot_id] = [command]
        registering = asyncio.Event()

        async def register(*args):
            registering.set()
            await asyncio.Event().wait()

        # Shutdown must not buffer a refused update for another run.
        dispatch = AsyncMock(return_value=False)
        poller = api.BotPoller(self.hass, self.bot, dispatch)
        with (
            patch.object(api, "_watch_stop") as watch,
            patch.object(api, "async_set_my_commands", register),
        ):
            poller.start("Secretary")
            try:
                await asyncio.wait_for(registering.wait(), 2)
                await asyncio.wait_for(watch.call_args.args[1](None), 2)
            finally:
                await poller.async_stop()
        dispatch.assert_awaited_once_with(command)
        self.assertFalse(manager.buffered)
        self.assertEqual(poller._pending, 0)

    async def test_cancelling_stop_cancels_active_worker_and_releases_bot(self):
        active, interrupted, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def dispatch(update):
            active.set()
            try:
                await asyncio.Event().wait()
            finally:
                interrupted.set()

        async def poll(hass, token, *, offset, limit):
            if offset is None:
                return [{"update_id": 1, **message(self.chat, COMMAND)}]
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        poller = api.BotPoller(self.hass, self.bot, dispatch)
        with patch.object(api, "_watch_stop"), patch.object(api, "async_get_updates", poll):
            poller.start("Secretary")
            await asyncio.wait_for(active.wait(), 2)
            stopping = asyncio.create_task(poller.async_stop())
            await asyncio.wait_for(stopped.wait(), 2)
            stopping.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await stopping
            self.assertTrue(interrupted.is_set())
            self.assertNotIn(self.bot.bot_id, api._manager(self.hass).running)

    async def test_unload_cancels_blocked_poll_and_removes_stop_hook(self):
        entered = asyncio.Event()

        async def wait(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        poller = api.BotPoller(self.hass, self.bot, AsyncMock())
        with patch.object(api, "_watch_stop") as watch, patch.object(api, "async_get_updates", wait):
            poller.start("Secretary")
            await asyncio.wait_for(entered.wait(), 2)
            task = poller._poll_task
            await poller.async_stop()
            self.assertTrue(task.cancelled())
            watch.return_value.assert_called_once_with()


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.proposer = user(), user()
        self.unload = []
        self.settings_updated = None
        self.reload_started = asyncio.Event()
        self.pending_updates = []
        self.sent = {}
        self._last_mid = 0
        self.answered = []
        self.writes = []
        self.calls = []
        self.store = MemoryStore()
        self.start_poller = api.BotPoller.start
        self.stores = mock_channels(self, self.store)
        self.enterContext(patch.object(api, "_post", side_effect=self.post))
        self.chat, self.other = private_chat(), private_chat()
        options = telegram_options(self.owner.id, self.chat)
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
            **self.channel, "bot_id": options["telegram_bot"]["bot_id"],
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
        self.entries = {self.entry.entry_id: self.entry}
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
        self.reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)

    async def stop(self):
        self.entry.state.value = "unload_in_progress"
        self.assertTrue(await async_unload_entry(self.hass, self.entry))
        while self.unload:
            self.unload.pop()()
        self.assertFalse(telegram.all_reviews(self.hass))
        self.assertIsNone(self.settings_updated)
        self.entry.state.value = "not_loaded"

    async def reload(self, **updates):
        self.entry.options = {**self.entry.options, **updates}
        await self.stop()
        await self.start()

    async def start_polling(self):
        """Run the real poller for this snapshot, with one synthetic batch at a time."""
        poller = self.hass.data[telegram._SERVICE].poller
        self.hass.async_create_background_task = lambda coro, name: asyncio.create_task(
            coro, name=name
        )
        batches = asyncio.Queue()
        polling = asyncio.Event()

        async def poll(hass, token, *, offset, limit):
            polling.set()
            return await batches.get()

        self.enterContext(patch.object(api, "_watch_stop"))
        self.enterContext(patch.object(api, "async_set_my_commands", return_value=True))
        self.enterContext(patch.object(api, "async_get_updates", poll))
        self.start_poller(poller, "Secretary")
        self.addAsyncCleanup(poller.async_stop)
        await asyncio.wait_for(polling.wait(), 2)

        async def deliver(*updates):
            polling.clear()
            batches.put_nowait([
                {"update_id": n, **update}
                for n, update in enumerate(updates, poller.offset or 1)
            ])
            await asyncio.wait_for(polling.wait(), 2)

        return deliver

    async def post(self, hass, token, method, data):
        self.assertIs(hass, self.hass)
        self.assertEqual(token, self.entry.options["telegram_bot"]["token"])
        self.calls.append((method, data))
        if method == "answerCallbackQuery":
            self.answered.append(data)
            return True
        if method == "sendChatAction":
            return True
        if method == "sendMessage":
            mid = len(self.sent) + 1
        elif method == "editMessageText":
            mid = data["message_id"]
            if self.sent.get(mid, {}).get("chat_id") != data["chat_id"]:
                raise Problem("unavailable")
        else:
            raise AssertionError(method)
        self.sent[mid] = data
        self._last_mid = mid
        return {"chat": {"id": data["chat_id"]}, "message_id": mid}

    async def write(self, key, proposal):
        saved = await self.store.async_load()
        self.writes.append((key, proposal, saved))
        await asyncio.sleep(0)
        return Outcome.APPLIED

    async def propose(self, proposal=None):
        proposal = proposal or self.proposal
        reviews = telegram.get_reviews(self.hass, account=proposal.account)
        if reviews is None:
            raise Problem("no_access")
        return await reviews.propose(self.proposer.id, proposal)

    def message(self, text):
        return message(self.chat, text)

    def reply(self, prompt, text, *, quote=False):
        update = message(self.chat, text, reply_to=prompt)
        if quote:
            update["message"]["reply_to_message"].update({
                "text": self.sent[prompt]["text"],
                "from": {"id": self.entry.options["telegram_bot"]["bot_id"], "is_bot": True},
            })
        return update

    def callback(self, value, mid=None, **kwargs):
        return callback(self.chat, value, self.mid if mid is None else mid, **kwargs)

    async def emit(self, update):
        await self.hass.data[telegram._SERVICE].receive(update)

    @property
    def mid(self):
        return self._last_mid

    @property
    def text(self):
        return self.sent[self.mid]["text"]

    def buttons(self, mid=None):
        return {
            plain(button["text"]): button["callback_data"]
            for row in self.sent[mid or self.mid]["reply_markup"].get("inline_keyboard", [])
            for button in row
        }

    def actions(self):
        return rendered_actions(self.hass, self.chat, self.mid, self.buttons())

    def tap(self, label, mid=None):
        return self.emit(self.callback(self.buttons(mid)[label], mid))

    async def open_pending(self):
        await self.emit(self.message(COMMAND))
        await self.emit(self.callback(self.actions()[PREFIX + "pending"]))

    async def open_request(self, key):
        await self.open_pending()
        await self.emit(self.callback(self.actions()[VIEW + key]))

    async def assert_menu(self):
        before = len(self.sent)
        await self.emit(self.message(COMMAND))
        self.assertEqual(self.mid, before + 1)
        self.assertEqual(self.sent[self.mid]["chat_id"], self.chat)
        self.assertIn(PREFIX + "pending", self.actions())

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
        green = replace(self.proposal, account="green", **connection)
        other = telegram.get_reviews(self.hass, account="green")
        self.assertIsNot(self.reviews, other)
        self.assertCountEqual(telegram.all_reviews(self.hass), (self.reviews, other))
        self.assertIsNone(telegram.get_reviews(self.hass, account="green", owner_id=self.owner.id))
        self.assertIsNone(telegram.get_reviews(self.hass, account="missing"))
        self.assertFalse(self.reviews.serving("green", "calendars"))
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.reviews.propose(self.proposer.id, green)
        green_key = await self.propose(green)
        self.assertEqual(list(other._book.pending), [green_key])
        self.assertEqual(list(self.reviews._book.pending), [blue_key])
        self.assertEqual(self.sent[self.mid]["chat_id"], self.other)
        self.assertNotIn(self.entry.options["telegram_bot"]["token"], json.dumps(self.store.data))

        original = self.chat
        self.chat = self.other
        await self.tap("Pending requests")
        self.assertIn(VIEW + green_key, self.actions())
        self.assertNotIn(VIEW + blue_key, self.actions())
        green_mid = self.mid
        await self.assert_used(self.callback(VIEW + blue_key))
        await self.emit(self.callback(approve, blue_mid))
        self.assertEqual(self.mid, green_mid)
        self.execute.assert_not_awaited()
        await self.tap("Secretary")
        await self.tap("Agenda")
        self.assertIn("green", self.text)
        self.assertNotIn("Next", self.buttons())

        self.chat = original
        await self.emit(self.callback(approve, blue_mid))
        self.execute.assert_awaited_once_with(blue_key, self.proposal)
        self.assertEqual(self.mid, blue_mid)
        self.chat = self.other
        await self.tap("Secretary", green_mid)
        await self.tap("Recent decisions")
        self.assertEqual(self.mid, green_mid)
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
        provider, draft = await self.mail_draft()
        provider.runtime_data.unregister_mail = telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        pending = await self.propose(draft)
        approve = self.callback(self.buttons()["Approve"])
        key = status_key(pending)
        self.assertEqual(await self.reviews.status(self.proposer.id, key), ("pending", "mail"))

        remaining = {owner: row for owner, row in paired.items() if owner != self.owner.id}
        other_store = self.stores[digest(next(iter(remaining)))]
        saved = await other_store.async_load()
        old_reviews = self.reviews
        poller = self.hass.data[telegram._SERVICE].poller
        self.update_entry(self.entry, options={**self.entry.options, "telegram_channels": remaining})
        with self.assertRaisesRegex(Problem, "no_access"):
            await old_reviews.status(self.proposer.id, key)
        await self.emit(approve)
        await self.emit(check)
        with patch.object(other_store, "async_save", wraps=other_store.async_save) as unchanged:
            await self.flush_updates()
            unchanged.assert_not_awaited()
        self.assertIs(self.hass.data[telegram._SERVICE].poller, poller)
        self.assertEqual(other_store.data, saved)
        self.assertEqual([r["id"] for r in saved["pending"]], [retained])
        self.assertEqual([d["account"] for d in saved["history"]], ["green"])
        self.assertEqual(set(self.store.data["unresolved"]), {uncertain})
        self.assertFalse(self.store.data["history"] or self.store.data["pending"])
        self.assertIsNone(self.store.data["binding"])
        self.assertIsNone(self.reviews)
        await self.emit(approve)
        await self.emit(check)
        with self.assertRaisesRegex(Problem, "no_access"):
            await old_reviews.status(self.proposer.id, key)
        self.check.assert_not_awaited()
        self.execute.assert_awaited_once_with(uncertain, self.proposal)
        self.execute.side_effect = self.write
        self.chat = self.other
        await self.open_request(retained)
        await self.tap("Approve")
        self.assertEqual(self.writes[0][:2], (retained, green))

    async def test_disconnecting_bot_and_all_chats_prunes_saved_books_on_reload(self):
        await self.propose(replace(self.proposal, title="Past decision"))
        await self.tap("Reject")
        self.execute.side_effect = TimeoutError
        uncertain = await self.propose()
        await self.tap("Approve")

        provider, draft = await self.mail_draft()
        provider.runtime_data.unregister_mail = telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        pending = await self.propose(draft)
        original = await self.store.async_load()
        self.assertEqual(
            {row["id"]: row["uncertain"] for row in original["pending"]},
            {uncertain: True, pending: False},
        )
        self.assertEqual(len(original["history"]), 1)
        blocked = {uuid4().hex: [digest("previously confirmed synthetic write")]}
        await self.store.async_save({**original, "blocked": blocked})

        options = apply_telegram_bot(self.entry.options, None)
        self.assertNotIn("telegram_bot", options)
        self.assertNotIn("telegram_channels", options)
        self.update_entry(self.entry, options=options)
        api.BotPoller.start.reset_mock()
        await self.flush_updates()

        saved = await self.store.async_load()
        self.assertIsNone(saved["binding"])
        self.assertEqual(saved["pending"], [])
        self.assertEqual(saved["history"], [])
        self.assertEqual(Book.load(saved).unresolved, {uncertain: self.proposal})
        self.assertEqual(saved["meeting_callers"], {uncertain: digest(uncertain + self.proposer.id)})
        self.assertEqual(saved["blocked"], blocked)
        self.assertNotIn(telegram._SERVICE, self.hass.data)
        api.BotPoller.start.assert_not_called()

    async def mail_draft(self):
        provider = await self.load_provider("blue")
        provider.state = NS(value="loaded")
        operations = ["mail_read", "mail_send"]
        provider.data.update(
            operations=operations, token={"scope": " ".join(scopes("google", operations))}
        )
        return provider, self.mail_proposal()

    def mail_proposal(self):
        return Proposal(
            account="blue", provider="google", binding=self.profile["binding"],
            identity=self.profile["identity"], feature="mail", builtin=True,
            source="sender@example.invalid",
            destination="To: recipient@example.invalid | Cc: - | Bcc: -",
            action=MAIL_SEND, title="Synthetic", content="Private", revision="1", conflicts=(),
        )

    async def test_send_card_edits_subject_and_body_with_a_fresh_review(self):
        _, draft = await self.mail_draft()
        await self.reload()
        source = self.enterContext(
            patch.object(mail_google.Gmail, "source", return_value=draft.source)
        )
        submit = self.enterContext(patch.object(mail_google.Gmail, "submit"))
        key = await self.propose(draft)
        self.assertNotIn("To correct it", self.text)
        approve = self.callback(self.buttons()["Approve"])
        await self.tap("Edit")
        self.assertEqual(set(self.buttons()), {"Subject", "Body", "Back"})
        await self.tap("Subject")
        self.assertEqual(self.sent[self.mid]["reply_markup"], {"force_reply": True})
        await self.emit(self.reply(self.mid, "Edited <subject>"))
        self.assertIn("Edited &lt;subject&gt;", self.text)
        self.assertEqual(self.reviews._book.pending[key].proposal.content, draft.content)
        await self.tap("Edit")
        await self.tap("Body")
        await self.emit(self.reply(self.mid, "  First line\r\nSecond line  "))
        self.assertIn("Details changed. Review again.", self.text)
        expected = replace(draft, title="Edited <subject>", content="  First line\nSecond line  ")
        self.assertEqual(self.reviews._book.pending[key].proposal, expected)
        self.assertEqual(source.await_count, 3)
        before = len(self.sent)
        await self.emit(approve)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertEqual(len(self.sent), before)
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Approve", self.buttons())
        submit.assert_not_awaited()

    async def test_chat_enabled_mail_card_omits_edit_and_drops_hint_at_size_limit(self):
        await self.reload(language="ru", watch={self.owner.id: {"enabled": True}})
        telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        key = await self.propose(replace(self.mail_proposal(), content="Sample update 🧪"))
        hint = "\n\nЧтобы исправить, ответьте на это сообщение текстом или голосом."
        self.assertTrue(self.text.endswith(hint), self.text)
        card = self.text.removesuffix(hint)
        buttons = {"Подтвердить", "Отклонить", "Отложить", "Ожидают решения", "Секретарь"}
        self.assertEqual(set(self.buttons()), buttons)

        limit = len(self.text.encode("utf-16-le")) // 2
        for cap, expected in ((limit, card + hint), (limit - 1, card)):
            with self.subTest(cap=cap), patch("custom_components.secretary.telegram_ui.MESSAGE_LIMIT", cap):
                await self.open_request(key)
                self.assertEqual(self.text, expected)
                self.assertEqual(set(self.buttons()), buttons)

        self.execute.side_effect = TimeoutError
        await self.tap("Подтвердить")
        self.assertEqual(set(self.buttons()), {"Проверить результат", "Ожидают решения", "Секретарь"})
        self.assertNotIn(hint, self.text)

    async def test_chat_enabled_mail_reply_has_hint_and_custom_keeps_edit(self):
        await self.reload(watch={self.owner.id: {"enabled": True, "voice": "off"}})
        telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        draft = replace(
            self.mail_proposal(), action=MAIL_REPLY,
            resource="<original@example.invalid>", revision="message-id:thread-id",
        )
        await self.propose(draft)
        hint = "To correct it, reply to this message by text."
        self.assertTrue(self.text.endswith("\n\n" + hint), self.text)
        self.assertNotIn("Edit content", self.buttons())
        self.assertIn("Approve", self.buttons())

        await self.propose(replace(self.proposal, action="create"))
        self.assertNotIn(hint, self.text)
        self.assertIn("Edit content", self.buttons())

    async def test_send_card_rejects_invalid_and_duplicate_field_edits(self):
        telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        draft = self.mail_proposal()
        duplicate = replace(draft, title="Other subject")
        await self.propose(duplicate)
        key = await self.propose(draft)
        approve = self.callback(self.buttons()["Approve"])
        self.refresh.reset_mock()
        for field, value, error in (
            ("Subject", "Line\nbreak", "Use a short plain-text subject"),
            ("Subject", "x" * 201, "Use a short plain-text subject"),
            ("Body", " ", "Use a short plain-text subject"),
            ("Body", "x" * 3201, "Use a short plain-text subject"),
            ("Subject", duplicate.title, "Unavailable"),
        ):
            with self.subTest(field=field, error=error):
                await self.tap("Edit")
                await self.tap(field)
                await self.emit(self.reply(self.mid, value))
                self.assertTrue(self.text.startswith(error), self.text)
                self.assertIn(draft.title, self.text)
                self.assertIn("Approve", self.buttons())
                self.assertEqual(self.reviews._book.pending[key].proposal, draft)
        before = len(self.sent)
        await self.emit(approve)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertEqual(len(self.sent), before)
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Approve", self.buttons())
        self.refresh.assert_not_awaited()
        self.execute.assert_not_awaited()

    async def test_builtin_mail_reply_keeps_direct_body_editing(self):
        telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        draft = replace(
            self.mail_proposal(), action=MAIL_REPLY,
            resource="<original@example.invalid>", revision="message-id:thread-id",
        )
        with patch.object(self.reviews, "_watch_runner", return_value=None):
            key = await self.propose(draft)
        self.assertNotIn("Edit", self.buttons())
        for value, error in ((" ", "The reply was empty"), ("x" * 3201, "Use a short plain-text subject")):
            with self.subTest(error=error):
                await self.tap("Edit content")
                await self.emit(self.reply(self.mid, value))
                self.assertTrue(self.text.startswith(error), self.text)
                self.assertEqual(self.reviews._book.pending[key].proposal, draft)
        await self.tap("Edit content")
        self.assertEqual(self.sent[self.mid]["reply_markup"], {"force_reply": True})
        await self.emit(self.reply(self.mid, "Revised reply"))
        self.execute.assert_not_awaited()
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, replace(draft, content="Revised reply"))

    async def test_reply_to_a_localized_field_prompt_expires_after_restart_with_watch_off(self):
        telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        await self.reload(language="ru")
        draft = self.mail_proposal()
        key = await self.propose(draft)
        await self.tap("Изменить")
        await self.tap("Тема")
        reply = self.reply(self.mid, "Late replacement", quote=True)
        await self.reload()
        await self.emit(reply)
        self.assertEqual(self.text, self.entry.runtime_data.message("menu_stale_reply", "en"))
        self.assertEqual(self.reviews._book.pending[key].proposal, draft)
        self.execute.assert_not_awaited()

    async def test_language_reload_drains_mail_verification_and_releases_reservation(self):
        _, draft = await self.mail_draft()
        await self.reload()  # Install the built-in mail adapter for the loaded profile.
        verifying, finish = asyncio.Event(), asyncio.Event()
        refused = []

        async def source(client):
            if client.gate.write_pending:
                verifying.set()
                await finish.wait()
                try:
                    client.gate.guard()
                except Problem as err:
                    refused.append(str(err))
                    raise
            return draft.source

        self.enterContext(patch.object(mail_google.Gmail, "source", source))
        submit = self.enterContext(patch.object(mail_google.Gmail, "submit"))
        key = await self.propose(draft)
        old_reviews = self.reviews
        deliver = await self.start_polling()
        try:
            await deliver(self.callback(self.buttons()["Approve"]))
            await asyncio.wait_for(verifying.wait(), 2)
            self.assertTrue(self.store.data["pending"][0]["uncertain"])
            self.update_entry(self.entry, options={**self.entry.options, "language": "ru"})
            reloading = asyncio.create_task(self.flush_updates())
            await asyncio.wait_for(self.reload_started.wait(), 2)
            self.assertFalse(reloading.done())
            self.assertFalse(old_reviews._channel.closed)
            self.assertIsNone(telegram.get_reviews(self.hass, account="blue"))
        finally:
            finish.set()
        await asyncio.wait_for(reloading, 2)
        self.assertEqual(refused, ["no_access"])
        submit.assert_not_awaited()
        self.assertTrue(old_reviews._channel.closed)
        self.assertEqual(self.entry.runtime_data.language, "ru")
        self.assertFalse(self.store.data["pending"][0]["uncertain"])
        self.assertFalse(self.reviews._book.pending[key].uncertain)
        await self.open_request(key)
        self.assertIn("Подтвердить", self.buttons())
        self.assertNotIn("Проверить результат", self.buttons())

    @asynccontextmanager
    async def blocked_agenda(self, *queued):
        browsing, finish = asyncio.Event(), asyncio.Event()

        async def browse(section, calendar):
            browsing.set()
            await finish.wait()
            return "Today"

        self.browse.side_effect = browse
        deliver = await self.start_polling()
        try:
            await deliver(self.callback(self.buttons()["Agenda"]), *queued)
            await asyncio.wait_for(browsing.wait(), 2)
            yield deliver
        finally:
            finish.set()

    async def test_shutdown_drains_acknowledged_commands_during_concurrent_unload(self):
        await self.assert_menu()
        poller = self.hass.data[telegram._SERVICE].poller
        async with self.blocked_agenda(self.message(COMMAND)):
            poll = poller._poll_task
            self.assertEqual(poller.offset, 3)
            shutdown = asyncio.create_task(api._watch_stop.call_args.args[1](None))
            await asyncio.wait_for(asyncio.gather(poll, return_exceptions=True), 2)
            self.assertTrue(poll.cancelled())
            unload = asyncio.create_task(self.stop())
            await asyncio.sleep(0)
            self.assertFalse(shutdown.done())
            self.assertFalse(unload.done())
            self.assertEqual(len(self.sent), 1)
        await asyncio.wait_for(asyncio.gather(shutdown, unload), 2)
        self.assertEqual([method for method, _ in self.calls], [
            "sendMessage", "answerCallbackQuery", "editMessageText", "sendMessage",
        ])
        self.assertIn("Pending requests", self.buttons())
        self.assertFalse(api._manager(self.hass).buffered)
        self.assertEqual(poller._pending, 0)

    async def check_reload_during_shutdown(self, **changes):
        await self.assert_menu()
        poller = self.hass.data[telegram._SERVICE].poller
        command = self.message(COMMAND)
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            async with self.blocked_agenda(command):
                poll = poller._poll_task
                shutdown = tasks.create_task(api._watch_stop.call_args.args[1](None))
                await asyncio.gather(poll, return_exceptions=True)
                self.assertTrue(poller.stopping)
                self.assertEqual(poller._pending, 2)
                dispatch = self.enterContext(
                    patch.object(poller, "dispatch", wraps=poller.dispatch)
                )
                self.update_entry(self.entry, options={**self.entry.options, **changes})
                reloading = tasks.create_task(self.flush_updates())
                await self.reload_started.wait()
                self.assertFalse(shutdown.done())
                self.assertFalse(reloading.done())
                self.assertTrue(poller._ready.is_set())

        # Drain the command without delivering through the superseded options.
        dispatch.assert_awaited_once_with({"update_id": 2, **command})
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(poller._pending, 0)
        self.assertFalse(api._manager(self.hass).buffered)
        self.assertIsNot(self.hass.data[telegram._SERVICE].poller, poller)

    async def test_channel_reload_does_not_pause_shutdown_drain(self):
        await self.check_reload_during_shutdown(
            telegram_channels={self.owner.id: {**self.channel, "label": "New"}},
        )

    async def test_full_reload_does_not_pause_shutdown_drain(self):
        await self.check_reload_during_shutdown(language="ru")

    async def test_channel_reload_holds_updates_for_the_new_snapshot(self):
        paired, _ = await self.pair_owners()
        poller = self.hass.data[telegram._SERVICE].poller
        poller.offset, poller._offset_at = 41, api.monotonic()
        deliver = await self.start_polling()
        self.chat = self.other

        async def reload(entry_id):
            await self.stop()
            with patch.object(poller, "fast_stale", wraps=poller.fast_stale) as check:
                await deliver(
                    message(self.channel["chat_id"], COMMAND), message(self.other, COMMAND),
                )
                check.assert_not_called()
            self.assertFalse(self.sent)
            await self.start()

        paired = {owner: row for owner, row in paired.items() if owner != self.owner.id}
        self.hass.config_entries.async_reload.side_effect = reload
        self.update_entry(self.entry, options={**self.entry.options, "telegram_channels": paired})
        await self.flush_updates()
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        self.assertEqual(poller.offset, 43)
        self.assertEqual(poller.fast_stale, self.hass.data[telegram._SERVICE].fast_stale)
        self.assertEqual([screen["chat_id"] for screen in self.sent.values()], [self.other])

    async def test_full_reload_replays_updates_before_listener_and_during_platform_unload(self):
        entries = self.mock_calendar_platform()
        await self.reload(language="en", accounts={"blue": {**self.profile, "published": ["team"]}})
        old = self.hass.data[telegram._SERVICE].poller
        deliver = await self.start_polling()
        command = self.message(COMMAND)
        first, second = [self.callback(PREFIX + "expired", mid=n) for n in (1, 2)]
        updates = [
            {"update_id": n, **update}
            for n, update in enumerate((command, first, command, second), 1)
        ]
        manager = api._manager(self.hass)

        async def unload(entry, platforms):
            self.assertFalse(old._ready.is_set())
            await deliver(command, second)
            self.assertEqual(old.offset, 5)
            self.assertEqual(old._pending, 2)
            return True

        entries.async_unload_platforms.side_effect = unload
        self.update_entry(self.entry, options={**self.entry.options, "language": "ru"})
        await deliver(command, first)
        await asyncio.wait_for(asyncio.gather(*old._workers), 2)
        self.assertEqual(manager.buffered[old.bot.bot_id], updates[:2])
        await asyncio.wait_for(self.flush_updates(), 2)
        entries.async_unload_platforms.assert_awaited_once_with(self.entry, ["calendar"])
        self.assertFalse(self.calls)
        self.assertEqual(manager.buffered[old.bot.bot_id], updates)

        current = self.hass.data[telegram._SERVICE].poller
        self.assertIsNot(current, old)
        await self.start_polling()
        await asyncio.wait_for(asyncio.gather(*current._workers), 2)
        self.assertEqual(current.offset, 5)
        self.assertFalse(manager.buffered)
        self.assertEqual(["Секретарь" in screen["text"] for screen in self.sent.values()], [True] * 2)
        self.assertIn("Ожидают решения", self.buttons())
        self.assertEqual(self.answered, [
            {
                "callback_query_id": tap["callback_query"]["id"],
                "text": "Эта кнопка уже использована", "show_alert": False,
            }
            for tap in (first, second)
        ])

    async def reload_with_waiting_update(self, update, *, channel_only):
        """Hold the review lock in propose until the old registry is revoked."""
        saving, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()
        save, receive = self.store.async_save, self.reviews.receive

        async def hold_save(data):
            await save(data)
            saving.set()
            await release.wait()

        async def receive_before_reload(incoming):
            received.set()
            return await receive(incoming)

        old = self.hass.data[telegram._SERVICE].poller
        deliver = await self.start_polling()
        with (
            patch.object(self.store, "async_save", hold_save),
            patch.object(self.reviews, "receive", receive_before_reload),
        ):
            proposal = asyncio.create_task(self.propose())
            try:
                await asyncio.wait_for(saving.wait(), 2)
                await deliver(update)
                await asyncio.wait_for(received.wait(), 2)
                self.assertTrue(self.reviews._lock.locked())
                self.assertFalse(old._queues[self.chat])
                self.assertEqual(old._pending, 1)
                options = dict(self.entry.options)
                if channel_only:
                    options["telegram_channels"] = {self.owner.id: {**self.channel, "label": "New"}}
                else:
                    options["language"] = "ru"
                self.update_entry(self.entry, options=options)
                reloading = asyncio.create_task(self.flush_updates())
                await asyncio.wait_for(self.reload_started.wait(), 2)
                self.assertNotIn(telegram._SERVICE, self.hass.data)
                self.assertFalse(reloading.done())
            finally:
                release.set()
            key, _ = await asyncio.wait_for(asyncio.gather(proposal, reloading), 2)
        self.assertIn(key, self.reviews._book.pending)
        current = self.hass.data[telegram._SERVICE].poller
        if channel_only:
            self.assertIs(current, old)
        else:
            self.assertIsNot(current, old)
            await self.start_polling()
        await asyncio.wait_for(asyncio.gather(*current._workers), 2)
        self.assertEqual(current.offset, 2)
        self.assertEqual((old._pending, current._pending), (0, 0))
        self.assertFalse(api._manager(self.hass).buffered)
        self.execute.assert_not_awaited()

    async def test_channel_reload_replays_command_waiting_on_proposal(self):
        await self.reload_with_waiting_update(self.message(COMMAND), channel_only=True)
        self.assertEqual([method for method, _ in self.calls], ["sendMessage"])
        self.assertIn("Pending requests", self.buttons())
        self.assertIn(PREFIX + "pending", self.actions())

    async def test_full_reload_replays_command_waiting_on_proposal(self):
        await self.reload_with_waiting_update(self.message(COMMAND), channel_only=False)
        self.assertEqual([method for method, _ in self.calls], ["sendMessage"])
        self.assertIn(PREFIX + "pending", self.actions())

    async def check_waiting_callback(self, channel_only):
        await self.assert_menu()
        tap = self.callback(self.buttons()["Pending requests"])
        await self.reload_with_waiting_update(tap, channel_only=channel_only)
        language = "en" if channel_only else "ru"
        self.assertEqual([method for method, _ in self.calls[1:]], [
            "answerCallbackQuery", "editMessageText",
        ])
        self.assertEqual(self.calls[1][1], {
            "callback_query_id": tap["callback_query"]["id"],
            "text": self.entry.runtime_data.message("secretary", language),
            "show_alert": False,
        })
        self.assertEqual(self.calls[2][1]["message_id"], 1)
        self.assertIn(
            self.entry.runtime_data.message("telegram_pending", language), self.text,
        )

    async def test_channel_reload_expires_live_callback_waiting_on_proposal(self):
        await self.check_waiting_callback(True)

    async def test_full_reload_expires_live_callback_waiting_on_proposal(self):
        await self.check_waiting_callback(False)

    async def reload_during_review(self, update, target, method):
        """Revoke selection while the old registry is still checking an update."""
        old = self.reviews
        poller = self.hass.data[telegram._SERVICE].poller
        deliver = await self.start_polling()
        waiting, release = asyncio.Event(), asyncio.Event()
        handled = asyncio.get_running_loop().create_future()
        check = getattr(target, method)
        incoming = api.parse_update(update)
        fast = incoming is not None and incoming.callback_id is not None and old.is_known_stale(incoming)
        route = "answer_stale" if fast else "receive"
        dispatch = getattr(old, route)

        async def hold():
            waiting.set()
            await release.wait()
            return await check()

        async def record(incoming):
            result = await dispatch(incoming)
            handled.set_result(result)
            return result

        async def reload(entry_id):
            # Begin unloading before the in-flight check can return its update.
            asyncio.get_running_loop().call_soon(release.set)
            result = await self.reload_service(entry_id)
            self.assertIs(await asyncio.wait_for(handled, 2), False)
            self.assertFalse(self.calls)
            return result

        self.hass.config_entries.async_reload.side_effect = reload
        with patch.object(target, method, hold), patch.object(old, route, record):
            try:
                await deliver(update)
                await asyncio.wait_for(waiting.wait(), 2)
                channels = {self.owner.id: {**self.channel, "label": "New"}}
                self.update_entry(self.entry, options={
                    **self.entry.options, "telegram_channels": channels,
                })
                await asyncio.wait_for(self.flush_updates(), 2)
            finally:
                release.set()
        self.assertIsNot(self.reviews, old)
        self.assertIs(self.hass.data[telegram._SERVICE].poller, poller)
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        self.assertEqual(poller._pending, 0)

    async def test_channel_reload_replays_command_during_expiry(self):
        channel = self.reviews._channel
        with patch.object(channel, "users", wraps=channel.users) as users:
            await self.reload_during_review(self.message(COMMAND), self.reviews, "_expire")
        users.assert_not_awaited()
        self.assertEqual([method for method, _ in self.calls], ["sendMessage"])
        self.assertIn(PREFIX + "pending", self.actions())

    async def test_channel_reload_replays_command_during_user_lookup(self):
        await self.reload_during_review(self.message(COMMAND), self.hass.auth, "async_get_users")
        self.assertEqual([method for method, _ in self.calls], ["sendMessage"])
        self.assertIn(PREFIX + "pending", self.actions())

    async def test_channel_reload_replays_stale_callback_during_user_lookup(self):
        self.hass.config.language = "ru"
        tap = self.callback(PREFIX + "expired", mid=1)
        await self.reload_during_review(tap, self.hass.auth, "async_get_users")
        self.assertEqual(self.answered[-1], {
            "callback_query_id": tap["callback_query"]["id"],
            "text": "Секретарь", "show_alert": False,
        })
        self.assertEqual(self.calls[-1][0], "sendMessage")
        self.assertIn("Выберите раздел", self.text)

    async def test_channel_reload_replays_closed_owner_callback_during_user_lookup(self):
        with (
            patch.object(self.store, "drop", True),
            self.assertRaisesRegex(RuntimeError, "not persisted"),
        ):
            await self.propose()
        self.assertTrue(self.reviews._channel.closed)
        tap = self.callback(PREFIX + "expired", mid=1)
        await self.reload_during_review(tap, self.hass.auth, "async_get_users")
        self.assertEqual(self.answered[-1], {
            "callback_query_id": tap["callback_query"]["id"],
            "text": "Secretary", "show_alert": False,
        })
        self.assertEqual(self.calls[-1][0], "sendMessage")
        self.assertIn("Choose a section", self.text)

    async def test_channel_reload_replays_fast_callback_refused_before_pause(self):
        old = self.hass.data[telegram._SERVICE].poller
        deliver = await self.start_polling()
        tap = self.callback(PREFIX + "expired", mid=1)

        async def replace_options():
            channels = {self.owner.id: {**self.channel, "label": "New"}}
            self.update_entry(self.entry, options={
                **self.entry.options, "telegram_channels": channels,
            })
            return [self.owner, self.proposer]

        with patch.object(self.hass.auth, "async_get_users", side_effect=replace_options):
            await deliver(tap)
            await asyncio.wait_for(asyncio.gather(*old._workers), 2)
        self.assertFalse(self.calls)
        await self.flush_updates()
        current = self.hass.data[telegram._SERVICE].poller
        self.assertIsNot(current, old)
        await self.start_polling()
        await asyncio.wait_for(asyncio.gather(*current._workers), 2)
        self.assertEqual(self.answered, [{
            "callback_query_id": tap["callback_query"]["id"],
            "text": "Secretary", "show_alert": False,
        }])
        self.assertIn("Choose a section", self.text)
        self.assertFalse(api._manager(self.hass).buffered)

    async def test_inactive_selected_owner_consumes_updates_without_reply(self):
        self.owner.is_active = False
        command = api.parse_update(self.message(COMMAND))
        stale = api.parse_update(self.callback(PREFIX + "expired", mid=1))
        self.assertTrue(self.reviews._channel.selected(self.owner.id))
        self.assertIs(await self.reviews.receive(command), True)
        self.assertIs(await self.reviews.answer_stale(stale), True)
        self.assertFalse(self.calls)

    async def test_closed_owner_consumes_updates_without_replay(self):
        await self.propose()
        button = self.buttons()["Approve"]
        with (
            patch.object(self.store, "async_save", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            await self.propose(replace(self.proposal, title="Another meeting"))
        self.assertTrue(self.reviews._channel.closed)
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose()
        await self.assert_only_stale_alerts(button, self.mid)

        runtime = self.hass.data[telegram._SERVICE]
        tap = self.callback(button)
        before = len(self.calls)
        self.owner.is_active = False
        self.assertIs(await runtime.fast_stale(tap), True)
        self.assertIs(await runtime.receive(tap), True)
        self.owner.is_active = True
        self.assertIsNone(runtime.fast_stale(self.callback(button, user_id=self.other)))
        self.assertIs(await runtime.receive(self.callback(button, kind="group")), True)

        # A fast check scheduled before shutdown must yield to the replacement registry.
        stale = runtime.fast_stale(tap)
        await self.stop()
        self.assertIs(await stale, False)
        self.assertIs(await runtime.receive(tap), False)
        self.assertEqual(len(self.calls), before)

    async def test_failed_channel_reload_rebuffers_paused_commands(self):
        poller = self.hass.data[telegram._SERVICE].poller
        deliver = await self.start_polling()
        command = self.message(COMMAND)

        async def reload(entry_id):
            await self.stop()
            await deliver(command)
            return False

        self.hass.config_entries.async_reload.side_effect = reload
        self.update_entry(self.entry, options={**self.entry.options, "telegram_channels": {}})
        await asyncio.wait_for(self.flush_updates(), 2)
        manager = api._manager(self.hass)
        self.assertNotIn(poller.bot.bot_id, manager.running)
        self.assertEqual(manager.buffered[poller.bot.bot_id], [{"update_id": 1, **command}])
        self.assertFalse(self.sent)

    async def test_failed_platform_unload_stops_polling_and_replays_on_retry(self):
        await self.check_failed_platform_unload(telegram_channels={})

    async def test_failed_full_reload_stops_polling_and_replays_on_retry(self):
        await self.check_failed_platform_unload(language="ru")

    async def check_failed_platform_unload(self, **changes):
        entries = self.mock_calendar_platform()
        await self.reload(accounts={"blue": {**self.profile, "published": ["team"]}})
        previous = dict(self.entry.options)
        old_runtime = self.hass.data[telegram._SERVICE]
        poller = old_runtime.poller
        deliver = await self.start_polling()
        command = self.message(COMMAND)

        async def failed_reload(entry_id):
            await deliver(command)
            return await async_unload_entry(self.hass, self.entry)

        entries.async_unload_platforms.return_value = False
        entries.async_reload.side_effect = failed_reload
        self.update_entry(self.entry, options={**previous, **changes})
        with patch.object(poller, "resume", wraps=poller.resume) as resume:
            await asyncio.wait_for(self.flush_updates(), 2)
        resume.assert_not_called()
        entries.async_unload_platforms.assert_awaited_once_with(self.entry, ["calendar"])
        self.assertIs(self.hass.data[telegram._SERVICE], old_runtime)
        self.assertIsNone(old_runtime.poller)
        manager = api._manager(self.hass)
        bot_id = poller.bot.bot_id
        self.assertNotIn(bot_id, manager.running)
        self.assertEqual(manager.buffered[bot_id], [{"update_id": 1, **command}])
        self.assertEqual(manager.probe_offset[bot_id][0], 2)
        self.assertFalse(self.sent)

        entries.async_unload_platforms.return_value = True
        entries.async_reload.side_effect = self.reload_service
        api.BotPoller.start.reset_mock()
        self.update_entry(self.entry, options=previous)
        await self.flush_updates()
        api.BotPoller.start.assert_called_once()
        replacement = self.hass.data[telegram._SERVICE].poller
        self.assertIsNot(replacement, poller)
        await self.start_polling()
        await asyncio.wait_for(asyncio.gather(*replacement._workers), 2)
        self.assertEqual(replacement.offset, 2)
        self.assertEqual([screen["chat_id"] for screen in self.sent.values()], [self.chat])
        self.assertIn("Pending requests", self.buttons())

    async def test_channel_removal_during_reservation_stops_dispatch(self):
        await self.propose()
        save = self.store.async_save

        async def remove_chat(data):
            await save(data)
            if any(row["uncertain"] for row in data["pending"]):
                self.update_entry(self.entry, options={**self.entry.options, "telegram_channels": {}})

        self.store.async_save = remove_chat
        await self.tap("Approve")
        self.execute.assert_not_awaited()
        self.assertEqual(self.entry.options["telegram_channels"], {})
        await self.flush_updates()
        self.assertIsNone(self.reviews)
        self.assertIsNone(self.store.data)

    async def test_offline_disconnect_and_service_removal_cover_both_books(self):
        paired, connection = await self.pair_owners()
        await self.propose()
        self.execute.side_effect = TimeoutError
        self.chat = self.other
        unknown = await self.propose(replace(self.proposal, account="green", **connection))
        await self.tap("Approve")
        await self.stop()
        self.hass.data.clear()
        self.entry.options = {**self.entry.options, "telegram_channels": {}}
        await self.start()
        self.assertIsNone(self.store.data)
        second = next(owner for owner in paired if owner != self.owner.id)
        self.assertIn(unknown, self.stores[digest(second)].data["unresolved"])
        await self.delete_entry(self.entry.entry_id)
        self.assertTrue(all(store.data is None for store in self.stores.values()))

    async def test_service_removal_retries_transient_owner_failure_once(self):
        await self.propose()
        index = self.stores["owners"]
        with (
            patch.object(
                self.store, "async_remove", wraps=self.store.async_remove,
                side_effect=[OSError, DEFAULT],
            ) as remove,
            patch.object(index, "async_remove", wraps=index.async_remove) as remove_index,
        ):
            await self.delete_entry(self.entry.entry_id)
        self.assertEqual(remove.await_count, 2)
        remove_index.assert_awaited_once()
        self.assertTrue(all(store.data is None for store in self.stores.values()))

    async def test_service_removal_keeps_failed_owner_indexed_after_silent_failure(self):
        paired, connection = await self.pair_owners()
        second = next(owner for owner in paired if owner != self.owner.id)
        await self.propose()
        await self.propose(replace(self.proposal, account="green", **connection))
        index = self.stores["owners"]
        saved = await self.store.async_load()
        self.store.drop = True
        with (
            patch.object(self.store, "async_remove", wraps=self.store.async_remove) as remove,
            self.assertLogs(telegram.__name__, level="WARNING"),
            self.assertRaisesRegex(RuntimeError, "could not remove all private approval stores"),
        ):
            await self.delete_entry(self.entry.entry_id)
        self.assertEqual(remove.await_count, 2)
        self.assertEqual(await self.store.async_load(), saved)
        self.assertEqual(await index.async_load(), {"owners": [digest(self.owner.id)]})
        self.assertIsNone(await self.stores[digest(second)].async_load())

        self.store.drop = False
        await async_remove_entry(self.hass, self.entry)
        self.assertIsNone(await self.store.async_load())
        self.assertIsNone(await index.async_load())

    async def test_service_removal_reports_silent_index_deletion_failure(self):
        await self.propose()
        index = self.stores["owners"]
        index.drop = True
        with (
            patch.object(index, "async_remove", wraps=index.async_remove) as remove,
            self.assertLogs(telegram.__name__, level="WARNING"),
            self.assertRaisesRegex(RuntimeError, "could not remove the approval store index"),
        ):
            await self.delete_entry(self.entry.entry_id)
        self.assertEqual(remove.await_count, 2)
        self.assertIsNone(await self.store.async_load())
        self.assertEqual(await index.async_load(), {"owners": [digest(self.owner.id)]})

        index.drop = False
        await async_remove_entry(self.hass, self.entry)
        self.assertIsNone(await index.async_load())

    async def test_service_removal_reports_persistent_index_failure(self):
        await self.propose()
        index = self.stores["owners"]
        with (
            patch.object(index, "async_remove", side_effect=OSError) as remove,
            self.assertLogs(telegram.__name__, level="WARNING"),
            self.assertRaisesRegex(
                RuntimeError, "^Secretary could not remove the approval store index$",
            ),
        ):
            await self.delete_entry(self.entry.entry_id)
        self.assertEqual(remove.await_count, 2)
        self.assertIsNone(self.store.data)
        self.assertIsNotNone(index.data)

    async def test_unreadable_index_removes_option_owners_and_former_owner_on_disk(self):
        await self.stop()
        channel_owner, account_owner, former = (uuid4().hex for _ in range(3))
        self.entry.options = {
            "telegram_channels": {self.owner.id: {"owner_id": channel_owner}},
            "accounts": {"blue": {"owner_id": account_owner}},
        }
        keys = {digest(owner) for owner in (self.owner.id, channel_owner, account_owner, former)}
        for key in keys:
            self.stores.setdefault(key, MemoryStore()).data = {"pending": []}
        index = self.stores["owners"]
        with (
            TemporaryDirectory() as root,
            patch.object(
                index, "async_load", wraps=index.async_load,
                side_effect=[OSError(self.owner.id), DEFAULT],
            ) as load,
            self.assertLogs(telegram.__name__, level="WARNING") as logs,
        ):
            directory = Path(root, ".storage")
            directory.mkdir()
            prefix = f"{DOMAIN}.approvals.{self.entry.entry_id}."
            unrelated = digest(uuid4().hex)
            for name in (
                prefix + digest(former), prefix + unrelated + ".bak", prefix + "A" * 64,
                f"{DOMAIN}.approvals.other.{unrelated}",
            ):
                (directory / name).touch()
            self.hass.config.path = lambda name: str(Path(root, name))
            self.hass.async_add_executor_job = AsyncMock(side_effect=asyncio.to_thread)
            await async_remove_entry(self.hass, self.entry)
        self.assertEqual(load.await_count, 2)  # Failed discovery, then verification.
        self.hass.async_add_executor_job.assert_any_await(
            telegram._stored_owners, str(directory), self.entry.entry_id,
        )
        self.assertNotIn(self.owner.id, str(logs.output))
        self.assertEqual(set(self.stores), {"owners", *keys})
        self.assertTrue(all(store.data is None for store in self.stores.values()))

    async def test_malformed_index_recovers_partial_and_cached_keys_despite_removal_error(self):
        runtime = self.hass.data[telegram._SERVICE]
        self.entry.options = {}
        partial, unreadable = digest(uuid4().hex), digest(uuid4().hex)
        runtime.unreadable_books.add(unreadable)
        broken = "0" * 64
        index = self.stores["owners"]
        index.data = {"owners": [broken, None, "invalid", partial]}
        for key in (digest(self.owner.id), unreadable, partial, broken):
            self.stores.setdefault(key, MemoryStore()).data = {"pending": []}
        with (
            patch.object(
                self.stores[broken], "async_remove", side_effect=OSError(broken),
            ) as failed,
            self.assertLogs(telegram.__name__, level="WARNING") as logs,
            self.assertRaisesRegex(
                RuntimeError, "^Secretary could not remove all private approval stores$",
            ),
        ):
            await async_remove_entry(self.hass, self.entry)
        self.assertEqual(failed.await_count, 2)
        self.assertNotIn(broken, str(logs.output))
        self.assertEqual(
            set(self.stores), {"owners", digest(self.owner.id), unreadable, partial, broken},
        )
        self.assertEqual(index.data, {"owners": [broken]})
        self.assertEqual(
            {key for key, store in self.stores.items() if store.data is not None},
            {"owners", broken},
        )
        await async_remove_entry(self.hass, self.entry)
        self.assertTrue(all(store.data is None for store in self.stores.values()))

    def mock_disk_stores(self):
        root = self.enterContext(TemporaryDirectory())
        directory = Path(root, ".storage")
        directory.mkdir()
        self.hass.config.path = lambda name: str(Path(root, name))
        self.hass.async_add_executor_job = AsyncMock(side_effect=asyncio.to_thread)
        unavailable = set()

        class DiskStore:
            def __init__(self, hass, entry_id, suffix="owners"):
                self.path = directory / f"{DOMAIN}.approvals.{entry_id}.{suffix}"

            async def async_load(self):
                return json.loads(self.path.read_text()) if self.path.exists() else None

            async def async_save(self, data):
                self.path.write_text(json.dumps(data))

            async def async_remove(self):
                if self.path in unavailable:
                    raise OSError
                self.path.unlink(missing_ok=True)

        self.enterContext(patch.object(telegram, "_store", DiskStore))
        return directory, unavailable, DiskStore

    def test_missing_storage_directory_has_no_private_stores(self):
        with TemporaryDirectory() as root:
            missing = str(Path(root, ".storage"))
            self.assertEqual(telegram._stored_owners(missing, self.entry.entry_id), set())
            self.assertEqual(telegram._orphaned_entries(missing, set()), [])

    async def test_service_removal_scans_for_private_books_without_an_index(self):
        await self.stop()
        _, _, DiskStore = self.mock_disk_stores()
        former = DiskStore(self.hass, self.entry.entry_id, digest(uuid4().hex))
        await former.async_save(Book().dump())
        with (
            patch.object(telegram, "_stored_owners", side_effect=PermissionError),
            self.assertLogs(telegram.__name__, level="WARNING"),
            self.assertRaisesRegex(RuntimeError, "could not discover all private approval stores"),
        ):
            await async_remove_entry(self.hass, self.entry)
        self.assertTrue(former.path.exists())
        self.assertFalse(DiskStore(self.hass, self.entry.entry_id).path.exists())

        await async_remove_entry(self.hass, self.entry)
        self.assertFalse(former.path.exists())

    async def test_service_removal_indexes_failed_deletions_and_scans_again_on_retry(self):
        await self.stop()
        _, unavailable, DiskStore = self.mock_disk_stores()
        key = digest(uuid4().hex)
        index = DiskStore(self.hass, self.entry.entry_id)
        blocked = DiskStore(self.hass, self.entry.entry_id, key)
        await blocked.async_save(Book().dump())
        unavailable.add(blocked.path)
        with (
            self.assertLogs(telegram.__name__, level="WARNING"),
            self.assertRaisesRegex(RuntimeError, "could not remove all private approval stores"),
        ):
            await async_remove_entry(self.hass, self.entry)
        self.assertEqual(await index.async_load(), {"owners": [key]})

        unindexed = DiskStore(self.hass, self.entry.entry_id, digest(uuid4().hex))
        await unindexed.async_save(Book().dump())
        unavailable.clear()
        await async_remove_entry(self.hass, self.entry)
        for store in (index, blocked, unindexed):
            self.assertFalse(store.path.exists())

    async def test_start_removes_orphaned_books_without_an_index(self):
        await self.stop()
        directory, _, DiskStore = self.mock_disk_stores()
        orphan = uuid4().hex
        for _ in range(2):
            await DiskStore(self.hass, orphan, digest(uuid4().hex)).async_save(Book().dump())
        backup = directory / f"{DOMAIN}.approvals.{orphan}.{digest(uuid4().hex)}.bak"
        backup.touch()
        with patch.object(telegram, "async_remove", wraps=telegram.async_remove) as remove:
            await self.start()
        remove.assert_awaited_once_with(self.hass, orphan)
        self.assertEqual(list(directory.glob(f"{DOMAIN}.approvals.{orphan}.*")), [backup])
        self.assertIsNotNone(self.reviews)

    async def test_start_recovers_detached_attempt_and_repairs_missing_index(self):
        await self.stop()
        _, _, DiskStore = self.mock_disk_stores()
        former = digest(uuid4().hex)
        key = uuid4().hex
        book = Book(unresolved={key: self.proposal})
        store = DiskStore(self.hass, self.entry.entry_id, former)
        await store.async_save({"binding": None, **book.dump()})
        original = store.path.read_bytes()
        await self.start()

        index = DiskStore(self.hass, self.entry.entry_id)
        expected = sorted([former, digest(self.owner.id)])
        self.assertEqual(await index.async_load(), {"owners": expected})
        runtime = self.hass.data[telegram._SERVICE]
        self.assertEqual(runtime.books[former].book.unresolved, {key: self.proposal})
        self.assertIsNone(runtime.books[former].channel)
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose()
        self.check.assert_awaited_once_with(key, self.proposal)
        self.refresh.assert_not_awaited()
        self.execute.assert_not_awaited()
        self.assertEqual(store.path.read_bytes(), original)

    async def test_start_blocks_all_queues_but_alerts_owners_if_storage_scan_fails(self):
        await self.stop()
        self.mock_disk_stores()
        await self.start()
        pending = await self.propose()
        old = self.buttons()["Approve"], self.mid
        with (
            patch.object(telegram, "_stored_owners", side_effect=PermissionError),
            self.assertLogs(telegram.__name__, level="WARNING"),
        ):
            await self.reload()
        runtime = self.hass.data[telegram._SERVICE]
        self.assertEqual(runtime.unreadable_books, {"storage_scan"})
        self.assertFalse(runtime.books)
        self.assertFalse(telegram.all_reviews(self.hass))
        await self.assert_unavailable_channel(*old)
        await self.reload()
        self.assertIn(pending, self.reviews._book.pending)

    async def test_failed_owner_index_save_keeps_both_chats_online_for_alerts(self):
        pending = await self.propose()
        approve = self.callback(self.buttons()["Approve"])
        index = self.stores["owners"]
        index.drop = True
        api.BotPoller.start.reset_mock()
        with self.assertLogs(telegram.__name__, level="WARNING"):
            paired, connection = await self.pair_owners()
        runtime = self.hass.data[telegram._SERVICE]
        self.assertEqual(runtime.unreadable_books, {"storage_index"})
        self.assertFalse(runtime.books)
        self.assertFalse(telegram.all_reviews(self.hass))
        self.assertEqual(set(runtime.unavailable_channels), set(paired))
        green = replace(self.proposal, account="green", **connection)
        before = len(self.calls)
        for owner, binding in paired.items():
            self.assertIsNone(telegram.get_reviews(self.hass, owner_id=owner))
            await self.emit(message(binding["chat_id"], COMMAND))
        for proposal in (self.proposal, green):
            with self.assertRaisesRegex(Problem, "no_access"):
                await self.propose(proposal)
        self.assertEqual(len(self.calls), before)

        api.BotPoller.start.assert_called_once()
        deliver = await self.start_polling()
        await self.assert_fast_stale_alerts(
            deliver, approve, callback(self.other, PREFIX + "pending", 1),
        )
        self.assertFalse(runtime.poller._poll_task.done())
        self.execute.assert_not_awaited()

        index.drop = False
        await self.reload()
        self.assertEqual(len(telegram.all_reviews(self.hass)), 2)
        self.assertIn(pending, self.reviews._book.pending)
        await self.assert_menu()
        await self.propose(green)
        self.assertEqual(self.sent[self.mid]["chat_id"], self.other)

    async def test_incomplete_scan_preserves_corrupt_index_for_startup_cleanup(self):
        await self.stop()
        _, unavailable, DiskStore = self.mock_disk_stores()
        removed = NS(entry_id=uuid4().hex, unique_id=DOMAIN, options=self.entry.options)
        indexed = digest(uuid4().hex)
        index = DiskStore(self.hass, removed.entry_id)
        known = DiskStore(self.hass, removed.entry_id, digest(self.owner.id))
        partial = DiskStore(self.hass, removed.entry_id, indexed)
        former = DiskStore(self.hass, removed.entry_id, digest(uuid4().hex))
        await index.async_save({"owners": [indexed, None]})
        original = index.path.read_bytes()
        for store in (known, partial, former):
            await store.async_save(Book().dump())

        # A failed deletion must not replace the damaged index with only that key.
        unavailable.add(partial.path)
        for blocked in (True, False):
            with self.subTest(blocked=blocked):
                with (
                    patch.object(Path, "iterdir", side_effect=PermissionError),
                    self.assertLogs(telegram.__name__, level="WARNING"),
                    self.assertRaisesRegex(
                        RuntimeError, "could not discover all private approval stores",
                    ),
                ):
                    await async_remove_entry(self.hass, removed)
                self.assertFalse(known.path.exists())
                self.assertEqual(partial.path.exists(), blocked)
                self.assertTrue(former.path.exists())
                self.assertEqual(index.path.read_bytes(), original)
            unavailable.clear()

        with self.assertLogs(telegram.__name__, level="WARNING"):
            await self.start()
        self.assertIsNotNone(self.reviews)
        self.assertFalse(former.path.exists())
        self.assertFalse(index.path.exists())

    async def test_start_retries_orphaned_removal_and_preserves_active_entries(self):
        provider = await self.load_provider("blue")
        pending = await self.propose()
        await self.stop()
        directory, unavailable, DiskStore = self.mock_disk_stores()
        removed = NS(entry_id=uuid4().hex, unique_id=DOMAIN)
        first, second = digest(self.owner.id), digest(uuid4().hex)
        index = DiskStore(self.hass, removed.entry_id)
        broken = DiskStore(self.hass, removed.entry_id, first)
        healthy = DiskStore(self.hass, removed.entry_id, second)
        await index.async_save({"owners": [first, second]})
        await broken.async_save(self.store.data)
        await healthy.async_save(self.store.data)
        unavailable.add(broken.path)
        with (
            self.assertLogs(telegram.__name__, level="WARNING"),
            self.assertRaisesRegex(RuntimeError, "could not remove all private approval stores"),
        ):
            await async_remove_entry(self.hass, removed)
        self.assertFalse(healthy.path.exists())
        self.assertTrue(broken.path.exists())
        self.assertEqual(await index.async_load(), {"owners": [first]})

        # The current service and another registered entry have their own indexes.
        active = DiskStore(self.hass, self.entry.entry_id, first)
        await active.async_save(self.store.data)
        for entry in (self.entry, provider):
            await DiskStore(self.hass, entry.entry_id).async_save({"owners": [first]})
        backup = directory / f"{DOMAIN}.approvals.{uuid4().hex}.owners.bak"
        backup.touch()
        with self.assertLogs(telegram.__name__, level="WARNING"):
            await self.start()
        self.assertIn(pending, self.reviews._book.pending)
        self.assertTrue(index.path.exists())
        await self.stop()
        unavailable.clear()
        await self.start()
        self.assertFalse(index.path.exists())
        self.assertFalse(broken.path.exists())
        self.assertIn(pending, self.reviews._book.pending)
        self.assertEqual(await active.async_load(), self.store.data)
        self.assertTrue(DiskStore(self.hass, provider.entry_id).path.exists())
        self.assertTrue(backup.exists())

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
        await self.open_pending()
        for key in (pending, uncertain):
            self.assertNotIn(VIEW + key, self.actions())
            await self.assert_used(self.callback(VIEW + key))
        self.execute.assert_awaited_once()

    async def test_other_owner_cannot_reconcile_an_active_uncertain_request(self):
        await self.pair_owners()
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        accounts = self.entry.options["accounts"]
        alias = {**accounts["green"], "identity": self.proposal.identity}
        self.register(alias, self.handler, "green")
        await self.reload(accounts={**accounts, "green": alias})
        self.check.return_value = Outcome.NOT_APPLIED
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose(replace(self.proposal, account="green", binding=alias["binding"]))
        self.assertTrue(self.reviews._book.pending[key].uncertain)
        self.check.assert_not_awaited()
        self.execute.assert_awaited_once()

    async def test_reassigned_profile_reconciles_only_with_the_new_owners_snapshot(self):
        await self.pair_owners()
        self.execute.side_effect = TimeoutError
        first = await self.propose()
        await self.tap("Approve")
        second_proposal = replace(self.proposal, title="Second attempt")
        second = await self.propose(second_proposal)
        await self.tap("Approve")

        accounts = self.entry.options["accounts"]
        blue = {
            **accounts["blue"], "owner_id": accounts["green"]["owner_id"],
            "owner_nonce": uuid4().hex,
        }
        await self.reload(accounts={**accounts, "blue": blue})
        self.chat = self.other
        self.assertEqual(set(self.store.data["unresolved"]), {first, second})
        self.assertEqual(self.store.data["binding"], {})
        current = replace(self.proposal, revision="current", conflicts=())
        self.refresh.reset_mock()
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose(current)
        self.check.assert_awaited_once_with(first, current)
        self.refresh.assert_not_awaited()
        self.assertIn(first, self.store.data["unresolved"])

        self.check.return_value = Outcome.NOT_APPLIED
        fresh = await self.propose(current)
        self.assertNotEqual(fresh, first)
        self.check.assert_awaited_with(first, current)
        self.refresh.assert_awaited_once_with(current)
        self.assertEqual(set(self.store.data["unresolved"]), {second})
        self.assertEqual(set(self.store.data["meeting_callers"]), {second})
        self.assertEqual(self.store.data["binding"], {})
        self.assertEqual(self.sent[self.mid]["chat_id"], self.other)

        # Discard the open duplicate while keeping the former owner's private blocker.
        store = self.stores[digest(blue["owner_id"])]
        duplicate = (await store.async_load())["pending"][0]
        duplicate["id"] = uuid4().hex
        duplicate["proposal"]["title"] = second_proposal.title
        store.data["pending"].append(duplicate)
        await self.reload()
        self.check.return_value = Outcome.APPLIED
        retry = replace(second_proposal, revision="new", conflicts=())
        self.store.drop = True
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(retry)
        self.assertEqual(self.reviews._book.unresolved, {second: second_proposal})
        self.assertFalse(self.reviews._book.blocked)
        self.assertIn(second, self.store.data["meeting_callers"])
        self.assertNotIn("blocked", self.store.data)

        self.store.drop = False
        self.check.reset_mock()
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(retry)
        self.assertFalse(self.store.data["unresolved"])
        self.assertNotIn("meeting_callers", self.store.data)
        self.assert_private_block(second, second_proposal)
        await self.reload()
        other = telegram.get_reviews(self.hass, account="blue")
        self.assertEqual(list(other._book.pending), [fresh])
        self.assertFalse(other._book.history)
        equivalent = replace(
            retry, start="2026-06-09T10:00:00.000+01:00", end="2026-06-09T09:45Z",
            attendees=tuple(reversed(retry.attendees)),
        )
        for candidate in (retry, equivalent):
            with self.assertRaisesRegex(Problem, "^unavailable$"):
                await self.propose(candidate)
        self.check.assert_awaited_once_with(second, retry)
        self.refresh.assert_awaited_once_with(current)
        self.assertEqual(self.execute.await_count, 2)

    def assert_private_block(self, key, proposal):
        blocked = self.store.data["blocked"]
        saved = blocked[key]
        self.assertIsInstance(saved, list)
        self.assertTrue(saved)
        for item in saved:
            self.assertRegex(item, r"^[0-9a-f]{64}\Z")
        self.assertEqual(saved, sorted(proposal.confirmed_digests()))
        encoded = json.dumps(blocked)
        self.assertNotIn("@", encoded)
        for field in (proposal.source, proposal.destination, proposal.title, proposal.content):
            self.assertNotIn(json.dumps(field)[1:-1], encoded)

    def test_malformed_private_confirmations_are_rejected(self):
        valid = "a" * 64
        for blocked in (
            None, [], {"": [valid]}, {1: [valid]}, {"key": []}, {"key": valid},
            {"key": {"title": "Private"}}, {"key": [valid, None]},
            {"key": [valid.upper()]}, {"key": ["g" * 64]}, {"key": [valid[:-1]]},
        ):
            with self.subTest(blocked=blocked), self.assertRaises(ValueError):
                Book.load({"pending": [], "history": [], "blocked": blocked})

    async def confirm_private_mail(self, draft):
        self.execute.side_effect = TimeoutError
        key = await self.propose(draft)
        await self.tap("Approve")
        self.assertTrue(self.reviews._book.pending[key].uncertain)
        profile = {
            **self.profile, "feature_propose": {"mail": [self.owner.id, self.proposer.id]},
        }
        self.chat = self.other
        await self.reload(accounts={"blue": profile}, telegram_channels=self.selection(self.chat))
        self.check.return_value = Outcome.APPLIED
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.reviews.propose(self.owner.id, draft)
        self.check.assert_awaited_once_with(key, draft)
        await self.reload()
        self.assert_private_block(key, draft)
        self.assertEqual(self.reviews._book.blocked, {
            key: tuple(self.store.data["blocked"][key]),
        })
        self.assertFalse(self.reviews._book.unresolved)
        self.execute.side_effect = self.write
        self.execute.reset_mock()

    async def test_private_custom_send_blocks_equivalent_envelopes_after_reload(self):
        draft = replace(
            self.mail_proposal(), builtin=False, content="First\nSecond",
            destination="To: one@example.invalid, two@example.invalid | Cc: - | Bcc: -",
        )
        equivalent = replace(
            draft, content="First\r\nSecond", source="sender@EXAMPLE.invalid", revision="new",
            destination="To: two@EXAMPLE.invalid, one@example.invalid | Cc: - | Bcc: -",
        )
        await self.confirm_private_mail(draft)
        self.assertFalse(draft.same_write(equivalent))
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(equivalent)
        self.assertFalse(self.reviews._book.pending)
        self.assertEqual(self.check.await_count, 1)
        self.execute.assert_not_awaited()

    async def test_private_custom_send_blocks_only_matching_drafts_after_reload(self):
        draft = replace(self.mail_proposal(), builtin=False, destination="recipient key A")
        await self.confirm_private_mail(draft)
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(draft)
        for other in (
            replace(draft, destination="recipient key B"),
            replace(draft, action="deliver draft"),
            replace(draft, resource="parent key"),
        ):
            with self.subTest(draft=other):
                key = await self.propose(other)
                self.assertEqual(self.reviews._book.pending[key].proposal, other)
                self.execute.assert_not_awaited()
                await self.tap("Approve")
                self.execute.assert_awaited_once_with(key, other)
                self.execute.reset_mock()
        self.assertEqual(self.check.await_count, 1)

    async def test_private_builtin_send_blocks_normalized_retry_but_allows_custom_review(self):
        unregister = telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        draft = replace(
            self.mail_proposal(), content="First\nSecond",
            destination="To: one@example.invalid, two@example.invalid | Cc: - | Bcc: -",
        )
        await self.confirm_private_mail(draft)
        gate = NS(
            profile=self.entry.runtime_data.accounts["blue"], reviews=self.reviews,
            client=NS(source=AsyncMock(return_value=draft.source)),
        )
        with patch.object(mail, "Gate", return_value=gate), self.assertRaisesRegex(
            Problem, "^unavailable$"
        ):
            await mail.async_prepare(
                self.hass, "blue", self.proposer.id, subject=draft.title, body="First\r\nSecond",
                to=["two@EXAMPLE.invalid", "one@example.invalid"],
            )
        self.assertFalse(self.reviews._book.pending)
        self.execute.assert_not_awaited()

        # A different owner's queue must apply the same private confirmation rules.
        new_owner = self.proposer.id
        profile = {
            **self.profile, "owner_id": new_owner, "owner_nonce": uuid4().hex,
            "feature_read": {"mail": [new_owner]},
        }
        self.chat = private_chat()
        await self.reload(
            accounts={"blue": profile}, telegram_channels=channels(new_owner, self.chat),
        )
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(draft)
        unregister()
        self.register(profile, self.handler, feature="mail")
        for other in (
            replace(draft, builtin=False),
            replace(draft, builtin=False, destination="opaque group"),
        ):
            key = await self.propose(other)
            self.execute.assert_not_awaited()
            await self.tap("Approve")
            self.execute.assert_awaited_once_with(key, other)
            self.execute.reset_mock()
        self.assertEqual(self.check.await_count, 1)

    async def test_private_confirmations_release_capacity_and_survive_detachment(self):
        paired, _ = await self.pair_owners()
        accounts = self.entry.options["accounts"]
        other = accounts["green"]["owner_id"]
        self.execute.side_effect = TimeoutError
        attempts = {}
        for i in range(MAX_PENDING):
            proposal = replace(self.proposal, title=f"Attempt {i}")
            key = await self.propose(proposal)
            await self.tap("Approve")
            attempts[key] = proposal

        # A different requester confirms all but one after a chat change.
        blue = {**accounts["blue"], "feature_propose": {"calendars": [self.owner.id]}}
        await self.reload(accounts={"blue": blue}, telegram_channels=self.selection(private_chat()))
        self.assertEqual(self.reviews._book.unresolved, attempts)
        self.check.return_value = Outcome.APPLIED
        proposals = list(attempts.values())
        for proposal in proposals[:-1]:
            with self.assertRaisesRegex(Problem, "^unavailable$"):
                await self.reviews.propose(self.owner.id, proposal)
        self.assertEqual(len(self.reviews._book.unresolved), 1)
        self.assertEqual(len(self.reviews._book.blocked), MAX_PENDING - 1)

        # The new owner confirms the last attempt while the old book has no chat.
        reassigned = {**accounts["blue"], "owner_id": other, "owner_nonce": uuid4().hex}
        await self.reload(accounts={"blue": reassigned}, telegram_channels={other: paired[other]})
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(proposals[-1])
        self.assertEqual(self.check.await_count, MAX_PENDING)
        await self.reload()
        self.assertIsNone(self.store.data["binding"])
        self.assertFalse(self.store.data["unresolved"])
        self.assertNotIn("meeting_callers", self.store.data)
        self.assertEqual(set(self.store.data["blocked"]), set(attempts))
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(proposals[-1])

        await self.reload(accounts=accounts, telegram_channels=paired)
        self.assertEqual(self.reviews._book.blocked, {
            key: tuple(sorted(proposal.confirmed_digests())) for key, proposal in attempts.items()
        })
        for proposal in proposals:
            with self.assertRaisesRegex(Problem, "^unavailable$"):
                await self.propose(proposal)
        self.assertEqual(self.check.await_count, MAX_PENDING)
        self.assertFalse(self.reviews._book.history)
        for i in range(MAX_PENDING):
            await self.propose(replace(self.proposal, title=f"Unrelated {i}"))
        self.assertEqual(len(self.reviews._book.pending), MAX_PENDING)
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(replace(self.proposal, title="Over capacity"))
        self.assertEqual(self.execute.await_count, MAX_PENDING)

    async def test_removed_owners_attempt_blocks_until_cleanup_is_durable(self):
        paired, _ = await self.pair_owners()
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        await self.tap("Approve")
        accounts = self.entry.options["accounts"]
        other = accounts["green"]["owner_id"]
        blue = {**accounts["blue"], "owner_id": other, "owner_nonce": uuid4().hex}
        await self.reload(accounts={"blue": blue}, telegram_channels={other: paired[other]})
        self.assertIsNone(self.store.data["binding"])
        self.check.return_value = Outcome.NOT_APPLIED
        self.refresh.reset_mock()
        self.store.drop = True
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose()
        self.assertIn(key, self.store.data["unresolved"])
        self.refresh.assert_not_awaited()
        self.store.drop = False
        await self.reload()
        fresh = await self.propose()
        self.assertNotEqual(fresh, key)
        self.assertIsNone(self.store.data)
        self.assertEqual(self.check.await_count, 2)
        self.execute.assert_awaited_once_with(key, self.proposal)
        self.refresh.assert_awaited_once_with(self.proposal)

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
        await self.open_pending()
        for key in (pending, uncertain):
            self.assertNotIn(VIEW + key, self.actions())
            await self.assert_used(self.callback(VIEW + key))
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose()
        self.check.assert_awaited_once_with(uncertain, self.proposal)
        self.execute.assert_awaited_once()

    async def test_unassigned_or_unpaired_owner_cannot_borrow_another_channel(self):
        for owner in (None, uuid4().hex):
            await self.reload(accounts={"blue": {**self.profile, "owner_id": owner}})
            self.assertFalse(self.reviews.serving("blue", "calendars"))
            self.assertIsNone(telegram.get_reviews(self.hass, account="blue"))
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
        self.assertIs(telegram.get_reviews(self.hass, owner_id=self.owner.id), previous)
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
        self.assertIs(telegram.get_reviews(self.hass, owner_id=self.owner.id), previous)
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
        self.assertIsNone(telegram.get_reviews(self.hass, owner_id=self.owner.id))
        self.assertIsNone(self.store.data)
        self.assertIsNone(self.stores["owners"].data)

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
            self.assertIsNone(telegram.get_reviews(self.hass, owner_id=self.owner.id))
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
            self.assertFalse(telegram.all_reviews(self.hass))
            self.assertIsNone(telegram.get_reviews(self.hass, owner_id=self.owner.id))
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
        self.assertIsNone(telegram.get_reviews(self.hass, owner_id=self.owner.id))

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

    async def assert_unavailable_channel(self, button, mid):
        self.assertIsNone(telegram.get_reviews(self.hass, owner_id=self.owner.id))
        before = len(self.calls)
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose()
        self.assertEqual(len(self.calls), before)
        await self.assert_only_stale_alerts(button, mid)

    async def assert_only_stale_alerts(self, button, mid):
        before = len(self.calls)
        await self.emit(self.message(COMMAND))
        self.assertEqual(len(self.calls), before)
        await self.assert_stale_alert(
            self.callback(button, mid), text="Menu expired — send /secretary",
        )

        poller = self.hass.data[telegram._SERVICE].poller
        deliver = await self.start_polling()
        tap = self.callback(button, mid)
        before = len(self.calls)
        with (
            patch.object(self.hass.config, "language", "ru"),
            patch.object(poller, "dispatch", wraps=poller.dispatch) as dispatch,
        ):
            await deliver(self.message(COMMAND), tap)
            await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        dispatch.assert_awaited_once()
        self.assertEqual(dispatch.await_args.args[0]["message"], self.message(COMMAND)["message"])
        self.assertEqual(poller._pending, 0)
        self.assertFalse(api._manager(self.hass).buffered)
        self.assertEqual(self.calls[before:], [("answerCallbackQuery", {
            "callback_query_id": tap["callback_query"]["id"],
            "text": "Меню устарело — отправьте /secretary", "show_alert": True,
        })])
        self.execute.assert_not_awaited()

    async def test_startup_expiry_failure_only_disables_the_affected_owner(self):
        _, connection = await self.pair_owners()
        with patch.object(review, "_now", return_value=100):
            expired = await self.propose()
        old = self.buttons()["Approve"], self.mid
        retained = await self.propose(replace(self.proposal, account="green", **connection))
        entries = self.mock_calendar_platform()
        accounts = self.entry.options["accounts"]
        published = {**accounts["blue"], "published": ["team"]}
        api.BotPoller.start.reset_mock()
        with (
            patch.object(self.store, "async_save", side_effect=OSError) as save,
            self.assertLogs(telegram.__name__, level="WARNING"),
        ):
            await self.reload(accounts={**accounts, "blue": published})
        save.assert_awaited_once()
        self.assertEqual(save.await_args.args[0]["history"][0]["status"], "expired")
        self.assertEqual(self.store.data["pending"][0]["id"], expired)
        self.assertIsNone(self.reviews)
        entries.async_forward_entry_setups.assert_awaited_once_with(self.entry, ["calendar"])
        entries.async_unload_platforms.assert_not_awaited()
        api.BotPoller.start.assert_called_once()
        await self.assert_unavailable_channel(*old)

        self.chat = self.other
        await self.emit(self.message(COMMAND))
        await self.tap("Pending requests")
        self.assertEqual(self.buttons()["1. create invitation"], self.actions()[VIEW + retained])
        await self.tap("1. create invitation")
        await self.tap("Reject")
        other = telegram.get_reviews(self.hass, account="green")
        self.assertEqual(other._book.history[0].status, "rejected")
        self.assertFalse(other._book.pending)

    async def test_unreadable_owner_book_isolated_but_blocks_writes_until_reload(self):
        _, connection = await self.pair_owners()
        original = await self.propose()
        old = self.buttons()["Approve"], self.mid
        green = replace(self.proposal, account="green", **connection)
        retained = await self.propose(green)
        entries = self.mock_calendar_platform()
        accounts = self.entry.options["accounts"]
        published = {**accounts["blue"], "published": ["team"]}
        with (
            patch.object(self.store, "async_load", side_effect=OSError),
            self.assertLogs(telegram.__name__, level="WARNING"),
        ):
            await self.reload(accounts={**accounts, "blue": published})
        entries.async_forward_entry_setups.assert_awaited_once_with(self.entry, ["calendar"])
        entries.async_unload_platforms.assert_not_awaited()
        self.assertIsNone(telegram.get_reviews(self.hass, account="blue"))
        self.assertEqual(self.store.data["pending"][0]["id"], original)
        await self.assert_unavailable_channel(*old)

        self.chat = self.other
        await self.assert_menu()
        await self.tap("Agenda")
        self.assertIn("green", self.text)
        await self.tap("Pending requests")
        await self.emit(self.callback(self.actions()[VIEW + retained]))
        self.assertIn("Approve", self.buttons())
        self.refresh.reset_mock()
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose(replace(green, title="Another meeting"))
        await self.tap("Approve")
        self.refresh.assert_not_awaited()
        self.execute.assert_not_awaited()
        await self.tap("1. create invitation")
        await self.tap("Reject")
        other = telegram.get_reviews(self.hass, account="green")
        self.assertEqual(other._book.history[0].status, "rejected")
        self.assertFalse(other._book.pending)

        await self.reload()
        self.assertIn(original, self.reviews._book.pending)
        await self.propose(green)

    async def test_cleanup_readback_failure_keeps_the_other_chat_available(self):
        paired, connection = await self.pair_owners()
        await self.propose()
        remaining = {owner: row for owner, row in paired.items() if owner != self.owner.id}
        saved = await self.store.async_load()
        with (
            patch.object(self.store, "async_load", side_effect=[saved, OSError]),
            self.assertLogs(telegram.__name__, level="WARNING"),
        ):
            await self.reload(telegram_channels=remaining)
        self.chat = self.other
        await self.assert_menu()
        with self.assertRaisesRegex(Problem, "unavailable"):
            await self.propose(replace(self.proposal, account="green", **connection))

    async def test_failed_cleanup_only_alerts_the_active_private_owner(self):
        await self.propose()
        button = self.buttons()["Approve"]
        with (
            patch.object(self.store, "drop", True),
            self.assertLogs(telegram.__name__, level="WARNING"),
        ):
            await self.reload(telegram_channels=self.selection(self.chat))
        await self.assert_unavailable_channel(button, self.mid)

        runtime = self.hass.data[telegram._SERVICE]
        before = len(self.calls)
        for update in (
            self.callback(button, user_id=self.other),
            self.callback(button, kind="group"),
            callback(self.other, button, self.mid),
            self.callback("unrelated"),
        ):
            self.assertIsNone(runtime.fast_stale(update))
            self.assertIs(await runtime.receive(update), True)
        self.owner.is_active = False
        self.assertIs(await runtime.fast_stale(self.callback(button)), True)
        self.assertIs(await runtime.receive(self.callback(button)), True)
        self.assertEqual(len(self.calls), before)
        await self.stop()
        self.assertTrue(runtime.unavailable_channels[self.owner.id].closed)

    async def test_malformed_single_owner_book_stays_unavailable_until_reload(self):
        key = await self.propose()
        button = self.buttons()["Approve"]
        saved = await self.store.async_load()
        del self.store.data["history"]
        with self.assertLogs(telegram.__name__, level="WARNING"):
            await self.reload()
        self.assertFalse(telegram.all_reviews(self.hass))
        self.assertIsNotNone(self.settings_updated)
        self.assertNotIn("history", self.store.data)
        await self.assert_unavailable_channel(button, self.mid)
        await self.store.async_save(saved)
        await self.reload()
        await self.open_request(key)
        self.assertIn("Approve", self.buttons())

    async def test_unreadable_owner_index_keeps_calendar_loaded_and_alerts_owner(self):
        key = await self.propose()
        old = self.buttons()["Approve"], self.mid
        entries = self.mock_calendar_platform()
        published = {**self.profile, "published": ["team"]}
        with (
            patch.object(self.stores["owners"], "async_load", side_effect=OSError) as load,
            self.assertLogs(telegram.__name__, level="WARNING") as logs,
        ):
            await self.reload(accounts={"blue": published})
        load.assert_awaited_once()
        self.assertEqual(logs.output, [
            f"WARNING:{telegram.__name__}:"
            "Secretary could not access the approval store index. Writes are blocked",
        ])
        entries.async_forward_entry_setups.assert_awaited_once_with(self.entry, ["calendar"])
        entries.async_unload_platforms.assert_not_awaited()
        self.assertIsNotNone(self.settings_updated)
        self.assertFalse(telegram.all_reviews(self.hass))
        self.assertIsNone(telegram.get_reviews(self.hass, account="blue"))
        await self.assert_unavailable_channel(*old)

        await self.reload()
        await self.open_request(key)
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def test_unreadable_owner_index_keeps_calendar_loaded_with_bot_disconnected(self):
        await self.propose()
        saved = await self.store.async_load()
        entries = self.mock_calendar_platform()
        connected = {**self.entry.options, "accounts": {
            "blue": {**self.profile, "published": ["team"]},
        }}
        api.BotPoller.start.reset_mock()
        self.update_entry(self.entry, options=apply_telegram_bot(connected, None))
        with (
            patch.object(self.stores["owners"], "async_load", side_effect=OSError) as load,
            self.assertLogs(telegram.__name__, level="WARNING"),
        ):
            await self.flush_updates()
        load.assert_awaited_once()
        entries.async_forward_entry_setups.assert_awaited_once_with(self.entry, ["calendar"])
        entries.async_unload_platforms.assert_not_awaited()
        self.assertIsNotNone(self.settings_updated)
        self.assertIsNone(self.entry.runtime_data.telegram_bot)
        self.assertFalse(self.entry.runtime_data.telegram_channels)
        api.BotPoller.start.assert_not_called()
        self.assertFalse(telegram.all_reviews(self.hass))
        self.assertIsNone(telegram.get_reviews(self.hass, account="blue"))
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose()
        self.execute.assert_not_awaited()
        self.assertEqual(await self.store.async_load(), saved)

        await self.reload()
        self.assertIsNone(await self.store.async_load())
        self.update_entry(self.entry, options=connected)
        await self.flush_updates()
        key = await self.propose()
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def test_owner_index_repair_io_failures_block_writes_until_reload(self):
        key = await self.propose()
        index = self.stores["owners"]
        for method, failure in (("async_save", OSError), ("async_load", [None, OSError])):
            with self.subTest(method=method):
                await index.async_remove()
                with (
                    patch.object(index, method, side_effect=failure),
                    self.assertLogs(telegram.__name__, level="WARNING"),
                ):
                    await self.reload()
                runtime = self.hass.data[telegram._SERVICE]
                self.assertEqual(runtime.unreadable_books, {"storage_index"})
                self.assertFalse(runtime.books)
                self.assertFalse(telegram.all_reviews(self.hass))
                with self.assertRaisesRegex(Problem, "no_access"):
                    await self.propose()
        await self.reload()
        self.assertIn(key, self.reviews._book.pending)

    async def test_rapid_binding_changes_during_reload_use_last_snapshot(self):
        await self.propose()
        old = self.callback(self.buttons()["Approve"])
        stale = self.hass.data[telegram._SERVICE].receive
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
        self.assertFalse(telegram.all_reviews(self.hass))
        self.assertIsNone(self.store.data)

    async def test_in_place_navigation_fallback_and_fresh_proposals(self):
        await self.assert_menu()
        menu = self.mid
        await self.tap("Pending requests")
        await self.tap("Secretary")
        self.assertEqual(self.mid, menu)
        self.assertEqual([method for method, _ in self.calls], [
            "sendMessage", "answerCallbackQuery", "editMessageText",
            "answerCallbackQuery", "editMessageText",
        ])
        key = await self.propose()
        self.assertEqual(self.mid, menu + 1)
        self.assertEqual(self.calls[-1][0], "sendMessage")
        old = self.callback(self.buttons()["Approve"])
        await self.tap("Decide later")
        self.assertEqual(self.mid, menu + 1)
        view = self.actions()[VIEW + key]
        with patch.object(api, "async_edit_message_text", return_value=None) as edit:
            await self.emit(self.callback(view))
            self.assertEqual(edit.await_args.args[3], menu + 1)
        self.assertEqual(self.mid, menu + 2)
        self.assertEqual(self.calls[-1][0], "sendMessage")
        # Presses on the message that could not be edited do not add more messages.
        await self.assert_used(self.callback(view, menu + 1))
        await self.assert_used(old)
        self.assertEqual(self.mid, menu + 2)
        self.execute.assert_not_awaited()
        await self.tap("Approve")
        self.assertEqual(self.execute.await_count, 1)
        self.assertEqual(self.calls[-1][0], "editMessageText")
        self.assertEqual(self.calls[-1][1]["message_id"], menu + 2)
        await self.assert_menu()

    async def test_old_card_that_cannot_be_edited_is_replaced_once(self):
        await self.propose()
        mid, old = self.mid, self.callback(self.buttons()["Approve"])
        await self.reload()
        with patch.object(api, "async_edit_message_text", return_value=None):
            await self.emit(old)
            self.assertEqual((self.mid, len(self.sent)), (mid + 1, 2))
            await self.assert_used(old)
        self.assertEqual(len(self.sent), 2)
        self.execute.assert_not_awaited()
        await self.tap("Approve")
        self.execute.assert_awaited_once()

    async def test_card_left_behind_by_a_menu_button_still_works(self):
        await self.propose()
        approve = self.callback(self.buttons()["Approve"])
        pending = self.callback(self.buttons()["Pending requests"])
        with patch.object(api, "async_edit_message_text", return_value=None):
            await self.emit(pending)
            await self.assert_used(pending)
            await self.emit(approve)
        self.execute.assert_not_awaited()
        await self.tap("Approve")
        self.execute.assert_awaited_once()

    async def test_card_left_behind_still_works_after_the_request_is_opened_elsewhere(self):
        key = await self.propose()
        approve = self.callback(self.buttons()["Approve"])
        with patch.object(api, "async_edit_message_text", return_value=None):
            await self.tap("Pending requests")
        await self.emit(self.message(COMMAND))
        await self.reviews._show(self.reviews._book.pending[key])
        await self.emit(approve)
        self.execute.assert_not_awaited()
        self.assertIn(self.reviews._channel.menu.label("telegram_outdated"), self.text)
        self.assertIn("Approve", self.buttons())

    async def test_old_buttons_keep_the_warning_that_a_refresh_delivered(self):
        key = await self.propose()
        decide = self.callback(self.buttons()["Approve"])
        await self.emit(self.message(COMMAND))
        await self.tap("Pending requests")
        listed = self.callback(next(
            token for label, token in self.buttons().items() if label.startswith("1. ")
        ))
        card, menu = decide["callback_query"]["message"]["message_id"], self.mid
        self.assertNotEqual(card, menu)
        await self.reload()
        request = self.reviews._book.pending[key]
        label = self.reviews._channel.menu.label
        warning = self.reviews._channel.menu.back(label("too_long"))

        async def with_controls(*args, **kwargs):
            await self.reviews._send_card(request, None, warning, ("reject", "defer"))
            return False

        async def in_list(*args, **kwargs):
            await self.reviews._pending("too_long")
            return False

        for button, mid, show in ((decide, card, with_controls), (listed, menu, in_list)):
            with patch.object(self.reviews, "_show", show):
                await self.emit(button)
            self.assertEqual(self.calls[-1][1]["message_id"], mid)
            self.assertIn(label("too_long"), self.sent[mid]["text"])
            self.assertNotIn(label("telegram_decided"), self.sent[mid]["text"])
        self.assertIn("Reject", self.buttons(card))

    async def test_uncertain_card_that_was_not_redrawn_recovers_from_its_old_button(self):
        self.execute.side_effect = TimeoutError
        await self.propose()
        approve = self.callback(self.buttons()["Approve"])
        with (
            patch.object(api, "async_edit_message_text", return_value=None),
            patch.object(api, "async_send_message", return_value=None),
        ):
            await self.emit(approve)
        await self.emit(approve)
        self.execute.assert_awaited_once()
        self.assertIn("Check result", self.buttons())

    async def test_second_edit_tap_keeps_the_open_prompt(self):
        key = await self.propose()
        edit = self.callback(self.buttons()["Edit content"])
        await self.emit(edit)
        prompt = self.mid
        await self.assert_used(edit)
        await self.emit(self.reply(prompt, "Revised text"))
        self.assertEqual(self.reviews._book.pending[key].proposal.content, "Revised text")
        self.assertIn("Approve", self.buttons())

    async def test_outdated_notice_never_costs_a_long_card_its_buttons(self):
        key = await self.propose()
        old = self.callback(self.buttons()["Approve"])
        await self.reload()
        menu = self.reviews._channel.menu
        request = self.reviews._book.pending[key]
        notice = menu.label("telegram_outdated")
        plain = len(menu.detail(request).text.encode("utf-16-le")) // 2
        with patch("custom_components.secretary.telegram_ui.MESSAGE_LIMIT", plain + len(notice)):
            await self.emit(old)
        self.assertNotIn(notice, self.text)
        self.assertIn("Approve", self.buttons())
        # An edit error must keep its explanation instead of the card.
        reason = menu.label("edit_bad_time")
        with patch("custom_components.secretary.telegram_ui.MESSAGE_LIMIT", plain + len(reason)):
            await self.reviews._edit_error(request, "edit_bad_time")
        self.assertIn(reason, self.text)
        self.assertNotIn("Approve", self.buttons())

    async def test_failed_detail_edit_cannot_fall_back_after_owner_deactivation(self):
        key = await self.propose()
        await self.open_pending()
        menu = self.mid
        view = self.callback(self.actions()[VIEW + key])
        before = self.sent.copy()

        async def deactivate(*args):
            self.owner.is_active = False
            return None

        with (
            patch.object(api, "async_edit_message_text", side_effect=deactivate) as edit,
            patch.object(api, "async_send_message", wraps=api.async_send_message) as send,
        ):
            await self.emit(view)
        edit.assert_awaited_once()
        self.assertEqual(edit.await_args.args[3], menu)
        self.assertIn(self.proposal.title, edit.await_args.args[4])
        send.assert_not_called()
        self.assertEqual(self.sent, before)
        self.assertNotIn(key, self.reviews._cards)

    async def test_restart_redraws_decision_card_and_repeated_press_is_quiet(self):
        key = await self.propose()
        card_mid = self.mid
        old_approve = self.buttons()["Approve"]
        self.assertTrue(old_approve.startswith(DECIDE))
        hint, dot, random = old_approve[len(DECIDE):].partition(".")
        self.assertTrue(dot and random)
        self.assertEqual(hint, status_key(key)[:16])
        self.assertNotIn(key, old_approve)
        self.assertLessEqual(len(old_approve.encode()), 64)

        await self.reload()
        before = len(self.calls)
        await self.emit(self.callback(old_approve, card_mid))
        self.execute.assert_not_awaited()
        self.assertFalse(self.writes)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.mid, card_mid)
        self.assertEqual(
            [method for method, _ in self.calls[before:]],
            ["answerCallbackQuery", "editMessageText"],
        )
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn(
            "These buttons were out of date. Check the card and choose again.",
            self.text,
        )
        self.assertIn("Planning", self.text)
        current_approve = self.buttons()["Approve"]
        self.assertNotEqual(current_approve, old_approve)
        self.assertEqual(self.reviews._cards[key].message_id, card_mid)

        before_calls = len(self.calls)
        await self.emit(self.callback(old_approve, card_mid))
        self.assertEqual(self.calls[before_calls:], [("answerCallbackQuery", {
            "callback_query_id": self.answered[-1]["callback_query_id"],
            "text": "This button has already been used", "show_alert": False,
        })])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.execute.await_count, 0)
        await self.tap("Approve")
        self.assertEqual(self.execute.await_count, 1)

    async def test_restart_old_button_shows_uncertain_check_card(self):
        self.execute.side_effect = TimeoutError
        key = await self.propose()
        old = self.buttons()["Approve"]
        mid = self.mid
        await self.tap("Approve")
        self.assertIn(key, self.reviews._book.pending)
        self.assertTrue(self.reviews._book.pending[key].uncertain)
        await self.reload()
        self.execute.reset_mock()
        before = len(self.sent)
        await self.emit(self.callback(old, mid))
        self.execute.assert_not_awaited()
        self.assertEqual(len(self.sent), before)
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Check result", self.buttons())

    async def test_replaced_card_buttons_redraw_each_message_without_deciding(self):
        key = await self.propose()
        old_mid, old = self.mid, self.buttons()["Approve"]
        await self.open_request(key)
        current_mid = self.mid
        current = self.buttons()["Approve"]
        self.assertNotEqual(current_mid, old_mid)

        await self.emit(self.callback(old, old_mid))
        self.execute.assert_not_awaited()
        self.assertFalse(self.writes)
        self.assertEqual(self.mid, old_mid)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Planning", self.text)
        self.assertNotEqual(self.buttons()["Approve"], old)

        await self.emit(self.callback(current, current_mid))
        self.execute.assert_not_awaited()
        self.assertEqual(self.mid, current_mid)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Planning", self.text)
        self.assertEqual(self.reviews._cards[key].message_id, current_mid)

    async def test_double_tap_during_long_approval_is_quiet_and_decides_once(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def hold(key, proposal):
            started.set()
            await release.wait()
            return await self.write(key, proposal)

        self.execute.side_effect = hold
        key = await self.propose()
        approve, mid = self.buttons()["Approve"], self.mid
        first = asyncio.create_task(self.emit(self.callback(approve, mid)))
        await asyncio.wait_for(started.wait(), 2)
        before = len(self.calls)
        await self.emit(self.callback(approve, mid))
        self.assertFalse(first.done())
        self.assertEqual(self.calls[before:], [("answerCallbackQuery", {
            "callback_query_id": self.answered[-1]["callback_query_id"],
            "text": "This button has already been used", "show_alert": False,
        })])
        self.assertFalse(self.answered[-1]["show_alert"])
        release.set()
        await asyncio.wait_for(first, 2)
        self.execute.assert_awaited_once_with(key, self.proposal)
        self.assertEqual(len(self.writes), 1)

    async def test_decided_and_expired_buttons_alert_without_redrawing(self):
        key = await self.propose()
        old, mid = self.buttons()["Approve"], self.mid
        await self.tap("Reject")
        before = len(self.sent)
        await self.assert_decided_alert(self.callback(old, mid))
        self.assertEqual(len(self.sent), before)
        self.assertEqual(self.execute.await_count, 0)

        with patch.object(review, "_now", return_value=100):
            await self.propose(replace(self.proposal, title="Expiring"))
            expiring, expiring_mid = self.buttons()["Approve"], self.mid
        with patch.object(review, "_now", return_value=100 + LIFETIME):
            before = len(self.sent)
            await self.assert_decided_alert(self.callback(expiring, expiring_mid))
            self.assertEqual(len(self.sent), before)

    async def test_menu_buttons_after_restart_open_sections_and_recheck_access(self):
        menus = []
        for _ in range(3):
            await self.emit(self.message(COMMAND))
            menus.append((self.mid, self.buttons()))
        for mid, buttons in menus:
            for value in buttons.values():
                self.assertLessEqual(len(value.encode()), 64)
        await self.reload()

        first_mid, first = menus[0]
        before = len(self.sent)
        await self.emit(self.callback(first["Agenda"], first_mid))
        self.assertEqual(self.mid, first_mid)
        self.assertEqual(len(self.sent), before)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.browse.assert_awaited_with("agenda", "team")

        second_mid, second = menus[1]
        await self.emit(self.callback(second["Pending requests"], second_mid))
        self.assertEqual(self.mid, second_mid)
        self.assertEqual(len(self.sent), before)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("Pending requests", self.text)

        third_mid, _ = menus[2]
        await self.emit(self.callback(NAV + "abcdefghijkl", third_mid))
        self.assertEqual(self.mid, third_mid)
        self.assertEqual(len(self.sent), before)
        self.assertIn("Choose a section", self.text)
        self.assertFalse(self.answered[-1]["show_alert"])

        await self.emit(self.message(COMMAND))
        revoked_mid = self.mid
        revoked_agenda = self.buttons()["Agenda"]
        await self.reload(accounts={"blue": {
            **self.profile, "features": ["mail", "tasks"],
            "feature_read": {"mail": [], "tasks": []},
        }})
        calls = self.browse.await_count
        await self.emit(self.callback(revoked_agenda, revoked_mid))
        self.assertEqual(self.mid, revoked_mid)
        self.assertIn("Choose a section", self.text)
        self.assertNotIn("Agenda", self.buttons())
        self.assertEqual(self.browse.await_count, calls)

    async def test_view_button_gone_from_a_live_pending_list_shows_the_notice(self):
        key = await self.propose()
        await self.open_pending()
        list_mid, view = self.mid, self.actions()[VIEW + key]
        request = self.reviews._book.pending[key]
        registration = self.reviews._channel.registration("blue", "calendars")
        await self.reviews.withdraw(self.proposer.id, request, registration)
        self.assertNotIn(key, self.reviews._book.pending)
        before = len(self.sent)
        await self.emit(self.callback(view, list_mid))
        self.assertEqual(self.mid, list_mid)
        self.assertEqual(len(self.sent), before)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("This request was already decided or has expired", self.text)

    async def test_page_retired_elsewhere_opens_home_in_place(self):
        await self.reload(accounts={"blue": {**self.profile, "calendars": ["team", "other"]}})
        await self.emit(self.message(COMMAND))
        await self.tap("Invitations")
        page_mid = self.mid
        page = self.buttons()["blue · Calendar 2"]
        self.assertTrue(page.startswith(PAGE))
        self.assertLessEqual(len(page.encode()), 64)
        await self.emit(self.message(COMMAND))
        self.assertNotEqual(self.mid, page_mid)
        before = len(self.sent)
        await self.emit(self.callback(page, page_mid))
        self.assertEqual(self.mid, page_mid)
        self.assertEqual(len(self.sent), before)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("Choose a section", self.text)
        self.assertIn("Pending requests", self.buttons())

    async def test_start_help_and_unsupported_messages_answer_once(self):
        await self.emit(self.message("/start"))
        self.assertTrue(self.text.startswith("<b>🗓 Secretary</b>\n"))
        self.assertIn("Pending requests", self.buttons())
        await self.emit(self.message("/help@test_bot"))
        self.assertTrue(self.text.startswith("<b>🗓 Secretary</b>\n"))
        before = len(self.calls)
        await self.emit(self.message("/help extra"))
        self.assertEqual(len(self.calls), before)

        def photo(message_id, caption="private words", group="album-1"):
            return {"message": {
                "chat": {"id": self.chat, "type": "private"},
                "from": {"id": self.chat}, "message_id": message_id,
                "date": 1800000000, "video": {"file_id": "private"},
                "caption": caption, "media_group_id": group,
            }}

        fake = NS(chat=NS(enabled=lambda _: True))
        with (
            patch.object(self.reviews, "_watch_runner", return_value=fake),
            patch.object(type(self.entry.runtime_data), "watch_enabled", return_value=True),
        ):
            before = len(self.sent)
            await self.emit(photo(50))
            await self.emit(photo(51))
            self.assertEqual(len(self.sent), before + 1)
            self.assertEqual(self.text, self.reviews._channel.menu.label("telegram_unsupported"))
            self.assertEqual(self.buttons(), {})
            self.assertNotIn("private", json.dumps(self.sent[self.mid]))
            pinned = {"message": {
                "chat": {"id": self.chat, "type": "private"},
                "from": {"id": self.chat}, "message_id": 52,
                "date": 1800000000, "pinned_message": {"message_id": 1},
            }}
            before = len(self.sent)
            await self.emit(pinned)
            self.assertEqual(len(self.sent), before)
            with patch.object(
                self.reviews._watch_runner.return_value.chat, "enabled", return_value=False,
            ):
                await self.emit(photo(53, group="album-2"))
            self.assertEqual(len(self.sent), before)
            other = photo(54, group="album-3")
            other["message"]["chat"]["id"] = other["message"]["from"]["id"] = self.other
            await self.emit(other)
            self.assertEqual(len(self.sent), before)

    async def test_live_replaced_registration_redraws_card_without_deciding(self):
        key = await self.propose()
        mid, approve = self.mid, self.buttons()["Approve"]
        self.unregister["calendars"]()
        self.register(self.profile, self.handler)
        before = len(self.sent)
        await self.tap("Approve")
        self.execute.assert_not_awaited()
        self.assertEqual(self.mid, mid)
        self.assertEqual(len(self.sent), before)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Approve", self.buttons())
        self.assertNotEqual(self.buttons()["Approve"], approve)

    async def test_changed_access_blocks_an_old_decision_button(self):
        key = await self.propose()
        mid, approve = self.mid, self.buttons()["Approve"]
        await self.reload(accounts={"blue": {
            **self.profile, "feature_read": {"calendars": []},
            "feature_propose": {"calendars": []},
        }})
        before = len(self.sent)
        await self.emit(self.callback(approve, mid))
        self.assertFalse(self.writes)
        self.execute.assert_not_awaited()
        self.assertEqual(len(self.sent), before)
        self.assertEqual(self.answered[-1]["text"], "This request was already decided or has expired")
        self.assertTrue(self.answered[-1]["show_alert"])

    async def test_view_buttons_after_restart_show_the_request_or_the_notice(self):
        key = await self.propose()
        await self.open_pending()
        mid, view = self.mid, self.actions()[VIEW + key]
        await self.reload()
        before = len(self.sent)
        await self.emit(self.callback(view, mid))
        self.assertEqual(self.mid, mid)
        self.assertEqual(len(self.sent), before)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("Approve", self.buttons())

        second = await self.propose(replace(self.proposal, title="Withdrawn"))
        await self.open_pending()
        gone_mid, gone = self.mid, self.actions()[VIEW + second]
        request = self.reviews._book.pending[second]
        registration = self.reviews._channel.registration("blue", "calendars")
        await self.reviews.withdraw(self.proposer.id, request, registration)
        await self.reload()
        before = len(self.sent)
        await self.emit(self.callback(gone, gone_mid))
        self.assertEqual(self.mid, gone_mid)
        self.assertEqual(len(self.sent), before)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("This request was already decided or has expired", self.text)

    async def test_all_callback_data_fits_sixty_four_bytes(self):
        await self.reload(accounts={"blue": {**self.profile, "calendars": ["team", "other"]}})
        key = await self.propose()
        await self.open_pending()
        await self.emit(self.callback(self.actions()[VIEW + key]))
        await self.assert_menu()
        await self.tap("Agenda")
        self.assertGreater(len(self.sent), 2)
        for mid, screen in self.sent.items():
            for row in screen["reply_markup"].get("inline_keyboard", []):
                for button in row:
                    data = button["callback_data"]
                    self.assertLessEqual(len(data.encode("utf-8")), 64, (mid, data))
                    self.assertNotIn(key, data)

    async def assert_stale_alert(self, update, *, text=None):
        if text is None:
            text = self.entry.runtime_data.message("telegram_stale", self.hass.config.language)
        before = len(self.calls)
        await self.emit(update)
        self.assertEqual(self.calls[before:], [("answerCallbackQuery", {
            "callback_query_id": update["callback_query"]["id"],
            "text": text, "show_alert": True,
        })])

    async def assert_decided_alert(self, update):
        before = len(self.calls)
        await self.emit(update)
        self.assertEqual(self.calls[before:], [("answerCallbackQuery", {
            "callback_query_id": update["callback_query"]["id"],
            "text": self.entry.runtime_data.message("telegram_decided", self.hass.config.language),
            "show_alert": True,
        })])

    async def assert_card_redrawn(self, update, *buttons):
        before, sent = len(self.calls), len(self.sent)
        await self.emit(update)
        self.assertEqual(
            [method for method, _ in self.calls[before:]], ["answerCallbackQuery", "editMessageText"],
        )
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertEqual(len(self.sent), sent)
        self.assertEqual(self.mid, update["callback_query"]["message"]["message_id"])
        self.assertIn(
            self.entry.runtime_data.message("telegram_outdated", self.hass.config.language), self.text,
        )
        for button in buttons:
            self.assertIn(button, self.buttons())

    async def assert_used(self, update):
        before = len(self.calls)
        await self.emit(update)
        self.assertEqual(self.calls[before:], [("answerCallbackQuery", {
            "callback_query_id": update["callback_query"]["id"],
            "text": self.entry.runtime_data.message("telegram_used", self.hass.config.language),
            "show_alert": False,
        })])

    async def assert_fast_stale_alerts(self, deliver, *taps):
        poller = self.hass.data[telegram._SERVICE].poller
        before = len(self.calls)
        with patch.object(poller, "dispatch", wraps=poller.dispatch) as dispatch:
            await deliver(*taps)
            await asyncio.wait_for(poller.async_finish_stale_checks(), 2)
        dispatch.assert_not_awaited()
        self.assertCountEqual(self.calls[before:], [
            ("answerCallbackQuery", {
                "callback_query_id": tap["callback_query"]["id"],
                "text": "Menu expired — send /secretary", "show_alert": True,
            })
            for tap in taps
        ])

    async def test_repeated_view_does_not_invalidate_new_approval_buttons(self):
        key = await self.propose()
        await self.tap("Decide later")
        mid = self.mid
        view = self.buttons()["1. create invitation"]
        await self.emit(self.callback(view, mid))
        self.assertEqual(self.mid, mid)
        approve = self.callback(self.buttons()["Approve"], mid)
        await self.assert_used(self.callback(view, mid))
        self.execute.assert_not_awaited()
        await self.emit(approve)
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def test_returning_to_pending_on_the_same_message_never_revives_old_buttons(self):
        key = await self.propose()
        await self.open_pending()
        mid = self.mid
        first_view = self.buttons()["1. create invitation"]
        first_home = self.buttons()["Secretary"]
        self.assertTrue(first_view.startswith(NAV))
        self.assertLessEqual(len(first_view.encode()), 64)
        self.assertNotIn(key, first_view)
        await self.emit(self.callback(first_view, mid))
        self.assertEqual(self.mid, mid)
        self.assertIn("Approve", self.buttons())
        await self.tap("Pending requests")
        self.assertEqual(self.mid, mid)
        second_view = self.buttons()["1. create invitation"]
        self.assertNotEqual(second_view, first_view)
        self.assertNotEqual(self.buttons()["Secretary"], first_home)

        for stale in (first_view, first_home, VIEW + key, COMMAND):
            await self.assert_used(self.callback(stale, mid))
        self.assertNotIn("Approve", self.buttons())
        self.assertEqual(self.buttons()["1. create invitation"], second_view)
        await self.emit(self.callback(second_view, mid))
        self.assertEqual(self.mid, mid)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("Approve", self.buttons())
        self.execute.assert_not_awaited()

    async def test_reload_expires_the_entire_menu_including_retained_request_links(self):
        key = await self.propose()
        await self.assert_menu()
        callbacks = [
            self.callback(self.buttons()[label])
            for label in ("Pending requests", "Recent decisions", "Agenda")
        ]
        await self.tap("Pending requests")
        callbacks.append(self.callback(self.buttons()["Secretary"]))
        callbacks.append(self.callback(self.buttons()["1. create invitation"]))

        await self.reload(language="ru")
        self.assertIn(key, self.reviews._book.pending)
        before = len(self.calls)
        for update in callbacks:
            await self.emit(update)
        answers = [
            data for method, data in self.calls[before:] if method == "answerCallbackQuery"
        ]
        self.assertEqual(len(answers), len(callbacks))
        self.assertTrue(all(not row["show_alert"] for row in answers))
        self.assertEqual(self.mid, 2)
        self.assertIn("Ожидают решения", self.text)
        self.browse.assert_not_awaited()
        self.execute.assert_not_awaited()
        await self.open_request(key)
        self.assertIn("Подтвердить", self.buttons())

    async def test_stale_alert_bypasses_busy_chat_and_review_lock(self):
        await self.reload(accounts={"blue": {**self.profile, "calendars": ["team", "other"]}})
        key = await self.propose()
        card_mid = self.mid
        approve = self.callback(self.buttons()["Approve"], card_mid)
        await self.open_request(key)
        await self.assert_menu()
        await self.tap("Invitations")
        page_mid = self.mid
        next_page = self.callback(self.buttons()["blue · Calendar 2"], page_mid)
        await self.assert_menu()
        old = self.buttons()["Pending requests"]
        await self.tap("Pending requests")
        await self.tap("Secretary")
        menu_mid = self.mid
        stale = self.callback(old, menu_mid)
        sent = len(self.sent)
        poller = self.hass.data[telegram._SERVICE].poller
        async with self.blocked_agenda() as deliver:
            before = len(self.calls)
            await deliver(self.message(COMMAND), self.callback(old, user_id=self.other))
            await deliver(stale)
            await asyncio.wait_for(poller.async_finish_stale_checks(), 2)
            self.assertEqual(self.calls[before:], [("answerCallbackQuery", {
                "callback_query_id": stale["callback_query"]["id"],
                "text": "This button has already been used", "show_alert": False,
            })])
            before = len(self.calls)
            await deliver(approve, next_page)
            self.assertEqual(self.calls[before:], [])
            self.assertTrue(self.reviews._lock.locked())
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        self.assertEqual(len(self.sent), sent + 1)
        self.assertEqual(poller._pending, 0)
        self.execute.assert_not_awaited()
        self.assertFalse(self.writes)

    async def test_busy_chat_answers_stale_pending_links_but_keeps_uncertain_checks(self):
        clock = self.enterContext(patch.object(review, "_now", return_value=100))
        rejected = await self.propose()
        expiring = await self.propose(replace(self.proposal, title="Expiring"))
        uncertain = await self.propose(replace(self.proposal, title="Uncertain"))
        self.execute.side_effect = TimeoutError
        await self.tap("Approve")

        await self.open_pending()
        first = self.callback(self.actions()[VIEW + rejected])
        await self.open_pending()
        removed = self.callback(self.actions()[VIEW + rejected])
        await self.open_pending()
        expired = self.callback(self.actions()[VIEW + expiring])
        await self.open_pending()
        check = self.callback(self.actions()[VIEW + uncertain])
        await self.emit(first)
        await self.tap("Reject")
        self.assertNotIn(rejected, self.reviews._book.pending)

        await self.assert_menu()
        mail = self.callback(self.actions()[PREFIX + "mail"])
        accounts = self.entry.runtime_data.accounts
        poller = self.hass.data[telegram._SERVICE].poller
        async with self.blocked_agenda() as deliver:
            # Expiry cannot prune the second request while Agenda holds the lock.
            clock.return_value += LIFETIME
            self.assertIn(expiring, self.reviews._book.pending)
            before = len(self.calls)
            with patch.dict(accounts, blue=replace(accounts["blue"], features=("calendars",))):
                await deliver(removed, expired, mail, check)
                await asyncio.wait_for(poller.async_finish_stale_checks(), 2)
            self.assertTrue(self.reviews._lock.locked())
            self.assertEqual(self.calls[before:], [])
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        answers = [row for row in self.answered if row["callback_query_id"] == check["callback_query"]["id"]]
        self.assertEqual(len(answers), 1)
        self.assertFalse(answers[0]["show_alert"])
        self.assertIn("Check result", self.buttons())
        self.assertEqual(list(self.reviews._book.pending), [uncertain])

    async def test_expired_approval_bypasses_busy_chat_and_failing_store(self):
        clock = self.enterContext(patch.object(review, "_now", return_value=100))
        key = await self.propose()
        approve, mid = self.buttons()["Approve"], self.mid
        await self.assert_menu()
        poller = self.hass.data[telegram._SERVICE].poller
        async with self.blocked_agenda() as deliver:
            clock.return_value = self.reviews._book.pending[key].expires + 1
            self.store.drop = True
            tap = self.callback(approve, mid)
            before = len(self.calls)
            await deliver(tap)
            await asyncio.wait_for(poller.async_finish_stale_checks(), 2)
            self.assertEqual(self.calls[before:], [("answerCallbackQuery", {
                "callback_query_id": tap["callback_query"]["id"],
                "text": self.entry.runtime_data.message("telegram_decided", "en"),
                "show_alert": True,
            })])
            self.hass.config.language = "ru"
            await self.assert_decided_alert(self.callback(approve, mid))
            self.assertTrue(self.reviews._lock.locked())
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        self.assertIn(key, self.reviews._book.pending)
        self.assertFalse(self.reviews._channel.closed)
        self.execute.assert_not_awaited()

    async def test_replaced_card_registration_bypasses_busy_chat_and_failed_expiry(self):
        clock = self.enterContext(patch.object(review, "_now", return_value=100))
        expired = await self.propose(replace(self.proposal, title="Expiring"))
        clock.return_value += 1
        current = await self.propose()
        approve, mid = self.buttons()["Approve"], self.mid
        await self.assert_menu()
        poller = self.hass.data[telegram._SERVICE].poller
        async with self.blocked_agenda() as deliver:
            tap = self.callback(approve, mid)
            self.assertFalse(self.reviews.is_known_stale(api.parse_update(tap)))
            self.unregister["calendars"]()
            self.register(self.profile, self.handler)
            clock.return_value = self.reviews._book.pending[expired].expires
            self.assertGreater(self.reviews._book.pending[current].expires, clock.return_value)
            self.store.drop = True
            before = len(self.calls)
            await deliver(tap)
            await asyncio.wait_for(poller.async_finish_stale_checks(), 2)
            self.assertEqual(self.calls[before:], [])
            self.assertTrue(self.reviews._lock.locked())
        await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        self.assertEqual(self.answered[-1]["text"], self.entry.runtime_data.message(
            "telegram_stale", "en",
        ))
        self.assertTrue(self.answered[-1]["show_alert"])
        self.assertNotIn(expired, self.reviews._book.pending)
        self.assertIn(current, self.reviews._book.pending)
        self.assertTrue(self.reviews._channel.closed)
        self.execute.assert_not_awaited()

    async def test_replaced_page_or_target_registration_bypasses_failed_expiry(self):
        green = {**self.profile, "binding": uuid4().hex, "identity": "google:" + uuid4().hex}
        unregister_green = self.register(green, self.handler, "green")
        clock = self.enterContext(patch.object(review, "_now", return_value=100))
        for account, profile, release in (
            ("blue", self.profile, self.unregister["calendars"]),
            ("green", green, unregister_green),
        ):
            with self.subTest(account=account):
                await self.reload(accounts={"blue": self.profile, "green": green})
                deliver = await self.start_polling()
                clock.return_value = 100
                expired = await self.propose()
                await self.assert_menu()
                before_browse = self.browse.await_count
                await self.tap("Agenda")
                self.assertEqual(self.browse.await_count, before_browse + 1)
                next_page = self.buttons()["green · Calendar 1"]
                with patch.object(self.store, "drop", True):
                    async with self.reviews._lock:
                        tap = self.callback(next_page)
                        waiting = asyncio.create_task(self.assert_stale_alert(tap))
                        await asyncio.sleep(0)  # The live button is waiting for the review lock.
                        self.assertFalse(waiting.done())
                        release()
                        self.register(profile, self.handler, account)
                        clock.return_value += LIFETIME
                    await asyncio.wait_for(waiting, 2)
                    await self.assert_fast_stale_alerts(deliver, self.callback(next_page))
                    await self.assert_stale_alert(self.callback(next_page))
                self.assertNotIn(expired, self.reviews._book.pending)
                self.assertTrue(self.reviews._channel.closed)
                self.assertEqual(self.browse.await_count, before_browse + 1)
                self.execute.assert_not_awaited()
                self.store.drop = False

    async def test_approval_and_view_expire_while_waiting_for_review_lock(self):
        clock = self.enterContext(patch.object(review, "_now", return_value=100))
        key = await self.propose()
        approve = self.callback(self.buttons()["Approve"])
        await self.open_pending()
        taps = (approve, self.callback(self.actions()[VIEW + key]))
        self.store.drop = True
        before = len(self.calls)
        async with self.reviews._lock:
            waiting = [asyncio.create_task(self.emit(tap)) for tap in taps]
            await asyncio.sleep(0)  # Both callbacks reach the lock with live tokens.
            self.assertTrue(all(not task.done() for task in waiting))
            clock.return_value = self.reviews._book.pending[key].expires
        await asyncio.wait_for(asyncio.gather(*waiting), 2)
        self.assertCountEqual(self.calls[before:], [
            ("answerCallbackQuery", {
                "callback_query_id": tap["callback_query"]["id"],
                "text": "Menu expired — send /secretary", "show_alert": True,
            })
            for tap in taps
        ])
        self.assertNotIn(key, self.reviews._book.pending)
        self.assertTrue(self.reviews._channel.closed)
        self.execute.assert_not_awaited()

    async def test_uncertain_card_can_check_result_past_expiry(self):
        key = await self.propose()
        self.execute.side_effect = TimeoutError
        await self.tap("Approve")
        check = self.callback(self.buttons()["Check result"])
        expires = self.reviews._book.pending[key].expires
        with patch.object(review, "_now", return_value=expires + 1):
            self.assertFalse(self.reviews.is_known_stale(api.parse_update(check)))
            await self.emit(check)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.check.assert_awaited_once_with(key, self.proposal)
        self.execute.assert_awaited_once()

    async def test_card_and_page_buttons_wait_for_delivery_before_stale_checks(self):
        await self.reload(accounts={"blue": {**self.profile, "calendars": ["team", "other"]}})
        stale = {}

        async def post(hass, token, method, data):
            result = await self.post(hass, token, method, data)
            if method in ("sendMessage", "editMessageText"):
                for label in ("Approve", "blue · Calendar 2"):
                    if value := self.buttons().get(label):
                        tap = api.parse_update(self.callback(value))
                        stale[label] = self.reviews.is_known_stale(tap)
            return result

        with patch.object(api, "_post", post):
            await self.propose()
            await self.assert_menu()
            await self.tap("Agenda")
        self.assertEqual(stale, {"Approve": False, "blue · Calendar 2": False})

    async def test_tap_before_send_returns_waits_for_the_new_screen(self):
        published, finish = asyncio.Event(), asyncio.Event()

        async def post(hass, token, method, data):
            result = await self.post(hass, token, method, data)
            if method == "sendMessage":
                published.set()
                await finish.wait()
            return result

        deliver = await self.start_polling()
        poller = self.hass.data[telegram._SERVICE].poller
        with patch.object(api, "_post", post):
            try:
                await deliver(self.message(COMMAND))
                await asyncio.wait_for(published.wait(), 2)
                tap = self.callback(self.buttons()["Pending requests"])
                self.assertFalse(self.reviews.is_known_stale(api.parse_update(tap)))
                await deliver(tap)
                self.assertFalse(self.answered)
            finally:
                finish.set()
            await asyncio.wait_for(asyncio.gather(*poller._workers), 2)
        self.assertFalse(self.reviews._inflight)
        self.assertEqual(len(self.answered), 1)
        self.assertFalse(self.answered[0]["show_alert"])
        self.assertEqual(self.calls[-1][0], "editMessageText")

    async def test_stale_decision_view_page_and_unknown_buttons_are_localized(self):
        key = await self.propose()
        mid = self.mid
        old = self.callback(self.buttons()["Approve"], mid)
        await self.tap("Pending requests")
        await self.assert_used(old)
        view = self.buttons()["1. create invitation"]
        await self.emit(self.callback(view, mid))
        self.assertIn("Approve", self.buttons())
        await self.tap("Reject")
        self.hass.config.language = "ru"
        await self.assert_decided_alert(old)
        await self.assert_used(self.callback(view, mid))
        await self.assert_used(self.callback(VIEW + key, mid))
        await self.emit(self.callback(PAGE + uuid4().hex, mid))
        self.assertEqual(self.answered[-1]["text"], "Секретарь")
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("Выберите раздел", self.text)
        await self.assert_used(self.callback(PREFIX + "pending", mid))
        await self.assert_used(self.callback(PREFIX + "unknown", mid))
        self.execute.assert_not_awaited()

    async def test_unchanged_destination_preserves_nonce_history_and_queue(self):
        await self.propose(replace(self.proposal, title="History"))
        await self.tap("Reject")
        key = await self.propose()
        saved = await self.store.async_load()
        settings = self.entry.runtime_data
        bot_id = settings.telegram_bot.bot_id
        channel = telegram_channel_options(settings, self.owner.id, bot_id, self.chat, "New label")
        self.assertEqual(channel["nonce"], self.channel["nonce"])
        with patch.object(self.store, "async_save", wraps=self.store.async_save) as write:
            await self.reload(telegram_channels={self.owner.id: channel})
            write.assert_not_awaited()
        self.assertEqual(self.store.data, saved)
        self.assertEqual(self.reviews._book.history[0].status, "rejected")
        await self.open_request(key)
        for bot, chat in ((bot_id + 1, self.chat), (bot_id, self.other)):
            changed = telegram_channel_options(settings, self.owner.id, bot, chat)
            self.assertNotEqual(changed["nonce"], channel["nonce"])
        with self.assertRaisesRegex(Problem, "duplicate_chat"):
            telegram_channel_options(settings, self.proposer.id, bot_id, self.chat)
        await self.reload(telegram_channels={
            self.owner.id: channel, **channels(self.proposer.id, self.chat),
        })
        self.assertFalse(telegram.all_reviews(self.hass))
        before = len(self.calls)
        await self.emit(self.message(COMMAND))
        self.assertEqual(len(self.calls), before)

    async def test_exact_private_delivery_and_one_durable_write(self):
        key = await self.propose()
        self.assertFalse(self.writes)
        self.assertEqual(self.mid, 1)
        name, data = self.calls[0]
        self.assertEqual(name, "sendMessage")
        self.assertEqual(data["chat_id"], self.chat)
        self.assertNotEqual(data["chat_id"], self.other)
        self.assertEqual(data["parse_mode"], "HTML")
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
        await self.assert_menu()
        await self.tap("Recent decisions")
        self.assertIn("Completed", self.text)
        self.assertEqual(len(self.writes), 1)

    async def test_forged_and_mismatched_callbacks_have_zero_writes(self):
        await self.propose()
        data = self.buttons()["Approve"]
        mid = self.mid
        missing = self.callback(data)
        del missing["callback_query"]["id"]
        for event in (
            self.callback(data, kind="group"), self.callback(data, kind="channel"), missing,
            self.callback(data, user_id=self.other), callback(self.other, data, mid),
            callback(-self.chat, data, mid), callback(True, data, mid),
            self.callback(data, mid=False), self.message(data),
        ):
            await self.emit(event)
        self.assertEqual(len(self.calls), 1)
        await self.emit(self.callback(data, mid=mid + 1))
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertIn("These buttons were out of date", self.text)
        await self.emit(self.callback(DECIDE + uuid4().hex))
        self.assertEqual(len(self.answered), 2)
        self.assertTrue(all(not row["show_alert"] for row in self.answered))
        self.assertEqual(self.execute.await_count, 0)
        self.assertIn("Approve", self.buttons())
        self.owner.is_active = False
        await self.tap("Approve")
        self.assertEqual(len(self.answered), 2)
        self.assertFalse(self.writes)
        self.owner.is_active = True
        self.proposer.is_active = False
        await self.tap("Approve")
        self.assertEqual(self.execute.await_count, 0)
        self.assertFalse(self.writes)

    async def test_defer_restart_new_message_and_reject(self):
        key = await self.propose()
        mid = self.mid
        old = self.callback(self.buttons()["Approve"], mid)
        await self.tap("Decide later")
        self.assertIn("Pending requests", self.text)
        view = self.callback(self.actions()[VIEW + key], mid)
        await self.assert_used(old)
        await self.emit(view)
        self.assertIn("Approve", self.buttons())
        second = self.callback(self.buttons()["Approve"], mid)
        await self.reload()
        await self.emit(second)
        self.assertEqual(self.mid, mid)
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Approve", self.buttons())
        await self.assert_used(view)
        await self.open_request(key)
        self.assertNotEqual(self.buttons()["Approve"], second["callback_query"]["data"])
        third = self.callback(self.buttons()["Approve"])
        await self.open_request(key)
        await self.emit(third)
        self.assertFalse(self.answered[-1]["show_alert"])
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
            await self.assert_decided_alert(approve)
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
        old_mid = self.mid
        original = self.callback(self.buttons()["Approve"], old_mid)
        await self.tap("Edit content")
        prompt = self.mid
        content = "Revised <description>\nSecond line"
        await self.emit(self.reply(prompt, content))
        self.assertIn("Revised &lt;description&gt;", self.text)
        self.assertIn("Second line", self.text)
        edited_mid = self.mid
        edited = self.callback(self.buttons()["Approve"], edited_mid)
        await self.emit(self.reply(prompt, "overwritten"))
        await self.emit(original)
        self.assertEqual(self.mid, old_mid)
        self.assertIn("These buttons were out of date", self.text)
        self.assertIn("Revised &lt;description&gt;", self.text)
        self.execute.assert_not_awaited()
        await self.emit(edited)
        self.assertEqual(self.mid, edited_mid)
        self.assertIn("These buttons were out of date", self.text)
        self.execute.assert_not_awaited()
        self.refresh.side_effect = lambda p: replace(p, conflicts=("New conflict",))
        await self.tap("Approve")
        self.assertIn("New conflict", self.text)
        self.assertFalse(self.writes)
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
                await self.emit(self.message(COMMAND))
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
                await self.open_pending()
                self.assertNotIn(VIEW + key, self.actions())
                await self.assert_used(self.callback(VIEW + key))
                await self.tap("Secretary")
                await self.tap("Recent decisions")
                self.assertNotIn("old decision", self.text)
                await self.tap("Secretary")
                await self.tap("Agenda")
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
        await self.emit(self.message(COMMAND))
        await self.tap("Agenda")
        self.assertIn("New agenda", self.text)
        self.browse.assert_not_awaited()
        proposal = replace(self.proposal, **new)
        key = await self.propose(proposal)
        self.assertNotIn(profile["adapter"]["private"], str(self.store.data))
        self.assertNotIn(new["identity"], self.text)
        await self.tap("Edit content")
        prompt = self.mid
        await self.emit(self.reply(prompt, "Revised"))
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
            await self.assert_menu()
            for action in (PREFIX + "pending", VIEW + key):
                await self.emit(self.callback(self.actions()[action]))
                self.assertIn('<code>"create"</code>', self.text)
                self.assertNotIn(meeting, self.text)
            await self.tap(reject)
            await self.emit(self.callback(self.actions()[COMMAND]))
            await self.emit(self.callback(self.actions()[PREFIX + "recent"]))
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

    async def test_reusing_handler_invalidates_the_edit_prompt(self):
        key = await self.propose()
        await self.tap("Edit content")
        prompt = self.mid
        self.unregister["calendars"]()
        self.register(self.profile, self.handler)
        await self.emit(self.reply(prompt, "Replaced"))
        self.refresh.assert_awaited_once()
        await self.open_request(key)
        await self.tap("Approve")
        self.execute.assert_awaited_once_with(key, self.proposal)

    async def test_reply_to_ordinary_bot_message_is_silent_with_watch_off(self):
        await self.assert_menu()
        replies = [self.reply(self.mid, "Sample reply to the menu", quote=True)]
        await self.tap("Agenda")
        replies.append(self.reply(self.mid, "Sample reply to Agenda", quote=True))
        await self.propose()
        replies.append(self.reply(self.mid, "Sample reply to an approval card", quote=True))
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                if restarted:
                    await self.reload()
                before = list(self.calls)
                for reply in replies:
                    await self.emit(reply)
                self.assertEqual(self.calls, before)

    async def test_reply_to_quoted_approval_prompt_expires_after_restart_with_watch_off(self):
        await self.propose()
        await self.tap("Edit content")
        self.assertEqual(self.sent[self.mid]["reply_markup"], {"force_reply": True})
        reply = self.reply(self.mid, "Late replacement", quote=True)
        await self.reload()

        await self.emit(reply)
        self.assertEqual(self.text, "That prompt has expired. Open the menu or request again.")
        self.assertEqual(self.store.data["pending"][0]["proposal"]["content"], self.proposal.content)
        self.execute.assert_not_awaited()

    async def test_reply_to_other_authors_quoting_a_prompt_is_silent_with_watch_off(self):
        await self.reload()
        before = list(self.calls)
        for author in ({"id": self.chat, "is_bot": False}, {"id": self.other, "is_bot": True}, None):
            with self.subTest(author=author):
                reply = message(self.chat, "Sample reply", reply_to=1)
                reply["message"]["reply_to_message"].update({
                    "text": "Reply with the task title.", "from": author,
                })
                await self.emit(reply)
                self.assertEqual(self.calls, before)

    async def test_menu_command_sent_as_a_reply_expires_the_edit_prompt(self):
        await self.propose()
        await self.tap("Edit content")
        prompt = self.mid
        self.assertEqual(self.sent[prompt]["reply_markup"], {"force_reply": True})
        await self.emit(self.reply(prompt, COMMAND))
        self.assertIn("Agenda", self.buttons())
        self.assertIn("Recent decisions", self.buttons())
        await self.emit(self.reply(prompt, "Late replacement"))
        self.assertIn("That prompt has expired", self.text)
        self.assertEqual(self.store.data["pending"][0]["proposal"]["content"], self.proposal.content)
        self.execute.assert_not_awaited()

    async def test_forwarded_field_reply_does_not_consume_the_prompt_with_watch_off(self):
        telegram.register_builtin(
            self.hass, "blue", "mail", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        draft = self.mail_proposal()
        key = await self.propose(draft)
        await self.tap("Edit")
        await self.tap("Subject")
        prompt = self.mid
        incoming = self.reply(prompt, "Forwarded subject", quote=True)
        incoming["message"]["forward_origin"] = {"type": "hidden_user", "sender_user_name": "Sample"}
        before = list(self.calls)
        await self.emit(incoming)
        self.assertEqual(self.calls, before)
        self.assertEqual(self.reviews._book.pending[key].proposal, draft)
        await self.emit(self.reply(prompt, "Add that I will be late", quote=True))
        self.assertEqual(self.reviews._book.pending[key].proposal.title, "Add that I will be late")
        self.execute.assert_not_awaited()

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
        await self.open_pending()
        self.assertNotIn(VIEW + key, self.actions())
        await self.assert_used(self.callback(VIEW + key))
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
        await self.open_pending()
        self.assertNotIn(VIEW + key, self.actions())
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
        await self.open_pending()
        self.assertNotIn(VIEW + key, self.actions())
        await self.assert_used(self.callback(VIEW + key))
        self.assertNotIn("Approve", self.buttons())
        self.assertFalse(self.writes)

    async def test_bot_change_and_disconnect_discard_old_queue_and_callbacks(self):
        await self.propose()
        original = self.callback(self.buttons()["Approve"])
        config = self.entry.options["telegram_bot"]
        await self.reload(telegram_bot={**config, "bot_id": private_chat()})
        self.assertFalse(self.store.data["pending"])
        await self.emit(original)
        await self.propose()
        previous = self.callback(self.buttons()["Approve"])
        await self.reload(telegram_channels=self.selection(self.other))
        self.chat = self.other
        await self.emit(previous)
        await self.open_pending()
        self.assertIn("Nothing here", self.text)
        await self.propose()
        previous_receive = self.hass.data[telegram._SERVICE].receive
        stale = self.callback(self.buttons()["Approve"])
        await self.reload(telegram_channels={})
        self.assertIsNone(self.reviews)
        self.assertIsNone(self.store.data)
        await previous_receive(stale)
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
        previous_receive = self.hass.data[telegram._SERVICE].receive
        await self.stop()
        self.store.drop = True
        self.entry.options = {
            **self.entry.options,
            "telegram_channels": {self.owner.id: {**self.channel, "chat_id": self.other}},
        }
        await self.start()
        self.assertIsNone(self.reviews)
        self.assertFalse(telegram.all_reviews(self.hass))
        await previous_receive(old)
        self.assertEqual(self.mid, 1)
        self.assertTrue(self.store.data["pending"])
        self.store.drop = False
        await self.reload()
        await self.emit(old)
        self.chat = self.other
        await self.open_pending()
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
            self.assertFalse(telegram.all_reviews(self.hass))
        self.assertIsNone(self.store.data)
        self.assertEqual(self.mid, 1)
        self.execute.assert_not_awaited()

    async def test_dropped_removal_and_explicit_nonce_rotation_do_not_revive(self):
        for disconnect in (True, False):
            with self.subTest(disconnect=disconnect):
                key = await self.propose()
                old = self.callback(self.buttons()["Approve"])
                previous_receive = self.hass.data[telegram._SERVICE].receive
                self.store.drop = True
                if disconnect:
                    await self.reload(telegram_channels={})
                await self.reload(telegram_channels=self.selection(self.chat))
                self.assertIsNone(self.reviews)
                self.assertTrue(self.store.data["pending"])
                self.store.drop = False
                await self.reload()
                await previous_receive(old)
                await self.emit(old)
                await self.open_pending()
                self.assertNotIn(VIEW + key, self.actions())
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
        await self.open_pending()
        self.assertIn("Nothing here", self.text)
        self.assertEqual(self.store.data["pending"], [])
        self.assertIn(key, self.store.data["unresolved"])
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose()
        self.check.assert_awaited_once_with(key, self.proposal)
        self.execute.assert_awaited_once()

    async def test_missing_or_mismatched_response_never_arms_buttons(self):
        async def wrong(*args, **kwargs):
            await self.post(*args, **kwargs)
            return {"chat": {"id": self.other}, "message_id": self.mid}

        with patch.object(api, "_post", side_effect=wrong):
            key = await self.propose()
        await self.tap("Approve")
        self.assertFalse(self.writes)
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
        equivalent = at("2026-06-09T09:00:00.000")
        self.assertTrue(local.same_write(equivalent))
        self.assertEqual(local.confirmed_digests(), equivalent.confirmed_digests())
        self.assertFalse(local.same_write(self.proposal))
        digests = self.proposal.confirmed_digests()
        self.assertTrue(digests.isdisjoint(local.confirmed_digests()))
        self.assertNotEqual(
            at("2026-06-09").confirmed_digests(), at("2026-06-09T00:00").confirmed_digests()
        )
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
                self.assertTrue(digests.isdisjoint(other.confirmed_digests()))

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
            prompt = self.mid
            edit = self.reply(prompt, retry.content)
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

    async def test_detached_private_receipt_blocks_another_requester_after_reload(self):
        key, deletion = await self.uncertain_deletion(detached=False)
        retry, = (await self.store.async_load())["pending"]
        retry.update(id=uuid4().hex, proposer=self.owner.id, uncertain=False)
        profile = {**self.profile, "feature_propose": {"calendars": [self.owner.id]}}
        await self.reload(accounts={"blue": profile}, telegram_channels=self.selection(self.other))
        self.chat = self.other
        self.check.return_value = Outcome.APPLIED
        for _ in range(2):
            # A saved retry cannot execute before or after private confirmation.
            self.store.data["pending"].append(retry)
            await self.reload()
            await self.open_request(retry["id"])
            await self.tap("Approve")
            self.assertIn("Unavailable", self.text)
            with self.assertRaisesRegex(Problem, "^unavailable$"):
                await self.reviews.propose(self.owner.id, deletion)
            self.assertFalse(self.store.data["unresolved"])
            self.assertNotIn("meeting_callers", self.store.data)
            self.assert_private_block(key, deletion)
            self.assertFalse(self.store.data["pending"])
        self.check.assert_awaited_once_with(key, deletion)
        self.refresh.assert_not_awaited()
        self.execute.assert_awaited_once_with(key, deletion)

    async def test_detached_private_absence_allows_a_new_requester_to_submit(self):
        key, deletion = await self.uncertain_deletion()
        profile = {**self.profile, "feature_propose": {"calendars": [self.owner.id]}}
        await self.reload(accounts={"blue": profile})
        self.check.return_value = Outcome.NOT_APPLIED
        self.refresh.side_effect = lambda p: p
        fresh = await self.reviews.propose(self.owner.id, deletion)
        self.assertNotEqual(fresh, key)
        self.assertFalse(self.store.data["unresolved"])
        self.assertNotIn("meeting_callers", self.store.data)
        self.assertEqual(list(self.reviews._book.pending), [fresh])
        self.check.assert_awaited_once_with(key, deletion)
        self.refresh.assert_awaited_once_with(deletion)
        self.execute.assert_awaited_once_with(key, deletion)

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
        await self.open_pending()
        self.assertNotIn(VIEW + key, self.actions())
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
        await self.open_pending()
        self.assertNotIn(VIEW + key, self.actions())
        await self.assert_used(self.callback(VIEW + key))
        await self.assert_decided_alert(check)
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

    async def test_plain_calendar_heading_uses_picker_name_or_number(self):
        calendars = ["first@example.invalid", "second@example.invalid"]
        profile = {**self.profile, "calendars": calendars}
        self.unregister["calendars"]()
        self.register(profile, replace(self.handler, calendar_names=lambda: {calendars[0]: "Sample calendar"}))
        await self.reload(accounts={"blue": profile})
        await self.assert_menu()
        await self.tap("Agenda")
        for index, heading in enumerate(("Sample calendar", "blue · Calendar 2")):
            if index:
                await self.tap(heading)
            self.browse.assert_awaited_with("agenda", calendars[index])
            self.assertEqual(self.text.splitlines()[2], heading)
            for calendar in calendars:
                self.assertNotIn(calendar, self.text.replace("\u2060", ""))

    async def test_many_calendars_open_directly_by_distinct_names(self):
        calendars = [f"calendar-{n}" for n in range(24)]
        accounts = {"blue": {**self.profile, "calendars": calendars}}
        shared = "Design, meetings: " + "x" * 100
        self.unregister["calendars"]()
        self.register(self.profile, replace(
            self.handler, calendar_names=lambda: dict.fromkeys(calendars, shared),
        ))
        self.browse.side_effect = lambda section, cal: f"Summary for {cal}"
        for language, section, forward, back in (
            ("en", "Agenda", "Next", "Previous"),
            ("ru", "Расписание", "Далее", "Назад"),
        ):
            await self.reload(accounts=accounts, language=language)
            await self.emit(self.message(COMMAND))
            await self.tap(section)
            first = self.buttons()
            named = [label for label in first if shared[:30] in label]
            self.assertEqual(len(named), 20)
            self.assertTrue(any(
                button["text"].startswith("✓ ") for row in
                self.sent[self.mid]["reply_markup"]["inline_keyboard"] for button in row
            ))
            self.assertNotIn(back, first)
            await self.tap(forward)
            second = self.buttons()
            later = [label for label in second if shared[:30] in label]
            self.assertEqual(len(later), 4)
            self.assertFalse(set(named) & set(later))
            self.assertNotIn(forward, second)
            await self.tap(later[-1])
            self.assertIn("24/24", self.text)
            self.browse.assert_awaited_with("agenda", calendars[-1])
            for token in self.buttons().values():
                self.assertTrue(token.startswith("sec:"))
                self.assertLessEqual(len(token.encode()), 64)
                self.assertNotIn("calendar-", token)
            await self.tap(back)
            await self.tap(named[3])
            self.browse.assert_awaited_with("agenda", calendars[3])
        self.assertEqual(self.browse.await_count, 6)
        self.execute.assert_not_awaited()

    async def test_equal_calendar_names_keep_distinct_numbers_across_pages(self):
        blue_cals = [f"blue-{n}" for n in range(20)]
        green_profile = {**self.profile, "binding": "b2", "identity": "g2", "calendars": ["green-0"]}
        accounts = {
            "blue": {**self.profile, "calendars": blue_cals},
            "green": green_profile,
        }
        await self.reload(accounts=accounts)
        blue_refresh = AsyncMock()
        green_refresh = AsyncMock()
        self.unregister["calendars"]()
        self.register(accounts["blue"], replace(
            self.handler,
            calendar_names=lambda: {"blue-0": "Work"},
            refresh_calendar_names=blue_refresh,
        ))
        telegram.register_builtin(
            self.hass, "green", "calendars",
            replace(
                self.handler,
                calendar_names=lambda: {"green-0": "Work"},
                refresh_calendar_names=green_refresh,
            ),
            profile=self.entry.runtime_data.accounts["green"],
        )
        await self.emit(self.message(COMMAND))
        await self.tap("Agenda")
        self.assertIn("1. Work", self.buttons())
        blue_refresh.assert_awaited_once()
        green_refresh.assert_not_awaited()
        await self.tap("Next")
        self.assertIn("2. Work", self.buttons())
        green_refresh.assert_awaited_once()

    async def test_slow_calendar_name_refreshes_share_page_budget_and_use_cached_labels(self):
        from custom_components.secretary import telegram_menu

        green_profile = {**self.profile, "binding": "b2", "identity": "g2", "calendars": ["g0"]}
        fast_profile = {**self.profile, "binding": "b3", "identity": "g3", "calendars": ["f0"]}
        accounts = {
            "blue": {**self.profile, "calendars": ["b0"]},
            "green": green_profile,
            "fast": fast_profile,
        }
        await self.reload(accounts=accounts)
        release = asyncio.Event()
        started = []
        cancelled = []
        blue_names = {"b0": "Blue Cached"}
        green_names = {"g0": "Green Cached"}
        fast_names = {"f0": "Old Fast"}

        async def slow(name, store, updated):
            started.append(name)
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(name)
                raise
            store[next(iter(store))] = updated

        async def fast_refresh():
            fast_names["f0"] = "New Fast"

        self.unregister["calendars"]()
        self.register(accounts["blue"], replace(
            self.handler,
            calendar_names=lambda: dict(blue_names),
            refresh_calendar_names=lambda: slow("blue", blue_names, "Blue Updated"),
        ))
        telegram.register_builtin(
            self.hass, "green", "calendars",
            replace(
                self.handler,
                calendar_names=lambda: dict(green_names),
                refresh_calendar_names=lambda: slow("green", green_names, "Green Updated"),
            ),
            profile=self.entry.runtime_data.accounts["green"],
        )
        telegram.register_builtin(
            self.hass, "fast", "calendars",
            replace(
                self.handler,
                calendar_names=lambda: dict(fast_names),
                refresh_calendar_names=fast_refresh,
            ),
            profile=self.entry.runtime_data.accounts["fast"],
        )
        with patch.object(telegram_menu, "_NAME_REFRESH_SECONDS", 0.02):
            await self.emit(self.message(COMMAND))
            await self.tap("Agenda")
            buttons = self.buttons()
            self.assertIn("Blue Cached", buttons)
            self.assertIn("Green Cached", buttons)
            self.assertIn("New Fast", buttons)
            self.assertEqual(cancelled, [])
            # Re-opening while slow refreshes are still running reuses them without starting duplicates.
            await self.emit(self.message(COMMAND))
            await self.tap("Agenda")
            self.assertEqual(started.count("blue"), 1)
            self.assertEqual(started.count("green"), 1)
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await self.emit(self.message(COMMAND))
            await self.tap("Agenda")
        buttons = self.buttons()
        self.assertIn("Blue Updated", buttons)
        self.assertIn("Green Updated", buttons)
        self.assertEqual(cancelled, [])

    async def test_calendar_name_with_check_mark_cannot_duplicate_the_current_choice(self):
        names = {"work": "Work", "marked": "✓ Work", "numbered": "1. ✓ Work"}
        self.unregister["calendars"]()
        self.register(self.profile, replace(self.handler, calendar_names=lambda: names))
        await self.reload(accounts={"blue": {**self.profile, "calendars": list(names)}})

        def target_labels():
            return [
                button["text"] for row in self.sent[self.mid]["reply_markup"]["inline_keyboard"]
                for button in row if button["callback_data"].startswith(PAGE)
            ]

        await self.emit(self.message(COMMAND))
        await self.tap("Agenda")
        self.assertEqual(target_labels(), ["✓ Work", "2. ✓ Work", "1. ✓ Work"])
        await self.tap("2. ✓ Work")
        self.browse.assert_awaited_with("agenda", "marked")
        self.assertEqual(target_labels(), ["Work", "✓ ✓ Work", "1. ✓ Work"])
        await self.tap("1. ✓ Work")
        self.browse.assert_awaited_with("agenda", "numbered")

    async def test_calendar_choices_are_distinct_from_localized_page_controls(self):
        calendars = [f"calendar-{n}" for n in range(21)]
        self.unregister["calendars"]()
        names = {}
        self.register(self.profile, replace(self.handler, calendar_names=lambda: names))
        accounts = {"blue": {**self.profile, "calendars": calendars}}
        for language, section, control in (("en", "Agenda", "Next"), ("ru", "Расписание", "Далее")):
            with self.subTest(language=language):
                target = control.swapcase()
                names.update({calendars[1]: target, calendars[2]: f"1. {control}"})
                await self.reload(accounts=accounts, language=language)
                await self.emit(self.message(COMMAND))
                await self.tap(section)
                labels = [
                    button["text"] for row in self.sent[self.mid]["reply_markup"]["inline_keyboard"]
                    for button in row
                ]
                self.assertEqual(sum(label.casefold() == control.casefold() for label in labels), 1)
                await self.tap(f"2. {target}")
                self.browse.assert_awaited_with("agenda", calendars[1])
                await self.tap(control)
                last = next(label for label in self.buttons() if label.endswith(" 21"))
                await self.tap(last)
                self.browse.assert_awaited_with("agenda", calendars[-1])

    async def test_calendar_name_is_distinct_from_a_numbered_event_button(self):
        await self.reload(accounts={"blue": {**self.profile, "calendars": ["team", "other"]}})
        open_item = AsyncMock(return_value=())
        self.browse.side_effect = lambda section, cal: (
            Listing((Row("Team event", item=open_item),)) if cal == "team" else Listing()
        )
        telegram.register_builtin(
            self.hass, "blue", "calendars",
            replace(self.handler, calendar_names=lambda: {"team": "Team", "other": "1"}),
            profile=self.entry.runtime_data.accounts["blue"],
        )
        await self.emit(self.message(COMMAND))
        await self.tap("Agenda")
        labels = [
            button["text"] for row in self.sent[self.mid]["reply_markup"]["inline_keyboard"]
            for button in row
        ]
        self.assertEqual(labels.count("1"), 1)
        await self.tap("1")
        self.assertIn("Team event", self.text)
        open_item.assert_awaited_once()
        await self.tap("Back")
        await self.tap("1. 1")
        self.browse.assert_awaited_with("agenda", "other")

    async def test_task_list_choice_is_distinct_from_the_back_button(self):
        submit = AsyncMock()
        listing = Listing(add=(
            ("Back", MenuAction("menu_add", submit, "menu_title_prompt")),
            ("Other list", MenuAction("menu_add", AsyncMock(), "menu_title_prompt")),
        ))
        telegram.register_builtin(
            self.hass, "blue", "tasks", replace(self.handler, browse=AsyncMock(return_value=listing)),
            profile=self.entry.runtime_data.accounts["blue"],
        )
        await self.emit(self.message(COMMAND))
        await self.tap("Tasks")
        await self.tap("Add")
        await self.tap("Back")
        self.assertIn("Add", self.buttons())
        await self.tap("Add")
        await self.tap("1. Back")
        await self.emit(self.reply(self.mid, "New task"))
        submit.assert_awaited_once_with("New task")

    async def test_second_add_tap_keeps_the_title_prompt(self):
        submit = AsyncMock()
        listing = Listing(add=(("", MenuAction("menu_add", submit, "menu_title_prompt")),))
        telegram.register_builtin(
            self.hass, "blue", "tasks", replace(self.handler, browse=AsyncMock(return_value=listing)),
            profile=self.entry.runtime_data.accounts["blue"],
        )
        await self.emit(self.message(COMMAND))
        await self.tap("Tasks")
        add = self.callback(self.buttons()["Add"])
        await self.emit(add)
        prompt = self.mid
        await self.assert_used(add)
        self.assertEqual(self.mid, prompt)
        await self.emit(self.reply(prompt, "New task"))
        submit.assert_awaited_once_with("New task")

    async def test_browse_rejects_stale_forged_or_unauthorized_navigation(self):
        profile = {**self.profile, "calendars": ["team", "other"]}
        await self.reload(accounts={"blue": profile})
        await self.emit(self.message(COMMAND))
        await self.tap("Invitations")
        token = self.buttons()["blue · Calendar 2"]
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
        back = self.callback(self.buttons()["blue · Calendar 1"])
        await self.reload()
        await self.emit(back)
        self.assertFalse(self.answered[-1]["show_alert"])
        self.assertEqual(self.answered[-1]["text"], "Secretary")
        self.assertIn("Choose a section", self.text)
        self.assertEqual(self.browse.await_count, 2)

        # The selected target loses access while the read is in flight.
        async def revoke(section, calendar):
            self.entry.options = {**self.entry.options, "accounts": {}}
            return "private result"

        self.browse.side_effect = revoke
        await self.assert_menu()
        before = self.mid
        await self.tap("Agenda")
        self.assertEqual(self.browse.await_count, 3)
        self.assertEqual(self.mid, before)
        self.execute.assert_not_awaited()

    async def test_navigation_cannot_follow_a_reinstalled_handler(self):
        profile = {**self.profile, "calendars": ["team", "other"]}
        await self.reload(accounts={"blue": profile})
        await self.emit(self.message(COMMAND))
        await self.tap("Agenda")
        stale = self.callback(self.buttons()["blue · Calendar 2"])
        self.unregister["calendars"]()
        self.register(profile, self.handler)
        await self.emit(stale)
        self.browse.assert_awaited_once_with("agenda", "team")
        self.assertIn("Choose a section", self.text)
        self.assertFalse(self.answered[-1]["show_alert"])
        await self.tap("Agenda")
        await self.tap("blue · Calendar 2")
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
        await self.emit(self.message(COMMAND))
        await self.tap("Почта")
        self.assertIn("1/2", self.text)
        self.assertIn("Сводка слишком длинная", self.text)
        self.assertNotIn("hidden", self.text)
        other.assert_not_awaited()
        await self.tap("green")
        other.assert_awaited_once_with("mail", None)
        self.assertIn("green", self.text)
        self.assertIn("Other summary", self.text)
        self.assertNotIn("blue", self.text)
        self.assertNotIn("Далее", self.buttons())
        self.browse.assert_awaited_once_with("mail", None)
        self.execute.assert_not_awaited()

    async def test_both_languages_and_existing_menu_coexist(self):
        await self.emit(self.callback("/lighting", mid=1))
        self.assertFalse(self.calls)
        await self.emit(self.message("/start"))
        self.assertTrue(self.text.startswith("<b>🗓 Secretary</b>\n"))
        await self.emit(self.message("/help@test_bot"))
        self.assertTrue(self.text.startswith("<b>🗓 Secretary</b>\n"))
        await self.emit(self.message(COMMAND))
        self.assertTrue(self.text.startswith("<b>🗓 Secretary</b>\n"))
        self.assertIn("Pending requests", self.buttons())
        self.assertIn("Recent decisions", self.buttons())
        for section in SECTIONS:
            await self.emit(self.callback(self.actions()[PREFIX + section]))
            self.assertIn(f"&lt;{section}&gt;", self.text)
            await self.tap("Secretary")
        await self.reload(language="ru")
        await self.emit(self.message(COMMAND))
        self.assertTrue(self.text.startswith("<b>🗓 Секретарь</b>\n"))
        self.assertIn("Ожидают решения", self.buttons())
        self.assertIn("Недавние решения", self.buttons())
        for label in ("Расписание", "Приглашения", "Черновики", "Почта", "Задачи"):
            await self.tap(label)
            self.assertIn(label, self.text)
            await self.tap("Секретарь")
        key = await self.propose()
        await self.tap("Отложить")
        self.assertIn(VIEW + key, self.actions())
        await self.tap("Секретарь")
        await self.tap("Задачи")
        self.assertNotIn(VIEW + key, self.actions())
        self.assertFalse(self.writes)
        self.assertTrue(
            all(
                name in ("sendMessage", "editMessageText", "answerCallbackQuery")
                for name, _ in self.calls
            )
        )
        await self.reload(accounts={"blue": {**self.profile, "features": ["mail"]}})
        await self.emit(self.message(COMMAND))
        self.assertNotIn("Задачи", self.buttons())
        self.assertNotIn("Расписание", self.buttons())
        self.assertIn("Почта", self.buttons())

    def task_proposal(self):
        return replace(
            self.proposal, feature="tasks", action="create", source="mock",
            destination="list", title="Private title", content="Private notes",
            attendees=(), start="", end="", time_zone="", conflicts=(),
        )

    async def test_private_task_confirmation_uses_receipt_proven_ownership(self):
        task = replace(
            self.task_proposal(), builtin=True, source="google", revision="new",
            scheduled="2026-06-09", deadline="2026-06-10",
        )
        telegram.register_builtin(
            self.hass, "blue", "tasks", self.handler,
            profile=self.entry.runtime_data.accounts["blue"],
        )
        key = uuid4().hex
        unmarked = replace(task, builtin=None)
        self.assertFalse(unmarked.confirmed_digests())
        await self.store.async_save(Book(unresolved={key: unmarked}).dump())
        await self.reload()
        self.check.return_value = Outcome.APPLIED
        with patch.object(self.reviews._channel, "has_task_receipt", return_value=True):
            with self.assertRaisesRegex(Problem, "^unavailable$"):
                await self.propose(task)
        self.check.assert_awaited_once_with(key, task)
        self.assert_private_block(key, task)
        self.assertFalse(self.store.data["unresolved"])
        await self.reload()
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await self.propose(replace(task, list_title="Renamed"))
        self.assertFalse(self.reviews._book.is_blocked(replace(task, deadline="2026-06-11")))
        self.assertFalse(self.reviews._book.is_blocked(replace(task, scheduled="2026-06-08")))
        self.execute.assert_not_awaited()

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
            prompt = self.mid
            content = "First\r\nSecond"
            await self.emit(self.reply(prompt, content))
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
        prompt = self.mid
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
        await self.emit(self.reply(prompt, "changed"))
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
