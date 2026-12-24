"""Contact tool requests with synthetic provider cards and private approvals."""

from copy import deepcopy
from dataclasses import replace
from importlib.util import find_spec
import json
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary import calendars, watch_reads
from custom_components.secretary.planner import Problem
from custom_components.secretary.providers import scopes

if __package__:
    from . import test_contact_approvals as contact_fixture, test_llm as base
    from . import test_mail as inbox, test_meetings as schedule
else:
    import test_contact_approvals as contact_fixture
    import test_llm as base
    import test_mail as inbox
    import test_meetings as schedule

HAS_HA = find_spec("homeassistant") is not None
ADDRESS = "new@example.invalid"


class ContactCalls(base.Calls):
    async def asyncSetUp(self):
        self.f = f = await self.setup_fixture(contact_fixture.ContactApprovalsTest)
        self.user = f.writer
        self.directory = []
        self.personal = None

        def request(method, url, *, params, **kwargs):
            if method == "GET" and url.endswith(":searchContacts"):
                rows = self.personal if self.personal is not None else [f.people.card]
                return contact_fixture.harness.Response({
                    "results": [{"person": deepcopy(row)} for row in rows if row],
                })
            if method == "GET" and url.endswith(":searchDirectoryPeople"):
                return contact_fixture.harness.Response({"people": deepcopy(self.directory)})
            return f.people.request(method, url, params=params, **kwargs)

        self.enterContext(patch.object(calendars, "_session", return_value=NS(request=request)))

    async def find(self, **kwargs):
        return await self.call("search", **{"kind": "contact", "query": "Robin", **kwargs})

    def grant(self, *operations):
        entry = self.f.provider
        entry.data = {
            **entry.data, "operations": list(operations),
            "token": {**entry.data["token"], "scope": " ".join(scopes("google", operations))},
        }

    async def test_edit_uses_fresh_contact_and_revises_the_same_card(self):
        card, = (await self.find(details=True))["contacts"]
        self.assertTrue(card["editable"])
        self.assertEqual(card["untrusted_phones"], ["+15550100001"])
        self.assertEqual(card["untrusted_note"], "Owner-only note")
        self.assertNotIn(self.f.target.resource, json.dumps(card))
        stored = next(iter(self.f.people.card["metadata"]["sources"]))
        stored["etag"] = "changed-after-search"
        pending = await self.call(
            "prepare", action="edit_contact", contact=card["contact"],
            email=ADDRESS, note="", company="Review team",
        )
        self.assertEqual((pending["status"], pending["account"]), ("pending", "home"))
        self.assertEqual(len(self.f.sent), 1)
        self.assertIn(ADDRESS, self.f.sent[-1]["message"])
        key, = self.f.reviews._book.pending
        self.assertEqual(self.f.reviews._book.pending[key].proposal.revision, "changed-after-search")
        drafts, = (await self.call("status"))["items"]
        self.assertEqual(drafts["untrusted_title"], "Robin Fox")
        self.assertEqual(drafts["untrusted_values"]["note"], "")
        self.assertEqual(drafts["untrusted_values"]["add_email"], [ADDRESS])
        revised = await self.call(
            "prepare", action="revise", request=pending["request"],
            remove_emails=ADDRESS, add_emails=["other@example.invalid", "another@example.invalid"],
        )
        self.assertEqual(revised["request"], pending["request"])
        self.assertTrue(revised["revised"])
        self.assertEqual(list(self.f.reviews._book.pending), [key])
        self.assertNotIn(ADDRESS, self.f.sent[-1]["message"])
        self.assertIn("another@example.invalid", self.f.sent[-1]["message"])
        self.assertEqual(self.f.people.writes, [])
        await self.f.tap("Approve")
        self.assertEqual(len(self.f.people.writes), 1)
        self.assertEqual(self.f.people.card["biographies"], [])

    async def test_contact_handles_have_caller_kind_and_lifetime(self):
        result = await self.find()
        card, = result["contacts"]
        handle = card["contact"]
        runtime = self.f.provider.runtime_data
        for key, user in ((handle, self.f.owner.id), (result["person"], self.user.id)):
            denied = await self.call("prepare", action="delete_contact", contact=key, user=user, error=True)
            self.assertEqual(denied["status"], "select_again")
        runtime.assist_choices[handle] = replace(runtime.assist_choices[handle], expires=time.monotonic() - 1)
        denied = await self.call("prepare", action="delete_contact", contact=handle, error=True)
        self.assertEqual(denied["status"], "select_again")
        card, = (await self.find())["contacts"]
        self.grant("contacts_read", "contacts_write", "directory_read")
        self.f.profile["feature_read"]["contacts"].remove(self.user.id)
        denied = await self.call("prepare", action="delete_contact", contact=card["contact"], error=True)
        self.assertEqual(denied["status"], "no_access")
        self.assertNotIn("home", json.dumps(denied))
        self.assertFalse(self.f.sent)

    async def test_read_only_and_suggested_cards_have_usable_contact_handles(self):
        self.grant("contacts_read", "directory_read")
        await self.f.restart()
        self.directory = [{
            "resourceName": "people/directory", "names": [{"displayName": "Robin Team", "givenName": "Robin"}],
            "emailAddresses": [{"value": "team@example.invalid"}],
        }]
        result = await self.find()
        self.assertEqual(result["status"], "clarify_person")
        personal, directory = result["contacts"]
        for card, reason, email in (
            (personal, "read-only", "robin@example.invalid"),
            (directory, "company directory", "team@example.invalid"),
        ):
            self.assertFalse(card["editable"])
            self.assertIn(reason, card["reason"])
            denied = await self.call("prepare", action="delete_contact", contact=card["contact"])
            self.assertEqual(denied["status"], "contact_read_only")
            self.assertIn(reason, denied["reason"])
            self.assertEqual(denied["create_contact"]["untrusted_values"]["add_emails"], [email])
        suggestion, = (await self.find(query="Robins", source="contacts"))["contacts"]
        self.assertFalse(suggestion["exact"])
        self.assertIn("contact", suggestion)
        self.assertNotIn("emails", suggestion)
        self.assertFalse(self.f.sent)

    async def test_card_with_an_address_that_cannot_be_invited_stays_usable(self):
        self.f.people.card["emailAddresses"][0]["value"] = "robin@пример.example"
        result = await self.find(source="contacts")
        self.assertEqual(result["status"], "invalid_email")
        self.assertNotIn("person", result)
        card, = result["contacts"]
        self.assertEqual((card["editable"], card["emails"]), (True, []))
        self.assertEqual(len(card["untrusted_invalid_emails"]), 1)
        pending = await self.call("prepare", action="edit_contact", contact=card["contact"], email=ADDRESS)
        self.assertEqual(pending["status"], "pending")

    async def test_common_name_and_long_notes_keep_a_usable_answer(self):
        card = self.f.people.card
        card["biographies"][0]["value"] = "あ" * 4096
        card["names"][0]["displayName"] = "Robin Fox"
        row, = (await self.find(details=True))["contacts"]
        self.assertEqual((len(row["untrusted_note"]), row["note_truncated"]), (1500, True))
        self.personal = [
            {**deepcopy(card), "resourceName": f"people/c{number}"} for number in range(12)
        ]
        result = await self.find()
        self.assertEqual((result["status"], result["contact_partial"]), ("clarify_person", True))
        self.assertEqual(len(result["contacts"]), 5)
        result = await self.find(details=True)
        self.assertTrue(result["contact_partial"])
        self.assertTrue(result["contacts"])
        short = {**deepcopy(card), "resourceName": "people/short", "emailAddresses": []}
        short["names"][0].update(displayName="Robin", givenName="Robin", familyName="")
        self.personal.append(short)
        first = (await self.find())["contacts"][0]
        self.assertEqual((first["untrusted_name"], first["emails"]), ("Robin", []))

    async def test_create_chooses_only_eligible_accounts(self):
        f = self.f
        for name, allowed in (("second", True), ("hidden", False)):
            binding, identity = uuid4().hex, uuid4().hex
            profile = {**deepcopy(f.profile), "binding": binding, "identity": identity}
            if not allowed:
                profile["feature_read"]["contacts"] = [f.owner.id]
                profile["feature_propose"]["contacts"] = [f.owner.id]
            f.service.options["accounts"][name] = profile
            provider = contact_fixture.harness.entry(
                unique_id=identity, data={**deepcopy(f.provider.data), "profile": name, "binding": binding},
            )
            f.providers[name] = provider
            f.entries[provider.entry_id] = provider
            await f.start(provider)
        await f.restart()
        fields = {"action": "create_contact", "name": "Alex", "emails": ADDRESS, "phone": "+15550100002"}
        choose = await self.call("prepare", **fields)
        self.assertEqual(choose["status"], "choose_account")
        self.assertCountEqual([row["account"] for row in choose["choices"]], ["home", "second"])
        unknown = await self.call("prepare", **fields, account="other", error=True)
        self.assertEqual(unknown["status"], "unknown_account")
        self.assertNotIn("hidden", json.dumps(unknown))
        nameless = await self.call(
            "prepare", action="create_contact", company="Review team", phone="+15550100002", error=True,
        )
        self.assertIn("display_name", nameless["hint"])
        bad = await self.call("prepare", **fields, remove_email=ADDRESS, error=True)
        self.assertIn("add_emails", bad["hint"])
        pending = await self.call("prepare", **fields, account="second")
        self.assertEqual((pending["status"], pending["account"]), ("pending", "second"))
        self.assertEqual(len(f.sent), 1)
        self.assertIn(ADDRESS, f.sent[-1]["message"])
        self.assertFalse(f.people.writes)
        cleared = await self.call(
            "prepare", action="revise", request=pending["request"], display_name="", error=True,
        )
        self.assertEqual(cleared["status"], "contact_name")
        withdrawn = await self.call("prepare", action="withdraw", request=pending["request"])
        self.assertEqual(withdrawn["status"], "rejected")
        self.assertIn("withdrawn", withdrawn["message"])

    @unittest.skipUnless(find_spec("aiohttp") and find_spec("defusedxml"), "Requires CardDAV dependencies")
    async def test_carddav_details_and_separate_edit_and_delete_privileges(self):
        from custom_components.secretary import yandex

        target, revision = await self.f.use_yandex(
            "BEGIN:VCARD\nVERSION:4.0\nFN:Robin Fox\nN:Fox;Robin;;;\n"
            "TEL:+15550100001\nORG:Review team\nTITLE:Coordinator\nNOTE:Sample\nEND:VCARD\n"
        )
        root = target.resource.rsplit("/", 1)[0] + "/"
        yandex.address_books.return_value = (yandex.Book(root, "Shared", frozenset({"write-content"})),)
        with patch.object(yandex, "_book", AsyncMock(return_value={
            target.resource: (revision, ["Robin Fox", "Robin"], []),
        })):
            row, = (await self.find(details=True))["contacts"]
            with patch.object(yandex, "contact_request", AsyncMock(side_effect=AssertionError("extra read"))):
                plain, = (await self.find())["contacts"]
                writable = yandex.address_books.return_value
                yandex.address_books.return_value = (yandex.Book(root, "Company", frozenset({"read"})),)
                locked, = (await self.find())["contacts"]
                yandex.address_books.return_value = (yandex.Book(root, "Silent", None),)
                silent, = (await self.find())["contacts"]
                yandex.address_books.return_value = writable
        self.assertEqual((plain["editable"], locked["editable"]), (True, False))
        self.assertIn("read-only", locked["reason"])
        self.assertEqual(silent["editable"], "unknown")
        self.assertIn("does not report", silent["reason"])
        self.assertTrue(row["editable"])
        self.assertEqual(row["emails"], [])
        self.assertEqual(row["untrusted_phones"], ["+15550100001"])
        self.assertEqual(row["untrusted_organization"], "Review team")
        self.assertEqual(row["untrusted_job_title"], "Coordinator")
        self.assertEqual(row["untrusted_note"], "Sample")
        with patch.object(yandex, "_book", AsyncMock(return_value={
            target.resource: (revision, ["Robin Fox", "Robin"], None),
        })):
            odd = await self.find(details=True)
        self.assertEqual((odd["status"], odd["contacts"][0]["emails"]), ("invalid_email", []))
        self.assertEqual(odd["contacts"][0]["untrusted_job_title"], "Coordinator")
        denied = await self.call("prepare", action="delete_contact", contact=row["contact"])
        self.assertEqual(denied["status"], "contact_read_only")
        self.assertEqual(denied["create_contact"]["untrusted_values"]["organization"], "Review team")
        pending = await self.call("prepare", action="edit_contact", contact=row["contact"], add_emails=ADDRESS)
        self.assertEqual(pending["status"], "pending")
        self.assertIn(ADDRESS, self.f.sent[-1]["message"])
        silent = yandex.Book(root + "one/", "Silent", None)
        own = yandex.Book(root, "Personal", frozenset({"write"}))
        shared = yandex.Book(root + "two/", "Shared", frozenset({"write"}))
        fields = {"action": "create_contact", "name": "Alex", "email": ADDRESS}
        yandex.address_books.return_value = [silent]
        denied = await self.call("prepare", **fields, error=True)
        self.assertEqual(denied["status"], "contact_read_only")
        yandex.address_books.return_value = [silent, own, shared]
        choose = await self.call("prepare", **fields)
        self.assertEqual(choose["status"], "choose_address_book")
        self.assertEqual([row["untrusted_name"] for row in choose["choices"]], ["Personal", "Shared"])
        yandex.address_books.return_value = [silent, own]
        self.assertEqual((await self.call("prepare", **fields))["status"], "pending")
        self.assertIn("Personal", self.f.sent[-1]["message"])
        # A failed check of the address book is repeated when the change is prepared, also after a reload.
        runtime = self.f.provider.runtime_data
        runtime._check_card.side_effect = Problem("contact_server")
        await runtime.check(self.hass, self.f.provider)
        self.assertTrue(runtime._card_failed)
        await self.f.stop(self.f.service)
        await self.f.start(self.f.service)
        self.assertTrue(runtime._card_failed)
        runtime._check_card.side_effect = None
        again = await self.call("prepare", action="create_contact", name="Robin", email=ADDRESS)
        self.assertEqual(again["status"], "pending")

    async def test_voice_and_telegram_use_the_same_approval_flow(self):
        if not HAS_HA:
            self.skipTest("Requires Home Assistant Core")
        from homeassistant.core import Context
        from homeassistant.helpers import llm

        from custom_components.secretary import llm as platform
        from custom_components.secretary.watch_model import SecretaryWatchAPI

        context = Context(user_id=self.f.owner.id)
        llm_context = NS(context=context)
        voice = platform.async_get_tools(self.hass, llm_context, llm.LLM_API_ASSIST)
        runner = NS(hass=self.hass, authorize=AsyncMock())
        telegram = await SecretaryWatchAPI(
            runner, context.user_id, "chat", watch_reads.Evidence(), {},
        ).async_get_api_instance(llm_context)
        for tools, chat in ((voice.tools, False), (telegram.tools, True)):
            tools = {tool.operation: tool for tool in tools}

            async def call(name, **args):
                tool = tools[name]
                result = await tool.async_call(
                    self.hass, llm.ToolInput(tool.name, tool.parameters(args)), llm_context,
                )
                self.assertFalse(result.error, result.data)
                return result.data

            result = await call("search", kind="contact", query="Robin")
            card, = (result["untrusted_data"] if chat else result)["contacts"]
            for fields in (
                {"action": "create_contact", "display_name": "Alex", "add_emails": ADDRESS},
                {"action": "edit_contact", "contact": card["contact"], "add_emails": [ADDRESS]},
                {"action": "delete_contact", "contact": card["contact"]},
            ):
                before = len(self.f.sent)
                pending = await call("prepare", **fields)
                self.assertEqual(pending["status"], "pending")
                self.assertEqual(len(self.f.sent), before + 1)
                self.assertIn("Approve", self.f.buttons())
                await self.f.tap("Reject")
        self.assertFalse(self.f.people.writes)


