"""Bounded, TLS-only CardDAV requests with synthetic XML and vCards."""

from contextlib import asynccontextmanager
from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from uuid import uuid4

from custom_components.secretary.planner import Problem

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
            (b"bad xml", "contact_server"), (b"x" * 2_100_000, "partial"),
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

    async def test_escape_query_and_preserve_all_card_addresses(self):
        self.responses.extend([
            PRINCIPAL,
            multistatus("<c:addressbook-home-set><href>/home/</href></c:addressbook-home-set>"),
            multistatus("<href>/home/book/</href><resourcetype><c:addressbook/></resourcetype>"),
            multistatus(
                "<href>one.vcf</href><c:address-data>BEGIN:VCARD\n"
                "FN:Lee\\, Robin\nNICKNAME:Lee,Robin\n"
                "item1.EMAIL;TYPE=work:one@examp\n le.invalid\n"
                "EMAIL:One@example.invalid\nEMAIL:two@example.invalid\nEND:VCARD\n</c:address-data>"
            ),
        ])
        cards = await yandex.contacts(self, self.user, self.password, "A & <B>")
        self.assertEqual(cards[0][1], ["Lee, Robin", "Lee", "Robin"])
        self.assertEqual(cards[0][2], [
            "one@example.invalid", "One@example.invalid", "two@example.invalid",
        ])
        self.assertIn(b"A &amp; &lt;B&gt;", self.calls[-1][2])
        self.assertIn(b"NICKNAME", self.calls[-1][2])
