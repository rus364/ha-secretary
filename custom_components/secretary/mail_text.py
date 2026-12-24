"""Extract and bound one selected message's untrusted text."""

from base64 import b64decode
from email import policy
from email.errors import InvalidBase64LengthDefect
from email.message import Message
from email.parser import BytesParser
from html.parser import HTMLParser
import re
from unicodedata import category

from .mail_model import normalize_newlines
from .planner import Problem
from .previews import _preview, _redact_emails

_TEXT_TYPES = {"text/plain", "text/html"}
_HIDDEN = {"head", "script", "style", "template"}
_BLOCKS = set((
    "address article aside blockquote br dd div dl dt footer h1 h2 h3 h4 h5 h6 "
    "header hr li main nav ol p pre section table td th tr ul"
).split())


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.pieces = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN:
            self.hidden.append(tag)
        if not self.hidden and tag in _BLOCKS:
            self.pieces.append("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if self.hidden[-1] == tag:
                self.hidden.pop()
        elif tag in _BLOCKS:
            self.pieces.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.pieces.append(re.sub(r"[ \t\r\n\f]+", " ", data))


def _html(value):
    parser = _VisibleText()
    parser.feed(value)
    parser.close()
    lines = (re.sub(" +", " ", line).strip() for line in "".join(parser.pieces).split("\n"))
    return "\n".join(line for line in lines if line)


def _decode(data, charset):
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except (LookupError, ValueError):
        return data.decode("utf-8", errors="replace")


def _attachment(part):
    return (
        len(part.get_all("Content-Disposition", [])) > 1
        or part.get_content_disposition() == "attachment"
        or bool(part.get_filename())
    )


def gmail_parts(payload):
    """Gmail supplies decoded MIME bytes inside base64url data."""
    pending = [payload]
    while pending:
        part = pending.pop()
        if not isinstance(part, dict) or part.get("filename"):
            continue
        try:
            headers = Message()
            for header in part.get("headers", []):
                if isinstance(header, dict) and isinstance(name := header.get("name"), str):
                    value = header.get("value")
                    if (
                        name.lower() in ("content-type", "content-disposition")
                        and isinstance(value, str)
                    ):
                        headers[name] = value
            if _attachment(headers):
                continue
            kind = part.get("mimeType")
            if not isinstance(kind, str):
                continue
            kind = kind.lower()
            if kind.startswith("multipart/"):
                children = part.get("parts")
                if isinstance(children, list):
                    pending.extend(reversed(children))
            elif kind in _TEXT_TYPES and isinstance(body := part.get("body"), dict):
                data = body.get("data")
                if body.get("attachmentId"):
                    yield kind, None
                elif isinstance(data, str):
                    decoded = b64decode(
                        data + "=" * (-len(data) % 4), altchars=b"-_", validate=True,
                    )
                    yield kind, _decode(decoded, headers.get_content_charset())
        except Exception:
            # A malformed part cannot hide a valid sibling.
            continue


def imap_parts(raw, truncated):
    try:
        pending = [BytesParser(policy=policy.compat32).parsebytes(raw)]
    except Exception:
        return
    while pending:
        part = pending.pop()
        try:
            if _attachment(part):
                continue
            kind = part.get_content_type()
            if kind.startswith("multipart/") and part.is_multipart():
                pending.extend(reversed(part.get_payload()))
            elif kind in _TEXT_TYPES:
                data = part.get_payload(decode=True)
                if isinstance(data, bytes):
                    if any(isinstance(defect, InvalidBase64LengthDefect) for defect in part.defects):
                        if not truncated:
                            continue
                        encoded = re.sub(rb"[^a-zA-Z0-9+/=]", b"", data)
                        data = b64decode(encoded[:len(encoded) // 4 * 4])
                    yield kind, _decode(data, part.get_content_charset())
        except Exception:
            continue


def answer(message, binding, ref, parts, *, truncated=False):
    hit = message.hit(binding, ref=ref, subject_preview=_preview)
    value = ""
    missing = False
    for kind, content in parts:
        if content is None:
            missing = True
        elif content.strip():
            if kind == "text/plain":
                value = content
                break
            if not value:
                try:
                    value = _html(content)
                except Exception:
                    # HTMLParser can reject a malformed declaration.
                    continue
    value = normalize_newlines(value).replace("\r", "\n")
    value = _redact_emails("".join(ch for ch in value if ch == "\n" or category(ch)[0] != "C"))
    if not value and (truncated or missing):
        raise Problem("mail_text_too_large")
    length = min(len(value), 6000)
    budget = 10000
    for index, ch in enumerate(value[:length]):
        # Count JSON escapes as well as the UTF-8 bytes of printable characters.
        budget -= len(ch.encode()) + (ch in '\n"\\')
        if budget < 0:
            length = index
            break
    result = {
        "untrusted_sender": _preview(hit.sender_name),
        "untrusted_subject": hit.subject,
        "received": hit.received.isoformat(),
        "untrusted_text": value[:length],
    }
    if truncated or missing or length < len(value):
        result["truncated"] = True
    return result
