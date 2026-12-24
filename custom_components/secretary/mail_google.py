"""Bounded Gmail API reads and a single reviewed MIME submission."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from datetime import UTC, datetime, time
import json
import re

from .approvals import Outcome
from .mail_model import FIELDS, MAX_HEADERS, Message, google_id, locator, mailbox
from .mail_text import answer, gmail_parts
from .planner import Problem

_ROOT = "https://gmail.googleapis.com/gmail/v1/users/me/"
_HEADERS = {key.lower() for key in FIELDS}
_LABELS = {"mail": "INBOX", "drafts": "DRAFT", "sent": "SENT"}
_RESPONSE_BYTES = 65536
_FULL_BYTES = 1024 * 1024


class _TooLarge(Problem):
    """A response or its selected headers exceeded the read budget."""


class _MalformedHeaders(Problem):
    """Invalid header data on an otherwise identified message."""


def _session(hass):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    return async_get_clientsession(hass)


async def _request(session, token, path, params, payload=None, *, max_bytes=_RESPONSE_BYTES):
    async with session.request(
        "GET" if payload is None else "POST",
        _ROOT + path,
        params=params,
        headers={"Authorization": "Bearer " + token},
        json=payload,
        allow_redirects=False,
        timeout=12,
    ) as response:
        if response.status == 404 and payload is None and path.startswith("messages/"):
            # Only a GET by message ID can report a vanished candidate.
            return None
        if response.status == 204 and payload is None and path == "messages":
            # Gmail sends no body when no message matches the selected fields.
            return {}
        if response.status != 200:
            raise Problem("mail_error")
        data = bytearray()
        async for chunk in response.content.iter_chunked(8192):
            if len(data) + len(chunk) > max_bytes:
                raise _TooLarge("mail_text_too_large" if max_bytes == _FULL_BYTES else "mail_error")
            data.extend(chunk)
        result = json.loads(data)
        if not isinstance(result, dict) or "error" in result:
            raise Problem("mail_error")
        return result


def _query(query):
    terms = []
    if query.sender:
        terms.append(f'from:"{query.sender}"')
    if query.topic:
        terms.append(f'subject:"{query.topic}"')
    if query.unread is not None:
        terms.append("is:unread" if query.unread else "is:read")
    for op, day in (("after", query.since), ("before", query.before)):
        if day:
            stamp = int(datetime.combine(day, time.min, UTC).timestamp())
            terms.append(f"{op}:{stamp - (op == 'after')}")
    return " ".join(terms)


def _location(row):
    if not isinstance(row, dict):
        raise Problem("mail_error")
    return google_id(row.get("id")) + ":" + google_id(row.get("threadId"))


def _metadata(data, location, section):
    labels = data.get("labelIds")
    if (
        location != _location(data)
        or not isinstance(labels, list)
        or any(not isinstance(label, str) or not label for label in labels)
    ):
        raise Problem("mail_error")
    if (
        _LABELS[section] not in labels
        or section == "mail" and ("DRAFT" in labels or "SENT" in labels)
        or "TRASH" in labels or "SPAM" in labels
    ):
        return None
    stamp = data.get("internalDate")
    if type(stamp) is not int and (
        not isinstance(stamp, str) or not re.fullmatch(r"-?[0-9]+", stamp)
    ):
        raise Problem("mail_error")
    received = datetime.fromtimestamp(int(stamp) // 1000, UTC)
    headers = _headers(data.get("payload"))
    return Message(location, received.date(), "UNREAD" in labels, headers, received)


def _headers(payload):
    items = payload.get("headers") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise _MalformedHeaders("mail_error")
    lines = []
    for item in items:
        if not isinstance(item, dict):
            raise _MalformedHeaders("mail_error")
        name, value = item.get("name"), item.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            raise _MalformedHeaders("mail_error")
        if name.lower() not in _HEADERS:
            continue
        # Unfold only the line break. The following whitespace is part of the value.
        value = re.sub(r"\r\n(?=[ \t])", "", value)
        if not name.isascii() or "\r" in value or "\n" in value or "\0" in value:
            raise _MalformedHeaders("mail_error")
        lines.append(f"{name}: {value}\r\n")
    try:
        headers = ("".join(lines) + "\r\n").encode()
    except UnicodeEncodeError:
        raise _MalformedHeaders("mail_error") from None
    if len(headers) > MAX_HEADERS:
        raise _TooLarge("mail_error")
    return headers


def _text(data, location, binding, ref):
    message = _metadata(data, location, "mail") if data is not None else None
    if message is None:
        raise Problem("mail_stale")
    return answer(message, binding, ref, gmail_parts(data["payload"]))


class Gmail:
    def __init__(self, gate):
        self.gate = gate

    async def _read(self, path, params, **limits):
        access = await self.gate.authorize()
        try:
            result = await _request(
                _session(self.gate.hass), access.credential, path, params, **limits,
            )
        except _TooLarge:
            # Search may continue after abandoning this response.
            await self.gate.check(access)
            raise
        await self.gate.check(access)
        return result

    async def source(self):
        profile = await self._read("profile", {"fields": "emailAddress"})
        return mailbox(profile["emailAddress"])

    async def fetch(self, location, section="mail", *, candidate=False):
        uid, _ = locator("google", location)
        data = await self._read(
            "messages/" + uid,
            {
                "format": "metadata",
                "metadataHeaders": list(FIELDS),
                "fields": "id,threadId,internalDate,labelIds,payload/headers",
            },
        )
        message = _metadata(data, location, section) if data is not None else None
        if message is None and not candidate:
            raise Problem("mail_stale")
        return message

    async def fetch_text(self, location, ref):
        uid, _ = locator("google", location)
        data = await self._read(
            "messages/" + uid,
            {
                "format": "full",
                "fields": "id,threadId,internalDate,labelIds,"
                          "payload(mimeType,filename,headers,body(data,attachmentId),parts)",
            },
            max_bytes=_FULL_BYTES,
        )
        return await self.gate.parse(_text, data, location, self.gate.profile.binding, ref)

    async def search(self, query, section, receipt=None):
        params = {
            "labelIds": _LABELS[section],
            "maxResults": str(query.limit),
            "fields": "messages(id,threadId)",
        }
        if section == "sent":
            params["fields"] += ",nextPageToken"
        terms = f"rfc822msgid:{receipt[1:-1]}" if receipt else _query(query)
        if terms:
            params["q"] = terms
        data = await self._read("messages", params)
        rows = data.get("messages", [])
        if not isinstance(rows, list) or len(rows) > query.limit:
            raise Problem("mail_error")
        # Only a complete page can establish a unique receipt. Even a malformed
        # continuation leaves the result unknown. Never follow it or retry here.
        if section == "sent" and "nextPageToken" in data:
            return []
        messages = []
        malformed = False
        candidates = section in ("mail", "drafts") and receipt is None
        for row in rows:
            location = _location(row)
            try:
                message = await self.fetch(location, section, candidate=candidates)
            except (_TooLarge, _MalformedHeaders) as error:
                if not candidates:
                    raise
                malformed |= isinstance(error, _MalformedHeaders)
                continue
            if message is not None:
                messages.append(message)
        # Do not report an empty mailbox on wholly malformed header responses.
        if malformed and not messages:
            raise Problem("mail_error")
        return messages

    async def submit(self, proposal, targets, raw):
        payload = {"raw": urlsafe_b64encode(raw).decode("ascii")}
        if proposal.resource:
            _, thread = locator("google", proposal.revision.split()[0])
            payload["threadId"] = thread
        session = _session(self.gate.hass)
        token = await self.gate.write_token(proposal.source)
        result = await _request(
            session, token, "messages/send", {"fields": "id,threadId,labelIds"}, payload
        )
        await self.gate.check_token(token)
        google_id(result["id"])
        actual = google_id(result["threadId"])
        labels = result.get("labelIds")
        if (
            actual == payload.get("threadId", actual)
            and isinstance(labels, list) and "SENT" in labels
        ):
            return Outcome.APPLIED
        return Outcome.UNKNOWN
