"""CardDAV app password and mail OAuth. TLS only, fixed service endpoints."""

import asyncio
import email
import imaplib
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.policy import default
from urllib.parse import urljoin, urlsplit
from xml.sax.saxutils import escape

from aiohttp import BasicAuth, ClientTimeout
from defusedxml.ElementTree import fromstring

from .bounded import read_bytes
from .planner import Problem, address

DAV = "https://carddav.yandex.ru/"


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


async def _dav(session, user, password, method, url, body, depth="0"):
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
            root = fromstring(await read_bytes(response), forbid_dtd=True)
            if root.tag != "{DAV:}multistatus" or root.find(".//{DAV:}error") is not None:
                raise Problem("contact_server")
            for status in root.iter("{DAV:}status"):
                if (status.text or "").split()[1:2] != ["200"]:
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
    """Unfold vCard lines. Preserve card boundaries and every address."""
    lines = re.sub(r"\r?\n[ \t]", "", text or "").splitlines()
    if not lines or lines[0].upper() != "BEGIN:VCARD" or lines[-1].upper() != "END:VCARD":
        raise Problem("contact_server")
    names, emails = [], []
    for line in lines[1:-1]:
        head, sep, value = line.partition(":")
        field = head.partition(";")[0].split(".")[-1].upper()
        if field in ("BEGIN", "END"):
            raise Problem("contact_server")
        if field not in ("FN", "NICKNAME", "EMAIL"):
            continue
        if not sep or "ENCODING=" in head.upper() or head.count('"') % 2:
            raise Problem("contact_server")
        parts = [""]
        escaped = False
        for char in value:
            if escaped:
                parts[-1] += "\n" if char in "nN" else char
                escaped = False
            elif char == "\\":
                escaped = True
            elif field == "NICKNAME" and char == ",":
                parts.append("")
            else:
                parts[-1] += char
        if escaped:
            raise Problem("contact_server")
        (emails if field == "EMAIL" else names).extend(p.strip() for p in parts)
    return names, emails


async def contacts(session, user, password, query, *, authorize=None):
    """Return one row per card. Contact URLs are used only as local identity evidence."""
    async def check():
        if authorize:
            await authorize()

    async with asyncio.timeout(35):
        await check()
        principal = await _discover(session, user, password, DAV, "current-user-principal")
        await check()
        home = await _discover(session, user, password, principal, "c:addressbook-home-set")
        await check()
        xml = await _dav(
            session, user, password, "PROPFIND", home,
            '<propfind xmlns="DAV:"><prop><resourcetype/></prop></propfind>', "1",
        )
        books = [
            safe_path(home, item.findtext("{DAV:}href"))
            for item in xml.findall("{DAV:}response")
            if item.find(".//{urn:ietf:params:xml:ns:carddav}addressbook") is not None
        ]
        if not 1 <= len(books) <= 10:
            raise Problem("contact_server")
        fields = "".join(
            f'<c:prop-filter name="{field}"><c:text-match match-type="contains">'
            f'{escape(query)}</c:text-match></c:prop-filter>'
            for field in ("FN", "NICKNAME", "EMAIL")
        )
        found = []
        for url in books:
            await check()
            book = await _dav(
                session, user, password, "REPORT", url,
                '<c:addressbook-query xmlns="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
                f'<prop><c:address-data/></prop><c:filter test="anyof">{fields}</c:filter>'
                '</c:addressbook-query>', "1",
            )
            for item in book.findall("{DAV:}response"):
                records = item.findall(".//{urn:ietf:params:xml:ns:carddav}address-data")
                if len(records) != 1 or len(found) >= 100:
                    raise Problem("contact_server")
                key = safe_path(url, item.findtext("{DAV:}href"))
                found.append((key, *_card(records[0].text)))
        return found


def _xoauth(user, token):
    return f"user={user}\x01auth=Bearer {token}\x01\x01"


def inbox(user, token, query):
    with imaplib.IMAP4_SSL(
        "imap.yandex.ru", 993, ssl_context=ssl.create_default_context(), timeout=13
    ) as box:
        box.authenticate(
            "XOAUTH2", lambda challenge: b"" if challenge else _xoauth(user, token).encode()
        )
        if box.select("INBOX", readonly=True)[0] != "OK":
            raise Problem("mail_error")
        if query:
            box.literal = query.encode()
            code, data = box.uid("SEARCH", "CHARSET", "UTF-8", "TEXT")
        else:
            code, data = box.uid("SEARCH", None, "UNSEEN")
        if code != "OK":
            raise Problem("mail_error")
        ids = data[0].split()[-10:]
        if not ids:
            return []
        code, raw = box.uid(
            "FETCH",
            b",".join(ids),
            "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
        )
        if code != "OK":
            raise Problem("mail_error")
        rows = []
        for record in raw:
            if isinstance(record, tuple):
                msg = email.message_from_bytes(record[1], policy=default)
                rows.append(
                    {
                        "from": str(msg.get("From", ""))[:180],
                        "title": str(msg.get("Subject", ""))[:240],
                        "date": str(msg.get("Date", "")),
                    }
                )
        return rows[::-1]


def letter(sender, recipients, subject, text):
    msg = EmailMessage()
    msg["From"] = address(sender)
    msg["To"] = ", ".join(address(x) for x in recipients)
    msg["Subject"] = subject
    msg.set_content(text)
    return msg


def send(user, token, msg):
    with smtplib.SMTP_SSL(
        "smtp.yandex.ru", 465, context=ssl.create_default_context(), timeout=20
    ) as conn:
        conn.auth(
            "XOAUTH2",
            lambda challenge=None: "" if challenge else _xoauth(user, token),
        )
        if conn.send_message(msg):
            raise Problem("partial_send")
