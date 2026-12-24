"""Bounded, TLS-only CardDAV requests with synthetic XML and vCards."""

from contextlib import asynccontextmanager
from importlib.util import find_spec
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary.people import (
    SUGGESTIONS, ClarifyAddress, ClarifyPerson, UnknownPerson, _match, _similar,
)
from custom_components.secretary.planner import Problem
from custom_components.secretary.providers import digest

AVAILABLE = find_spec("aiohttp") and find_spec("defusedxml")
if AVAILABLE:
    from custom_components.secretary import yandex


def multistatus(inner):
    return (
        '<multistatus xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
        f"<response>{inner}</response></multistatus>"
    ).encode()


PRINCIPAL = multistatus(
    "<current-user-principal><href>/principal</href></current-user-principal>"
)


@unittest.skipUnless(AVAILABLE, "Requires aiohttp and defusedxml")
class CardDAVTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.password = uuid4().hex
        self.user = "example@example.invalid"
        self.responses = []
        self.calls = []

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        self.assertTrue(url.startswith(yandex.DAV))
        self.assertFalse(kwargs["allow_redirects"])
        self.assertGreater(kwargs["timeout"].total, 0)
        self.calls.append((method, url, kwargs["data"]))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result

        async def chunks(size):
            yield result

        yield SimpleNamespace(
            status=result if isinstance(result, int) else 207,
            content=SimpleNamespace(iter_chunked=chunks),
        )

    async def test_authentication_and_unavailability(self):
        for result, error in (
            (401, "invalid_app_password"), (503, "contact_server"),
            (302, "contact_server"), (TimeoutError(self.password), "contact_server"),
            (b"bad xml", "contact_server"), (b"x" * (yandex.LIMIT + 1), "partial"),
            (multistatus("<status>HTTP/1.1 507 Insufficient Storage</status>"), "contact_server"),
        ):
            self.responses.append(result)
            with self.assertRaises(Problem) as caught:
                await yandex.verify_contacts(self, self.user, self.password)
            self.assertEqual(str(caught.exception), error)
        self.responses.append(PRINCIPAL)
        await yandex.verify_contacts(self, self.user, self.password)

    async def test_denies_unsafe_discovery_paths(self):
        for href in ("http://carddav.yandex.ru/", "//other.invalid/a",
                     "https://carddav.yandex.ru@other.invalid/", "", "/a\\b"):
            with self.assertRaises(Problem):
                yandex.safe_path(yandex.DAV, href)

    def book(self, **cards):
        """Listing and card replies of one book. A card is (etag, vCard lines)."""
        def reply(rows):
            return (
                '<multistatus xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
                + "".join(f"<response>{row}</response>" for row in rows) + "</multistatus>"
            ).encode()

        listing = reply([
            "<href>/home/book/</href><propstat><status>HTTP/1.1 404 Not Found</status></propstat>",
            *(f"<href>/home/book/{key}</href><getetag>{tag}</getetag>"
              for key, (tag, _) in cards.items()),
        ])
        return listing, lambda *keys: reply(
            f"<href>/home/book/{key}</href><c:address-data>BEGIN:VCARD\n"
            f"{cards[key][1]}\nEND:VCARD\n</c:address-data>"
            for key in keys
        )

    def discovery(self, *books):
        rows = "</response><response>".join(
            f"<href>/home/{book}/</href><resourcetype><c:addressbook/></resourcetype>"
            for book in books or ("book",)
        )
        return [
            PRINCIPAL,
            multistatus("<c:addressbook-home-set><href>/home/</href></c:addressbook-home-set>"),
            multistatus(rows),
        ]

    async def test_optional_book_property_denials_leave_privileges_unknown(self):
        for status in ("401 Unauthorized", "403 Forbidden", "404 Not Found"):
            with self.subTest(status=status):
                self.responses.extend([*self.discovery()[:2], multistatus(
                    "<href>/home/book/</href><propstat><prop>"
                    "<resourcetype><c:addressbook/></resourcetype></prop>"
                    "<status>HTTP/1.1 200 OK</status></propstat>"
                    "<propstat><prop><current-user-privilege-set/><displayname/></prop>"
                    f"<status>HTTP/1.1 {status}</status><error/></propstat>"
                )])
                (book,) = await yandex.address_books(
                    self, self.user, self.password, AsyncMock(), details=True,
                )
                self.assertIsNone(book.privileges)
                self.assertEqual(book.name, "")

    async def test_does_not_ignore_denials_for_required_properties_or_responses(self):
        for denial in (
            "<propstat><prop><current-user-privilege-set/><resourcetype/></prop>"
            "<status>HTTP/1.1 403 Forbidden</status></propstat>",
            "<status>HTTP/1.1 401 Unauthorized</status>",
        ):
            self.responses.extend([*self.discovery()[:2], multistatus("<href>/home/book/</href>" + denial)])
            with self.assertRaisesRegex(Problem, "contact_server"):
                await yandex.address_books(self, self.user, self.password, AsyncMock(), details=True)

    async def lookup(self, query, **kwargs):
        return await yandex.contacts(self, self.user, self.password, query, **kwargs)

    async def test_reads_cards_with_requests_yandex_supports(self):
        listing, cards = self.book(one=("a", (
            "FN:Lee\\, Robin\nNICKNAME:Lee,Robin\n"
            "item1.EMAIL;TYPE=work:one@examp\n le.invalid\n"
            "EMAIL:One@example.invalid\nEMAIL:two@example.invalid"
        )))
        self.responses.extend([*self.discovery(), listing, cards("one")])
        (key, names, emails), = await self.lookup("robin  LEE")
        self.assertEqual(key, "https://carddav.yandex.ru/home/book/one")
        self.assertEqual(names, ["Lee, Robin", "Lee", "Robin", "Lee Robin", "Robin Lee"])
        self.assertEqual(emails, [
            "one@example.invalid", "One@example.invalid", "two@example.invalid",
        ])
        self.assertEqual(
            [method for method, _, _ in self.calls], ["PROPFIND"] * 4 + ["REPORT"]
        )
        self.assertIn(b"addressbook-multiget", self.calls[-1][2])
        self.assertIn(b"<href>/home/book/one</href>", self.calls[-1][2])
        self.assertNotIn(b"LEE", self.calls[-1][2])

    async def test_blank_email_lines_do_not_change_contact_matching(self):
        listing, cards = self.book(
            phone=("a", "FN:Lee\nTEL:5550100\nEMAIL:"),
            mixed=("a", "FN:Robin\nEMAIL:   \nEMAIL:robin@example.invalid"),
            malformed=("a", "FN:Casey\nEMAIL:casey"),
        )
        cache = {}
        self.responses.extend([*self.discovery(), listing, cards("phone", "mixed", "malformed")])
        phone = await self.lookup("Lee", cache=cache)
        with self.assertRaises(UnknownPerson) as caught:
            _match("Lee", phone)
        self.assertTrue(caught.exception.no_email)

        self.responses.extend([*self.discovery(), listing])
        (key, names, emails), = await self.lookup("Robin", cache=cache)
        self.assertEqual(emails, ["", "robin@example.invalid"])
        self.assertEqual(_match("Robin", [(key, names, emails)]),
                         _match("Robin", [(key, names, ["robin@example.invalid"])]))

        self.responses.extend([*self.discovery(), listing])
        malformed = await self.lookup("Casey", cache=cache)
        with self.assertRaisesRegex(Problem, "invalid_email"):
            _match("Casey", malformed)

    async def test_matches_either_name_order_and_both_scripts(self):
        listing, cards = self.book(
            four=("d", "FN:Robin\\nLee\nEMAIL:four@example.invalid"),
            one=("a", "N:Kovalyov;Pyotr;;;\nFN:Ковалёв Пётр\nEMAIL:one@example.invalid"),
            two=("b", "FN:Ковалев Петр Ильич\nEMAIL:two@example.invalid"),
            three=("c", "EMAIL:three@example.invalid"),
        )
        cache = {}
        self.responses.extend([*self.discovery(), listing, cards("four", "one", "two", "three")])
        for query, expected in (
            ("Robin Lee", ["four"]),
            ("Пётр Ковалёв", ["one"]), ("ковалев петр", ["one"]), ("Pyotr Kovalyov", ["one"]),
            ("Kovalyov", ["one"]), ("Ковалёв Пётр Ильич", ["two"]), ("Ковал", []),
        ):
            found = await self.lookup(query, cache=cache)
            self.assertEqual([key.rpartition("/")[2] for key, _, _ in found], expected, query)
            if expected:
                self.assertEqual(_match(query, found)[0], f"{expected[0]}@example.invalid")
            self.responses.extend([*self.discovery(), listing])

    async def test_phone_only_and_multi_address_cards_keep_their_separate_outcomes(self):
        cache = {}
        listing, cards = self.book(
            one=("a", "FN:Кристина Орлова\nNICKNAME:Кристина\nTEL:+10000000000"),
            two=("b", "FN:Кристина Соколова\nNICKNAME:Кристина\n"
                 "EMAIL:home@example.invalid\nEMAIL:work@example.invalid"),
        )
        self.responses.extend([*self.discovery(), listing, cards("one", "two")])
        rows = await self.lookup("Кристина", cache=cache)
        with self.assertRaises(ClarifyPerson) as ambiguous:
            _match("Кристина", rows)
        self.assertEqual(ambiguous.exception.names, ("Кристина Соколова", "Кристина Орлова"))
        with self.assertRaises(ClarifyAddress) as choices:
            _match("Кристина Соколова", rows)
        self.assertEqual([email for email, _ in choices.exception.choices], ["home@example.invalid", "work@example.invalid"])
        with self.assertRaises(UnknownPerson) as phone:
            _match("Кристина Орлова", rows)
        self.assertTrue(phone.exception.no_email)
        self.assertEqual(phone.exception.names, ("Кристина Орлова",))
        self.responses.extend([*self.discovery(), listing])
        everyone = []
        self.assertEqual(await self.lookup("Кристинка", cache=cache, everyone=everyone), [])
        self.assertEqual(_similar("Кристинка", everyone), ("Кристина Орлова", "Кристина Соколова"))

    async def test_display_name_distinguishes_namesakes_in_any_field_order(self):
        listing, cards = self.book(**{
            key: (key, f"N:Kim;Lee;;;\nNICKNAME:Lee from the chat\nFN:Lee Kim ({team})\n"
                       f"EMAIL:{key}@example.invalid")
            for key, team in (("one", "Finance"), ("two", "Engineering"))
        })
        self.responses.extend([*self.discovery(), listing, cards("one", "two")])
        with self.assertRaises(ClarifyPerson) as caught:
            _match("Lee Kim", await self.lookup("Lee Kim"))
        expected = {"Lee Kim (Finance)", "Lee Kim (Engineering)"}
        self.assertEqual(set(caught.exception.names), expected)
        self.assertEqual({name for _, _, name in caught.exception.choices}, expected)

    async def test_cache_follows_changed_and_deleted_cards(self):
        cache = {}
        listing, cards = self.book(
            one=("a", "FN:Lee\nEMAIL:one@example.invalid"),
            two=("b", "FN:Lee\nEMAIL:two@example.invalid"),
        )
        self.responses.extend([*self.discovery(), listing, cards("one", "two")])
        self.assertEqual(len(await self.lookup("Lee", cache=cache)), 2)
        listing, cards = self.book(two=("c", "FN:Lee\nEMAIL:new@example.invalid"))
        self.responses.extend([*self.discovery(), listing, cards("two")])
        self.assertEqual([row[2] for row in await self.lookup("Lee", cache=cache)], [["new@example.invalid"]])
        self.assertNotIn(b"/one", self.calls[-1][2])
        self.assertEqual([len(cards) for cards in cache.values()], [1])

    async def test_an_interrupted_load_continues_where_it_stopped(self):
        listing, cards = self.book(
            one=("a", "FN:Lee\nEMAIL:one@example.invalid"),
            two=("b", "FN:Reed\nEMAIL:two@example.invalid"),
        )
        cache = {}
        with patch.object(yandex, "BATCH", 1):
            self.responses.extend([*self.discovery(), listing, cards("one"), TimeoutError()])
            with self.assertRaises(Problem):
                await self.lookup("Reed", cache=cache)
            self.responses.extend([*self.discovery(), listing, cards("two")])
            (_, _, emails), = await self.lookup("Reed", cache=cache)
        self.assertEqual(emails, ["two@example.invalid"])
        self.assertEqual([len(book) for book in cache.values()], [2])

    async def test_reads_large_books_in_batches(self):
        listing, cards = self.book(**{
            f"n{i}": ("a", f"FN:Person {i}\nEMAIL:n{i}@example.invalid") for i in range(5)
        })
        self.responses.extend([
            *self.discovery(), listing, cards("n0", "n1"), cards("n3", "n2"), cards("n4"),
        ])
        with patch.object(yandex, "BATCH", 2):
            self.assertEqual(len(await self.lookup("Person 4")), 1)
        self.assertEqual(len(self.calls), 7)

    async def test_splits_a_batch_with_a_reply_that_is_too_large(self):
        listing, cards = self.book(**{
            f"n{i}": ("a", f"FN:Person {i}\nEMAIL:n{i}@example.invalid") for i in range(3)
        })
        large = b"x" * (yandex.LIMIT + 1)
        self.responses.extend([
            *self.discovery(), listing, large, cards("n0"), large, cards("n1"), cards("n2"),
        ])
        self.assertEqual(len(await self.lookup("Person 2")), 1)
        # A single card over the limit cannot be split further.
        listing, _ = self.book(n0=("a", ""))
        self.responses.extend([*self.discovery(), listing, large])
        with self.assertRaisesRegex(Problem, "partial"):
            await self.lookup("Person 0")

    async def test_unreadable_name_can_be_anyone(self):
        for hidden in (
            "FN;ENCODING=b:TGVl", "N;ENCODING=QUOTED-PRINTABLE:Lee", 'FN;X="a:Lee', "FN:Lee\\",
            "BEGIN:VCARD",
        ):
            listing, cards = self.book(
                one=("a", "FN:Lee\nEMAIL:one@example.invalid"),
                two=("b", f"{hidden}\nEMAIL:two@example.invalid"),
            )
            self.responses[:] = [*self.discovery(), listing, cards("one", "two")]
            with self.assertRaisesRegex(Problem, "contact_server"):
                await self.lookup("Lee")

    async def test_incomplete_cards_never_hide_a_match(self):
        listing, cards = self.book(
            one=("a", "FN:Lee\nEMAIL:one@example.invalid"),
            two=("b", "FN:Morgan\nNOTE;ENCODING=b:TGVl\nEMAIL;ENCODING=b:dHdv"),
        )
        both = [*self.discovery(), listing, cards("one", "two")]
        self.responses.extend(both)
        self.assertEqual(len(await self.lookup("Lee")), 1)
        self.responses.extend(both)
        with self.assertRaisesRegex(Problem, "contact_server"):
            await self.lookup("Morgan")
        gone = cards("one").replace(b"</multistatus>", (
            b"<response><href>/home/book/two</href>"
            b"<status>HTTP/1.1 404 Not Found</status></response></multistatus>"
        ))
        self.responses.extend([*self.discovery(), listing, gone])
        self.assertEqual(len(await self.lookup("Lee")), 1)
        # Without its data an existing card could still be the requested person.
        hidden = gone.replace(b"<status>", b"<propstat><status>").replace(
            b"</status>", b"</status></propstat>"
        )
        self.responses.extend([*self.discovery(), listing, hidden])
        with self.assertRaisesRegex(Problem, "contact_server"):
            await self.lookup("Lee")
        # Missing, unexpected or repeated cards make the answer incomplete.
        other = cards("one").replace(b"book/one", b"book/other")
        for reply in (cards("one"), other, cards("one", "one", "two")):
            self.responses.extend([*self.discovery(), listing, reply])
            with self.assertRaisesRegex(Problem, "contact_server"):
                await self.lookup("Lee")

    async def test_access_is_checked_before_every_request(self):
        listing, cards = self.book(one=("a", "FN:Lee\nEMAIL:one@example.invalid"))
        for allowed in range(5):
            self.calls.clear()
            self.responses[:] = [*self.discovery(), listing, cards("one")]
            check = AsyncMock(side_effect=[None] * allowed + [Problem("no_access")])
            cache = {}
            with self.assertRaisesRegex(Problem, "no_access"):
                await self.lookup("Lee", authorize=check, cache=cache)
            self.assertEqual(len(self.calls), allowed)
            self.assertFalse(cache)

    def test_name_comparison_keeps_digests_of_saved_proposals(self):
        names = ["Пётр", "Ковалёв Пётр"]
        rows = [("people/1", names, ["one@example.invalid"])]
        proof = digest(json.dumps(
            ["people/1", ["ковалёв пётр", "пётр"], ["one@example.invalid"]]
        ))
        for query in ("Пётр", "Петр", "ковалев  пётр"):
            self.assertEqual(_match(query, rows), ("one@example.invalid", proof, "Ковалёв Пётр"))

    def test_same_name_choices_are_bounded_by_total_addresses(self):
        rows = [("one", ["Alex Kim"], ["one@example.invalid"])]
        other = [f"other{i}@example.invalid" for i in range(SUGGESTIONS - 1)]
        for addresses, expected in ((other, SUGGESTIONS), (other + ["extra@example.invalid"], 0)):
            with self.assertRaises(ClarifyPerson) as caught:
                _match("Alex Kim", rows + [("two", ["Alex Kim"], addresses)])
            self.assertEqual(caught.exception.names, ("Alex Kim",))
            self.assertEqual(len(caught.exception.choices), expected)
