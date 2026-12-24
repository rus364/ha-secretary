"""CardDAV app password. TLS only, fixed service endpoints."""

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from xml.sax.saxutils import escape

from aiohttp import BasicAuth, ClientTimeout
from defusedxml.ElementTree import fromstring

from .bounded import read_bytes, single_attempt
from .planner import Problem, folded

DAV = "https://carddav.yandex.ru/"
CARDS = "urn:ietf:params:xml:ns:carddav"
# A company address book has thousands of cards, so read them in batches.
BATCH = 500
LIMIT = 8 * 1024 * 1024


def safe_path(base, href):
    if not href or not href.isprintable() or "\\" in href:
        raise Problem("contact_server")
    try:
        target = urljoin(base, href)
        parts = urlsplit(target)
    except ValueError:
        raise Problem("contact_server") from None
    if (
        parts.scheme != "https" or parts.netloc != "carddav.yandex.ru"
        or parts.fragment or parts.query
    ):
        raise Problem("contact_server")
    return target


async def _dav(session, user, password, method, url, body, depth="0", *, missing=False,
               optional=()):
    try:
        async with session.request(
            method, safe_path(DAV, url), data=body.encode(),
            headers={"Depth": depth, "Content-Type": "application/xml; charset=utf-8"},
            auth=BasicAuth(user, password, encoding="utf-8"),
            allow_redirects=False, timeout=ClientTimeout(total=15),
        ) as response:
            if response.status == 401:
                raise Problem("invalid_app_password")
            if response.status != 207:
                raise Problem("contact_server")
            root = fromstring(await read_bytes(response, LIMIT), forbid_dtd=True)
            if root.tag != "{DAV:}multistatus":
                raise Problem("contact_server")
            allowed = ("200", "404") if missing else ("200",)
            ignored = set()
            if optional:
                for propstat in root.iter("{DAV:}propstat"):
                    props = propstat.find("{DAV:}prop")
                    statuses = propstat.findall("{DAV:}status")
                    if (
                        props is not None and len(props) and all(prop.tag in optional for prop in props)
                        and len(statuses) == 1
                        and "".join((statuses[0].text or "").split()[1:2]) in ("401", "403", "404")
                    ):
                        ignored.update(statuses)
                        ignored.update(propstat.findall("{DAV:}error"))
            if any(error not in ignored for error in root.iter("{DAV:}error")):
                raise Problem("contact_server")
            for status in root.iter("{DAV:}status"):
                if status in ignored:
                    continue
                if "".join((status.text or "").split()[1:2]) not in allowed:
                    raise Problem("contact_server")
            return root
    except Problem:
        raise
    except Exception:
        raise Problem("contact_server") from None


async def _discover(session, user, password, base, prop):
    xml = await _dav(
        session, user, password, "PROPFIND", base,
        '<propfind xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
        f'<prop><{prop}/></prop></propfind>',
    )
    links = xml.findall(".//{*}" + prop.split(":")[-1] + "/{DAV:}href")
    if len(links) != 1:
        raise Problem("contact_server")
    return safe_path(base, links[0].text)


async def verify_contacts(session, user, password):
    """Only an authentication rejection is evidence of a bad password."""
    await _discover(session, user, password, DAV, "current-user-principal")


def _card(text):
    """Unfold vCard lines. Return names and every address, or None for an unreadable part.

    The display name comes first, because lookups show the first full name.
    One odd card must not break every lookup, so the caller decides whether it matters.
    """
    lines = re.sub(r"\r?\n[ \t]", "", text or "").splitlines()
    if not lines or lines[0].upper() != "BEGIN:VCARD" or lines[-1].upper() != "END:VCARD":
        return None, None
    display, names, emails = [], [], []
    for line in lines[1:-1]:
        head, sep, value = line.partition(":")
        field = head.partition(";")[0].split(".")[-1].upper()
        if field in ("BEGIN", "END"):
            return None, None
        if field not in ("FN", "N", "NICKNAME", "EMAIL"):
            continue
        readable = sep and "ENCODING=" not in head.upper() and not head.count('"') % 2
        parts = [""]
        escaped = False
        for char in value:
            if escaped:
                parts[-1] += "\n" if char in "nN" else char
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == {"NICKNAME": ",", "N": ";"}.get(field):
                parts.append("")
            else:
                parts[-1] += char
        if escaped or not readable:
            if field != "EMAIL":
                return None, None
            emails = None
        parts = [" ".join(part.split()) for part in parts]
        if field == "EMAIL":
            if emails is not None:
                emails.extend(parts)
        elif field == "N":
            names.extend(_orders(*(parts + [""])[1::-1]))
        elif field == "NICKNAME":
            names.extend(parts)
        else:
            display.extend(parts)
            if len(words := parts[0].replace(",", " ").split()) == 2:
                names.extend(_orders(*words))
    return list(dict.fromkeys(filter(None, display + names))), emails


