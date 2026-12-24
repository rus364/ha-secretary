"""Contact patches, conditional writes and recovery with synthetic providers."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from importlib.util import find_spec
import json
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.secretary.accounts import Connection
from custom_components.secretary.contact_data import (
    ContactChange, ContactKey, ContactValue, async_contact_books, async_create_contact,
    async_delete_contact, async_read_contact, async_reconcile_contact, async_update_contact,
)
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import GOOGLE, digest
from custom_components.secretary.vcard import VCard

_DAV = find_spec("defusedxml") and find_spec("aiohttp")
_BOOK = "https://carddav.yandex.ru/home/book/"
_CARD = _BOOK + "contact.vcf"
_SAMPLE = (
    "BEGIN:VCARD\nVERSION:3.0\nN:Fox;Robin;Middle;Dr.;Jr.\nFN:Dr. Robin Middle Fox Jr.\n"
    "item1.EMAIL;TYPE=work:work@example.invalid\nitem1.X-ABLabel:Business\n"
    "item2.EMAIL;TYPE=home:home@example.\n invalid\nitem2.X-ABLabel:Personal\n"
    "TEL;TYPE=home:+15550100001\nTEL;TYPE=cell:+15550100002\n"
    "ORG:Office;Division;Team\\; A\nTITLE:Engineer\nNOTE:Old note\n"
    "PHOTO;ENCODING=b:YWJj\n ZGVm\nX-EXAMPLE;X-DATA=\"left:right\":raw\n"
    "END:VCARD\n"
)


class VCardTest(unittest.TestCase):
    def test_preserves_physical_lines_groups_and_other_components(self):
        for version, newline in (("3.0", "\n"), ("4.0", "\r\n")):
            with self.subTest(version=version):
                source = _SAMPLE.replace("3.0", version).replace("\n", newline)
                original = VCard(source)
                fields = original.fields()
                self.assertEqual(fields["emails"][0].label, "Business")
                self.assertEqual(fields["emails"][1].types, ("home",))
                edited = original.edit(ContactChange(
                    given_name="River", organization="New, Office", job_title="", note="",
                    remove_emails=(fields["emails"][0],), remove_phones=(fields["phones"][0],),
                    add_emails=(ContactValue("HOME@example.invalid"), ContactValue("new@example.invalid")),
                    add_phones=(ContactValue("+15550100003", types=("work",)),),
                ))
                self.assertIn("N:Fox;River;Middle;Dr.;Jr." + newline, edited)
                self.assertIn("FN:Dr. River Middle Fox Jr." + newline, edited)
                self.assertIn(r"ORG:New\, Office;Division;Team\; A" + newline, edited)
                self.assertNotIn("item1.", edited)
                self.assertNotIn("TITLE:", edited)
                self.assertNotIn("NOTE:", edited)
                for untouched in (
                    "item2.EMAIL;TYPE=home:home@example.\n invalid\nitem2.X-ABLabel:Personal\n",
                    "PHOTO;ENCODING=b:YWJj\n ZGVm\n",
                    'X-EXAMPLE;X-DATA="left:right":raw\n',
                ):
                    self.assertIn(untouched.replace("\n", newline), edited)
                saved = VCard(edited).fields()
                self.assertEqual([entry.value for entry in saved["emails"]],
                                 ["home@example.invalid", "new@example.invalid"])
                self.assertEqual([entry.types for entry in saved["phones"]], [("cell",), ("work",)])
                self.assertEqual(saved["note"], "")

    def test_folds_unicode_without_corrupting_octets_or_escapes(self):
        value = "ёж" * 58 + r"\;, tail"
        card = VCard(_SAMPLE).edit(ContactChange(note=value))
        physical = card.splitlines()
        note_start = next(i for i, line in enumerate(physical) if line.startswith("NOTE:"))
        self.assertTrue(physical[note_start + 1].startswith(" "))
        self.assertTrue(all(len(line.encode()) <= 75 for line in physical))
        self.assertEqual(VCard(card).fields()["note"], value)

    def test_replaces_only_a_unique_whole_name_part(self):
        for given, old, new, expected in (
            ("Robin", "robin\n\t  fox", "River", "River  fox"),
            ("Robin", "Fox Robin", "River", "Fox River"),
            ("Robin", "Captain Robin", "Rob", "Captain Rob"),
            ("Robin", "Robin (robin)", "River", "River (robin)"),
            ("Robin", "Robin, Robin", "River", "Robin, Robin"),
            ("Robin", "robin and ROBIN", "River", "robin and ROBIN"),
            ("Robin", "Robinson", "River", "Robinson"),
            ("Robin", "Dr. Robin  Fox", "", "Dr.  Fox"),
            ("Robin", "Captain Robin", "", "Captain"),
            ("Robin", "Robin", "", ""),
            ("Иван", "Ёлкин Иван", "Пётр", "Ёлкин Пётр"),
            ("Пётр", "петр и Ёлкин", "Иван", "Иван и Ёлкин"),
            ("Anne Marie", "Captain ANNE  MARIE", "Ada", "Captain Ada"),
            ("Straße", "Team STRASSE!", "Hill", "Team Hill!"),
            ("José", "JOSE\u0301  Fox", "Robin", "Robin  Fox"),
        ):
            with self.subTest(old=old):
                source = _SAMPLE.replace("N:Fox;Robin;", f"N:Fox;{given};")
                source = source.replace("Dr. Robin Middle Fox Jr.", old)
                edited = VCard(source).edit(ContactChange(given_name=new))
                self.assertEqual(VCard(edited).fields()["display_name"], expected)

    def test_fills_empty_name_parts_only_in_matching_compositions(self):
        for old, expected in (
            ("Fox", "Robin Fox"), ("fox", "fox"), ("Fox ", "Fox "),
            ("Captain Fox", "Captain Fox"), ("", "Robin Fox"),
        ):
            with self.subTest(old=old):
                source = _SAMPLE.replace("N:Fox;Robin;Middle;Dr.;Jr.", "N:Fox;;;;")
                source = source.replace("Dr. Robin Middle Fox Jr.", old)
                edited = VCard(source).edit(ContactChange(given_name="Robin"))
                self.assertEqual(VCard(edited).fields()["display_name"], expected)
        source = _SAMPLE.replace("N:Fox;Robin;", "N:;Robin;")
        source = source.replace("Dr. Robin Middle Fox Jr.", "Dr. Robin Middle Jr.")
        edited = VCard(source).edit(ContactChange(family_name="Fox"))
        self.assertEqual(VCard(edited).fields()["display_name"], "Dr. Robin Middle Fox Jr.")

    def test_two_name_parts_are_replaced_against_the_original_text(self):
        source = _SAMPLE.replace("Dr. Robin Middle Fox Jr.", "Fox, Robin")
        edited = VCard(source).edit(ContactChange(given_name="Fox", family_name="Robin"))
        self.assertEqual(VCard(edited).fields()["display_name"], "Robin, Fox")
        edited = VCard(source.replace("Fox, Robin", "Fox Robin")).edit(
            ContactChange(given_name="", family_name=""),
        )
        self.assertEqual(VCard(edited).fields()["display_name"], "")

    def test_keeps_display_name_when_an_unchanged_part_overlaps(self):
        for display in ("Anne Marie", "Anne Marie (Anne)", "ANNE Marie (Anne)"):
            with self.subTest(display=display):
                source = f"BEGIN:VCARD\nVERSION:3.0\nN:Anne;Anne Marie;;;\nFN:{display}\nEND:VCARD\n"
                edited = VCard(source).edit(ContactChange(given_name="Ada"))
                self.assertEqual(edited, source.replace("N:Anne;Anne Marie;", "N:Anne;Ada;"))

    def test_keeps_a_display_name_that_can_hold_one_word_of_an_unchanged_part(self):
        for names, display in (
            ("Lee,Park;Lee", "Lee"), ("Lee,Park;Lee", "Lee Park"), ("Lee Park;Lee", "Lee"),
            ("Lee-Anne;Lee", "Lee"), ("Lee-Anne;Lee", "Lee-Anne"),
        ):
            with self.subTest(names=names, display=display):
                source = f"BEGIN:VCARD\nVERSION:3.0\nN:{names};;;\nFN:{display}\nEND:VCARD\n"
                edited = VCard(source).edit(ContactChange(given_name="River"))
                self.assertEqual(edited, source.replace(f"N:{names};", f"N:{names.partition(';')[0]};River;"))

    def test_preserves_a_custom_display_name_and_can_replace_it_explicitly(self):
        line = "item7.FN;LANGUAGE=en:Captain\n\t Robin\n"
        source = _SAMPLE.replace("FN:Dr. Robin Middle Fox Jr.\n", line)
        edited = VCard(source).edit(ContactChange(family_name="Reed"))
        self.assertEqual(edited, source.replace("N:Fox;", "N:Reed;"))
        explicit = VCard(edited).edit(ContactChange(display_name="Team, Lead"))
        self.assertEqual(explicit, edited.replace(line, "item7.FN;LANGUAGE=en:Team\\, Lead\n"))
        self.assertEqual(VCard(explicit).fields()["display_name"], "Team, Lead")
        reset = VCard(explicit).edit(ContactChange(display_name=""))
        self.assertEqual(VCard(reset).fields()["display_name"], "Dr. Robin Middle Reed Jr.")

    def test_new_cards_require_and_generate_a_display_name(self):
        card = VCard.new("fixture")
        for change, expected in (
            (ContactChange(display_name="Chosen", given_name="Robin"), "Chosen"),
            (ContactChange(given_name="Robin", family_name="Fox", organization="Office"), "Robin Fox"),
            (ContactChange(organization="Office", nickname="R"), "Office"),
            (ContactChange(nickname="R", add_emails=(ContactValue("a@example.invalid"),)), "R"),
            (ContactChange(add_emails=(ContactValue("a@example.invalid"), ContactValue("b@example.invalid")),
                           add_phones=(ContactValue("+15550100001"),)), "a@example.invalid"),
            (ContactChange(add_phones=(ContactValue("+15550100001"),)), "+15550100001"),
        ):
            with self.subTest(expected=expected):
                saved = VCard(card.edit(change))
                self.assertEqual(saved.fields()["display_name"], expected)
        for change in (ContactChange(display_name=""), ContactChange(note="A note")):
            with self.assertRaisesRegex(Problem, "invalid_contact"):
                card.edit(change)
        custom = VCard(card.source.replace("FN:", "FN:Custom"))
        with self.assertRaisesRegex(Problem, "invalid_contact"):
            custom.edit(ContactChange(display_name=""))

    def test_refuses_ambiguous_fields_and_preserves_untouched_opaque_fields(self):
        for note in ('NOTE;ENCODING=b:abc', 'NOTE;X-EXAMPLE="missing:old', "NOTE:one\nNOTE:two"):
            with self.subTest(note=note):
                card = VCard(_SAMPLE.replace("NOTE:Old note", note))
                self.assertIn("note", card.fields()["unreadable"])
                self.assertIn(note, card.edit(ContactChange(nickname="R")))
                with self.assertRaisesRegex(Problem, "contact_card_format"):
                    card.edit(ContactChange(note="New note"))
        for kwargs, error in (({}, "invalid_contact"),
                              ({"add_emails": (ContactValue("invalid"),)}, "invalid_email")):
            with self.assertRaisesRegex(Problem, error):
                ContactChange(**kwargs)

    def test_unescaped_commas_in_a_note_are_text(self):
        card = VCard(_SAMPLE.replace("NOTE:Old note", "NOTE:Tea, no sugar"))
        self.assertEqual(card.fields()["note"], "Tea, no sugar")
        edited = card.edit(ContactChange(note="Tea, milk"))
        self.assertIn("NOTE:Tea\\, milk", edited)
        self.assertEqual(VCard(edited).fields()["note"], "Tea, milk")

    def test_line_breaks_are_allowed_only_in_notes(self):
        for kwargs in (
            {"given_name": "one\ntwo"}, {"organization": "one\r\ntwo"},
            {"note": "one\rtwo"}, {"note": "one\ttwo"}, {"note": "one\x00two"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(Problem, "invalid_contact"):
                ContactChange(**kwargs)
        source = _SAMPLE.replace("N:Fox;Robin", r"N:Fox;Rob\nin")
        self.assertIn("given_name", VCard(source).fields()["unreadable"])


def _person(*, etag="revision-1", source="CONTACT", emails=("keep@example.invalid",), note=None):
    origin = {"id": "contact1", "type": source}
    person = {
        "resourceName": "people/contact1",
        "metadata": {"sources": [{**origin, "etag": etag}]},
        "names": [{"givenName": "Robin", "familyName": "Fox", "middleName": "M",
                   "metadata": {"source": origin}}],
        "emailAddresses": [
            {"metadata": {"source": origin}, "value": value, "type": "custom",
             "formattedType": "Custom", "displayName": "Preferred"}
            for value in emails
        ],
        "organizations": [
            {"metadata": {"source": origin}, "name": "Office", "title": "Engineer",
             "department": "Support", "domain": "example.invalid", "type": "work"},
            {"metadata": {"source": origin}, "name": "Club", "title": "Lead"},
        ],
        "birthdays": [{"date": {"year": 2000}}],
    }
    if note is not None:
        person["biographies"] = [
            {"metadata": {"source": origin}, "value": note, "contentType": "TEXT_PLAIN"},
        ]
    return person


class _ProviderCase:
    def setup_provider(self, provider):
        self.runtime = Connection()
        binding, id_ = "synthetic-binding", "verified-synthetic-identity"
        self.profile = {
            "provider": provider, "binding": binding, "identity": id_, "features": ["contacts"],
            "feature_read": {"contacts": ["reader"]},
        }
        self.service = SimpleNamespace(
            unique_id=DOMAIN, entry_id="service", state=SimpleNamespace(value="loaded"),
            options={"accounts": {"home": self.profile}}, data={},
        )
        self.entry = SimpleNamespace(
            entry_id="connection", unique_id=id_, state=self.service.state, runtime_data=self.runtime,
            data={"profile": "home", "provider": provider, "binding": binding, "service_id": "service",
                  "operations": ["contacts_read", "contacts_write"], "token": {"access_token": "fixture"}},
            async_start_reauth=Mock(),
        )
        self.key = ContactKey(binding, "people/contact1" if provider == "google" else _CARD)
        if provider == "google":
            self.entry.data["token"]["scope"] = GOOGLE + "contacts"
            self.runtime._verify = AsyncMock(return_value=None)
        else:
            email = "provider@example.invalid"
            self.entry.data["token"]["scope"] = "login:email"
            self.entry.data.update(contacts_user=digest(email), contacts_password="fixture")
            self.runtime._verify = AsyncMock(return_value=email)
            self.runtime._check_card = AsyncMock()
        self.user = SimpleNamespace(is_active=True, system_generated=False)
        self.hass = SimpleNamespace(
            auth=SimpleNamespace(async_get_user=AsyncMock(return_value=self.user)),
            config_entries=SimpleNamespace(
                async_entries=lambda *_: [self.service, self.entry],
                async_get_entry=lambda _: self.entry,
            ),
        )
        self.approved = Mock()
        self.responses = []
        self.calls = []
        self.enterContext(patch("custom_components.secretary.contact_data._session", return_value=self))

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        self.assertFalse(kwargs["allow_redirects"])
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if callable(response):
            response = response()
        if isinstance(response, Exception):
            raise response
        if isinstance(response, int):
            response = (response, b"", {})
        if isinstance(response, dict):
            response = (200, json.dumps(response).encode(), {})
        status, data, headers = response

        async def chunks(_):
            yield data

        yield SimpleNamespace(
            status=status, headers=headers, content=SimpleNamespace(iter_chunked=chunks)
        )

    def read(self):
        return async_read_contact(self.hass, "reader", "home", self.key)

    def update(self, change, revision="revision-1"):
        return async_update_contact(
            self.hass, "reader", "home", self.key, revision, change, authorize=self.approved,
        )

    def remove(self, revision="revision-1"):
        return async_delete_contact(
            self.hass, "reader", "home", self.key, revision, authorize=self.approved,
        )

    def create(self, book, change):
        return async_create_contact(
            self.hass, "reader", "home", book, change, authorize=self.approved,
        )

    def reconcile(self, receipt):
        return async_reconcile_contact(self.hass, "reader", "home", receipt)


class GoogleContactsTest(_ProviderCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.setup_provider("google")

    async def test_update_replaces_only_changed_contact_fields(self):
        before = _person(emails=("keep@example.invalid", "remove@example.invalid"))
        before["emailAddresses"] += [
            {"value": "directory@example.invalid", "metadata": {"source": {"type": "DOMAIN_PROFILE"}}}
        ]
        self.responses.append(before)
        card = await self.read()
        self.assertEqual(card.revision, "revision-1")
        self.assertEqual([email.value for email in card.emails],
                         ["keep@example.invalid", "remove@example.invalid"])
        after = _person(etag="revision-2", emails=("keep@example.invalid",))
        after["organizations"][0]["title"] = "Lead"
        self.responses.extend([before, after, after])
        result = await self.update(ContactChange(job_title="Lead", remove_emails=card.emails[1:]))
        self.assertEqual(result.state, "applied")
        self.assertEqual(result.adjusted, ())
        self.assertEqual(result.card.job_title, "Lead")
        self.assertEqual([method for method, _, _ in self.calls], ["GET", "GET", "PATCH", "GET"])
        request = self.calls[-2][2]
        self.assertEqual(request["params"]["updatePersonFields"], "organizations,emailAddresses")
        self.assertEqual(request["json"]["metadata"]["sources"], [
            {"type": "CONTACT", "id": "contact1", "etag": "revision-1"}
        ])
        self.assertEqual(request["json"]["emailAddresses"], [
            {"value": "keep@example.invalid", "type": "custom", "displayName": "Preferred"}
        ])
        self.assertEqual(request["json"]["organizations"], [
            {"name": "Office", "title": "Lead", "department": "Support",
             "domain": "example.invalid", "type": "work"},
            {"name": "Club", "title": "Lead"},
        ])
        self.assertEqual(set(request["json"]), {"resourceName", "metadata", "organizations", "emailAddresses"})

    async def test_create_and_delete_verify_by_reading(self):
        (book,) = await async_contact_books(self.hass, "reader", "home")
        after = _person(etag="created")
        self.responses.extend([after, after])
        result = await self.create(book.key, ContactChange(given_name="Robin", family_name="Fox"))
        self.assertEqual(result.state, "applied")
        self.assertEqual(self.calls[0][1], "https://people.googleapis.com/v1/people:createContact")
        self.assertEqual(result.card.key, self.key)
        self.responses.extend([after, 200, 404])
        self.assertEqual((await self.remove("created")).state, "applied")
        self.assertEqual([method for method, _, _ in self.calls], ["POST", "GET", "GET", "DELETE", "GET"])

    async def test_name_update_omits_missing_unstructured_name_and_generated_attributes(self):
        before = _person()
        before["names"][0].update(displayName="Robin M Fox", displayNameLastFirst="Fox, Robin M")
        after = _person(etag="revision-2")
        after["names"][0].update(givenName="River", unstructuredName="River Fox", type="")
        self.responses.extend([before, after, after])
        result = await self.update(ContactChange(given_name="River"))
        self.assertEqual(result.state, "applied")
        self.assertEqual(result.card.given_name, "River")
        self.assertEqual(self.calls[-2][2]["json"]["names"], [
            {"givenName": "River", "familyName": "Fox", "middleName": "M"},
        ])

    async def test_name_update_preserves_unstructured_text_around_the_changed_part(self):
        for given, raw, expected, stored, state in (
            ("Robin", "Captain Robin", "Captain River", "Captain River", "applied"),
            ("Robin", "Captain Robin", "Captain River", "River Fox", "uncertain"),
            ("Robin", "Fox, ROBIN", "Fox, River", "Fox, River", "applied"),
            ("Robin", "Robin / Robin", "Robin / Robin", "Robin / Robin", "applied"),
            ("Robin", "Captain Robinson", "Captain Robinson", "Captain Robinson", "applied"),
            ("Robin", "", "River M Fox", "River M Fox", "applied"),
            ("", "Fox M", "Fox River M", "Fox River M", "applied"),
            ("", "Fox  M", "Fox  M", "Fox  M", "applied"),
        ):
            with self.subTest(given=given, raw=raw, stored=stored):
                before = _person()
                before["names"][0].update(givenName=given, unstructuredName=raw, displayName=raw)
                after = _person(etag="revision-2")
                after["names"][0].update(givenName="River", unstructuredName=stored)
                self.responses.extend([before, after, after])
                self.assertEqual((await self.update(ContactChange(given_name="River"))).state, state)
                self.assertEqual(self.calls[-2][2]["json"]["names"][0]["unstructuredName"], expected)

    async def test_name_update_keeps_an_overlapping_unstructured_name(self):
        before = _person()
        before["names"][0].update(givenName="Anne Marie", familyName="Anne", unstructuredName="Anne Marie")
        after = deepcopy(before)
        after["metadata"]["sources"][0]["etag"] = "revision-2"
        after["names"][0]["givenName"] = "Ada"
        self.responses.extend([before, after, after])
        result = await self.update(ContactChange(given_name="Ada"))
        self.assertEqual((result.state, result.adjusted), ("applied", ()))
        self.assertEqual(self.calls[-2][2]["json"]["names"][0]["unstructuredName"], "Anne Marie")

    async def test_explicit_display_name_verifies_the_server_display_when_parts_are_reparsed(self):
        for display, state in (("River Reed", "applied"), ("Robin Fox", "uncertain")):
            with self.subTest(display=display):
                after = _person(etag="revision-2")
                after["names"][0].update(givenName="River", familyName="Reed", displayName=display,
                                         unstructuredName="River Reed")
                self.responses.extend([_person(), after, after])
                result = await self.update(ContactChange(display_name="River Reed"))
                self.assertEqual(result.state, state)
                self.assertEqual(result.adjusted, ("family_name", "given_name") if state == "applied" else ())
                self.assertEqual(self.calls[-2][2]["json"]["names"], [{
                    "givenName": "Robin", "familyName": "Fox", "middleName": "M",
                    "unstructuredName": "River Reed",
                }])
                if result.card:
                    self.assertEqual((result.card.display_name, result.card.family_name), (display, "Reed"))

    async def test_explicit_display_name_also_verifies_each_requested_name_part(self):
        for change, given, family, state in (
            (ContactChange(display_name="Captain River", given_name="River"), "River", "Reed", "applied"),
            (ContactChange(display_name="Captain River", given_name="River"), "Robin", "Reed", "uncertain"),
            (ContactChange(display_name="Captain River", family_name=""), "River", "", "applied"),
            (ContactChange(display_name="Captain River", family_name=""), "River", "Fox", "uncertain"),
            (ContactChange(display_name="Captain River", given_name="River", family_name="Reed"),
             "River", "Reed", "applied"),
        ):
            with self.subTest(change=change.singles(), given=given, family=family):
                after = _person(etag="revision-2")
                after["names"][0].update(givenName=given, familyName=family, displayName="Captain River")
                self.responses.extend([_person(), after, after])
                result = await self.update(change)
                self.assertEqual(result.state, state)
                if result.card:
                    self.assertEqual((result.card.given_name, result.card.family_name), (given, family))

    async def test_display_name_noop_compares_the_visible_value(self):
        before = _person()
        before["names"][0].update(displayName="Robin M Fox", unstructuredName="Captain Robin")
        self.responses.append(before)
        result = await self.update(ContactChange(display_name="Robin M Fox"))
        self.assertEqual(result.state, "unchanged")
        self.assertEqual([method for method, _, _ in self.calls], ["GET"])

        after = _person(etag="revision-2")
        after["names"][0]["displayName"] = "Captain Robin"
        self.responses.extend([before, after, after])
        result = await self.update(ContactChange(display_name="Captain Robin"))
        self.assertEqual(result.state, "applied")
        self.assertEqual(self.calls[-2][2]["json"]["names"][0]["unstructuredName"], "Captain Robin")

        after["names"][0].update(givenName="River", displayName="Robin M Fox")
        self.responses.extend([before, after, after])
        result = await self.update(ContactChange(display_name="Robin M Fox", given_name="River"))
        self.assertEqual(result.state, "applied")
        self.assertEqual(self.calls[-2][2]["json"]["names"][0]["unstructuredName"], "Robin M Fox")

    async def test_creates_a_contact_with_only_an_explicit_display_name(self):
        (book,) = await async_contact_books(self.hass, "reader", "home")
        after = _person(etag="created")
        after["names"][0].update(displayName="Robin Fox", unstructuredName="Robin Fox")
        self.responses.extend([after, after])
        result = await self.create(book.key, ContactChange(display_name="Robin Fox"))
        self.assertEqual(result.state, "applied")
        self.assertEqual(result.adjusted, ("family_name", "given_name", "middle_name"))
        self.assertEqual(result.card.display_name, "Robin Fox")
        self.assertEqual(self.calls[0][2]["json"], {"names": [{"unstructuredName": "Robin Fox"}]})

    async def test_readback_compares_entry_values_types_and_duplicates(self):
        before = _person(emails=("a@example.invalid", "a@example.invalid", "b@example.invalid"))
        shared, duplicate, other = before["emailAddresses"]
        shared["type"] = duplicate["type"] = "WORK"
        metadata = shared["metadata"]
        before["phoneNumbers"] = [
            {"value": "+15550100001", "type": "CELL", "metadata": metadata},
            {"value": "+15550100002", "type": "Workshop", "metadata": metadata},
        ]
        change = ContactChange(add_emails=(ContactValue("c@example.invalid"),),
                               add_phones=(ContactValue("+15550100003", types=("home",)),))
        after = _person(etag="revision-2")
        after["emailAddresses"] = [
            {"value": "c@example.invalid", "metadata": metadata},
            {**other, "type": "CUSTOM", "formattedType": "New label"},
            {**duplicate, "type": "work"}, {**shared, "type": "work"},
        ]
        after["phoneNumbers"] = [
            {"value": "+15550100003", "type": "HOME", "metadata": metadata},
            {"value": "+15550100002", "type": "workshop", "metadata": metadata},
            {"value": "+15550100001", "type": "cell", "metadata": metadata},
        ]
        for difference in (
            "none", "collapsed email", "missing phone", "email type added", "custom email type changed",
            "custom phone type changed", "cell replaced by mobile",
        ):
            with self.subTest(difference=difference):
                readback = deepcopy(after)
                if difference == "collapsed email":
                    readback["emailAddresses"].pop()
                elif difference == "missing phone":
                    readback["phoneNumbers"].pop()
                elif difference == "email type added":
                    readback["emailAddresses"][0]["type"] = "internet"
                elif difference == "custom email type changed":
                    readback["emailAddresses"][1]["type"] = "other custom"
                elif difference == "custom phone type changed":
                    readback["phoneNumbers"][1]["type"] = "other custom"
                elif difference == "cell replaced by mobile":
                    readback["phoneNumbers"][-1]["type"] = "mobile"
                self.responses.extend([before, after, readback])
                result = await self.update(change)
                self.assertEqual(result.state, "applied" if difference == "none" else "uncertain")
                self.assertEqual(result.adjusted, ("emails", "phones") if difference == "none" else ())
                self.assertEqual([method for method, _, _ in self.calls[-3:]], ["GET", "PATCH", "GET"])

    async def test_strict_readback_uses_writable_labels_and_ignores_google_output_attributes(self):
        (book,) = await async_contact_books(self.hass, "reader", "home")
        after = _person(etag="created", emails=("one@example.invalid",))
        metadata = after["names"][0]["metadata"]
        after["emailAddresses"] = [
            {"value": "one@example.invalid", "type": "custom", "formattedType": "Custom", "metadata": metadata},
        ]
        after["phoneNumbers"] = [
            {"value": "+15550100001", "type": "home", "formattedType": "Home",
             "canonicalForm": "+15550100001", "metadata": metadata},
        ]
        change = ContactChange(add_emails=(ContactValue("one@example.invalid", types=("custom",)),),
                               add_phones=(ContactValue("+15550100001", types=("home",)),))
        self.responses.extend([after, after])
        result = await self.create(book.key, change)
        self.assertEqual((result.state, result.adjusted), ("applied", ()))

        labeled = deepcopy(after)
        labeled["emailAddresses"][0]["displayName"] = "Custom label"
        self.responses.extend([labeled, labeled])
        result = await self.create(book.key, change)
        self.assertEqual((result.state, result.adjusted), ("applied", ("emails",)))

    async def test_display_name_derived_by_google_is_not_an_adjustment(self):
        (book,) = await async_contact_books(self.hass, "reader", "home")
        after = _person(etag="created")
        after["names"][0].update(
            givenName="Robin", familyName="Fox", displayName="Robin Fox", unstructuredName="Robin Fox",
        )
        after["names"][0].pop("middleName", None)
        self.responses.extend([after, after])
        result = await self.create(book.key, ContactChange(given_name="Robin", family_name="Fox"))
        self.assertNotIn("unstructuredName", self.calls[-2][2]["json"]["names"][0])
        self.assertEqual((result.state, result.adjusted), ("applied", ()))

    async def test_different_managed_name_in_readback_is_uncertain(self):
        after = _person(etag="revision-2")
        self.responses.extend([_person(), after, after])
        result = await self.update(ContactChange(given_name="River"))
        self.assertEqual(result.state, "uncertain")
        self.assertEqual([method for method, _, _ in self.calls], ["GET", "PATCH", "GET"])

    async def test_multiline_note_read_update_and_create(self):
        before = _person(note="First\r\nSecond")
        self.responses.append(before)
        self.assertEqual((await self.read()).note, "First\nSecond")

        after = _person(etag="revision-2", note="Updated\r\nNote")
        self.responses.extend([before, after, after])
        updated = await self.update(ContactChange(note="Updated\r\nNote"))
        self.assertEqual(updated.state, "applied")
        self.assertEqual(updated.card.note, "Updated\nNote")
        self.assertEqual(self.calls[-2][2]["json"]["biographies"][0]["value"], "Updated\nNote")

        (book,) = await async_contact_books(self.hass, "reader", "home")
        after = _person(etag="created", note="New\r\nNote")
        self.responses.extend([after, after])
        created = await self.create(book.key, ContactChange(note="New\nNote"))
        self.assertEqual(created.state, "applied")
        self.assertEqual(created.card.note, "New\nNote")
        self.assertEqual(self.calls[-2][2]["json"]["biographies"][0]["value"], "New\nNote")

    async def test_missing_permission_read_only_and_stale_are_refused(self):
        self.entry.data["operations"] = ["contacts_read"]
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.update(ContactChange(given_name="River"))
        self.assertFalse(self.calls)
        self.entry.data["operations"] = ["contacts_read", "contacts_write"]
        for source in ("DOMAIN_PROFILE", "OTHER_CONTACT"):
            directory = _person(source=source)
            self.responses.extend([directory, directory])
            card = await self.read()
            self.assertEqual(card.editable, "no")
            self.assertEqual(card.deletable, "no")
            with self.assertRaisesRegex(Problem, "contact_read_only"):
                await self.remove(card.revision)
        self.responses.append(_person(etag="revision-2"))
        with self.assertRaisesRegex(Problem, "stale_contact"):
            await self.update(ContactChange(given_name="River"))
        self.assertTrue(all(method == "GET" for method, _, _ in self.calls))

    async def test_card_and_book_capabilities_require_granted_write_permission(self):
        for operations, scope, capability in (
            (["contacts_read"], "contacts", "no"),
            (["contacts_read", "contacts_write"], "contacts.readonly", "no"),
            (["contacts_read", "contacts_write"], "contacts", "yes"),
        ):
            with self.subTest(operations=operations, scope=scope):
                self.entry.data["operations"] = operations
                self.entry.data["token"]["scope"] = GOOGLE + scope
                self.responses.append(_person())
                card = await self.read()
                (book,) = await async_contact_books(self.hass, "reader", "home")
                self.assertEqual((card.editable, card.deletable, card.book.editable, book.editable),
                                 (capability,) * 4)

    async def test_failed_precondition_is_a_definite_stale_result(self):
        error = {"error": {"errors": [{"reason": "failedPrecondition"}]}}
        self.responses.extend([_person(), (400, json.dumps(error).encode(), {})])
        with self.assertRaisesRegex(Problem, "stale_contact"):
            await self.update(ContactChange(given_name="River"))
        self.assertEqual([method for method, _, _ in self.calls], ["GET", "PATCH"])

    async def test_lost_response_is_never_repeated_and_can_be_reconciled(self):
        self.responses.extend([_person(), TimeoutError("private response")])
        result = await self.update(ContactChange(given_name="River"))
        self.assertEqual(result.state, "uncertain")
        after = _person(etag="revision-2")
        after["names"][0].update(givenName="River", middleName="Renamed", honorificSuffix="Jr.")
        self.responses.append(after)
        replay = await self.reconcile(result.receipt)
        self.assertEqual((replay.state, replay.adjusted), ("applied", ("honorific_suffix", "middle_name")))
        self.assertEqual([method for method, _, _ in self.calls], ["GET", "PATCH", "GET"])
        (book,) = await async_contact_books(self.hass, "reader", "home")
        self.responses.append(TimeoutError())
        lost = await self.create(book.key, ContactChange(given_name="New"))
        self.assertEqual((await self.reconcile(lost.receipt)).state, "uncertain")
        self.assertEqual(self.calls[-1][0], "POST")

    async def test_cleared_fields_missing_from_response_and_revoked_before_write(self):
        before = _person()
        after = _person(etag="revision-2")
        del after["names"][0]["givenName"]
        self.responses.extend([before, after, after])
        result = await self.update(ContactChange(given_name=""))
        self.assertEqual(result.card.given_name, "")
        self.assertEqual(self.calls[-2][2]["json"]["names"], [{"familyName": "Fox", "middleName": "M"}])

        def revoke():
            self.entry.data = {**self.entry.data, "operations": ["contacts_read"]}
            return after

        self.responses.append(revoke)
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.update(ContactChange(given_name="Revoked"), "revision-2")
        self.assertEqual(self.calls[-1][0], "GET")

    async def test_approval_guard_is_checked_again_before_mutation(self):
        self.approved.side_effect = [None, Problem("no_access")]
        self.responses.append(_person())
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.update(ContactChange(given_name="River"))
        self.assertEqual([method for method, _, _ in self.calls], ["GET"])

    async def test_duplicate_email_is_a_noop(self):
        self.responses.append(_person())
        result = await self.update(ContactChange(add_emails=(ContactValue("KEEP@example.invalid"),)))
        self.assertEqual(result.state, "unchanged")
        self.assertEqual([method for method, _, _ in self.calls], ["GET"])


@unittest.skipUnless(_DAV, "Requires aiohttp and defusedxml")
class YandexContactsTest(_ProviderCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.setup_provider("yandex")

    @staticmethod
    def xml(inner):
        return (207, (
            '<multistatus xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
            f"<response>{inner}</response></multistatus>"
        ).encode(), {})

    def discovery(self, *privileges):
        tags = "".join(f"<privilege><{name}/></privilege>" for name in privileges)
        privilege = f"<current-user-privilege-set>{tags}</current-user-privilege-set>"
        status = "200 OK" if privileges else "404 Not Found"
        self.responses.extend((
            self.xml("<current-user-principal><href>/principal</href></current-user-principal>"),
            self.xml("<c:addressbook-home-set><href>/home/</href></c:addressbook-home-set>"),
            self.xml(
                "<href>/home/book/</href>"
                "<propstat><prop><resourcetype><c:addressbook/></resourcetype>"
                "<displayname>Book</displayname></prop><status>HTTP/1.1 200 OK</status></propstat>"
                f"<propstat><prop>{privilege}</prop><status>HTTP/1.1 {status}</status></propstat>"
            ),
        ))

    @staticmethod
    def card(body=_SAMPLE, etag='"revision-1"'):
        return (200, body.encode(), {"ETag": etag})

    async def test_unknown_privileges_send_conditional_update_and_replace_only_one_cache_entry(self):
        self.discovery()
        self.responses.append(self.card())
        card = await self.read()
        self.assertEqual(card.editable, "unknown")
        self.assertEqual(card.deletable, "unknown")
        self.assertEqual(card.book.name, "Book")
        self.assertIn(b"current-user-privilege-set", self.calls[2][2]["data"])

        from custom_components.secretary import yandex

        old = self.runtime.contact_cards = {_BOOK: {_CARD: ("old", [], []), "other": ("a", [], [])}}
        started, release = asyncio.Event(), asyncio.Event()

        async def stale_book(*_):
            started.set()
            await release.wait()
            return {_CARD: ("old", ["Robin"], ["work@example.invalid"])}

        with patch.object(yandex, "_book", side_effect=stale_book):
            self.discovery("read")
            lookup = asyncio.create_task(yandex.contacts(
                self, "provider@example.invalid", "fixture", "Robin", cache=old,
            ))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.discovery()
                self.responses.append(self.card())
                change = ContactChange(add_emails=(ContactValue("new@example.invalid", types=("work",)),))
                edited = VCard(_SAMPLE).edit(change)
                self.responses.extend([204, self.card(edited, '"revision-2"')])
                result = await self.update(change, card.revision)
                self.assertEqual(result.state, "applied")
                self.assertEqual(result.adjusted, ())
            finally:
                release.set()
                await lookup
        method, url, put = self.calls[-2]
        self.assertEqual((method, url), ("PUT", _CARD))
        self.assertEqual(put["headers"]["If-Match"], card.revision)
        self.assertEqual(put["data"], edited.encode())
        cache = self.runtime.contact_cards[_BOOK]
        self.assertEqual(cache["other"], ("a", [], []))
        self.assertEqual(cache[_CARD][0], '"revision-2"')
        self.assertIn("new@example.invalid", cache[_CARD][2])

    async def test_known_book_privileges_refuse_before_sending(self):
        self.discovery("read")
        self.responses.append(self.card())
        with self.assertRaisesRegex(Problem, "contact_read_only"):
            await self.update(ContactChange(nickname="River"), '"revision-1"')
        self.assertEqual([method for method, _, _ in self.calls], ["PROPFIND"] * 3 + ["GET"])
        self.discovery("bind")
        (book,) = await async_contact_books(self.hass, "reader", "home")
        self.assertEqual(book.editable, "yes")
        self.discovery("bind")
        self.responses.append(self.card())
        card = await self.read()
        self.assertEqual(card.editable, "no")
        self.assertEqual(card.deletable, "no")

    async def test_card_and_book_capabilities_require_granted_write_permission(self):
        self.entry.data["operations"] = ["contacts_read"]
        for privileges in (("all",), ()):
            with self.subTest(privileges=privileges):
                self.discovery(*privileges)
                self.responses.append(self.card())
                card = await self.read()
                self.discovery(*privileges)
                (book,) = await async_contact_books(self.hass, "reader", "home")
                self.assertEqual((card.editable, card.deletable, card.book.editable, book.editable), ("no",) * 4)
        with self.assertRaisesRegex(Problem, "no_access"):
            await self.update(ContactChange(nickname="River"), '"revision-1"')
        self.assertTrue(all(method in ("PROPFIND", "GET") for method, _, _ in self.calls))

    async def test_delete_uses_book_unbind_privilege_independently_of_editing(self):
        for privileges, edit, delete in (
            (("write-content",), "yes", "no"), (("bind",), "no", "no"),
            (("unbind",), "no", "yes"), (("write",), "yes", "yes"),
            (("all",), "yes", "yes"), ((), "unknown", "unknown"),
        ):
            with self.subTest(privileges=privileges):
                self.discovery(*privileges)
                self.responses.append(self.card())
                card = await self.read()
                self.assertEqual((card.editable, card.deletable), (edit, delete))

                self.discovery(*privileges)
                self.responses.append(self.card())
                if delete == "no":
                    with self.assertRaisesRegex(Problem, "contact_read_only"):
                        await self.remove(card.revision)
                    self.assertEqual(self.calls[-1][0], "GET")
                elif delete == "unknown":
                    self.responses.append(403)
                    with self.assertRaisesRegex(Problem, "contact_read_only"):
                        await self.remove(card.revision)
                    self.assertEqual(self.calls[-1][0], "DELETE")
                else:
                    self.responses.extend([204, 404])
                    self.assertEqual((await self.remove(card.revision)).state, "applied")
                    method, _, kwargs = self.calls[-2]
                    self.assertEqual((method, kwargs["headers"]["If-Match"]), ("DELETE", card.revision))

    async def test_unbind_does_not_allow_delete_without_a_strong_revision(self):
        self.discovery("unbind")
        self.responses.append(self.card(etag='W/"revision-1"'))
        card = await self.read()
        self.assertEqual(card.deletable, "no")
        self.discovery("unbind")
        self.responses.append(self.card(etag='W/"revision-1"'))
        with self.assertRaisesRegex(Problem, "contact_read_only"):
            await self.remove(card.revision)
        self.assertEqual(self.calls[-1][0], "GET")

    async def test_yandex_precondition_and_read_only_responses(self):
        for status, error in ((412, "stale_contact"), (403, "contact_read_only"),
                              (405, "contact_read_only")):
            with self.subTest(status=status):
                self.discovery()
                self.responses.extend([self.card(), status])
                with self.assertRaisesRegex(Problem, error):
                    await self.update(ContactChange(nickname="River"), '"revision-1"')
                self.assertEqual(self.calls[-1][0], "PUT")

    async def test_create_lost_answer_uses_uid_and_reconcile_only_reads(self):
        self.discovery("bind")
        self.responses.append(TimeoutError())
        result = await self.create(ContactKey(self.key.binding, _BOOK),
                                   ContactChange(given_name="River"))
        method, url, kwargs = self.calls[-1]
        self.assertEqual(method, "PUT")
        self.assertEqual(kwargs["headers"]["If-None-Match"], "*")
        uid = re.search(rb"UID:([a-f0-9-]{36})\r\n", kwargs["data"])[1].decode()
        self.assertEqual(url, _BOOK + uid + ".vcf")
        self.assertEqual(result.state, "uncertain")
        self.discovery("bind")
        stored = kwargs["data"].decode().replace("N:;River;;;", "N:;River;Middle;Dr.;Jr.")
        self.responses.append(self.card(stored, '"created"'))
        replay = await self.reconcile(result.receipt)
        self.assertEqual(replay.state, "applied")
        self.assertEqual(replay.adjusted, ("honorific_prefix", "honorific_suffix", "middle_name"))
        self.assertEqual(replay.card.given_name, "River")
        self.assertEqual(sum(method == "PUT" for method, _, _ in self.calls), 1)

    async def test_readback_reports_entry_adjustments_after_verification_succeeds(self):
        after = (
            "BEGIN:VCARD\r\nVERSION:3.0\r\nREV:20261224T120000Z\r\nPRODID:Example\r\n"
            "NICKNAME:River\r\nTITLE:Engineer\r\nNOTE:Old note\r\n"
            "TEL;TYPE=MOBILE,VOICE:+15550100002\r\nTEL;TYPE=home,X-CUSTOM:+15550100001\r\n"
            "EMAIL;TYPE=HOME,PREF:home@example.invalid\r\nEMAIL;TYPE=INTERNET,WORK:work@example.invalid\r\n"
            "ORG:Office;Division;Team\\; A\r\nFN:Dr. Robin Middle Fox Jr.\r\n"
            "N:Fox;Robin;Middle;Dr.;Jr.\r\nEND:VCARD\r\n"
        )
        self.discovery("write")
        self.responses.extend([self.card(), 204, self.card(after, '"revision-2"')])
        result = await self.update(ContactChange(nickname="River"), '"revision-1"')
        self.assertEqual(result.state, "applied")
        self.assertEqual(result.card.nickname, "River")
        self.assertEqual(result.adjusted, ("emails", "phones"))

    async def test_strict_readback_ignores_unmanaged_properties_and_reports_changed_labels(self):
        change = ContactChange(nickname="River")
        edited = VCard(_SAMPLE).edit(change)
        saved = edited.replace("END:VCARD", "PRODID:Example\nREV:20261224T120000Z\nUID:fixture\nEND:VCARD")
        saved = saved.replace("home@example.\n invalid", "home@example.invalid")
        for label, adjusted in (("Business", ()), ("Renamed", ("emails",))):
            with self.subTest(label=label):
                self.discovery("write")
                self.responses.extend([
                    self.card(), 204, self.card(saved.replace("X-ABLabel:Business", f"X-ABLabel:{label}"),
                                                '"revision-2"'),
                ])
                result = await self.update(change, '"revision-1"')
                self.assertEqual((result.state, result.adjusted), ("applied", adjusted))

    async def test_readback_refuses_collapsed_duplicates_and_changed_well_known_types(self):
        repeated = "TEL;TYPE=cell:+15550100002\n"
        before = _SAMPLE.replace(repeated, repeated * 2)
        after = VCard(before).edit(ContactChange(nickname="River"))
        for saved in (
            after.replace(repeated * 2, repeated),
            after.replace("TEL;TYPE=home:", "TEL;TYPE=fax:"),
            after.replace("item1.EMAIL;TYPE=work:", "item1.EMAIL;TYPE=home:"),
            after.replace("item1.EMAIL;TYPE=work:work@example.invalid\n", ""),
        ):
            self.discovery("write")
            self.responses.extend([self.card(before), 204, self.card(saved, '"revision-2"')])
            result = await self.update(ContactChange(nickname="River"), '"revision-1"')
            self.assertEqual(result.state, "uncertain")
            self.assertEqual([method for method, _, _ in self.calls[-3:]], ["GET", "PUT", "GET"])

    async def test_changed_or_unreadable_managed_field_in_readback_is_uncertain(self):
        for note in ("NOTE:Different\n", "NOTE;ENCODING=b:abc\n"):
            with self.subTest(note=note):
                self.discovery("write")
                before = _SAMPLE.replace("NOTE:Old note\n", "")
                after = before.replace("END:VCARD", f"NICKNAME:River\n{note}END:VCARD")
                self.responses.extend([self.card(before), 204, self.card(after, '"revision-2"')])
                result = await self.update(ContactChange(nickname="River"), '"revision-1"')
                self.assertEqual(result.state, "uncertain")
                self.assertEqual([method for method, _, _ in self.calls[-3:]], ["GET", "PUT", "GET"])

    async def test_multiline_note_read_update_and_create(self):
        before = _SAMPLE.replace("NOTE:Old note", r"NOTE:First\NSecond")
        self.discovery("write")
        self.responses.append(self.card(before))
        self.assertEqual((await self.read()).note, "First\nSecond")

        after = before.replace(r"NOTE:First\NSecond", r"NOTE:Updated\nNote")
        self.discovery("write")
        self.responses.extend([self.card(before), 204, self.card(after, '"revision-2"')])
        updated = await self.update(ContactChange(note="Updated\r\nNote"), '"revision-1"')
        self.assertEqual(updated.state, "applied")
        self.assertEqual(updated.card.note, "Updated\nNote")
        self.assertIn(b"NOTE:Updated\\nNote\n", self.calls[-2][2]["data"])

        self.discovery("write")
        key = ContactKey(self.key.binding, _BOOK)
        with self.assertRaisesRegex(Problem, "invalid_contact"):
            await self.create(key, ContactChange(note="New\nNote"))
        self.assertEqual(self.calls[-1][0], "PROPFIND")

        self.discovery("write")
        after = "BEGIN:VCARD\r\nVERSION:3.0\r\nN:;;;;\r\nFN:Robin\r\nNOTE:New\\nNote\r\nEND:VCARD\r\n"
        self.responses.extend([201, self.card(after, '"created"')])
        created = await self.create(key, ContactChange(note="New\nNote", display_name="Robin"))
        self.assertEqual(created.state, "applied")
        self.assertEqual(created.adjusted, ())
        self.assertEqual(created.card.note, "New\nNote")
        self.assertIn(b"NOTE:New\\nNote\r\n", self.calls[-2][2]["data"])

    async def test_readback_failure_remains_uncertain_and_delete_is_conditional(self):
        self.discovery("write")
        self.responses.extend([self.card(), 204, 503])
        result = await self.update(ContactChange(nickname="River"), '"revision-1"')
        self.assertEqual(result.state, "uncertain")
        self.discovery("write")
        self.responses.extend([self.card(), 204, 404])
        result = await self.remove('"revision-1"')
        self.assertEqual(result.state, "applied")
        self.assertEqual(self.calls[-2][0], "DELETE")
        self.assertEqual(self.calls[-2][2]["headers"]["If-Match"], '"revision-1"')

    async def test_writes_for_one_connection_hold_the_lock_through_readback(self):
        self.discovery("write")
        self.responses.extend([self.card(), 204, 404])
        self.discovery("write")
        self.responses.append(404)
        first = asyncio.create_task(self.remove('"revision-1"'))
        second = asyncio.create_task(self.remove('"revision-1"'))
        self.assertEqual((await first).state, "applied")
        with self.assertRaisesRegex(Problem, "stale_contact"):
            await second
        self.assertEqual([method for method, _, _ in self.calls],
                         ["PROPFIND"] * 3 + ["GET", "DELETE", "GET"] + ["PROPFIND"] * 3 + ["GET"])


if __name__ == "__main__":
    unittest.main()
