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
_VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
_MAX_DEPTH = 32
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
        if tag == "body" and "head" in self.hidden:
            del self.hidden[len(self.hidden) - 1 - self.hidden[::-1].index("head"):]
        hide = tag in _HIDDEN or any(name == "hidden" for name, _ in attrs)
        if tag not in _VOID and (hide or (self.hidden and tag == self.hidden[-1])):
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


def gmail_parts(payload, _depth=0):
    """Gmail supplies decoded MIME bytes inside base64url data."""
    if _depth > _MAX_DEPTH or not isinstance(payload, dict) or payload.get("filename"):
        return None
    try:
        headers = Message()
        for header in payload.get("headers", []):
            if isinstance(header, dict) and isinstance(name := header.get("name"), str):
                value = header.get("value")
                if (
                    name.lower() in ("content-type", "content-disposition")
                    and isinstance(value, str)
                ):
                    headers[name] = value
        if _attachment(headers):
            return None
        kind = payload.get("mimeType")
        if not isinstance(kind, str):
            return None
        kind = kind.lower()
        if kind.startswith("multipart/"):
            children = payload.get("parts")
            if not isinstance(children, list):
                return None
            nodes = [
                node for child in children
                if (node := gmail_parts(child, _depth + 1)) is not None
            ]
            return (kind, nodes) if nodes else None
        if kind in _TEXT_TYPES and isinstance(body := payload.get("body"), dict):
            data = body.get("data")
            if body.get("attachmentId"):
                return kind, None
            if isinstance(data, str):
                decoded = b64decode(
                    data + "=" * (-len(data) % 4), altchars=b"-_", validate=True,
                )
                return kind, _decode(decoded, headers.get_content_charset())
    except Exception:
        # A malformed part cannot hide a valid sibling.
        return None
    return None


def _imap_node(part, truncated, depth=0):
    if depth > _MAX_DEPTH:
        return None
    try:
        if _attachment(part):
            return None
        kind = part.get_content_type().lower()
        if kind.startswith("multipart/") and part.is_multipart():
            nodes = [
                node for child in part.get_payload()
                if (node := _imap_node(child, truncated, depth + 1)) is not None
            ]
            return (kind, nodes) if nodes else None
        if kind in _TEXT_TYPES:
            data = part.get_payload(decode=True)
            if isinstance(data, bytes):
                if any(isinstance(defect, InvalidBase64LengthDefect) for defect in part.defects):
                    if not truncated:
                        return None
                    encoded = re.sub(rb"[^a-zA-Z0-9+/=]", b"", data)
                    data = b64decode(encoded[:len(encoded) // 4 * 4])
                return kind, _decode(data, part.get_content_charset())
    except Exception:
        return None
    return None


def imap_parts(raw, truncated):
    try:
        root = BytesParser(policy=policy.compat32).parsebytes(raw)
    except Exception:
        return None
    return _imap_node(root, truncated)


def _extract(node):
    if node is None:
        return "", False, False
    kind, content = node
    if kind == "text/plain":
        if content is None:
            return "", True, True
        return (content if content.strip() else ""), False, True
    if kind == "text/html":
        if content is None:
            return "", True, False
        if not content.strip():
            return "", False, False
        try:
            return _html(content), False, False
        except Exception:
            # HTMLParser can reject a malformed declaration.
            return "", False, False
    results = [_extract(child) for child in content]
    if kind == "multipart/alternative":
        for text, missing, is_plain in results:
            if text and is_plain:
                return text, missing, True
        for text, missing, _ in results:
            if text:
                return text, missing, False
        return "", any(missing for _, missing, _ in results), False
    sections = [text for text, _, _ in results if text]
    missing = any(missing for _, missing, _ in results)
    all_plain = bool(sections) and all(is_plain for text, _, is_plain in results if text)
    if not sections:
        return "", missing, False
    if len(sections) == 1:
        return sections[0], missing, all_plain
    return "\n\n".join(section.strip("\r\n") for section in sections), missing, all_plain


def answer(message, binding, ref, parts, *, truncated=False):
    hit = message.hit(binding, ref=ref, subject_preview=_preview)
    value, missing, _ = _extract(parts)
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