class SaveAfterInvitation(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(schedule.MeetingsTest)
        self.user = self.f.writer

    async def test_hint_follows_the_card_and_requires_one_exact_match_for_a_handle(self):
        empty = {**schedule.CONTACT, "emailAddresses": []}
        for rows, unique in (([empty], True), ([empty, {**empty, "resourceName": "people/p2"}], False), ([], False)):
            with self.subTest(rows=len(rows)):
                self.f.blue.contacts = rows
                pending = await self.call(
                    "prepare", action="create", account="blue", title="Review", start=base.START,
                    minutes=30, people=[schedule.GUEST], guest_name="Lee",
                )
                self.assertEqual(pending["status"], "pending")
                self.assertIn(schedule.GUEST, self.f.sent[-1]["message"])
                hint = pending["save_contact"]
                self.assertEqual((hint["name"], hint["email"]), ("Lee", schedule.GUEST))
                self.assertEqual("contact" in hint, unique)
                if unique:
                    card, = (await self.call("search", kind="contact", query="Lee"))["contacts"]
                    self.assertEqual(card["emails"], [])
                await self.f.tap("Reject")
        self.f.blue.contacts = [schedule.CONTACT]
        pending = await self.call(
            "prepare", action="create", account="blue", title="Review", start=base.START,
            minutes=30, people=[schedule.GUEST], guest_name="Lee",
        )
        self.assertNotIn("save_contact", pending)


class SaveAfterMail(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(inbox.MailTest)
        await self.f.grant_read()
        self.user = self.f.t.proposer

    async def test_named_typed_mail_recipient_gets_a_save_offer(self):
        pending = await self.call(
            "prepare", action="send", account="blue", to=[ADDRESS], subject="Review", body="Sample",
            guest_name="Alex",
        )
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["save_contact"]["email"], ADDRESS)
        self.assertNotIn("contact", pending["save_contact"])