def _orders(one, other):
    """People say either order. A company book can store "Family Given" in one script
    and the separate parts in another."""
    return [one, other, *((f"{one} {other}", f"{other} {one}") if one and other else ())]


async def _changed(session, user, password, url, keys, check):
    """Read cards, in smaller groups if a reply is too large. Omit just deleted cards."""
    try:
        await check()
        return await _multiget(session, user, password, url, keys)
    except Problem as err:
        if str(err) != "partial" or len(keys) == 1:
            raise
    half = len(keys) // 2
    return {
        **await _changed(session, user, password, url, keys[:half], check),
        **await _changed(session, user, password, url, keys[half:], check),
    }


async def _multiget(session, user, password, url, keys):
    links = "".join(f"<href>{escape(urlsplit(key).path)}</href>" for key in keys)
    book = await _dav(
        session, user, password, "REPORT", url,
        f'<c:addressbook-multiget xmlns="DAV:" xmlns:c="{CARDS}">'
        f"<prop><c:address-data/></prop>{links}</c:addressbook-multiget>", "1", missing=True,
    )
    found, seen = {}, set()
    for item in book.findall("{DAV:}response"):
        key = safe_path(url, item.findtext("{DAV:}href"))
        records = [r for r in item.findall(f".//{{{CARDS}}}address-data") if r.text]
        if key in seen or key not in keys or len(records) > 1:
            raise Problem("contact_server")
        seen.add(key)
        if records:
            found[key] = _card(records[0].text)
        elif "404" not in (item.findtext("{DAV:}status") or ""):
            # Only the response's own status means a deleted card. A 404 for the property
            # leaves a card that could still match.
            raise Problem("contact_server")
    if seen != set(keys):
        raise Problem("contact_server")
    return found


async def _book(session, user, password, url, cache, check):
    """Yandex rejects addressbook-query, so list the cards and read the changed ones.

    A large book can outlast the caller's patience. Finished parts stay in the cache.
    """
    await check()
    listing = await _dav(
        session, user, password, "PROPFIND", url,
        '<propfind xmlns="DAV:"><prop><getetag/></prop></propfind>', "1", missing=True,
    )
    tags = {}
    for item in listing.findall("{DAV:}response"):
        key = safe_path(url, item.findtext("{DAV:}href"))
        if key.rstrip("/") != url.rstrip("/"):
            tags[key] = item.findtext(".//{DAV:}getetag")
    known = cache.get(url, {})
    cards = {
        key: known[key] for key, tag in tags.items()
        if tag and key in known and known[key][0] == tag
    }
    stale = [key for key in tags if key not in cards]
    for start in range(0, len(stale), BATCH):
        batch = stale[start:start + BATCH]
        found = await _changed(session, user, password, url, batch, check)
        cards.update((key, (tags[key], *card)) for key, card in found.items())
        cache[url] = {**cards}
    return cards


@dataclass(frozen=True, repr=False)
class Book:
    url: str
    name: str
    privileges: frozenset[str] | None

    def editable(self, action="update"):
        if self.privileges is None:
            return "unknown"
        required = {"create": "bind", "update": "write-content", "delete": "unbind"}[action]
        return "yes" if self.privileges & {"all", "write", required} else "no"


