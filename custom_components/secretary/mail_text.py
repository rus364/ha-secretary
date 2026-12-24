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
_HEAD_ELEMENTS = {
    "base", "basefont", "bgsound", "head", "html", "link", "meta",
    "noframes", "noscript", "script", "style", "template", "title",
}
_INLINE_HIDDEN = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important)?\s*(?:;|$)",
    re.IGNORECASE,
)
_VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
_P_CLOSERS = set((
    "address article aside blockquote details dialog dd div dl dt fieldset figcaption "
    "figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr li main nav ol p pre "
    "search section table ul"
).split())
_IMPLIED_CLOSE = {
    "p": _P_CLOSERS,
    "li": {"li"},
    "dt": {"dt", "dd"},
    "dd": {"dt", "dd"},
    "option": {"option", "optgroup"},
    "optgroup": {"optgroup"},
    "tr": {"tr"},
    "td": {"td", "th", "tr"},
    "th": {"td", "th", "tr"},
    "thead": {"tbody", "tfoot"},
    "tbody": {"tbody", "tfoot"},
    "tfoot": {"tbody", "tfoot"},
    "rt": {"rt", "rp"},
    "rp": {"rt", "rp"},
}
_IMPLIED_SCOPE = {
    "p": {"table", "td", "th", "caption", "template", "blockquote", "div", "section", "article"},
    "li": {"ul", "ol", "menu", "template"},
    "dt": {"dl", "template"},
    "dd": {"dl", "template"},
    "option": {"select", "template"},
    "optgroup": {"select", "template"},
    "tr": {"table", "template"},
    "td": {"table", "template"},
    "th": {"table", "template"},
    "thead": {"table", "template"},
    "tbody": {"table", "template"},
    "tfoot": {"table", "template"},
    "rt": {"ruby", "template"},
    "rp": {"ruby", "template"},
}
_CLOSES_BY = {}
for _open_tag, _closers in _IMPLIED_CLOSE.items():
    for _closer in _closers:
        _CLOSES_BY.setdefault(_closer, []).append(_open_tag)
_MAX_DEPTH = 32
_BLOCKS = set((
    "address article aside blockquote br dd div dl dt footer h1 h2 h3 h4 h5 h6 "
    "header hr li main nav ol p pre section table td th tr ul"
).split())


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.pieces = []
        self.stack = []
        self.positions = {}
        self.hidden = 0
        self.pre = 0

    def _pop_to(self, index):
        while len(self.stack) > index:
            tag, hidden = self.stack.pop()
            self.positions[tag].pop()
            if hidden:
                self.hidden -= 1
            if tag == "pre":
                self.pre -= 1

    def _close_tag(self, target):
        pos = self.positions.get(target)
        if pos:
            self._pop_to(pos[-1])

    def _close_implied(self, tag):
        candidates = _CLOSES_BY.get(tag)
        if not candidates:
            return
        while True:
            best = -1
            for open_tag in candidates:
                pos = self.positions.get(open_tag)
                if not pos or pos[-1] <= best:
                    continue
                idx = pos[-1]
                scope_top = max(
                    (
                        self.positions[s][-1]
                        for s in _IMPLIED_SCOPE.get(open_tag, ())
                        if self.positions.get(s)
                    ),
                    default=-1,
                )
                if idx > scope_top:
                    best = idx
            if best < 0:
                return
            self._pop_to(best)

    def handle_starttag(self, tag, attrs):
        if tag not in _HEAD_ELEMENTS:
            self._close_tag("head")
        self._close_implied(tag)
        hide = tag in _HIDDEN or any(
            name == "hidden"
            or (name == "style" and isinstance(value, str) and _INLINE_HIDDEN.search(value))
            for name, value in attrs
        )
        if tag not in _VOID:
            self.positions.setdefault(tag, []).append(len(self.stack))
            self.stack.append((tag, hide))
            if hide:
                self.hidden += 1
            if tag == "pre":
                self.pre += 1
        if not self.hidden and tag in _BLOCKS:
            self.pieces.append(("\n", bool(self.pre)))

    def handle_endtag(self, tag):
        was_hidden = self.hidden > 0
        was_pre = self.pre > 0
        self._close_tag(tag)
        if not was_hidden and not self.hidden and tag in _BLOCKS:
            self.pieces.append(("\n", was_pre and self.pre > 0))

    def handle_data(self, data):
        if not self.hidden:
            if self.pre:
                self.pieces.append((normalize_newlines(data).replace("\r", "\n"), True))
            else:
                self.pieces.append((re.sub(r"[ \t\r\n\f]+", " ", data), False))


