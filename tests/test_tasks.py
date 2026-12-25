"""Synthetic Google transport, real account gates, Telegram reviews and task handlers."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from importlib.util import find_spec
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary import (
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
    meetings,
    task_data,
    tasks,
    telegram,
)
from custom_components.secretary.accounts import set_binding, summary
from custom_components.secretary.approvals import Outcome, Proposal
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import GOOGLE
from custom_components.secretary.settings import account_options
from custom_components.secretary.telegram_ui import COMMAND, PREFIX, VIEW, button_label, split_button

if __package__:
    from .test_telegram import (
        MemoryStore, callback, message, mock_channels, plain, private_chat, rendered_actions,
        telegram_options, user,
    )
else:
    from test_telegram import (
        MemoryStore, callback, message, mock_channels, plain, private_chat, rendered_actions,
        telegram_options, user,
    )

ROOT = "https://tasks.googleapis.com/tasks/v1"
LISTS = ROOT + "/users/@me/lists"
ITEMS = ROOT + "/lists/a%2Fb%3F/tasks"
ITEM = ITEMS + "/i%23d"


class TaskTransportTest(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(find_spec("aiohttp"), "Requires aiohttp")
    async def test_disconnect_does_not_transmit_delete_twice(self):
        from aiohttp import ClientSession

        requests = []

        async def disconnect(reader, writer):
            try:
                requests.append(await reader.readuntil(b"\r\n\r\n"))
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(disconnect, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server, ClientSession() as session:
            with (
                patch.object(task_data, "_ROOT", f"http://127.0.0.1:{port}"),
                patch.object(task_data, "_session", return_value=session),
                self.assertRaisesRegex(Problem, "^unavailable$"),
            ):
                await task_data.request(
                    None, "test-token", task_data.path("list", "item"), revision='"v1"', delete=True,
                )

        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertTrue(request.startswith(b"DELETE /lists/list/tasks/item HTTP/1.1\r\n"))
        self.assertIn(b'If-Match: "v1"\r\n', request)


class Response:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status
        self.content = NS(iter_chunked=self.chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def chunks(self, size):
        if self.status == 204:
            raise AssertionError("Unexpected read from a DELETE response")
        body = json.dumps(self.body).encode()
        for offset in range(0, len(body), size):
            yield body[offset:offset + size]


class Google:
    def __init__(self):
        self.calls = []
        self.writes = []
        self.failure = None
        self.on_write = None
        self.deleted = {}
        self.row = {
            "id": "i#d", "etag": '"v1"', "title": "Open", "notes": "Window",
            "status": "needsAction", "due": "2026-02-02T00:00:00+14:00",
            "deadline": {"date": {"year": 2026, "month": 2, "day": 4}},
        }

    def request(self, method, url, *, headers, params, json, allow_redirects, timeout, middlewares=()):
        assert not allow_redirects and timeout > 0
        self.calls.append((method, url, params))
        if method == "GET":
            if url == LISTS:
                if "pageToken" not in params:
                    return Response({
                        "items": [{"id": "another", "title": "Inbox\u200b"}],
                        "nextPageToken": "next",
                    })
                assert params["pageToken"] == "next"
                return Response({"items": [{"id": "a/b?", "title": "Inbox"}]})
            if url == ROOT + "/lists/another/tasks":
                return Response({})
            if url == ITEMS:
                assert params["showCompleted"] == params["showHidden"] == "true"
                if "pageToken" in params:
                    return Response({"items": [] if self.row["id"] in self.deleted else [self.row]})
                if params.get("showDeleted") == "true":
                    return Response({"items": list(self.deleted.values())})
                return Response({"nextPageToken": "two", "items": [{
                    "id": "closed", "title": "Closed", "status": "completed",
                    "etag": '"v0"', "hidden": True, "completed": "2026-02-01T10:00:00Z",
                }]})
            assert url == ITEM
            return Response(self.row)
        self.writes.append((method, url, json))
        if method == "DELETE":
            assert url == ITEM and json is None
            if headers["If-Match"] != self.row["etag"] or self.failure == "race":
                return Response({}, 412)
            self.deleted[self.row["id"]] = {"id": self.row["id"], "deleted": True}
            if self.on_write:
                self.on_write()
            if self.failure == "lost":
                raise TimeoutError
            return Response(None, 204)
        if method == "PATCH":
            assert url == ITEM
            if headers["If-Match"] != self.row["etag"] or self.failure == "race":
                return Response({}, 412)
            self.row.update(json, etag=uuid4().hex)
        else:
            assert method == "POST" and url == ITEMS and "If-Match" not in headers
            self.row = {**json, "id": "i#d", "etag": uuid4().hex}
        if self.on_write:
            self.on_write()
        if self.failure == "lost":
            raise TimeoutError
        if self.failure == "mismatch":
            return Response({**self.row, "title": "Different"})
        return Response(self.row)


def entry(**fields):
    hooks = []
    return NS(
        entry_id=uuid4().hex, state=NS(value="not_loaded"),
        hooks=hooks, async_on_unload=hooks.append, add_update_listener=lambda cb: lambda: None,
        **fields,
    )


class ProviderChat:
    """Keep a history of rendered screens, including edits to the same message."""

    def mock_provider_chat(self):
        mock_channels(self, self.book)
        self.sent = []
        destinations = {}

        def render(chat_id, mid, text, rows, force_reply=False):
            self.sent.append({
                "chat_id": chat_id, "message_id": mid, "message": text, "inline_keyboard": rows,
                "force_reply": force_reply,
            })
            return mid

        async def send(hass, token, chat_id, text, rows, *, force_reply=False):
            mid = len(destinations) + 1
            destinations[mid] = chat_id
            return render(chat_id, mid, text, rows, force_reply)

        async def edit(hass, token, chat_id, message_id, text, rows):
            self.assertEqual(destinations[message_id], chat_id)
            return render(chat_id, message_id, text, rows)

        self.enterContext(patch.object(telegram.api, "async_send_message", side_effect=send))
        self.enterContext(patch.object(telegram.api, "async_edit_message_text", side_effect=edit))
        self.answer_callback = self.enterContext(
            patch.object(telegram.api, "async_answer_callback_query", return_value=True)
        )

    def buttons(self):
        return {
            plain(label): data for row in self.sent[-1]["inline_keyboard"]
            for button in ((row,) if isinstance(row, str) else row)
            for label, data in (split_button(button),)
        }

    async def reply(self, text, prompt=None):
        if prompt is None:
            prompt = self.sent[-1]["message_id"]
        await self.hass.data[telegram._SERVICE].receive(message(self.chat, text, reply_to=prompt))

    def actions(self):
        return rendered_actions(self.hass, self.chat, self.sent[-1]["message_id"], self.buttons())

    def decision(self, label):
        return self.buttons()[label], self.sent[-1]["message_id"]

    def tap(self, label):
        return self.click(*self.decision(label))

    async def click(self, value, mid=None):
        if mid is None:
            mid = self.sent[-1]["message_id"]
        await self.hass.data[telegram._SERVICE].receive(callback(self.chat, value, mid))

    async def assert_stale_alert(self, value, mid=None):
        before = len(self.sent)
        self.answer_callback.reset_mock()
        await self.click(value, mid)
        self.answer_callback.assert_awaited_once()
        self.assertTrue(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(
            self.answer_callback.await_args.args[-1],
            self.service.runtime_data.message("telegram_stale", self.hass.config.language),
        )
        self.assertEqual(len(self.sent), before)

    async def assert_decided_alert(self, value, mid=None):
        before = len(self.sent)
        self.answer_callback.reset_mock()
        await self.click(value, mid)
        self.answer_callback.assert_awaited_once()
        self.assertTrue(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(
            self.answer_callback.await_args.args[-1],
            self.service.runtime_data.message("telegram_decided", self.hass.config.language),
        )
        self.assertEqual(len(self.sent), before)

    async def assert_card_redrawn(self, value, mid, *buttons):
        before = len(self.sent)
        self.answer_callback.reset_mock()
        await self.click(value, mid)
        self.answer_callback.assert_awaited_once()
        self.assertFalse(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(len(self.sent), before + 1)
        self.assertEqual(self.sent[-1]["message_id"], mid)
        self.assertIn(
            self.service.runtime_data.message("telegram_outdated", self.hass.config.language),
            self.sent[-1]["message"],
        )
        for button in buttons:
            self.assertIn(button, self.buttons())

    async def assert_used(self, value, mid=None):
        before = len(self.sent)
        self.answer_callback.reset_mock()
        await self.click(value, mid)
        self.answer_callback.assert_awaited_once()
        self.assertFalse(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(
            self.answer_callback.await_args.args[-1],
            self.service.runtime_data.message("telegram_used", self.hass.config.language),
        )
        self.assertEqual(len(self.sent), before)

    async def open_menu(self):
        before = len(self.sent)
        await self.hass.data[telegram._SERVICE].receive(message(self.chat, COMMAND))
        self.assertEqual(len(self.sent), before + 1)

    async def open_pending(self):
        await self.open_menu()
        mid = self.sent[-1]["message_id"]
        await self.click(self.actions()[PREFIX + "pending"])
        self.assertIn(COMMAND, self.actions())
        self.assertEqual(self.sent[-1]["message_id"], mid)

    async def pending_link(self, key):
        await self.open_pending()
        return self.actions()[VIEW + key], self.sent[-1]["message_id"]

    async def open_request(self, key):
        link = await self.pending_link(key)
        await self.click(*link)


class TaskTest(ProviderChat, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.writer = user(), user()
        self.users = {u.id: u for u in (self.owner, self.writer)}
        self.stores = {}
        self.enterContext(patch.object(
            task_data, "store",
            side_effect=lambda hass, e: self.stores.setdefault(e.entry_id, MemoryStore()),
        ))
        self.enterContext(patch.object(meetings, "receipt_store", return_value=MemoryStore()))
        self.book = MemoryStore()
        self.mock_provider_chat()
        self.chat = private_chat()
        self.service = entry(
            unique_id=DOMAIN, data={},
            options={"accounts": {}, **telegram_options(self.owner.id, self.chat)},
        )
        self.entries = {self.service.entry_id: self.service}
        self.providers = {}
        self.add_profile("one")
        self.add_profile("two")
        self.add_profile("home", "yandex", local=True)
        self.google = Google()
        self.other_google = Google()
        self.other_google.row["title"] = "Second account"
        backends = {
            "Bearer " + self.providers["one"].data["token"]["access_token"]: self.google,
            "Bearer " + self.providers["two"].data["token"]["access_token"]: self.other_google,
        }

        def request(method, url, **kwargs):
            backend = backends[kwargs["headers"]["Authorization"]]
            return backend.request(method, url, **kwargs)

        self.enterContext(patch.object(task_data, "_session", return_value=NS(request=request)))
        self.hass = NS(
            data={}, config=NS(language="en", time_zone="UTC"),
            auth=NS(
                async_get_user=AsyncMock(side_effect=self.users.get),
                async_get_users=AsyncMock(side_effect=lambda: list(self.users.values())),
            ),
            config_entries=NS(
                async_entries=lambda domain: list(self.entries.values()),
                async_get_entry=self.entries.get,
                async_update_entry=lambda e, **kw: vars(e).update(kw),
                async_forward_entry_setups=AsyncMock(),
                async_unload_platforms=AsyncMock(return_value=True),
            ),
        )
        await self.start(self.service)
        for e in self.providers.values():
            await self.start(e)
        self.assertFalse(self.google.calls)
        self.assertFalse(self.other_google.calls)
        self.hass.config_entries.async_forward_entry_setups.assert_not_awaited()

    def add_profile(self, name, provider="google", local=False):
        binding = uuid4().hex
        uid = provider + ":" + uuid4().hex
        self.service.options["accounts"][name] = {
            "provider": provider, "features": ["tasks"], "binding": binding,
            "identity": uid, "local_tasks": local, "owner_id": self.owner.id,
            "feature_read": {"tasks": [self.owner.id]},
            "feature_propose": {"tasks": [self.writer.id]},
        }
        e = entry(unique_id=uid, data={
            "profile": name, "provider": provider, "binding": binding,
            "operations": ["tasks_read", "tasks_write"] if provider == "google" else [],
            "service_id": self.service.entry_id,
            "token": {"scope": GOOGLE + "tasks" if provider == "google" else "login:info",
                      "access_token": uuid4().hex},
        })
        self.providers[name] = e
        self.entries[e.entry_id] = e

    async def start(self, e):
        e.state.value = "setup_in_progress"
        self.assertTrue(await async_setup_entry(self.hass, e))
        e.state.value = "loaded"
        if e is not self.service:
            e.runtime_data._verify = AsyncMock(return_value=None)

    async def stop(self, e):
        e.state.value = "unload_in_progress"
        self.assertTrue(await async_unload_entry(self.hass, e))
        while e.hooks:
            e.hooks.pop()()
        e.state.value = "not_loaded"
        del e.runtime_data

    async def restart(self):
        await self.stop(self.service)
        for provider in self.providers.values():
            await self.stop(provider)
        self.hass.data.clear()
        for provider in self.providers.values():
            await self.start(provider)
        await self.start(self.service)

    async def lists(self, name="one", source="google"):
        return await tasks.async_lists(self.hass, self.owner.id, name, source=source)

    async def search(self, target, **kwargs):
        return await tasks.async_search(self.hass, self.owner.id, target, **kwargs)

    async def propose(self, target, **kwargs):
        return await tasks.async_propose(self.hass, self.writer.id, target, **kwargs)

    async def menu_tasks(self, account):
        await self.open_menu()
        await self.tap("Tasks")
        if account != "one":
            await self.tap(account)

    async def test_pending_and_result_lines_name_tasks_by_action(self):
        _, target = await self.lists()
        await self.propose(target, action="create", title="Pending only")
        await self.open_menu()
        await self.tap("Pending requests")
        self.assertIn("1. Create task · Pending only · one", self.sent[-1]["message"])
        self.assertIn("1. Create task", self.buttons())
        await self.tap("1. Create task")
        await self.tap("Reject")
        self.assertIn("Rejected\n", self.sent[-1]["message"])
        self.assertIn("Create task · Pending only · one\n", self.sent[-1]["message"])

        await self.propose(target, action="create", title="Approved task")
        await self.tap("Approve")
        self.assertIn("Completed\n", self.sent[-1]["message"])
        self.assertIn("Create task · Approved task · one\n", self.sent[-1]["message"])

    async def test_menu_add_rename_postpone_finish_and_delete_on_each_source(self):
        for profile in self.service.options["accounts"].values():
            profile["feature_propose"]["tasks"].append(self.owner.id)
        await self.restart()
        for account, source in (("one", "google"), ("home", "local")):
            with self.subTest(source=source):
                target = (await self.lists(account, source))[-1]
                await self.menu_tasks(account)
                await self.tap("Add")
                if source == "google":
                    self.assertFalse(self.sent[-1]["force_reply"])
                    await self.tap(target.label)
                prompt = self.sent[-1]["message_id"]
                self.assertTrue(self.sent[-1]["force_reply"])
                await self.hass.data[telegram._SERVICE].receive(message(self.chat, "Ordinary text"))
                self.assertFalse(self.book.data and self.book.data["pending"])
                await self.reply("Check window", prompt)
                self.assertIn("Check window", self.sent[-1]["message"])
                self.assertEqual(self.book.data["pending"][0]["proposer"], self.owner.id)
                before = await self.search(target)
                self.assertNotIn("Check window", [task.title for task in before])
                approve = self.decision("Approve")
                await self.reply("Wrong title", prompt)
                self.assertIn("prompt has expired", self.sent[-1]["message"])
                await self.click(*approve)

                await self.menu_tasks(account)
                await self.tap("1")
                await self.tap("Edit title")
                await self.reply("Check side window")
                self.assertEqual((await self.search(target))[0].title, "Check window")
                await self.tap("Approve")
                await self.menu_tasks(account)
                await self.tap("1")
                await self.tap("Choose a date")
                await self.reply("2027-02-05")
                await self.tap("Approve")
                task, = await self.search(target)
                self.assertEqual((task.title, task.scheduled), ("Check side window", "2027-02-05"))

                await self.menu_tasks(account)
                await self.tap("1")
                await self.tap("Finish")
                await self.tap("Approve")
                await self.menu_tasks(account)
                await self.tap("1")
                self.assertNotIn("Finish", self.buttons())
                self.assertNotIn("Edit title", self.buttons())
                await self.tap("Delete")
                self.assertIn("Permanently delete task", self.sent[-1]["message"])
                self.assertIn("Check side window", self.sent[-1]["message"])
                self.assertNotIn("Edit content", self.buttons())
                self.assertTrue(any(t.task_id == task.task_id for t in await self.search(target, view="done")))
                await self.tap("Approve")
                self.assertFalse(any(t.task_id == task.task_id for t in await self.search(target, view="all")))
                self.assertEqual(self.book.data["history"][0]["status"], "applied")

    async def test_menu_permissions_default_list_and_stale_delete(self):
        await self.menu_tasks("one")
        self.assertNotIn("Add", self.buttons())
        await self.tap("1")
        self.assertNotIn("Delete", self.buttons())
        profile = self.service.options["accounts"]["one"]
        profile["feature_propose"]["tasks"].append(self.owner.id)
        profile["default_task_list"] = "a/b?"
        await self.restart()
        await self.menu_tasks("one")
        await self.tap("Add")
        self.assertTrue(self.sent[-1]["force_reply"])
        stale = self.sent[-1]["message_id"]
        await self.menu_tasks("one")
        await self.reply("Old prompt", stale)
        self.assertIn("prompt has expired", self.sent[-1]["message"])
        await self.menu_tasks("one")
        await self.tap("1")
        self.google.row["etag"] = '"changed"'
        await self.tap("Delete")
        self.assertIn("Menu expired", self.sent[-1]["message"])
        self.assertFalse(self.google.writes)
        self.assertFalse(self.book.data and self.book.data["pending"])
        self.google.row["assignmentInfo"] = {}
        await self.menu_tasks("one")
        await self.tap("1")
        self.assertNotIn("Delete", self.buttons())

    async def test_menu_add_allows_a_list_choice_when_the_default_is_missing(self):
        profile = self.service.options["accounts"]["one"]
        profile["feature_propose"]["tasks"].append(self.owner.id)
        profile["default_task_list"] = "missing-list"
        await self.restart()
        targets = await self.lists()
        self.assertEqual(len(targets), 2)
        await self.menu_tasks("one")
        await self.tap("Add")
        self.assertFalse(self.sent[-1]["force_reply"])
        self.assertTrue({button_label(target.label) for target in targets} <= self.buttons().keys())
        target = targets[-1]
        await self.tap(button_label(target.label))
        self.assertTrue(self.sent[-1]["force_reply"])
        await self.reply("Check the window")
        draft = self.book.data["pending"][0]["proposal"]
        self.assertEqual((draft["action"], draft["destination"]), ("create", target.list_id))
        self.assertFalse(self.google.writes)

    @patch.object(tasks, "_LOCAL_TASK_LIMIT", 1)
    async def test_menu_add_excludes_full_default_local_list(self):
        profile = self.service.options["accounts"]["one"]
        profile["feature_propose"]["tasks"].append(self.owner.id)
        profile.update(local_tasks=True, default_task_list=task_data.local_list_id(profile["binding"]))
        await self.restart()
        local, = await self.lists("one", "local")
        google = await self.lists()
        await self.propose(local, action="create", title="Last local task")
        await self.tap("Approve")

        await self.menu_tasks("one")
        self.assertIn("Last local task", self.sent[-1]["message"])
        await self.tap("Add")
        self.assertFalse(self.sent[-1]["force_reply"])
        self.assertNotIn(button_label(local.label), self.buttons())
        self.assertTrue({button_label(target.label) for target in google} <= self.buttons().keys())
        await self.tap(button_label(google[-1].label))
        await self.reply("New remote task")
        proposal = self.book.data["pending"][0]["proposal"]
        self.assertEqual((proposal["source"], proposal["destination"]), ("google", google[-1].list_id))
        self.assertFalse(self.google.writes)

    async def test_menu_add_keeps_all_lists_when_the_default_id_matches_both_sources(self):
        profile = self.service.options["accounts"]["one"]
        profile["feature_propose"]["tasks"].append(self.owner.id)
        default = task_data.local_list_id(profile["binding"])
        profile.update(local_tasks=True, default_task_list=default)
        await self.restart()
        request = self.google.request

        def duplicate_id(method, url, **kwargs):
            if url == LISTS and "pageToken" not in kwargs["params"]:
                return Response({
                    "items": [{"id": default, "title": "Remote list"}], "nextPageToken": "next",
                })
            if url == f"{ROOT}/lists/{default}/tasks":
                return Response({})
            return request(method, url, **kwargs)

        with patch.object(self.google, "request", side_effect=duplicate_id):
            await self.menu_tasks("one")
            await self.tap("Add")
        self.assertFalse(self.sent[-1]["force_reply"])
        self.assertTrue({"Remote list", "Inbox", "HA local only · no sync"} <= self.buttons().keys())

    async def test_conditional_delete_and_lost_acknowledgement_reconcile_without_retry(self):
        target = (await self.lists())[-1]
        task, = await self.search(target)
        fields = {"action": "delete", "task_id": task.task_id, "revision": task.revision}
        with self.assertRaisesRegex(Problem, "invalid_task"):
            await self.propose(target, **fields, title="Unreviewed change")
        self.google.failure = "lost"
        key = await self.propose(target, **fields)
        approve = self.decision("Approve")
        await self.click(*approve)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.restart()
        await self.open_request(key)
        self.assertTrue(self.google.deleted[task.task_id]["deleted"])
        calls = self.google.calls.copy()
        await self.tap("Check result")
        await self.click(*approve)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertFalse(self.book.data["history"])
        self.assertEqual(self.google.calls, calls)
        self.assertEqual(self.google.writes, [("DELETE", ITEM, None)])

    async def test_acknowledged_delete_can_be_confirmed_from_receipt_after_restart(self):
        target = (await self.lists())[-1]
        task, = await self.search(target)
        provider = self.providers["one"]
        self.google.on_write = lambda: setattr(provider.runtime_data, "status", "unavailable")
        key = await self.propose(target, action="delete", task_id=task.task_id, revision=task.revision)
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.restart()
        await self.open_request(key)
        calls = self.google.calls.copy()
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(self.google.calls, calls)
        self.assertEqual(self.google.writes, [("DELETE", ITEM, None)])

    async def test_postpone_shortcuts_use_the_tap_day_and_move_a_deadline_only_task(self):
        profile = self.service.options["accounts"]["home"]
        profile["feature_propose"]["tasks"].append(self.owner.id)
        self.hass.config.time_zone = "Europe/Istanbul"
        await self.restart()
        target, = await self.lists("home", "local")
        await self.propose(target, action="create", title="Check window", deadline="2026-02-05")
        await self.tap("Approve")
        before_midnight = datetime(2026, 2, 2, 20, 59, tzinfo=UTC)
        after_midnight = before_midnight + timedelta(minutes=2)
        for label, expected in (("Tomorrow", "2026-02-04"), ("Next week", "2026-02-10")):
            await self.menu_tasks("home")
            with patch.object(tasks, "datetime", wraps=datetime) as clock:
                clock.now.side_effect = lambda zone: before_midnight.astimezone(zone)
                await self.tap("1")
                clock.now.side_effect = lambda zone: after_midnight.astimezone(zone)
                await self.tap(label)
            draft = self.book.data["pending"][0]["proposal"]
            self.assertEqual(draft["deadline"], expected)
            self.assertFalse(draft["scheduled"])
            await self.tap("Approve")

        await self.menu_tasks("home")
        await self.tap("1")
        with patch.object(tasks, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone: after_midnight.astimezone(zone)
            await self.tap("Next week")
        self.assertFalse(self.book.data["pending"])
        self.assertIn("Check the task fields", self.sent[-1]["message"])

        self.service.options["language"] = "ru"
        await self.restart()
        await self.open_menu()
        await self.tap("Задачи")
        await self.tap("home")
        await self.tap("1")
        self.assertIn("Завтра", self.buttons())
        self.assertNotIn("завтра", self.buttons())
        with patch.object(tasks, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda zone: after_midnight.astimezone(zone)
            await self.tap("Завтра")
        self.assertEqual(self.book.data["pending"][0]["proposal"]["deadline"], "2026-02-04")

    async def test_delete_rejection_stays_distinct_from_later_provider_deletion(self):
        target = (await self.lists())[-1]
        task, = await self.search(target)
        key = await self.propose(target, action="delete", task_id=task.task_id, revision=task.revision)
        self.google.failure = "race"
        await self.tap("Approve")
        self.assertFalse(self.google.deleted)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        proposal = Proposal.load(self.book.data["pending"][0]["proposal"])
        self.google.row["etag"] = '"newer"'
        self.google.deleted[task.task_id] = {"id": task.task_id, "deleted": True}
        await self.restart()
        adapter = self.providers["one"].runtime_data.tasks
        self.assertIs(await adapter.reconcile(key, replace(proposal, revision='"newer"')), Outcome.UNKNOWN)
        await self.open_request(key)
        calls = self.google.calls.copy()
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"][0]["uncertain"])
        self.assertIn("A new approval is required", self.sent[-1]["message"])
        self.assertFalse(self.book.data["history"])
        self.assertEqual(self.google.calls, calls)
        self.assertEqual(self.google.writes, [("DELETE", ITEM, None)])

    async def test_menu_can_delete_a_task_with_an_omitted_title(self):
        self.service.options["accounts"]["one"]["feature_propose"]["tasks"].append(self.owner.id)
        del self.google.row["title"]
        await self.restart()
        target = (await self.lists())[-1]
        task, = await self.search(target)
        with self.assertRaisesRegex(Problem, "invalid_task"):
            await self.propose(target, action="create", title=" ")
        with self.assertRaisesRegex(Problem, "invalid_task"):
            await self.propose(
                target, action="edit", task_id=task.task_id, revision=task.revision, title="",
            )
        await self.menu_tasks("one")
        self.assertIn("Untitled task", self.sent[-1]["message"])
        await self.tap("1")
        self.assertIn("Untitled task", self.sent[-1]["message"])
        self.assertIn("Edit title", self.buttons())
        for unavailable in ("Finish", "Tomorrow", "Next week", "Choose a date"):
            self.assertNotIn(unavailable, self.buttons())
        await self.tap("Delete")
        self.assertEqual(self.book.data["pending"][0]["proposal"]["title"], "")
        for value in ("Permanently delete task", "Untitled task", "Inbox", "Window", "Scheduled day", "Deadline"):
            self.assertIn(value, self.sent[-1]["message"])
        self.assertNotIn("Edit content", self.buttons())
        self.assertFalse(self.google.writes)
        await self.tap("Approve")
        self.assertEqual(self.google.writes, [("DELETE", ITEM, None)])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")

    async def test_menu_can_rename_a_task_with_a_whitespace_title(self):
        self.service.options["accounts"]["one"]["feature_propose"]["tasks"].append(self.owner.id)
        self.google.row["title"] = " \t "
        await self.restart()
        await self.menu_tasks("one")
        await self.tap("1")
        self.assertIn("Delete", self.buttons())
        for unavailable in ("Finish", "Tomorrow", "Next week", "Choose a date"):
            self.assertNotIn(unavailable, self.buttons())
        await self.tap("Edit title")
        await self.reply("Window")
        draft = self.book.data["pending"][0]["proposal"]
        self.assertEqual((draft["action"], draft["title"]), ("edit", "Window"))
        self.assertFalse(self.google.writes)

    async def test_google_page_accepts_one_hundred_maximum_length_multibyte_notes(self):
        target = (await self.lists())[-1]
        notes = "🗓" * 8192
        rows = [
            {**self.google.row, "id": f"item-{i:02}", "title": f"Task {i:02}", "notes": notes}
            for i in range(100)
        ]
        request = self.google.request

        def full_page(method, url, **kwargs):
            if method == "GET" and url == ITEMS:
                self.assertEqual(kwargs["params"]["maxResults"], "100")
                return Response({"items": rows})
            return request(method, url, **kwargs)

        with patch.object(self.google, "request", side_effect=full_page):
            last, = await self.search(target, offset=99)
        self.assertEqual(last.task_id, "item-99")
        self.assertEqual(last.notes_preview, notes[:159] + "…")

    async def test_lists_that_look_the_same_get_a_tag(self):
        adapter = self.providers["one"].runtime_data.tasks
        rows = [{"id": "a", "title": "Мой"}, {"id": "b", "title": "Мои\u0306"}, {"id": "c", "title": "Дом"}]
        with patch.object(tasks.task_data, "pages", return_value=rows):
            labels = [found.label for found in await adapter.lists(self.owner.id, "google")]
        self.assertRegex(labels[0], "^Мой #")
        self.assertRegex(labels[1], "^Мои\u0306 #")
        self.assertEqual(labels[2], "Дом")

    async def test_discovery_paging_search_and_grants(self):
        first, a = await self.lists()
        _, b = await self.lists("two")
        # Lists of the same name have to differ in a review.
        self.assertNotEqual(first.label, a.label)
        self.assertRegex(a.label, "^Inbox #[0-9a-f]{4}$")
        self.assertEqual(a.label, b.label)
        self.assertEqual(a.list_id, "a/b?")
        self.assertNotEqual(a.binding, b.binding)
        self.assertEqual(await self.search(first), [])
        self.assertEqual((await self.search(b))[0].task_id, "i#d")
        self.providers["two"].runtime_data._verify.assert_awaited()
        with self.assertRaises(Problem):
            await self.search(replace(a, list_id="@default"))
        with self.assertRaises(Problem):
            await self.search(replace(a, account="two"))
        with self.assertRaises(Problem):
            await self.search(replace(a, list_id=a.label))
        with self.assertRaises(Problem):
            await tasks.async_lists(self.hass, self.writer.id, "one", source="google")
        with self.assertRaises(Problem):
            await tasks.async_propose(self.hass, self.owner.id, a, action="create", title="No")
        for args in ({"limit": 21}, {"view": "due"}, {"on": "2026-02-29", "view": "due"}):
            with self.assertRaises(Problem):
                await self.search(a, **args)
        hit, = await self.search(a, query="WINDOW", view="due", on="2026-02-04")
        self.assertEqual((hit.scheduled, hit.deadline), ("2026-02-02", "2026-02-04"))
        self.assertEqual(await self.search(a, view="overdue", on="2026-02-04"), [])
        self.assertEqual(await self.search(a, view="overdue", on="2026-02-05"), [hit])
        self.assertEqual((await self.search(a, view="done"))[0].title, "Closed")
        self.assertFalse(self.google.writes)

    async def test_approved_edit_uses_selected_account_with_identical_ids(self):
        _, one = await self.lists("one")
        _, two = await self.lists("two")
        self.assertEqual((one.label, one.list_id), (two.label, two.list_id))
        first, = await self.search(one)
        second, = await self.search(two)
        self.assertEqual((first.task_id, first.revision), (second.task_id, second.revision))
        self.assertEqual((first.title, second.title), ("Open", "Second account"))

        await self.propose(
            two, action="edit", task_id=second.task_id, revision=second.revision,
            notes="Changed only here",
        )
        self.assertIn("Second account", self.sent[-1]["message"])
        self.assertFalse(self.google.writes or self.other_google.writes)
        await self.tap("Approve")
        self.assertEqual(self.other_google.writes, [
            ("PATCH", ITEM, {"notes": "Changed only here"}),
        ])
        self.assertFalse(self.google.writes)
        self.assertEqual(await self.search(one), [first])
        edited, = await self.search(two)
        self.assertEqual(edited.notes_preview, "Changed only here")
        self.assertFalse(self.book.data["pending"])

    async def test_reject_edit_clear_dates_complete_and_replay(self):
        _, target = await self.lists()
        await self.propose(target, action="create", title="Pending only")
        await self.open_menu()
        await self.tap("Tasks")
        self.assertIn("Open", self.sent[-1]["message"])
        self.assertNotIn("Pending only", self.sent[-1]["message"])
        await self.tap("Pending requests")
        await self.tap("1. Create task")
        await self.tap("Reject")
        hit, = await self.search(target)
        await self.propose(
            target, action="edit", task_id=hit.task_id, revision=hit.revision,
            deadline="", scheduled="2026-03-01", title="Updated",
        )
        self.assertIn("Now called: <code>", self.sent[-1]["message"])
        for value in ("Window", "Deadline: No date · now: Wednesday, 4 February 2026",
                      "Sunday, 1 March 2026 · now: Monday, 2 February 2026", "Inbox"):
            self.assertIn(value, self.sent[-1]["message"])
        self.assertFalse(self.google.writes)
        await asyncio.gather(self.tap("Approve"), self.tap("Approve"))
        self.assertEqual(self.google.writes, [("PATCH", ITEM, {
            "title": "Updated", "deadline": None, "due": "2026-03-01T00:00:00.000Z",
        })])
        edited, = await self.search(target, view="due", on="2026-03-01")
        self.assertEqual(edited.title, "Updated")
        self.assertEqual(edited.notes_preview, "Window")
        await self.propose(
            target, action="complete", task_id=edited.task_id, revision=edited.revision,
        )
        await self.tap("Approve")
        self.assertEqual(self.google.writes[-1], ("PATCH", ITEM, {"status": "completed"}))
        self.assertEqual(await self.search(target), [])
        self.assertEqual(len(await self.search(target, view="done")), 2)
        self.assertNotIn("Window", json.dumps(summary(self.providers["one"])))

    async def test_stale_and_conditional_patch(self):
        _, target = await self.lists()
        hit, = await self.search(target)
        await self.propose(target, action="edit", task_id=hit.task_id,
                           revision=hit.revision, notes="Revised")
        self.google.row.update(etag='"v2"', title="Changed")
        await self.tap("Approve")
        self.assertFalse(self.google.writes)
        self.google.failure = "race"
        key = await self.propose(target, action="edit", task_id=hit.task_id,
                                 revision='"v2"', title="Other")
        await self.tap("Approve")
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"][-1]["uncertain"])
        self.assertEqual(len(self.google.writes), 1)

        self.google.failure = "lost"
        await self.open_request(key)
        await self.tap("Approve")
        self.assertEqual(self.google.row["title"], "Other")
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][-1]["uncertain"])
        self.assertEqual(len(self.google.writes), 2)

    async def test_google_insert_after_restart_and_edited_review(self):
        _, target = await self.lists()
        key = await self.propose(target, action="create", title="New", notes="Original",
                                 deadline="2026-03-03", scheduled="2026-03-01")
        await self.restart()
        await self.open_request(key)
        await self.tap("Edit")
        await self.tap("Title")
        await self.reply("Revised title")
        await self.tap("Edit")
        await self.tap("Notes")
        await self.reply("Revised")
        self.assertFalse(self.google.writes)
        for value in ("Revised", "Deadline: Tuesday, 3 March 2026\n", "Scheduled day: Sunday, 1 March 2026\n"):
            self.assertIn(value, self.sent[-1]["message"])
        await self.tap("Approve")
        created, = await self.search(target)
        self.assertEqual((created.title, created.notes_preview), ("Revised title", "Revised"))
        self.assertEqual(created.deadline, "2026-03-03")
        self.assertEqual(len(self.google.writes), 1)
        self.assertFalse(self.book.data["pending"])

    async def test_edit_task_fields_recheck_the_revision_and_keep_the_previous_values(self):
        _, target = await self.lists()
        task, = await self.search(target)
        key = await self.propose(
            target, action="edit", task_id=task.task_id, revision=task.revision, title="Draft title",
        )
        approve = self.decision("Approve")
        original, = self.book.data["pending"]
        for kind, value in (("Title", " "), ("Notes", "x" * 8193)):
            await self.open_request(key)
            await self.tap("Edit")
            await self.tap(kind)
            await self.reply(value)
            self.assertIn("Check the task fields", self.sent[-1]["message"])
            self.assertEqual(self.book.data["pending"], [original])

        await self.open_request(key)
        await self.tap("Edit")
        await self.tap("Title")
        await self.reply("Revised title")
        await self.tap("Edit")
        await self.tap("Notes")
        await self.reply("Revised notes")
        current, = self.book.data["pending"]
        draft = current["proposal"]
        self.assertEqual((draft["title"], draft["content"]), ("Revised title", "Revised notes"))
        self.assertEqual((draft["previous_title"], draft["previous_content"]), (task.title, "Window"))
        before = len(self.sent)
        await self.click(*approve)
        self.assertFalse(self.answer_callback.await_args.kwargs["show_alert"])
        self.assertEqual(len(self.sent), before + 1)
        self.assertEqual(self.sent[-1]["message_id"], approve[1])
        self.assertIn("These buttons were out of date", self.sent[-1]["message"])
        self.assertIn("Approve", self.buttons())

        await self.tap("Edit")
        await self.tap("Title")
        self.google.row["etag"] = '"changed"'
        await self.reply("Stale change")
        self.assertIn("Unavailable", self.sent[-1]["message"])
        self.assertEqual(self.book.data["pending"], [current])
        self.assertFalse(self.google.writes)

    async def test_task_dispatch_requires_reserved_key_and_exact_snapshot(self):
        _, target = await self.lists()
        adapter = self.providers["one"].runtime_data.tasks
        snapshot = adapter._snapshot

        async def verify_dispatch(proposal, *, data=None):
            if data is None:
                for key in (None, "", "unreserved"):
                    with self.assertRaisesRegex(Problem, "no_access"):
                        await adapter.execute(key, proposal)
            else:
                key = self.book.data["pending"][0]["id"]
                with self.assertRaisesRegex(Problem, "no_access"):
                    await adapter.execute(key, replace(proposal))
                with self.assertRaisesRegex(Problem, "no_access"):
                    await asyncio.create_task(adapter.execute(key, proposal))
            return await snapshot(proposal, data=data)

        with patch.object(adapter, "_snapshot", side_effect=verify_dispatch):
            await self.propose(target, action="create", title="Only this review")
            self.assertFalse(self.google.writes)
            await self.tap("Approve")
        self.assertEqual(len(self.google.writes), 1)
        self.assertFalse(self.book.data["pending"])

    async def test_replaced_registration_blocks_task_write_after_authorization(self):
        target, = await self.lists("home", "local")
        await self.propose(target, action="create", title="Do not save")
        entry = self.providers["home"]
        adapter = entry.runtime_data.tasks
        authorize = adapter.can_propose

        async def replace_handler(user_id, source):
            await authorize(user_id, source)
            adapter.unregister()
            telegram.register_handler(
                self.hass, "home", "tasks", adapter.handler, profile=adapter.profile
            )

        with patch.object(adapter, "can_propose", side_effect=replace_handler) as check:
            await self.tap("Approve")
        check.assert_awaited_once()
        self.assertIsNone(self.stores[entry.entry_id].data)
        self.assertTrue(self.book.data["pending"][0]["uncertain"])

    async def test_task_cannot_release_reservation_with_mail_stop_result(self):
        with patch.object(
            tasks.TaskAdapter, "execute", return_value=Outcome.NOT_SUBMITTED
        ) as call:
            await self.restart()
            _, target = await self.lists()
            key = await self.propose(target, action="create", title="No proof")
            await self.tap("Approve")
            await self.open_request(key)
            await self.tap("Check result")
            call.assert_awaited_once()
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(target, action="create", title="No proof")

    async def test_owner_can_confirm_insert_after_requester_deactivation(self):
        _, target = await self.lists()
        key = await self.propose(target, action="create", title="Private", notes="Details")
        provider = self.providers["one"]
        self.google.on_write = lambda: setattr(self.writer, "is_active", False)
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(self.stores[provider.entry_id].data, {
            "identity": provider.unique_id, "binding": target.binding, "items": {},
            "receipts": {key: ["google", target.list_id, ""]},
        })

        await self.restart()
        await self.open_request(key)
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.google.writes), 1)
        self.assertEqual(self.google.writes[0][0], "POST")

    async def test_legacy_task_result_needs_original_receipt_and_live_read_access(self):
        _, target = await self.lists()
        key = await self.propose(target, action="create", title="Private", notes="Details")
        provider = self.providers["one"]
        self.google.on_write = lambda: setattr(self.writer, "is_active", False)
        await self.tap("Approve")
        row, = self.book.data["pending"]
        self.assertTrue(row["uncertain"])
        self.assertIs(row["proposal"].pop("builtin"), True)
        store = self.stores[provider.entry_id]
        original = store.data
        with patch.object(tasks.TaskAdapter, "reconcile") as reconcile:
            await self.restart()
            for changes in (
                {"identity": self.providers["two"].unique_id},
                {"binding": uuid4().hex}, {"receipts": {}},
                {"receipts": {key: ["google", target.list_id, "other"]}},
            ):
                store.data = {**original, **changes}
                await self.open_request(key)
                self.assertNotIn("Details", self.sent[-1]["message"])
                self.assertNotIn("Private", self.sent[-1]["message"])
                await self.tap("Check result")
                self.assertTrue(self.book.data["pending"][0]["uncertain"])
            reconcile.assert_not_awaited()
        store.data = original
        await self.restart()
        provider.data["operations"] = ["tasks_write"]
        await self.open_request(key)
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        provider.data["operations"] = ["tasks_read"]
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(len(self.google.writes), 1)

    async def test_detached_legacy_task_receipt_cannot_move_to_another_connection(self):
        _, target = await self.lists()
        key = await self.propose(target, action="create", title="Once")
        provider = self.providers["one"]
        self.google.on_write = lambda: setattr(self.writer, "is_active", False)
        await self.tap("Approve")
        self.writer.is_active = True
        row, = self.book.data["pending"]
        row["proposal"].pop("builtin")
        self.service.options["telegram_channels"][self.owner.id]["nonce"] = uuid4().hex
        await self.restart()
        self.assertIsNone(self.book.data["unresolved"][key]["builtin"])
        self.assertFalse(self.book.data["pending"])
        original = deepcopy(self.book.data)
        with self.assertRaisesRegex(Problem, "applied"):
            await self.propose(target, action="create", title="Once")
        self.assertFalse(self.book.data["unresolved"])
        self.book.data = original
        replacement = uuid4().hex
        self.service.options["accounts"]["one"]["binding"] = replacement
        provider.data["binding"] = replacement
        # Even a copied request ID on the new connection cannot prove ownership.
        self.stores[provider.entry_id].data["binding"] = replacement
        with patch.object(tasks.TaskAdapter, "reconcile") as reconcile:
            await self.restart()
            with self.assertRaisesRegex(Problem, "uncertain"):
                await self.propose(
                    replace(target, binding=replacement), action="create", title="Once"
                )
            reconcile.assert_not_awaited()
        self.assertIn(key, self.book.data["unresolved"])
        self.assertEqual(len(self.google.writes), 1)

    async def test_patch_receipt_needs_current_read_access_but_no_write_grant(self):
        _, target = await self.lists()
        hit, = await self.search(target)
        key = await self.propose(
            target, action="edit", task_id=hit.task_id, revision=hit.revision, notes="New"
        )
        provider = self.providers["one"]

        def revoke_read():
            provider.data["operations"] = ["tasks_write"]

        self.google.on_write = revoke_read
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertEqual(self.stores[provider.entry_id].data["receipts"], {
            key: ["google", target.list_id, hit.task_id],
        })
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        provider.data["operations"] = ["tasks_read"]
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(self.book.data["history"][0]["status"], "applied")
        self.assertEqual(self.google.writes, [("PATCH", ITEM, {"notes": "New"})])

    async def test_post_response_status_loss_requires_fresh_owner_verification(self):
        _, target = await self.lists()
        await self.propose(target, action="create", title="Confirmed remotely")
        runtime = self.providers["one"].runtime_data
        self.google.on_write = lambda: setattr(runtime, "status", "unavailable")
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        runtime._verify.side_effect = Problem("unavailable")
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        runtime._verify.side_effect = None
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(len(self.google.writes), 1)

    async def test_detached_insert_receipt_stays_with_original_connection(self):
        _, target = await self.lists()
        key = await self.propose(target, action="create", title="Only once")
        original = self.providers["one"]
        self.google.on_write = lambda: set_binding(self.hass, self.service, "one")
        await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        saved = self.stores[original.entry_id].data
        self.assertEqual(saved["binding"], target.binding)
        self.assertIn(key, saved["receipts"])

        await self.stop(self.service)
        await self.stop(original)
        self.entries.pop(original.entry_id)
        self.add_profile("one")
        replacement = self.providers["one"]
        replacement.unique_id = original.unique_id
        self.service.options["accounts"]["one"]["identity"] = original.unique_id
        await self.start(replacement)
        await self.start(self.service)
        self.assertIn(key, self.book.data["unresolved"])
        await self.open_pending()
        self.assertNotIn(VIEW + key, self.actions())
        await self.assert_used(VIEW + key)
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(
                replace(target, binding=replacement.data["binding"]),
                action="create", title="Only once",
            )
        self.assertIsNone(self.stores[replacement.entry_id].data)
        self.assertEqual(len(self.google.writes), 1)

    async def test_uncertain_insert_never_resends(self):
        _, target = await self.lists()
        self.google.failure = "lost"
        key = await self.propose(target, action="create", title="Lost")
        await self.tap("Approve")
        await self.restart()
        await self.open_request(key)
        await self.tap("Check result")
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(target, action="create", title="Lost")
        self.assertEqual(len(self.google.writes), 1)
        self.assertEqual(self.google.writes[0][:2], ("POST", ITEMS))

    async def test_mismatched_response_cannot_confirm(self):
        _, target = await self.lists()
        self.google.failure = "mismatch"
        await self.propose(target, action="create", title="Check")
        await self.tap("Approve")
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        self.assertIsNone(self.stores[self.providers["one"].entry_id].data)
        self.assertEqual(len(self.google.writes), 1)

    async def test_local_only_identity_restart_removal_and_reuse(self):
        e = self.providers["home"]
        with self.assertRaises(Problem):
            await self.lists("home", "google")
        with self.assertRaises(Problem):
            await self.lists("one", "local")
        target, = await self.lists("home", "local")
        self.assertIn("no sync", target.label)
        self.assertEqual(e.data["operations"], [])
        with self.assertRaises(Problem):
            await self.propose(replace(target, source="google"), action="create", title="No")
        key = await self.propose(target, action="create", title="Local", notes="Private",
                                 deadline="2026-02-09")
        self.assertEqual(await self.search(target), [])
        proposal = Proposal.load(self.book.data["pending"][0]["proposal"])
        with self.assertRaisesRegex(Problem, "no_access"):
            await e.runtime_data.tasks.execute(key, proposal)
        self.assertEqual(await self.search(target), [])
        await self.restart()
        await self.open_request(key)
        await self.tap("Approve")
        await self.restart()
        self.assertEqual(
            await e.runtime_data.tasks.reconcile(key, proposal), Outcome.APPLIED
        )
        hit, = await self.search(target)
        self.assertEqual(hit.notes_preview, "Private")
        await self.propose(target, action="complete", task_id=hit.task_id,
                           revision=hit.revision)
        await self.tap("Approve")
        self.assertEqual(len(await self.search(target, view="done")), 1)
        self.assertFalse(self.google.calls)
        await self.stop(e)
        self.entries.pop(e.entry_id)
        await async_remove_entry(self.hass, e)
        self.assertIsNone(self.stores[e.entry_id].data)
        self.add_profile("home", "yandex", local=True)
        await self.start(self.providers["home"])
        with self.assertRaises(Problem):
            await self.search(target)
        new, = await self.lists("home", "local")
        self.assertNotEqual(new.list_id, target.list_id)
        self.assertEqual(await self.search(new), [])

    @patch.object(tasks, "_LOCAL_TASK_LIMIT", 1)
    async def test_local_capacity_checked_before_reservation_and_at_intake(self):
        target, = await self.lists("home", "local")
        first = await self.propose(target, action="create", title="Last slot")
        blocked = await self.propose(target, action="create", title="No room")
        await self.open_request(first)
        await self.tap("Approve")
        store = self.stores[self.providers["home"].entry_id]
        self.assertEqual(list(store.data["receipts"]), [first])

        with patch.object(store, "async_save", wraps=store.async_save) as save:
            await self.open_request(blocked)
            await self.tap("Approve")
            pending, = self.book.data["pending"]
            self.assertEqual(pending["id"], blocked)
            self.assertFalse(pending["uncertain"])
            await self.open_request(blocked)
            await self.tap("Reject")
            self.assertFalse(self.book.data["pending"])

            await self.restart()
            with self.assertRaisesRegex(Problem, "unavailable"):
                await self.propose(target, action="create", title="Still full")
            self.assertFalse(self.book.data["pending"])
            save.assert_not_awaited()

        hit, = await self.search(target)
        self.assertEqual(hit.title, "Last slot")
        await self.propose(target, action="edit", task_id=hit.task_id,
                           revision=hit.revision, title="Edited")
        await self.tap("Approve")
        edited, = await self.search(target)
        self.assertEqual(edited.title, "Edited")
        await self.propose(target, action="complete", task_id=edited.task_id,
                           revision=edited.revision)
        await self.tap("Approve")
        done, = await self.search(target, view="done")
        self.assertEqual(done.task_id, hit.task_id)
        self.assertEqual(len(store.data["items"]), 1)

    async def test_store_save_and_readback_sanitize_errors_and_allow_cancellation(self):
        e = self.providers["home"]
        data = await task_data.load(self.hass, e)
        store = self.stores[e.entry_id]
        for method in ("async_save", "async_load"):
            with self.subTest(method=method), patch.object(store, method) as operation:
                operation.side_effect = OSError("private")
                with self.assertRaisesRegex(Problem, "^unavailable$") as error:
                    await task_data.save(self.hass, e, data)
                self.assertTrue(error.exception.__suppress_context__)
                operation.side_effect = asyncio.CancelledError
                with self.assertRaises(asyncio.CancelledError):
                    await task_data.save(self.hass, e, data)

    async def test_task_store_rejects_stale_binding_before_writing(self):
        provider = self.providers["one"]
        snapshot = await task_data.load(self.hass, provider)
        provider.data = {**provider.data, "binding": uuid4().hex}
        with self.assertRaisesRegex(Problem, "unavailable"):
            await task_data.save(self.hass, provider, snapshot)
        self.assertIsNone(self.stores[provider.entry_id].data)

    async def test_dropped_google_receipt_never_confirms_or_retries(self):
        _, target = await self.lists()
        key = await self.propose(target, action="create", title="No receipt")
        store = task_data.store(self.hass, self.providers["one"])
        store.drop = True
        await self.tap("Approve")
        store.drop = False
        self.assertIsNone(store.data)
        await self.restart()
        await self.open_request(key)
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(target, action="create", title="No receipt")
        self.assertEqual(len(self.google.writes), 1)

    async def test_failed_receipt_readback_blocks_until_reconciled(self):
        _, target = await self.lists()
        await self.propose(target, action="create", title="New")
        store = task_data.store(self.hass, self.providers["one"])
        with patch.object(store, "async_load", side_effect=[None, OSError("private")]):
            await self.tap("Approve")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        await self.tap("Check result")
        self.assertFalse(self.book.data["pending"])
        self.assertEqual(len(self.google.writes), 1)

    async def test_local_missing_receipt_stays_blocked_after_restart(self):
        target, = await self.lists("home", "local")
        key = await self.propose(target, action="create", title="Unconfirmed")
        store = self.stores[self.providers["home"].entry_id]
        store.drop = True
        await self.tap("Approve")
        store.drop = False
        await self.restart()
        await self.open_request(key)
        await self.tap("Check result")
        self.assertTrue(self.book.data["pending"][0]["uncertain"])
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose(target, action="create", title="Unconfirmed")
        self.assertEqual(await self.search(target), [])

    async def test_disable_enable_revoke_and_language(self):
        e = self.providers["one"]
        profile = self.service.options["accounts"]["one"]
        _, target = await self.lists()
        await self.propose(target, action="create", title="Blocked")
        self.writer.is_active = False
        await self.tap("Approve")
        self.assertFalse(self.google.writes)
        self.owner.is_active = False
        with self.assertRaises(Problem):
            await self.search(target)
        self.owner.is_active = self.writer.is_active = True
        await self.stop(self.service)
        profile["features"] = []
        await self.start(self.service)
        self.assertIsNone(e.runtime_data.tasks)
        await self.stop(self.service)
        profile["features"] = ["tasks"]
        self.service.options["language"] = "ru"
        await self.start(self.service)
        home = self.providers["home"].runtime_data.tasks
        self.assertIn("Яндекса", (await home.browse("tasks", None)).notes[0])
        self.assertIn("без синхронизации", (await self.lists("home", "local"))[0].label)
        await self.propose(target, action="create", title="Test", deadline="2026-02-10")
        self.assertIn("Создать задачу", self.sent[-1]["message"])
        self.assertIn("Крайний срок", self.sent[-1]["message"])
        e.data["operations"] = ["tasks_read"]
        with self.assertRaises(Problem):
            await self.propose(target, action="create", title="No")
        self.assertTrue(await self.search(target))
        e.data["operations"] = ["tasks_write"]
        await self.restart()
        self.assertIsNone(e.runtime_data.tasks)
        self.assertFalse(self.google.writes)

    async def test_local_and_remote_do_not_substitute_for_missing_permissions(self):
        e = self.providers["one"]
        await self.stop(self.service)
        self.service.options["accounts"]["one"]["local_tasks"] = True
        e.data["token"]["scope"] = ""
        await self.start(self.service)
        self.assertEqual(e.runtime_data.tasks.sources, ("local",))
        target, = await self.lists("one", "local")
        with self.assertRaisesRegex(Problem, "unsupported_tasks"):
            await self.lists("one")
        with self.assertRaises(Problem):
            await self.propose(replace(target, source="google"), action="create", title="No")
        e.runtime_data._verify.side_effect = Problem("unavailable")
        with self.assertRaises(Problem):
            await self.search(target)
        self.assertFalse(self.google.calls)

    async def test_options_replaced_while_forwarding_dashboard(self):
        await self.stop(self.service)
        self.service.options["accounts"]["one"]["task_reader"] = self.owner.id

        async def revoke(entry, platforms):
            accounts = dict(entry.options["accounts"])
            accounts["one"] = {
                **accounts["one"], "features": ["tasks", "mail"],
                "feature_read": {"mail": [self.owner.id]}, "task_reader": None,
            }
            entry.options = {**entry.options, "accounts": accounts, "language": "ru"}

        entries = self.hass.config_entries
        entries.async_forward_entry_setups.side_effect = revoke
        await self.start(self.service)
        self.assertIsNone(self.providers["one"].runtime_data.tasks)
        self.assertEqual(self.service.runtime_data.language, "ru")
        self.assertTrue(await self.lists("two"))
        await self.open_menu()
        await self.tap("Задачи")
        self.assertIn("Задачи", self.sent[-1]["message"])
        await self.stop(self.service)
        entries.async_forward_entry_setups.assert_awaited_once_with(self.service, ["todo"])
        entries.async_unload_platforms.assert_awaited_once_with(self.service, ["todo"])

    async def enable_both_dashboards(self):
        await self.stop(self.service)
        profile = self.service.options["accounts"]["one"]
        profile.update(
            features=["calendars", "tasks"], calendars=["team"],
            published=["team"], task_reader=self.owner.id,
        )
        data = self.providers["one"].data
        data["operations"].append("calendar_read")
        data["token"]["scope"] += " " + GOOGLE + "calendar.events.readonly"

    async def test_both_dashboards_use_one_snapshot_and_retry_failed_teardown(self):
        await self.enable_both_dashboards()
        await self.start(self.service)
        entries = self.hass.config_entries
        platforms = ["calendar", "todo"]
        entries.async_forward_entry_setups.assert_awaited_once_with(self.service, platforms)
        adapter = self.providers["one"].runtime_data.tasks
        self.assertIs(adapter.options, self.service.options)
        self.assertIsNone(self.providers["one"].runtime_data.meetings)
        reviews = telegram.get_reviews(self.hass, owner_id=self.owner.id)
        entries.async_unload_platforms.return_value = False
        self.assertFalse(await async_unload_entry(self.hass, self.service))
        entries.async_unload_platforms.assert_awaited_once_with(self.service, platforms)
        self.assertIs(telegram.get_reviews(self.hass, owner_id=self.owner.id), reviews)
        adapter.current()

        entries.async_unload_platforms.reset_mock()
        entries.async_unload_platforms.return_value = True
        set_binding(self.hass, self.service, "one")
        with self.assertRaises(Problem):
            adapter.current()
        await self.stop(self.service)
        entries.async_unload_platforms.assert_awaited_once_with(self.service, platforms)
        await self.start(self.service)
        entries.async_forward_entry_setups.assert_awaited_once()
        self.assertIsNone(self.providers["one"].runtime_data.tasks)
        self.providers["two"].runtime_data.tasks.current()

    async def test_binding_replaced_while_forwarding_both_dashboards(self):
        _, target = await self.lists("two")
        key = await self.propose(target, action="create", title="Retained")
        await self.enable_both_dashboards()
        entries = self.hass.config_entries

        async def disconnect(service, platforms):
            self.assertIsNone(telegram.get_reviews(self.hass, owner_id=self.owner.id))
            self.assertIsNone(self.providers["one"].runtime_data.tasks)
            set_binding(self.hass, service, "one")

        entries.async_forward_entry_setups.side_effect = disconnect
        await self.start(self.service)
        for operation in (entries.async_forward_entry_setups, entries.async_unload_platforms):
            operation.assert_awaited_once_with(self.service, ["calendar", "todo"])
        profile = self.service.runtime_data.accounts["one"]
        self.assertFalse(profile.published or profile.task_reader or profile.connection)
        self.assertIsNone(self.providers["one"].runtime_data.tasks)
        self.assertEqual([r["id"] for r in self.book.data["pending"]], [key])
        await self.open_request(key)
        await self.tap("Approve")
        self.assertFalse(self.google.writes)
        self.assertEqual(len(self.other_google.writes), 1)
        await self.stop(self.service)
        entries.async_unload_platforms.assert_awaited_once()

    async def test_partial_forward_failure_rolls_back_before_retry(self):
        await self.enable_both_dashboards()
        entries = self.hass.config_entries
        entries.async_forward_entry_setups.side_effect = OSError
        with self.assertRaises(OSError):
            await self.start(self.service)
        entries.async_unload_platforms.assert_awaited_once_with(
            self.service, ["calendar", "todo"]
        )
        self.assertIsNone(telegram.get_reviews(self.hass, owner_id=self.owner.id))
        self.assertIsNone(self.providers["one"].runtime_data.tasks)
        entries.async_forward_entry_setups.side_effect = None
        await self.start(self.service)
        self.providers["one"].runtime_data.tasks.current()
        await self.stop(self.service)
        self.assertEqual(entries.async_unload_platforms.await_count, 2)

    async def test_provider_reload_invalidates_only_its_approval_buttons(self):
        _, target = await self.lists()
        key = await self.propose(target, action="create", title="Reopen")
        first = self.providers["one"]
        other = self.providers["two"].runtime_data.tasks
        release = first.runtime_data.tasks.unregister
        await self.stop(first)
        await self.start(first)
        release()
        other.current()
        await self.tap("Approve")
        self.assertFalse(self.google.writes)
        await self.open_request(key)
        await self.tap("Approve")
        self.assertEqual(len(self.google.writes), 1)

    async def test_user_removed_during_verification_never_reads_a_task_page(self):
        def remove_reader(hass, provider):
            self.users.pop(self.owner.id)

        self.providers["one"].runtime_data._verify.side_effect = remove_reader
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.lists()
        self.assertFalse(self.google.calls)

    async def test_operation_revoked_during_final_user_check_prevents_task_read(self):
        provider = self.providers["one"]

        def revoke(user_id):
            if provider.runtime_data.granted:
                provider.data["operations"].clear()
            return self.users[user_id]

        self.hass.auth.async_get_user.side_effect = revoke
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.lists()
        self.assertFalse(self.google.calls)

    async def test_late_task_page_survives_a_token_refresh_but_no_other_change(self):
        provider = self.providers["one"]
        original = provider.data

        def replace(**changes):
            async def renew(*args, **kwargs):
                provider.data = {**original, **changes}
                return {"items": [{"id": "old", "title": "Previous session"}]}

            return patch.object(task_data, "request", side_effect=renew)

        with replace(token={**original["token"], "access_token": "synthetic-refreshed"}):
            self.assertTrue(await self.lists())
        for changes in (
            {"binding": "another-account"},
            {"operations": []},
            {"token": {**original["token"], "scope": "openid"}},
            {"token": None},
        ):
            provider.data = original
            with self.subTest(changes=changes), replace(**changes):
                with self.assertRaisesRegex(Problem, "no_access|detached"):
                    await self.lists()
        provider.data = original
        self.assertEqual(len(await self.lists()), 2)

    async def test_dashboard_opt_in_clears_on_grant_removal(self):
        await self.stop(self.service)
        profile = self.service.options["accounts"]["one"]
        profile["task_reader"] = self.owner.id
        await self.start(self.service)
        self.hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
            self.service, ["todo"]
        )
        await self.stop(self.service)
        self.hass.config_entries.async_unload_platforms.assert_awaited_once()
        updated = account_options(profile, {
            "features": ["tasks"], "task_reader": self.owner.id,
        }, {self.owner.id: "Reader"})
        self.assertIsNone(updated["task_reader"])

    async def dashboard(self, *accounts):
        from custom_components.secretary import todo

        await self.stop(self.service)
        for name in accounts:
            self.service.options["accounts"][name]["task_reader"] = self.owner.id
        await self.start(self.service)
        entities = []
        with (
            patch.object(todo, "async_call_later", return_value=lambda: None) as timer,
            patch.object(todo, "async_track_time_interval", return_value=lambda: None),
        ):
            await todo.async_setup_entry(self.hass, self.service, entities.extend)
        return entities, timer.call_args.args[2]

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_dashboard_local_store_failure_and_recovery(self):
        from homeassistant.exceptions import HomeAssistantError

        self.service.options["accounts"]["one"]["local_tasks"] = True
        entities, refresh = await self.dashboard("one", "two")
        target, = await self.lists("one", "local")
        await self.propose(target, action="create", title="Local")
        await self.tap("Approve")
        await refresh()
        local, _, first, _, second = entities
        self.assertEqual(local.todo_items[0].summary, "Local")
        store = self.stores[self.providers["one"].entry_id]
        for error in (OSError, HomeAssistantError):
            self.google.row["title"] += " updated"
            self.other_google.row["title"] += " updated"
            with patch.object(store, "async_load", side_effect=error("private")):
                await refresh()
            self.assertFalse(local.available)
            self.assertIsNone(local.todo_items)
            self.assertEqual(first.todo_items[-1].summary, self.google.row["title"])
            self.assertEqual(second.todo_items[-1].summary, self.other_google.row["title"])
            await refresh()
            self.assertEqual(local.todo_items[0].summary, "Local")

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_dashboard_timeout_does_not_starve_later_lists_or_accounts(self):
        from custom_components.secretary import todo

        entities, refresh = await self.dashboard("one", "two")
        adapter = self.providers["one"].runtime_data.tasks
        read = adapter.items
        attempts = []

        async def slow_first(user, target):
            attempts.append(target.list_id)
            if target.list_id == "another":
                await asyncio.sleep(0.1)
            return await read(user, target)

        with (
            patch.object(todo, "_READ_TIMEOUT", 0.01),
            patch.object(adapter, "items", slow_first),
        ):
            for title in ("Open", "Updated"):
                self.google.row["title"] = title
                await asyncio.gather(refresh(), refresh())
                self.assertEqual(len(entities), 3)
                self.assertEqual(
                    {e.todo_items[-1].summary for e in entities if e.todo_items},
                    {title, "Second account"},
                )
        self.assertEqual(attempts, ["another", "a/b?"] * 2)

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_read_only_dashboard_refresh_and_revocation(self):
        from homeassistant.components.todo import TodoItemStatus, TodoListEntity

        entities, refresh = await self.dashboard("one")
        await refresh()
        self.assertEqual(len(entities), 2)
        entity = entities[1]
        self.assertIsInstance(entity, TodoListEntity)
        self.assertEqual(entity.supported_features, 0)
        item = entity.todo_items[-1]
        self.assertEqual(item.uid, "i#d")
        self.assertIn("2026-02-02", item.description)
        self.assertIn("Window", item.description)
        self.assertEqual(item.due, date(2026, 2, 4))
        self.google.row.update(status="completed", title="Edited")
        await entity.async_update()
        self.assertEqual(entity.todo_items[-1].status, TodoItemStatus.COMPLETED)
        self.assertEqual(entity.todo_items[-1].summary, "Edited")
        self.owner.is_active = False
        self.assertFalse(entity.available)
        self.assertIsNone(entity.todo_items)
        self.assertFalse(self.google.writes)
