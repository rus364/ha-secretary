"""Synthetic provider and private Telegram checks for contact approvals."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from importlib.util import find_spec
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from custom_components.secretary import accounts, contact_data, contacts, telegram
from custom_components.secretary.approvals import Book, Proposal, status_key
from custom_components.secretary.assist_scope import run
from custom_components.secretary.contact_fields import ContactChange, ContactKey, ContactValue
from custom_components.secretary.contact_review import ContactReview, revise_contact
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import GOOGLE, digest
from custom_components.secretary.telegram_ui import Screen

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
        self.refusal = None
        self.groups = {}

    def saved(self, **fields):
        return {
            "resourceName": "people/p1",
            "metadata": {"sources": [{**self.origin, "etag": uuid4().hex}]},
            **{
                group: [{**row, "metadata": {"source": self.origin}} for row in rows]
                for group, rows in fields.items()
            },
        }

    def request(self, method, url, *, params, json=None, **kwargs):
        if method == "GET":
            if url.endswith("contactGroups:batchGet"):
                return harness.Response({"responses": [
                    {"requestedResourceName": key, "contactGroup": self.groups[key]}
                    for label, key in params if label == "resourceNames" and key in self.groups
                ]})
            if self.on_read:
                self.on_read()
            if self.card is None:
                return harness.Response({}, 404)
            return harness.Response({
                key: deepcopy(value) for key, value in self.card.items()
                if key == "resourceName" or key in params["personFields"].split(",")
            })
        self.writes.append((method, deepcopy(json)))
        if self.refusal:
            return harness.Response({}, self.refusal)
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

    def propose(self, action, change=None, *, proposer=None):
        create = action == "create"
        return contacts.async_propose_contact(
            self.hass, (proposer or self.writer).id, "home", self.abook if create else self.target,
            action=action, change=change,
            revision="" if create else self.people.card["metadata"]["sources"][0]["etag"],
        )

    async def use_yandex(self, card):
        from custom_components.secretary import yandex

        email = "provider@example.invalid"
        self.profile["provider"] = "yandex"
        self.provider.data = {
            **self.provider.data, "provider": "yandex", "token": {"scope": "login:email"},
            "contacts_password": "fixture", "contacts_user": digest(email),
        }
        root = yandex.DAV.rstrip("/") + "/synthetic/"
        revision = '"synthetic-v1"'
        book = yandex.Book(root, "Synthetic", frozenset({"write"}))
        self.enterContext(patch.object(yandex, "address_books", AsyncMock(return_value=(book,))))
        transport = yandex.contact_request

        async def read_or_write(*args, **kwargs):
            if kwargs.get("method", "GET") == "GET":
                return card, revision
            return await transport(*args, **kwargs)

        self.enterContext(patch.object(yandex, "contact_request", AsyncMock(side_effect=read_or_write)))
        self.people.request = Mock()
        await self.restart()
        self.provider.runtime_data._verify.return_value = email
        self.provider.runtime_data._check_card = AsyncMock()
        target = ContactKey(self.target.binding, root + "contact.vcf")
        return target, revision

    async def test_google_card_cannot_approve_when_a_sent_name_group_is_hidden(self):
        for action, note in (("create", None), ("create", "Still visible"), ("edit", "Still visible")):
            with self.subTest(action=action, note=note):
                key = await self.propose(action, ContactChange(
                    given_name="G" * 256, family_name="F" * 256, note=note,
                ))
                if note:
                    self.assertIn(note, self.sent[-1]["message"])
                self.assertNotIn("Approve", self.buttons())
                review = self.reviews._book.pending[key].proposal.contact
                self.assertTrue(review.incomplete)
                self.assertFalse(review.unchanged)
        self.assertFalse(self.people.writes)

    @unittest.skipUnless(find_spec("aiohttp") and find_spec("defusedxml"), "Requires CardDAV dependencies")
    async def test_yandex_card_cannot_approve_when_a_sent_name_group_is_hidden(self):
        target, revision = await self.use_yandex(
            "BEGIN:VCARD\nVERSION:4.0\nFN:Synthetic Display\nN:Fox,Roe;Robin;;;\nEND:VCARD\n"
        )
        key = await contacts.async_propose_contact(
            self.hass, self.writer.id, "home", target, action="edit", revision=revision,
            change=ContactChange(given_name="Riley", note="Still visible"),
        )
        self.assertIn("Still visible", self.sent[-1]["message"])
        self.assertNotIn("Approve", self.buttons())
        self.assertTrue(self.reviews._book.pending[key].proposal.contact.incomplete)
        self.people.request.assert_not_called()

    async def test_uncertain_create_blocks_retry_with_different_domain_case(self):
        def lost():
            raise TimeoutError

        self.people.on_change = lost
        key = await self.propose("create", ContactChange(add_emails=(ContactValue("alex@EXAMPLE.INVALID"),)))
        await self.tap("Approve")
        self.assertTrue(self.reviews._book.pending[key].uncertain)
        self.assertEqual(self.people.writes[0][1]["emailAddresses"], [{"value": "alex@example.invalid"}])
        await self.restart()
        email = ContactValue("alex@example.invalid")
        for change in (
            ContactChange(add_emails=(email,)),
            ContactChange(add_emails=(email, email), nickname=""),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(Problem, "uncertain"):
                await self.propose("create", change)
        self.assertEqual(len(self.people.writes), 1)

    async def test_draft_entry_edits_compare_normalized_addresses(self):
        key = await self.propose("create", ContactChange(
            given_name="Robin", add_emails=(ContactValue("alex@EXAMPLE.INVALID"),),
        ))
        for field, expected in (("add_email", ("alex@example.invalid",)), ("remove_email", ())):
            with self.subTest(field=field):
                await run(self.hass, NS(user_id=self.writer.id), "prepare", {
                    "action": "revise", "request": status_key(key), field: "alex@example.invalid",
                })
                change = self.reviews._book.pending[key].proposal.contact.change
                self.assertEqual(tuple(entry.value for entry in change.add_emails), expected)
                self.assertFalse(change.remove_emails)
        await self.tap("Approve")
        self.assertNotIn("emailAddresses", self.people.writes[0][1])

    async def test_removals_of_two_identical_rows_stay_separate_requests(self):
        self.people.card["emailAddresses"].append(dict(self.people.card["emailAddresses"][0]))
        contact = await contact_data.async_read_contact(self.hass, self.writer.id, "home", self.target)
        keys = {
            await self.propose("edit", ContactChange(remove_emails=(entry,))) for entry in contact.emails[:2]
        }
        self.assertEqual(len(keys), 2)
        # A confirmed write of one row keeps the other request.
        first, second = (self.reviews._book.pending[key].proposal for key in keys)
        self.assertIsNone(first.retry_match(second, uncertain=False))
        self.assertTrue(first.blocks_retry(second))
        self.assertFalse(first.blocks_retry(second, uncertain=False))
        await self.tap("Approve")
        self.assertEqual(len(self.people.writes), 1)
        self.assertEqual(len(self.reviews._book.pending), 1)
        # The provider can still have the old revision while the result is unknown.
        self.reviews._book.pending[next(iter(self.reviews._book.pending))].uncertain = True
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose("edit", ContactChange(remove_emails=(ContactValue(contact.emails[0].value),)))

    async def test_removal_card_shows_the_stored_label_of_the_address(self):
        self.people.card["emailAddresses"][0].update(type="work", formattedType="Work", displayName="Preferred")
        await self.propose("edit", ContactChange(remove_emails=(ContactValue("robin@example.invalid"),)))
        self.assertIn("Preferred · Work", self.sent[-1]["message"])

    async def test_pending_creates_are_one_request_only_when_their_cards_show_the_same_contact(self):
        name = {"given_name": "Robin", "family_name": "Fox"}
        first = await self.propose("create", ContactChange(**name))
        for same in ({"nickname": ""}, {"display_name": "Robin Fox"}):
            self.assertEqual(await self.propose("create", ContactChange(**name, **same)), first)
        other = await self.propose("create", ContactChange(**name, nickname="Rob"))
        self.assertNotEqual(other, first)
        self.reviews._book.pending[first].uncertain = True
        with self.assertRaisesRegex(Problem, "uncertain"):
            await self.propose("create", ContactChange(**name, display_name="Robin Fox"))

    @unittest.skipUnless(find_spec("aiohttp") and find_spec("defusedxml"), "Requires CardDAV dependencies")
    async def test_uncertain_yandex_create_blocks_the_same_generated_name(self):
        await self.use_yandex("")
        book = ContactKey(self.target.binding, "https://carddav.yandex.ru/synthetic/")
        create = lambda **fields: contacts.async_propose_contact(
            self.hass, self.writer.id, "home", book, action="create", change=ContactChange(**fields), revision="",
        )
        key = await create(organization=" ", nickname="Robin")
        self.reviews._book.pending[key].uncertain = True
        with self.assertRaisesRegex(Problem, "uncertain"):
            await create(organization=" ", nickname="Robin", display_name="Robin")

    async def test_draft_can_replace_only_the_case_of_an_address(self):
        old = self.people.card["emailAddresses"][0]["value"]
        new = old.replace(old[0], old[0].swapcase(), 1)
        removal = ContactChange(remove_emails=(ContactValue(old),))
        same, other = (
            ContactChange(remove_emails=(ContactValue(old),), add_emails=(ContactValue(value),))
            for value in (new, old.upper())
        )
        both = {"add_email": new, "remove_email": old}
        swapped = dict(reversed(both.items()))
        note = ContactChange(note="Synthetic")
        twice = replace(other, add_emails=(ContactValue(old.upper(), types=("work",)), ContactValue(new)))
        for change, fields in (
            (note, both), (note, swapped), (same, both), (same, swapped), (other, both), (other, swapped),
            (removal, {"add_email": new}),
        ):
            with self.subTest(fields=fields):
                self.reviews._book.pending.clear()
                key = await self.propose("edit", change)
                await run(self.hass, NS(user_id=self.writer.id), "prepare", {
                    "action": "revise", "request": status_key(key), **fields,
                })
                change = self.reviews._book.pending[key].proposal.contact.change
                self.assertEqual([entry.value for entry in change.remove_emails], [old])
                self.assertEqual([entry.value for entry in change.add_emails], [new])
        change = revise_contact(ContactReview(twice), swapped).change
        self.assertEqual(change.add_emails, (ContactValue(new, types=("work",)),))
        await self.tap("Approve")
        self.assertIn(new, [row["value"] for row in self.people.writes[0][1]["emailAddresses"]])

    @unittest.skipUnless(find_spec("aiohttp") and find_spec("defusedxml"), "Requires CardDAV dependencies")
    async def test_review_revise_retries_a_failed_carddav_probe(self):
        target, revision = await self.use_yandex("BEGIN:VCARD\nVERSION:4.0\nFN:Robin\nEND:VCARD\n")
        key = await contacts.async_propose_contact(
            self.hass, self.writer.id, "home", target, action="edit", revision=revision,
            change=ContactChange(note="Original"),
        )
        probe = self.provider.runtime_data._check_card
        probe.side_effect = Problem("unavailable")
        with self.assertRaisesRegex(Problem, "no_access"):
            await accounts.async_read_access(self.hass, "home", "contacts_read", self.writer.id)
        self.assertFalse(accounts.operation_available(self.provider, "contacts_write"))
        probe.reset_mock()
        changes = {"action": "revise", "request": status_key(key), "note": "Recovered"}
        data = self.provider.data
        self.provider.data = {**data, "operations": ["contacts_read"]}
        with self.assertRaisesRegex(Problem, "no_access"):
            await run(self.hass, NS(user_id=self.writer.id), "prepare", changes)
        probe.assert_not_awaited()
        self.provider.data = data
        with self.assertRaisesRegex(Problem, "no_access"):
            await run(self.hass, NS(user_id=self.writer.id), "prepare", changes)
        probe.assert_awaited()
        self.assertEqual(self.reviews._book.pending[key].proposal.contact.change.note, "Original")
        probe.side_effect = None
        result, _ = await run(self.hass, NS(user_id=self.writer.id), "prepare", changes)
        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["revised"])
        self.assertIn("Recovered", self.sent[-1]["message"])
        self.people.request.assert_not_called()

    @unittest.skipUnless(find_spec("aiohttp") and find_spec("defusedxml"), "Requires CardDAV dependencies")
    async def test_carddav_write_refusals_release_the_request_for_manual_approval(self):
        target, revision = await self.use_yandex("BEGIN:VCARD\nVERSION:4.0\nFN:Robin\nEND:VCARD\n")
        key = await contacts.async_propose_contact(
            self.hass, self.writer.id, "home", target, action="edit", revision=revision,
            change=ContactChange(note="Private draft"),
        )
        for status in (403, 405):
            with self.subTest(status=status):
                self.people.request.return_value = harness.Response({}, status)
                approve = self.decision("Approve")
                await self.click(*approve)
                self.assertIn("Nothing was submitted", self.sent[-1]["message"])
                self.assertIn("read-only", self.sent[-1]["message"])
                self.assertNotIn("Check result", self.buttons())
                self.assertFalse(self.reviews._book.pending[key].uncertain)
                self.assertFalse(Book.load(self.book.data).pending[key].uncertain)
                await self.assert_used(*approve)
                await self.open_request(key)
                self.assertIn("Approve", self.buttons())
        self.assertEqual([call.args[0] for call in self.people.request.call_args_list], ["PUT", "PUT"])

    async def test_google_write_permission_refusal_releases_the_request(self):
        self.people.refusal = 403
        key = await self.propose("edit", ContactChange(note="Private draft"))
        await self.tap("Approve")
        self.assertIn("read-only", self.sent[-1]["message"])
        self.assertFalse(self.reviews._book.pending[key].uncertain)
        self.assertEqual(len(self.people.writes), 1)
        self.assertEqual(self.people.card["biographies"][0]["value"], "Owner-only note")

    async def test_explicit_slot_can_remove_one_of_two_identical_addresses(self):
        self.people.card["emailAddresses"].append(deepcopy(self.people.card["emailAddresses"][0]))
        await self.propose("edit", ContactChange(remove_emails=(ContactValue("robin@example.invalid", slot=1),)))
        await self.tap("Approve")
        self.assertEqual(self.people.writes[0][1]["emailAddresses"], [{"value": "robin@example.invalid"}])

    async def test_changed_revision_does_not_use_a_slot_to_disambiguate_duplicates(self):
        await self.propose("edit", ContactChange(remove_emails=(ContactValue("robin@example.invalid", slot=0),)))
        self.people.card["emailAddresses"].append(deepcopy(self.people.card["emailAddresses"][0]))
        self.people.card["metadata"]["sources"][0]["etag"] = "changed"
        await self.tap("Approve")
        self.assertFalse(self.people.writes)

    async def test_create_edit_delete_and_escaped_full_values(self):
        key = await self.propose("create", ContactChange(given_name="Robin", note="<b>draft</b>"))
        self.assertIn("Create contact", self.sent[-1]["message"])
        self.assertIn("&lt;b&gt;draft&lt;/b&gt;", self.sent[-1]["message"])
        self.assertEqual(self.people.writes, [])
        approve = self.decision("Approve")
        await self.click(*approve)
        await self.assert_decided_alert(*approve)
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

    async def test_result_lines_name_approved_rejected_and_withdrawn_contacts(self):
        await self.propose("edit", ContactChange(given_name="Alex", family_name="Example"))
        await self.tap("Approve")
        menu = self.reviews._channel.menu
        self.assertIn(f"{menu.label('applied')}\n", self.sent[-1]["message"])
        self.assertIn("Edit contact · Robin Fox · home\n", self.sent[-1]["message"])

        await self.propose("delete")
        await self.tap("Reject")
        self.assertIn(f"{menu.label('rejected')}\n", self.sent[-1]["message"])
        self.assertIn("Delete contact · Alex Example · home\n", self.sent[-1]["message"])

        key = await self.propose("edit", ContactChange(note="Withdraw me"))
        request = self.reviews._book.pending[key]
        registration = self.reviews._channel.registration("home", "contacts")
        await self.reviews.withdraw(self.writer.id, request, registration)
        self.assertIn(f"{menu.label('withdrawn')}\n", self.sent[-1]["message"])
        self.assertIn("Edit contact · Alex Example · home\n", self.sent[-1]["message"])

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
        runner = NS(chat=NS(enabled=lambda _: True), config=lambda _: NS(voice="off"))
        with patch.object(self.reviews, "_watch_runner", return_value=runner):
            await self.propose("edit", ContactChange(note="Draft"))
        self.assertIn(self.reviews._channel.menu.label("review_reply_hint"), self.sent[-1]["message"])
        self.assertNotIn(self.reviews._channel.menu.label("edit_fields"), self.buttons())
        self.assertIn("Approve", self.buttons())

    async def test_google_delete_shows_attachments_and_readable_extra_fields(self):
        custom_group = "contactGroups/synthetic123"
        self.people.groups[custom_group] = {"groupType": "USER_CONTACT_GROUP", "name": "Hiking"}
        self.people.card.update(self.people.saved(
            photos=[{"url": "https://example.invalid/fixture.png"}],
            coverPhotos=[{"url": "https://example.invalid/cover.png"}],
            birthdays=[{"date": {"year": 1990, "month": 5, "day": 17}}],
            urls=[{"value": "https://example.invalid/robin"}],
            userDefined=[{"key": "Favorite trail", "value": "Ridge"}],
            clientData=[{"key": "private-client", "value": "hidden-client-value"}],
            externalIds=[{"value": "synthetic-id", "type": "account"}],
            ageRanges=[{"ageRange": "hidden-age"}],
            locales=[{"value": "hidden-locale"}],
            memberships=[
                {"contactGroupMembership": {"contactGroupResourceName": key}}
                for key in ("contactGroups/myContacts", custom_group, "contactGroups/syntheticMissing")
            ],
        ))
        self.people.card["locales"].append({
            "value": "hidden-profile-locale", "metadata": {"source": {"type": "PROFILE", "id": "profile1"}},
        })
        self.people.card["ageRanges"].append("hidden-malformed")
        self.people.card["etag"] = "hidden-metadata"
        await self.propose("delete")
        message = self.sent[-1]["message"]
        for value in (
            "Photo", "Cover photo", "Address: <code>Synthetic Street", "Birthday: <code>1990-05-17",
            "Website: <code>https://example.invalid/robin", "Favorite trail</code>: <code>Ridge",
            "Group: <code>Hiking", "Group: Unreadable",
            "Other card data: <code>synthetic-id · account</code>", "Fields not shown: 4.",
        ):
            self.assertIn(value, message)
        for value in ("fixture.png", "cover.png", "contactGroups", "myContacts", "hidden-", "metadata"):
            self.assertNotIn(value, message)
        await self.tap("Approve")
        self.assertEqual(self.people.writes, [("DELETE", None)])

    async def test_long_delete_keeps_core_fields_and_rechecks_the_revision_after_restart(self):
        self.service.options = {**self.service.options, "language": "ru"}
        await self.restart()
        self.people.card["emailAddresses"].append({"metadata": {"source": self.people.origin}})
        self.people.card["biographies"][0]["value"] = "a" * 4096
        self.people.card.update({
            key: rows for key, rows in self.people.saved(
                urls=[{"value": "https://example.invalid/short"}],
                addresses=[{"streetAddress": "b" * 4097}],
                photos=[{"url": "https://example.invalid/fixture.png"}],
            ).items() if key in ("urls", "addresses", "photos")
        })
        key = await self.propose("delete")
        message = self.sent[-1]["message"]
        self.assertTrue(Screen(message).fits())
        for value in ("Robin Fox", "robin@example.invalid", "+15550100001", "Фото", "Не удалось прочитать",
                      "Не показано полей: 2.", "https://example.invalid/short"):
            self.assertIn(value, message)
        self.assertNotIn("a" * 512, message)
        await self.restart()
        await self.open_request(key)
        self.people.card["metadata"]["sources"][0]["etag"] = "changed"
        self.people.card["biographies"][0]["value"] = "z" * 4096
        approve = self.reviews._channel.menu.label("approve")
        first = self.decision(approve)
        await self.click(*first)
        self.assertEqual(self.people.writes, [])
        await self.assert_used(*first)
        self.assertIn(self.reviews._channel.menu.label("changed"), self.sent[-1]["message"])
        await self.tap(approve)
        self.assertEqual(self.people.writes, [("DELETE", None)])

    @unittest.skipUnless(find_spec("aiohttp") and find_spec("defusedxml"), "Requires CardDAV dependencies")
    async def test_yandex_delete_with_photo_and_labeled_extra_fields(self):
        from custom_components.secretary import yandex

        root = yandex.DAV.rstrip("/") + "/synthetic/"
        revision = '"synthetic-v1"'
        card = (
            "BEGIN:VCARD\nVERSION:4.0\nFN:Robin Fox\nN:Fox;Robin;;;\n"
            "EMAIL:robin@example.invalid\nTEL;VALUE=uri:tel:+15550100001\n"
            "PHOTO;ENCODING=b:YWJj\nSOUND;ENCODING=b:YWJj\nLOGO;ENCODING=b:YWJj\nKEY;ENCODING=b:YWJj\n"
            "BDAY;VALUE=date:19900517\nitem1.ADR:;;Synthetic Street;City;;;\n"
            "item1.X-ABLabel:Delivery\nX-EXAMPLE:Readable\\, value\nCATEGORIES:Hiking\n"
            "NOTE;ENCODING=QUOTED-PRINTABLE:opaque-value\n"
            "PRODID:ignored-product\nUID:ignored-uid\nREV:ignored-revision\nX-ADDRESSBOOKSERVER-KIND:ignored-kind\n"
            "END:VCARD\n"
        )
        email = "provider@example.invalid"
        self.profile["provider"] = "yandex"
        self.provider.data = {
            **self.provider.data, "provider": "yandex", "token": {"scope": "login:email"},
            "contacts_password": "fixture", "contacts_user": digest(email),
        }
        book = yandex.Book(root, "Synthetic", frozenset({"unbind"}))
        with (
            patch.object(yandex, "address_books", AsyncMock(return_value=(book,))),
            patch.object(yandex, "contact_request", AsyncMock(side_effect=[
                (card, revision), (card, revision), (card, revision), (card, revision), None, None,
            ])) as request,
        ):
            await self.restart()
            self.provider.runtime_data._verify.return_value = email
            self.provider.runtime_data._check_card = AsyncMock()
            target = ContactKey(self.target.binding, root + "contact.vcf")
            await contacts.async_propose_contact(
                self.hass, self.writer.id, "home", target, action="delete", revision=revision,
            )
            message = self.sent[-1]["message"]
            for value in ("Photo", "Sound", "Logo", "Key", "Birthday: <code>1990-05-17", "Delivery</code>",
                          "Synthetic Street, City", "X-EXAMPLE</code>: <code>Readable, value",
                          "Group: <code>Hiking", "Note: Unreadable"):
                self.assertIn(value, message)
            for value in ("item1", "ENCODING", "YWJj", "ignored-", "opaque-value"):
                self.assertNotIn(value, message)
            await self.tap("Approve")
            writes = [call for call in request.await_args_list if call.kwargs.get("method") == "DELETE"]
            self.assertEqual(len(writes), 1)
            self.assertEqual(writes[0].kwargs["revision"], revision)

    async def test_owner_defaults_to_proposer_only_without_a_saved_choice(self):
        self.profile["feature_propose"].pop("contacts")
        await self.restart()
        await self.propose("edit", ContactChange(note="Owner draft"), proposer=self.owner)
        await self.tap("Approve")
        self.assertEqual(len(self.people.writes), 1)
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose("edit", ContactChange(note="Reader draft"))
        self.profile["feature_propose"]["contacts"] = []
        await self.restart()
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose("edit", ContactChange(note="Owner draft"), proposer=self.owner)
        self.profile["feature_propose"].pop("contacts")
        self.profile["feature_read"]["contacts"].remove(self.owner.id)
        await self.restart()
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.propose("edit", ContactChange(note="Owner draft"), proposer=self.owner)
        self.assertEqual(len(self.people.writes), 1)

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
        self.assertIn("Edit contact · Robin Fox · home\n", self.sent[-1]["message"])
        self.assertIn("Display name", self.sent[-1]["message"])
        self.assertIn("Provider spelling", self.sent[-1]["message"])

    async def test_old_stored_proposal_and_malformed_contact(self):
        key = await self.propose("edit", ContactChange(note="Round trip"))
        saved = self.book.data["pending"][0]["proposal"]
        self.assertEqual(Book.load(self.book.data).pending[key].proposal, self.reviews._book.pending[key].proposal)
        old_contact = {k: v for k, v in saved["contact"].items() if k not in ("deletion", "deletion_omitted")}
        self.assertEqual(Proposal.load({**saved, "contact": old_contact}), Proposal.load(saved))
        older = {k: v for k, v in saved.items() if k != "contact"}
        older.update(feature="tasks", source="local", title="Older task")
        self.assertIsNone(Proposal.load(older).contact)
        for update in ({"bogus": "value"}, {"name": "x" * 513}):
            with self.assertRaises(ValueError):
                Proposal.load({**saved, "contact": {**saved["contact"], **update}})
