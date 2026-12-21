"""CardDAV app password and mail OAuth. TLS only, fixed service endpoints."""

import email
import imaplib
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.policy import default
from urllib.parse import urljoin
from xml.sax.saxutils import escape

from aiohttp import BasicAuth, ClientTimeout
from defusedxml.ElementTree import fromstring

from .planner import Problem, address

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