async def address_books(session, user, password, check, *, details=False):
    await check()
    principal = await _discover(session, user, password, DAV, "current-user-principal")
    await check()
    home = await _discover(session, user, password, principal, "c:addressbook-home-set")
    await check()
    extra = "<current-user-privilege-set/><displayname/>" if details else ""
    xml = await _dav(
        session, user, password, "PROPFIND", home,
        f'<propfind xmlns="DAV:"><prop><resourcetype/>{extra}</prop></propfind>', "1",
        optional=("{DAV:}current-user-privilege-set", "{DAV:}displayname") if details else (),
    )
    books = []
    for item in xml.findall("{DAV:}response"):
        if item.find(f".//{{{CARDS}}}addressbook") is None:
            continue
        url = safe_path(home, item.findtext("{DAV:}href"))
        privileges = None
        label = ""
        for propstat in item.findall("{DAV:}propstat"):
            if (propstat.findtext("{DAV:}status") or "").split()[1:2] != ["200"]:
                continue
            prop = propstat.find("{DAV:}prop")
            if prop is None:
                continue
            if (reported := prop.find("{DAV:}current-user-privilege-set")) is not None:
                privileges = frozenset(
                    privilege.tag.removeprefix("{DAV:}")
                    for grant in reported.findall("{DAV:}privilege")
                    for privilege in grant if privilege.tag.startswith("{DAV:}")
                )
            label = prop.findtext("{DAV:}displayname") or label
        books.append(Book(url, label, privileges))
    if not 1 <= len(books) <= 10:
        raise Problem("contact_server")
    return books


def strong_etag(value):
    return isinstance(value, str) and re.fullmatch(r'"[!#-~]{0,510}"', value) is not None


async def contact_request(session, user, password, url, *, method="GET", body=None,
                          revision=None, create=False):
    """Read raw vCard bytes or issue one conditional mutation."""
    url = safe_path(DAV, url)
    write = method != "GET"
    headers = {"Accept": "text/vcard"}
    if body is not None:
        headers["Content-Type"] = "text/vcard; charset=utf-8"
    if create:
        headers["If-None-Match"] = "*"
    elif write:
        if not strong_etag(revision):
            raise Problem("contact_read_only")
        headers["If-Match"] = revision
    try:
        async with session.request(
            method, url, data=body, headers=headers, allow_redirects=False,
            auth=BasicAuth(user, password, encoding="utf-8"), timeout=ClientTimeout(total=15),
            **(single_attempt() if write else {}),
        ) as response:
            status = response.status
            if status == 404:
                if write:
                    raise Problem("stale_contact")
                return None
            if status == 401:
                raise Problem("no_access")
            if status in (403, 405) and write:
                raise Problem("contact_read_only")
            if status == 403:
                raise Problem("no_access")
            if status == 412 and write:
                raise Problem("stale_contact")
            if not 200 <= status < 300:
                raise Problem(
                    "contact_uncertain" if write and (status == 408 or status >= 500) else "contact_server"
                )
            if write:
                return None
            return (await read_bytes(response, LIMIT)).decode("utf-8"), response.headers.get("ETag")
    except Problem as err:
        if not write or str(err) != "unavailable":
            raise
        raise Problem("contact_uncertain") from None
    except Exception:
        raise Problem("contact_uncertain" if write else "contact_server") from None


async def contacts(
    session, user, password, query, *, authorize=None, cache=None, everyone=None, candidates=None,
):
    """Return one row per card with this exact name. Card URLs are only identity evidence.

    When given, the everyone list receives the readable names of all cards, and the
    candidates list receives every card with its update and delete capabilities.

    The cache keeps cards of one connection in memory between lookups.
    """
    async def check():
        if authorize:
            await authorize()

    cache = {} if cache is None else cache
    async with asyncio.timeout(40):
        listed = await address_books(session, user, password, check, details=candidates is not None)
        books = [book.url for book in listed]
        reads = [
            asyncio.ensure_future(
                _book(session, user, password, url, cache, check)
            )
            for url in books
        ]
        try:
            loaded = await asyncio.gather(*reads)
        finally:
            for read in reads:
                read.cancel()
        cache.clear()
        cache.update(zip(books, loaded, strict=True))
        wanted = folded(query)
        found = []
        for book, cards in zip(listed, loaded, strict=True):
            for key, (tag, names, emails) in cards.items():
                # An unreadable name can be anyone, so a single match proves nothing.
                if names is None:
                    raise Problem("contact_server")
                if everyone is not None:
                    everyone.append(names)
                if candidates is not None:
                    editable = book.editable() if strong_etag(tag) else "no"
                    candidates.append((key, names, emails, editable))
                if any(folded(name) == wanted for name in names):
                    # The caller of a card search still gets the card, but cannot invite it.
                    if emails is None and candidates is None:
                        raise Problem("contact_server")
                    found.append((key, names, emails))
        return found
