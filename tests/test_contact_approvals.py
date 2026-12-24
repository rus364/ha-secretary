"""Synthetic provider and private Telegram checks for contact approvals."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary import contact_data, contacts, telegram
from custom_components.secretary.approvals import Book, Proposal, status_key
from custom_components.secretary.assist_scope import run
from custom_components.secretary.contact_fields import ContactChange, ContactKey, ContactValue
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import GOOGLE

if __package__:
    from . import test_tasks as harness
    from .test_telegram import MemoryStore, private_chat, telegram_options, user
else:
    import test_tasks as harness
    from test_telegram import MemoryStore, private_chat, telegram_options, user


class People:
    def __init__(self):
        self.origin = {"id": "p1", "type": "CONTACT"}
        self.card = self.saved(
            names=[{"givenName": "Robin", "familyName": "Fox"}],
            biographies=[{"value": "Owner-only note"}],
            emailAddresses=[{"value": "robin@example.invalid"}],
            phoneNumbers=[{"value": "+15550100001"}],
            addresses=[{"streetAddress": "Synthetic Street"}],
        )
        self.writes = []
        self.on_change = None
        self.on_read = None

    def saved(self, **fields):
        return {
            "resourceName": "people/p1",
            "metadata": {"sources": [{**self.origin, "etag": uuid4().hex}]},
            **{
                group: [{**row, "metadata": {"source": self.origin}} for row in rows]
                for group, rows in fields.items()
            },
        }

    def request(self, method, url, *, params, json, **kwargs):
        if method == "GET":
            if self.on_read:
                self.on_read()
            if self.card is None:
                return harness.Response({}, 404)
            return harness.Response({
                key: deepcopy(value) for key, value in self.card.items()
                if key == "resourceName" or key in params["personFields"].split(",")
            })
        self.writes.append((method, deepcopy(json)))
        if method == "DELETE":
            self.card = None
        else:
            if method == "PATCH":
                assert json["metadata"]["sources"] == self.card["metadata"]["sources"]
            original = {key: value for key, value in (self.card or {}).items()
                        if key not in ("metadata", "resourceName")} if method == "PATCH" else {}
            self.card = self.saved(**{
                **original, **{key: value for key, value in json.items()
                              if key not in ("metadata", "resourceName")},
            })
        if self.on_change:
            self.on_change()
        return harness.Response(deepcopy(self.card), 204 if method == "DELETE" else 200)


class ContactApprovalsTest(harness.ProviderChat, unittest.IsolatedAsyncioTestCase):
    start = harness.TaskTest.start
    stop = harness.TaskTest.stop
    restart = harness.TaskTest.restart

    async def asyncSetUp(self):
        self.owner, self.writer = user(), user()
        self.users = {u.id: u for u in (self.owner, self.writer)}
        self.chat, self.book = private_chat(), MemoryStore()
        self.mock_provider_chat()
        binding, identity = uuid4().hex, uuid4().hex
        self.profile = {
            "provider": "google", "features": ["contacts"], "binding": binding,
            "identity": identity, "owner_id": self.owner.id,
            "feature_read": {"contacts": [self.owner.id, self.writer.id]},
            "feature_propose": {"contacts": [self.owner.id, self.writer.id]},
        }
        self.service = harness.entry(unique_id=DOMAIN, data={}, options={
            "accounts": {"home": self.profile}, **telegram_options(self.owner.id, self.chat),
        })
        self.provider = harness.entry(unique_id=identity, data={
            "profile": "home", "provider": "google", "binding": binding,
            "operations": ["contacts_read", "contacts_write"], "service_id": self.service.entry_id,
            "token": {"scope": GOOGLE + "contacts", "access_token": "fixture"},
        })
        self.providers = {"home": self.provider}
        self.entries = {e.entry_id: e for e in (self.service, self.provider)}
        self.hass = NS(
            data={}, config=NS(language="en", time_zone="UTC"),
            auth=NS(
                async_get_user=AsyncMock(side_effect=self.users.get),
                async_get_users=AsyncMock(side_effect=lambda: list(self.users.values())),
            ),
            config_entries=NS(
                async_entries=lambda _: list(self.entries.values()),
                async_get_entry=self.entries.get,
                async_update_entry=lambda e, **kw: vars(e).update(kw),
            ),
        )
        self.people = People()
        self.enterContext(patch.object(contact_data, "_session", return_value=self.people))
        await self.start(self.service)
        await self.start(self.provider)
        self.target = ContactKey(binding, self.people.card["resourceName"])
        self.abook = ContactKey(binding, "google-contacts")

    @property
    def reviews(self):
        return telegram.get_reviews(self.hass, account="home")

    def propose(self, action, change=None):
        create = action == "create"
        return contacts.async_propose_contact(
            self.hass, self.writer.id, "home", self.abook if create else self.target,
            action=action, change=change,
            revision="" if create else self.people.card["metadata"]["sources"][0]["etag"],
        )

    async def test_create_edit_delete_and_escaped_full_values(self):
        key = await self.propose("create", ContactChange(given_name="Robin", note="<b>draft</b>"))
        self.assertIn("Create contact", self.sent[-1]["message"])
        self.assertIn("&lt;b&gt;draft&lt;/b&gt;", self.sent[-1]["message"])
        self.assertEqual(self.people.writes, [])
        approve = self.decision("Approve")
        await self.click(*approve)
        await self.assert_stale_alert(*approve)
        self.assertEqual((await self.reviews.status(self.writer.id, status_key(key)))[0], "applied")

        await self.propose("edit", ContactChange(add_emails=(ContactValue("r@example.invalid"),)))
        self.assertIn("r@example.invalid", self.sent[-1]["message"])
        self.assertIn("Before", self.sent[-1]["message"])
        await self.tap("Approve")
        self.people.card["addresses"] = [{
            "streetAddress": "Synthetic Street", "metadata": {"source": self.people.origin},
        }]
        await self.propose("delete")
        self.assertIn("Delete contact", self.sent[-1]["message"])
        self.assertIn("Synthetic Street", self.sent[-1]["message"])
        self.assertIn("r@example.invalid", self.sent[-1]["message"])
        await self.tap("Approve")
        self.assertEqual([verb for verb, _ in self.people.writes], ["POST", "PATCH", "DELETE"])
        self.assertIsNone(self.people.card)

    async def test_russian_field_menu_and_assist_revision_preserve_authorship(self):
        self.service.options = {**self.service.options, "language": "ru"}
        await self.restart()
        key = await self.propose("edit", ContactChange(nickname="Requested"))
        request = self.reviews._book.pending[key]
        self.assertIn("Изменить контакт", self.sent[-1]["message"])
        await self.tap(self.reviews._channel.menu.label("edit_fields"))
        await self.tap("Заметка")
        await self.reply("Owner-only replacement")
        self.assertIn("Owner-only replacement", self.sent[-1]["message"])
        await run(self.hass, NS(user_id=self.writer.id), "prepare", {
            "action": "revise", "request": status_key(key), "add_email": "another@example.invalid",
            "remove_phone": "+15550100001",
        })
        result, _ = await run(self.hass, NS(user_id=self.writer.id), "status", {})
        draft = result["items"][0]
        self.assertEqual(draft["untrusted_values"], {
            "nickname": "Requested", "add_email": ["another@example.invalid"],
            "remove_phone": ["+15550100001"],
        })
        self.assertNotIn("Owner-only", json.dumps(draft))
        self.assertEqual(self.reviews._book.pending[key].expires, request.expires)
        await self.tap(self.reviews._channel.menu.label("approve"))
        self.assertEqual(len(self.people.writes), 1)
        self.assertEqual(self.people.card["phoneNumbers"], [])

    async def test_changed_card_requires_second_approval_and_already_applied_is_done(self):
        key = await self.propose("edit", ContactChange(note="Requested note"))
        self.people.card["metadata"]["sources"][0]["etag"] = "changed"
        self.people.card["biographies"][0]["value"] = "Concurrent note"
        await self.tap("Approve")
        self.assertIn("Concurrent note", self.sent[-1]["message"])
        self.assertIn("Requested note", self.sent[-1]["message"])
        self.assertEqual(self.people.writes, [])
        self.people.card["metadata"]["sources"][0]["etag"] = "same change"
        self.people.card["biographies"][0]["value"] = "Requested note"
        await self.tap("Approve")
        self.assertEqual(self.people.writes, [])
        self.assertEqual((await self.reviews.status(self.writer.id, status_key(key)))[0], "applied")

    async def test_revoke_writer_owner_and_operation_while_approval_is_pending(self):
        for lost in ("requester", "owner", "operation"):
            with self.subTest(lost=lost):
                key = await self.propose("edit", ContactChange(note=lost))
                old_options, old_data = self.service.options, self.provider.data
                if lost == "operation":
                    self.provider.data = {**old_data, "operations": ["contacts_read"]}
                else:
                    profile = deepcopy(self.profile)
                    user_id = self.writer.id if lost == "requester" else self.owner.id
                    profile["feature_read"]["contacts"].remove(user_id)
                    self.service.options = {**old_options, "accounts": {"home": profile}}
                await self.tap("Approve")
                self.assertEqual(self.people.writes, [])
                self.service.options, self.provider.data = old_options, old_data
                await self.open_request(key)
                await self.tap(self.reviews._channel.menu.label("reject"))

    async def test_uncertain_with_receipt_recovers_after_restart(self):
        def lost():
            raise TimeoutError

        key = await self.propose("edit", ContactChange(note="Possible write"))
        self.people.on_change = lost
        await self.tap("Approve")
        self.assertIn("did not confirm", self.sent[-1]["message"])
        self.assertIsNotNone(self.reviews._book.pending[key].proposal.contact.receipt)
        self.assertEqual(len(self.people.writes), 1)
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose("edit", ContactChange(note="Possible write"))
        await self.restart()
        await self.open_request(key)
        self.assertNotIn("Approve", self.buttons())
        await self.tap("Check result")
        self.assertEqual(len(self.people.writes), 1)
        self.assertEqual((await self.reviews.status(self.writer.id, status_key(key)))[0], "applied")

    async def test_grant_lost_during_final_provider_read_blocks_dispatch(self):
        await self.propose("edit", ContactChange(note="Synthetic update"))
        reads = 0

        def revoke():
            nonlocal reads
            reads += 1
            if reads == 2:
                self.writer.is_active = False

        self.people.on_read = revoke
        await self.tap("Approve")
        self.assertEqual(reads, 2)
        self.assertEqual(self.people.writes, [])

    async def test_telegram_conversation_shows_reply_hint_and_hides_edit_button(self):
        runner = NS(chat=NS(enabled=lambda _: True))
        with patch.object(self.reviews, "_watch_runner", return_value=runner):
            await self.propose("edit", ContactChange(note="Draft"))
        self.assertIn(self.reviews._channel.menu.label("review_reply_hint"), self.sent[-1]["message"])
        self.assertNotIn(self.reviews._channel.menu.label("edit_fields"), self.buttons())
        self.assertIn("Approve", self.buttons())

    async def test_unrenderable_attachment_blocks_delete(self):
        self.people.card["photos"] = [{
            "url": "https://example.invalid/fixture.png", "metadata": {"source": self.people.origin},
        }]
        await self.propose("delete")
        self.assertIn("Approval is unavailable", self.sent[-1]["message"])
        self.assertNotIn("Approve", self.buttons())
        await self.tap("Reject")
        self.assertEqual(self.people.writes, [])

    async def test_interrupted_after_reservation_stays_unknown_without_receipt(self):
        def interrupted():
            raise asyncio.CancelledError

        key = await self.propose("edit", ContactChange(note="Interrupted"))
        self.people.on_change = interrupted
        with self.assertRaises(asyncio.CancelledError):
            await self.tap("Approve")
        await self.restart()
        await self.open_request(key)
        self.assertNotIn("Approve", self.buttons())
        await self.tap("Check result")
        self.assertTrue(self.reviews._book.pending[key].uncertain)
        self.assertEqual(len(self.people.writes), 1)

    async def test_new_large_card_is_refused_and_grown_card_has_no_approve(self):
        with self.assertRaisesRegex(Problem, "too_long"):
            await self.propose("create", ContactChange(note="x" * 4096))
        key = await self.propose("edit", ContactChange(note="Small"))
        self.people.card["metadata"]["sources"][0]["etag"] = "changed"
        self.people.card["biographies"][0]["value"] = ">" * 4096
        await self.tap("Approve")
        self.assertNotIn("Approve", self.buttons())
        self.assertEqual(self.people.writes, [])
        self.assertIn(key, self.reviews._book.pending)

    async def test_expiry_disables_provider_write(self):
        key = await self.propose("edit", ContactChange(note="Expires"))
        request = self.reviews._book.pending[key]
        with patch("custom_components.secretary.review._now", return_value=request.expires):
            await self.reviews.expire()
            await self.tap("Approve")
        self.assertEqual(self.people.writes, [])
        self.assertEqual(self.reviews._book.history[0].status, "expired")

    async def test_provider_adjustments_include_stored_values(self):
        def adjust():
            self.people.card["names"][0]["unstructuredName"] = "Provider spelling"
            self.people.card["names"][0]["displayName"] = "Reviewed spelling"

        self.people.on_change = adjust
        await self.propose("edit", ContactChange(display_name="Reviewed spelling"))
        await self.tap("Approve")
        self.assertIn("stored these fields differently", self.sent[-1]["message"])
        self.assertIn("Display name", self.sent[-1]["message"])
        self.assertIn("Provider spelling", self.sent[-1]["message"])

    async def test_old_stored_proposal_and_malformed_contact(self):
        key = await self.propose("edit", ContactChange(note="Round trip"))
        saved = self.book.data["pending"][0]["proposal"]
        self.assertEqual(Book.load(self.book.data).pending[key].proposal, self.reviews._book.pending[key].proposal)
        older = {k: v for k, v in saved.items() if k != "contact"}
        older.update(feature="tasks", source="local", title="Older task")
        self.assertIsNone(Proposal.load(older).contact)
        for update in ({"bogus": "value"}, {"name": "x" * 513}):
            with self.assertRaises(ValueError):
                Proposal.load({**saved, "contact": {**saved["contact"], **update}})