def _html(value):
    parser = _VisibleText()
    parser.feed(value)
    parser.close()
    lines = []
    normal = []
    pre = []

    def flush_normal():
        if not normal:
            return
        for raw in "".join(normal).split("\n"):
            cleaned = re.sub(" +", " ", raw).strip()
            if cleaned:
                lines.append(cleaned)
        normal.clear()

    def flush_pre():
        if not pre:
            return
        block = "".join(pre).strip("\n")
        if block:
            lines.extend(block.split("\n"))
        pre.clear()

    for chunk, is_pre in parser.pieces:
        if is_pre:
            flush_normal()
            pre.append(chunk)
        else:
            flush_pre()
            normal.append(chunk)
    flush_normal()
    flush_pre()
    return "\n".join(lines)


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


def _cid(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if len(value) >= 2 and value[0] == "<" and value[-1] == ">":
        return value[1:-1].strip()
    return value


def _related_root(children, start, cid_of):
    if not children:
        return None
    if start:
        for child in children:
            if cid_of(child) == start:
                return child
        return None
    return children[0]


def _gmail_headers(payload):
    headers = Message()
    raw = payload.get("headers") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return headers
    for header in raw:
        if isinstance(header, dict) and isinstance(name := header.get("name"), str):
            value = header.get("value")
            if (
                name.lower() in ("content-type", "content-disposition", "content-id")
                and isinstance(value, str)
            ):
                headers[name] = value
    return headers


def gmail_parts(payload, _depth=0):
    """Gmail supplies decoded MIME bytes inside base64url data."""
    if _depth > _MAX_DEPTH or not isinstance(payload, dict) or payload.get("filename"):
        return None
    try:
        headers = _gmail_headers(payload)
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
            if kind == "multipart/related":
                start = _cid(headers.get_param("start"))
                root = _related_root(
                    children, start,
                    lambda child: _cid(_gmail_headers(child).get("Content-ID"))
                    if isinstance(child, dict) else "",
                )
                return gmail_parts(root, _depth + 1)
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
            children = part.get_payload()
            if kind == "multipart/related":
                start = _cid(part.get_param("start"))
                root = _related_root(
                    children, start,
                    lambda child: _cid(child.get("Content-ID")),
                )
                return _imap_node(root, truncated, depth + 1) if root is not None else None
            nodes = [
                node for child in children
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


def _clean(value):
    value = normalize_newlines(value).replace("\r", "\n")
    return "".join(ch for ch in value if ch == "\n" or category(ch)[0] != "C")


def _extract(node):
    if node is None:
        return "", False, False
    kind, content = node
    if kind == "text/plain":
        if content is None:
            return "", True, True
        cleaned = _clean(content)
        return (cleaned if cleaned.strip() else ""), False, True
    if kind == "text/html":
        if content is None:
            return "", True, False
        if not content.strip():
            return "", False, False
        try:
            cleaned = _clean(_html(content))
            return (cleaned if cleaned.strip() else ""), False, False
        except Exception:
            # HTMLParser can reject a malformed declaration.
            return "", False, False
    if kind == "multipart/alternative":
        missing = False
        fallback = None
        for child in content:
            if child[0] == "text/plain":
                text, child_missing, _ = _extract(child)
                if text:
                    return text, child_missing, True
                missing = missing or child_missing
        for child in content:
            if child[0].startswith("multipart/"):
                text, child_missing, is_plain = _extract(child)
                if text and is_plain:
                    return text, child_missing, True
                if text and fallback is None:
                    fallback = (text, child_missing)
                missing = missing or child_missing
        if fallback is not None:
            return fallback[0], fallback[1], False
        for child in content:
            if child[0] == "text/html":
                text, child_missing, _ = _extract(child)
                if text:
                    return text, child_missing, False
                missing = missing or child_missing
        return "", missing, False
    results = [_extract(child) for child in content]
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
    value = _redact_emails(_clean(value))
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
