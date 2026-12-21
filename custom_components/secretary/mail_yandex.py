"""Yandex Mail OAuth over direct TLS. All socket work runs in the HA executor."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import imaplib
import re
import smtplib
import ssl
from threading import Event

from .mail_model import FIELDS, MAX_HEADERS, Message, locator, mailbox
from .planner import Problem

_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
_FETCH = "(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (" + " ".join(
    FIELDS
) + f")]<0.{MAX_HEADERS}>)"


class _Mailbox(imaplib.IMAP4_SSL):
    """Refuse oversized literals even if the server ignores partial FETCH."""

    def read(self, size):
        if not 0 <= size <= MAX_HEADERS:
            raise Problem("mail_error")
        return super().read(size)


def _ok(result):
    status, data = result
    if status != "OK":
        raise Problem("mail_error")
    return data


def _folder(box, section, check):
    if section == "mail":
        return "INBOX"
    flag = b"\\sent" if section == "sent" else b"\\drafts"
    check()
    names = []
    for item in _ok(box.list()):
        if not isinstance(item, bytes):
            continue
        match = re.fullmatch(
            rb'\(([^)]*)\) (?:"[^"]"|NIL) ("?[a-zA-Z0-9&+,._/ -]{1,200}"?)', item
        )
        if match and flag in match[1].lower().split():
            names.append(match[2].strip(b'"'))
    if len(names) != 1:
        raise Problem("mail_error")
    return b'"' + names[0] + b'"'


def _date(day):
    return f"{day.day:02}-{_MONTHS[day.month-1]}-{day.year}"


def _search(box, query, receipt, check):
    terms = []
    if receipt:
        terms.extend(("HEADER", "Message-ID", f'"{receipt}"'))
    if query.sender:
        terms.extend(("FROM", f'"{query.sender}"'))
    if query.unread is not None:
        terms.append("UNSEEN" if query.unread else "SEEN")
    # IMAP SEARCH uses the mailbox date without a time zone. Filter UTC
    # boundaries again using INTERNALDATE after fetching the candidates.
    if query.since:
        terms.extend(("SINCE", _date(query.since - timedelta(days=1))))
    if query.before:
        terms.extend(("BEFORE", _date(query.before + timedelta(days=1))))
    if query.topic:
        terms = ["CHARSET", "UTF-8", *terms, "SUBJECT"]
        box.literal = query.topic.encode()
    check()
    data = _ok(box.uid("SEARCH", *(terms or ["ALL"])))
    if len(data) != 1 or not isinstance(data[0], bytes):
        raise Problem("mail_error")
    return [v.decode("ascii") for v in reversed(data[0].rsplit(None, query.limit)[-query.limit:])]


def _message(data, location, uid):
    rows = [row for row in data if isinstance(row, tuple)]
    if len(rows) != 1:
        raise Problem("mail_stale")
    info, headers = rows[0]
    if len(data) == 2 and data[0] is rows[0] and isinstance(data[1], bytes):
        # A server may append UID, FLAGS or INTERNALDATE after the literal.
        info += b" " + data[1]
    match = re.search(rb"\bUID ([0-9]+)\b", info)
    flags = re.search(rb"\bFLAGS \(([^)]*)\)", info)
    stamp = re.search(
        rb'INTERNALDATE "([ 0-9]+)-([A-Za-z]{3})-(\d{4} \d\d:\d\d:\d\d [+-]\d{4})"',
        info,
    )
    if (
        not match or match[1].decode() != uid or not flags or not stamp
        or b"\\deleted" in flags[1].lower().split()
        or len(headers) >= MAX_HEADERS
    ):
        raise Problem("mail_stale")
    month = _MONTHS.index(stamp[2].decode().title()) + 1
    received = datetime.strptime(
        f"{int(stamp[1])}-{month}-{stamp[3].decode()}", "%d-%m-%Y %H:%M:%S %z"
    ).astimezone(UTC).date()
    return Message(location, received, b"\\seen" not in flags[1].lower().split(), headers)


def _oauth(user, token):
    return f"user={user}\x01auth=Bearer {token}\x01\x01"


def _read(check, user, token, section, query, receipt, location):
    check()
    with _Mailbox(
        "imap.yandex.ru", 993, ssl_context=ssl.create_default_context(), timeout=10
    ) as box:
        check()
        _ok(box.authenticate(
            "XOAUTH2",
            lambda challenge: b"" if challenge else _oauth(user, token).encode(),
        ))
        folder = _folder(box, section, check)
        check()
        _ok(box.select(folder, readonly=True))
        validity = box.response("UIDVALIDITY")[1][0].decode("ascii")
        if location:
            expected, uid = locator("yandex", location)
            if expected != validity:
                raise Problem("mail_stale")
            ids = [uid]
        else:
            ids = _search(box, query, receipt, check)
        rows = []
        for uid in ids:
            ref = f"{validity}:{uid}"
            locator("yandex", ref)
            check()
            rows.append(_message(_ok(box.uid("FETCH", uid, _FETCH)), ref, uid))
        return rows


class _SMTP(smtplib.SMTP_SSL):
    """A DATA challenge can outlive the decision or the awaiting HA task."""

    def __init__(self, *args, check, **kwargs):
        self._check = check
        super().__init__(*args, **kwargs)

    def send(self, data):
        # smtplib sends the envelope, DATA command and body separately.
        self._check()
        return super().send(data)


def _submit(check, user, token, targets, raw):
    check()
    conn = _SMTP(
        "smtp.yandex.ru", 465, check=check, context=ssl.create_default_context(), timeout=10
    )
    try:
        if conn.ehlo()[0] != 250:
            return False
        status, _ = conn.auth(
            "XOAUTH2",
            lambda challenge=None: _oauth(user, token) if challenge is None else "",
        )
        if status != 235:
            return False
        if conn.mail(user)[0] != 250:
            return False
        # Never transmit DATA for a subset. In particular, a blind copy is
        # only an explicit RCPT command, never part of the SMTP headers.
        for target in targets.envelope:
            if conn.rcpt(target)[0] not in (250, 251):
                return False
        return conn.data(raw)[0] == 250
    finally:
        conn.close()


class YandexMail:
    def __init__(self, gate):
        self.gate = gate

    async def _run(self, method, user, token, *args):
        loop = asyncio.get_running_loop()
        cancelled = Event()

        def check():
            # A worker can survive cancellation of its awaiting HA task.
            if cancelled.is_set():
                raise Problem("unavailable")
            future = asyncio.run_coroutine_threadsafe(self.gate.check_token(token), loop)
            future.result(timeout=5)
            if cancelled.is_set():
                raise Problem("unavailable")

        try:
            result = await self.gate.hass.async_add_executor_job(
                method, check, user, token, *args
            )
            await self.gate.check_token(token)
            return result
        finally:
            cancelled.set()

    async def source(self):
        return mailbox((await self.gate.authorize()).email)

    async def _read(self, section, query=None, receipt=None, location=None):
        access = await self.gate.authorize()
        return await self._run(
            _read, mailbox(access.email), access.credential, section, query, receipt, location
        )

    async def search(self, query, section, receipt=None):
        return await self._read(section, query, receipt)

    async def fetch(self, location):
        return (await self._read("mail", location=location))[0]

    async def submit(self, proposal, targets, raw):
        token = await self.gate.write_token(proposal.source)
        return await self._run(_submit, proposal.source, token, targets, raw)
