"""CardDAV app password. TLS only, fixed service endpoints."""

import re
from urllib.parse import urljoin
from xml.sax.saxutils import escape

from aiohttp import BasicAuth, ClientTimeout
from defusedxml.ElementTree import fromstring

from .planner import Problem

DAV = "https://carddav.yandex.ru/"


def safe_path(base, href):
    target = urljoin(base, href)
    if not target.startswith(DAV):
        raise Problem("contact_server")
    return target


async def verify_contacts(session, user, password):
    """Only retain an app password after checking the authenticated principal."""
    try:
        async with session.request(
            "PROPFIND",
            DAV,
            data=b'<propfind xmlns="DAV:"><prop><current-user-principal/></prop></propfind>',
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            auth=BasicAuth(user, password, encoding="utf-8"),
            allow_redirects=False,
            timeout=ClientTimeout(total=15),
        ) as response:
            if response.status == 207:
                root = fromstring(await response.read())
                if root.findtext(".//{DAV:}current-user-principal/{DAV:}href"):
                    return
    except Exception:
        pass
    raise Problem("invalid_app_password")


async def contacts(session, user, password, query):
    async def request(url, method, body, depth="0"):
        async with session.request(
            method,
            url,
            data=body.encode(),
            headers={"Depth": depth, "Content-Type": "application/xml; charset=utf-8"},
            auth=BasicAuth(user, password, encoding="utf-8"),
            allow_redirects=False,
            timeout=ClientTimeout(total=15),
        ) as response:
            if response.status not in (200, 207):
                raise Problem("contact_server")
            return fromstring(await response.read())

    async def discover(base, prop):
        xml = await request(
            base,
            "PROPFIND",
            f'<propfind xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav"><prop><{prop}/></prop></propfind>',
        )
        return safe_path(
            base, xml.findtext(".//{*}" + prop.split(":")[-1] + "/{DAV:}href") or ""
        )

    principal = await discover(DAV, "current-user-principal")
    home = await discover(principal, "c:addressbook-home-set")
    xml = await request(
        home,
        "PROPFIND",
        '<propfind xmlns="DAV:"><prop><resourcetype/></prop></propfind>',
        "1",
    )
    found = []
    for item in xml.findall("{DAV:}response"):
        if item.find(".//{*}addressbook") is None:
            continue
        url = safe_path(home, item.findtext("{DAV:}href"))
        fields = "".join(
            f'<c:prop-filter name="{field}"><c:text-match match-type="contains">{escape(query)}</c:text-match></c:prop-filter>'
            for field in ("FN", "EMAIL")
        )
        book = await request(
            url,
            "REPORT",
            f'<c:addressbook-query xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav"><prop><c:address-data/></prop><c:filter test="anyof">{fields}</c:filter></c:addressbook-query>',
            "1",
        )
        for record in book.iter("{urn:ietf:params:xml:ns:carddav}address-data"):
            card = re.sub(r"\r?\n[ \t]", "", record.text or "")
            name = re.search(r"(?im)^FN(?:;[^:]*)?:(.+)$", card)
            for value in re.findall(
                r"(?im)^(?:item\d+\.)?EMAIL(?:;[^:]*)?:(.+)$", card
            ):
                found.append(
                    {
                        "name": name[1].strip() if name else value.strip(),
                        "email": value.strip(),
                    }
                )
    return found
