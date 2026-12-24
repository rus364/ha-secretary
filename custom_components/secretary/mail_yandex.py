"""Yandex Mail over direct TLS. All socket work runs in the HA executor."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import imaplib
import re
import smtplib
import ssl
from threading import Event

from .approvals import Outcome
from .mail_model import FIELDS, MAX_HEADERS, Message, locator
from .mail_text import answer, imap_parts
from .planner import Problem

_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
_ATTEMPTS = 3
_FETCH = "(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (" + " ".join(
    FIELDS
) + f")]<0.{MAX_HEADERS}>)"
_TEXT_BYTES = 256 * 1024
_FETCH_TEXT = f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[]<0.{_TEXT_BYTES}>)"
_HEADERS = {name.lower().encode("ascii") for name in FIELDS}


class _Mailbox(imaplib.IMAP4_SSL):
    """Refuse oversized literals even if the server ignores partial FETCH."""

    literal_limit = MAX_HEADERS

    def read(self, size):
        if not 0 <= size <= self.literal_limit:
            raise Problem("mail_text_too_large" if self.literal_limit == _TEXT_BYTES else "mail_error")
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


def _search_window(box, query, receipt, check, since, before, *, oldest=False):
    terms = []
    if receipt:
        terms.extend(("HEADER", "Message-ID", f'"{receipt}"'))
    if query.sender:
        terms.extend(("FROM", f'"{query.sender}"'))
    if query.unread is not None:
        terms.append("UNSEEN" if query.unread else "SEEN")
    if since:
        terms.extend(("SINCE", _date(since)))
    if before:
        terms.extend(("BEFORE", _date(before)))
    check()
    if query.topic:
        # imaplib consumes the literal on each command. SUBJECT must be last.
        terms = ["CHARSET", "UTF-8", *terms, "SUBJECT"]
        box.literal = query.topic.encode()
    data = _ok(box.uid("SEARCH", *(terms or ["ALL"])))
    if len(data) != 1 or not isinstance(data[0], bytes):
        raise Problem("mail_error")
    if oldest:
        return data[0].split(None, query.limit)[:query.limit]
    return reversed(data[0].rsplit(None, query.limit)[-query.limit:])


def _search(box, query, receipt, check):
    # SEARCH ignores the time zone. Give the requested mailbox dates their
    # own budget, then sample each adjacent day near the relevant midnight.
    # Query.matches checks the actual UTC date derived from INTERNALDATE.
    windows = [(query.since, query.before, False)]
    if query.before:
        windows.append((query.before, query.before + timedelta(days=1), True))
    if query.since:
        windows.append((query.since - timedelta(days=1), query.since, False))
    seen = set()
    for since, before, oldest in windows:
        ids = _search_window(box, query, receipt, check, since, before, oldest=oldest)
        for uid in ids:
            # Do not collapse duplicate evidence in an ordinary Sent lookup.
            if len(windows) > 1 and uid in seen:
                continue
            seen.add(uid)
            yield uid.decode("ascii")


def _fetched(data, uid):
    if data == [None]:  # imaplib's successful UID FETCH with no matching UID
        return None
    if (
        len(data) not in (1, 2) or not isinstance(data[0], tuple)
        or len(data) == 2 and not isinstance(data[1], bytes)
    ):
        raise Problem("mail_error")
    info, literal = data[0]
    if len(data) == 2:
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
        or not isinstance(literal, bytes)
    ):
        raise Problem("mail_stale")
    month = _MONTHS.index(stamp[2].decode().title()) + 1
    received = datetime.strptime(
        f"{int(stamp[1])}-{month}-{stamp[3].decode()}", "%d-%m-%Y %H:%M:%S %z"
    ).astimezone(UTC)
    return info, literal, received, flags[1].lower().split()


def _message(data, location, uid):
    row = _fetched(data, uid)
    if row is None:
        return None
    _, headers, received, flags = row
    if len(headers) > MAX_HEADERS:
        raise Problem("mail_stale")
    # At the BODY.PEEK limit the last header may be incomplete.
    if len(headers) == MAX_HEADERS or b"\\deleted" in flags:
        return None
    return Message(location, received.date(), b"\\seen" not in flags, headers, received)


def _text(data, location, binding, ref):
    _, uid = locator("yandex", location)
    row = _fetched(data, uid)
    if row is None:
        raise Problem("mail_stale")
    info, raw, received, flags = row
    if b"\\deleted" in flags:
        raise Problem("mail_stale")
    size = re.search(rb"\bRFC822\.SIZE ([0-9]{1,10})\b", info, re.IGNORECASE)
    if len(raw) > _TEXT_BYTES:
        raise Problem("mail_text_too_large")
    if (
        not size or not re.search(rb"\bBODY\[\]<0> \{[0-9]+\}", info, re.IGNORECASE)
        or len(raw) != min(int(size[1]), _TEXT_BYTES)
    ):
        raise Problem("mail_error")
    truncated = len(raw) < int(size[1])
    boundary = re.search(rb"\r?\n(\r?\n)", raw)
    if boundary is None:
        raise Problem("mail_text_too_large" if truncated else "mail_error")
    # Reproduce the earlier HEADER.FIELDS selection while preserving wire folds.
    lines = re.split(rb"(?<=\n)(?![ \t])", raw[:boundary.start(1)])
    headers = b"".join(line for line in lines if line.partition(b":")[0].lower() in _HEADERS)
    message = Message(
        location, received.date(), b"\\seen" not in flags, headers + boundary[1], received,
    )
    return answer(message, binding, ref, imap_parts(raw, truncated), truncated=truncated)


def _sasl(user, secret, password):
    """Mechanism and response for an app password or an OAuth token."""
    if password:
        return "PLAIN", f"\0{user}\0{secret}"
    return "XOAUTH2", f"user={user}\x01auth=Bearer {secret}\x01\x01"


def _open(box, sasl):
    mechanism, response = sasl
    return box.authenticate(mechanism, lambda challenge: b"" if challenge else response.encode())


def _connect(check=lambda: None):
    """Yandex drops some new connections before the sign-in. The next one usually works."""
    for attempt in range(_ATTEMPTS):
        check()
        try:
            return _Mailbox(
                "imap.yandex.ru", 993, ssl_context=ssl.create_default_context(), timeout=10
            )
        except (imaplib.IMAP4.abort, ConnectionError, ssl.SSLEOFError):
            if attempt == _ATTEMPTS - 1:
                raise


def _verify(user, password):
    with _connect() as box:
        try:
            _ok(_open(box, _sasl(user, password, True)))
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise Problem("invalid_mail_password") from None


async def verify_mail(hass, user, password):
    """Sign in without opening a folder. Only a refusal blames the password."""
    try:
        async with asyncio.timeout(20):
            await hass.async_add_executor_job(_verify, user, password)
    except Problem:
        raise
    except Exception:
        raise Problem("mail_server") from None


def _read(check, user, sasl, section, query, receipt, location, text=False):
    with _connect(check) as box:
        check()
        _ok(_open(box, sasl))
        folder = _folder(box, section, check)
        check()
        _ok(box.select(folder, readonly=True))
        validity = box.response("UIDVALIDITY")[1][0].decode("ascii")
        if location:
            expected, uid = locator("yandex", location)
            if expected != validity:
                raise Problem("mail_stale")
            if text:
                check()
                box.literal_limit = _TEXT_BYTES
                try:
                    return _ok(box.uid("FETCH", uid, _FETCH_TEXT))
                finally:
                    box.literal_limit = MAX_HEADERS
            ids = [uid]
        else:
            ids = _search(box, query, receipt, check)
        rows = []
        for uid in ids:
            ref = f"{validity}:{uid}"
            locator("yandex", ref)
            check()
            message = _message(_ok(box.uid("FETCH", uid, _FETCH)), ref, uid)
            if message is None:
                if location or receipt is not None or section not in ("mail", "drafts"):
                    raise Problem("mail_stale")
                continue
            rows.append(message)
        return rows


class _Blocked(Problem):
    """The command or DATA body was stopped before the socket write."""


class _SMTP(smtplib.SMTP_SSL):
    """A DATA challenge can outlive the decision or the awaiting HA task."""

    def __init__(self, *args, check, **kwargs):
        self._check = check
        self._body_attempted = None
        super().__init__(*args, **kwargs)

    def send(self, data):
        self._check()
        # SMTP.data sends the command separately, then the dot-stuffed body
        # after 354. Count any other write as a possible submission, even if
        # sendall raises before reporting how many bytes reached the server.
        if self._body_attempted is False and data.lower() not in ("data\r\n", b"data\r\n"):
            self._body_attempted = True
        return super().send(data)

    def data(self, msg):
        self._body_attempted = False
        try:
            return super().data(msg)
        except Exception as error:
            if self._body_attempted:
                raise
            code = str(error) if isinstance(error, Problem) else "mail_error"
            raise _Blocked(code) from None


def _submit(check, user, sasl, targets, raw):
    mechanism, response = sasl
    conn = None
    try:
        # Only the worker can attest that it stopped before DATA. Cancellation
        # of the awaiting task alone cannot establish that the worker stopped.
        try:
            check()
            conn = _SMTP(
                "smtp.yandex.ru", 465, check=check,
                context=ssl.create_default_context(), timeout=10,
            )
            if conn.ehlo()[0] != 250:
                return Outcome.NOT_SUBMITTED
            status, _ = conn.auth(
                mechanism, lambda challenge=None: response if challenge is None else "",
            )
            if status != 235 or conn.mail(user)[0] != 250:
                return Outcome.NOT_SUBMITTED
            # Never transmit DATA for a subset, including a refused blind copy.
            for target in targets.envelope:
                if conn.rcpt(target)[0] not in (250, 251):
                    return Outcome.NOT_SUBMITTED
            check()
        except Exception:
            # No body can have been submitted during setup or the envelope.
            return Outcome.NOT_SUBMITTED
        try:
            status, _ = conn.data(raw)
        except _Blocked:
            return Outcome.NOT_SUBMITTED
        except Exception:
            return Outcome.UNKNOWN
        return Outcome.APPLIED if status == 250 else Outcome.UNKNOWN
    finally:
        if conn is not None:
            # Closing this one-shot socket cannot change the submission result.
            with suppress(Exception):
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
                method, check, user, _sasl(user, token, self.gate.password), *args
            )
            # A stopped worker returns no mail data. A later revocation must
            # not erase its evidence that it cannot submit the message.
            if result is not Outcome.NOT_SUBMITTED:
                await self.gate.check_token(token)
            return result
        finally:
            cancelled.set()

    async def source(self):
        return (await self.gate.authorize()).email

    async def _read(self, section, query=None, receipt=None, location=None, *, text=False):
        access = await self.gate.authorize()
        return await self._run(
            _read, access.email, access.credential, section, query, receipt, location, text
        )

    async def search(self, query, section, receipt=None):
        return await self._read(section, query, receipt)

    async def fetch(self, location):
        return (await self._read("mail", location=location))[0]

    async def fetch_text(self, location, ref):
        data = await self._read("mail", location=location, text=True)
        return await self.gate.parse(_text, data, location, self.gate.profile.binding, ref)

    async def submit(self, proposal, targets, raw):
        token = await self.gate.write_token(proposal.source)
        return await self._run(_submit, proposal.source, token, targets, raw)
