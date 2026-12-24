"""Restricted messages and search results shared by both mail transports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from email import encoders, policy
from email.message import EmailMessage
from email.parser import BytesParser, HeaderParser
from email.utils import format_datetime
import re
from typing import TYPE_CHECKING

from .planner import Problem, literal_address
from .providers import digest

if TYPE_CHECKING:
    from .approvals import Proposal

MAIL_SEND = "Send email"
MAIL_REPLY = "Reply to email"
FIELDS = (
    "From", "Reply-To", "Subject", "Message-ID", "References", "In-Reply-To",
    "To", "Cc", "Bcc",
)
MAX_HEADERS = 16384
_MAX_PRIOR_IDS = 20
# Sent copies can contain 21 literal IDs with CRLF folds, ten 254-byte
# mailboxes in one group, or a MIME-encoded 200-character subject.
_RECEIPT_LIMITS = {
    "references": (_MAX_PRIOR_IDS + 1) * 259 + _MAX_PRIOR_IDS * 3,
    "to": 3072, "cc": 3072, "bcc": 3072, "subject": 4096,
}
_ID = r"<[A-Za-z0-9_+.-]{1,128}@[A-Za-z0-9.-]{1,128}>"
_GOOGLE_ID = r"[a-zA-Z0-9_-]{1,128}"
_UID = r"[1-9][0-9]{0,9}"


def mailbox(value: str) -> str:
    """An explicit ASCII mailbox, without names, routes, groups or quoting."""
    value = literal_address(value)
    local, domain = value.split("@")
    if (
        len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local
        or any(len(label) > 63 or label.startswith("-") or label.endswith("-")
               for label in domain.split("."))
    ):
        raise Problem("invalid_email")
    return value


def _group(values) -> tuple[str, ...]:
    if type(values) not in (tuple, list) or len(values) > 10:
        raise Problem("invalid_email")
    # Keep group order stable across local-part case variants.
    return tuple(sorted((mailbox(value) for value in values), key=str.lower))


@dataclass(frozen=True, repr=False)
class Recipients:
    to: tuple[str, ...]
    cc: tuple[str, ...]
    bcc: tuple[str, ...]

    @property
    def envelope(self):
        return self.to + self.cc + self.bcc

    @classmethod
    def make(cls, to, cc, bcc):
        result = cls(_group(to), _group(cc), _group(bcc))
        targets = result.envelope
        if (
            not result.to or len(targets) > 10
            or len({target.lower() for target in targets}) != len(targets)
        ):
            raise Problem("invalid_email")
        return result

    def fields(self):
        for label, values in (("To", self.to), ("Cc", self.cc), ("Bcc", self.bcc)):
            yield label, ", ".join(values) or "-"

    def display(self):
        return " | ".join(f"{label}: {value}" for label, value in self.fields())

    @classmethod
    def _grouped(cls, value):
        match = re.fullmatch(
            r"To: ([^|]+) \| Cc: ([^|]+) \| Bcc: ([^|]+)", value, re.ASCII | re.IGNORECASE
        )
        if not match:
            raise Problem("invalid_email")
        return cls.make(*(part.split(", ") if part != "-" else ()
                          for part in match.groups()))

    @classmethod
    def parse(cls, value):
        result = cls._grouped(value)
        if result.display() != value:
            raise Problem("invalid_email")
        return result

    @classmethod
    def retry_key(cls, value: str) -> str:
        """Compare only validated groups or the legacy single To mailbox."""
        try:
            recipients = cls._grouped(value)
        except Problem:
            recipients = cls.make((value,), (), ())
        return recipients.display()


def envelope_match(
    first: Proposal, second: Proposal, *, compare_opaque: bool = False
) -> bool | None:
    """Case variants may alias, but only exact local parts prove equality."""
    match = True
    for left, right, normalize in (
        (first.source, second.source, mailbox),
        (first.destination, second.destination, Recipients.retry_key),
    ):
        try:
            left, right = normalize(left), normalize(right)
        except Problem:
            # Different custom keys can coexist before either write is attempted.
            if compare_opaque and left.lower() != right.lower():
                return False
            match = None
            continue
        if left.lower() != right.lower():
            return False
        if left != right:
            match = None
    return match


def subject(value: str) -> str:
    if (
        not isinstance(value, str) or not value or len(value) > 200
        or not value.isprintable() or value != value.strip() or "=?" in value
    ):
        raise Problem("mail_content")
    return value


def normalize_newlines(value: str) -> str:
    return value.replace("\r\n", "\n")


def body(value: str) -> str:
    if not isinstance(value, str) or len(value) > 3200:
        raise Problem("mail_content")
    value = normalize_newlines(value)
    if not value.strip() or any(
        not c.isprintable() and c != "\n" for c in value
    ):
        raise Problem("mail_content")
    return value


@dataclass(frozen=True, repr=False)
class Query:
    sender: str | None = None
    topic: str | None = None
    since: date | None = None
    before: date | None = None
    unread: bool | None = None
    limit: int = 5

    def __post_init__(self):
        if (
            type(self.limit) is not int or not 1 <= self.limit <= 10
            or self.unread is not None and type(self.unread) is not bool
            or any(d is not None and (type(d) is not date or not 1971 <= d.year <= 9998)
                   for d in (self.since, self.before))
            or self.since and self.before and self.since >= self.before
            or self.topic is not None and (
                not isinstance(self.topic, str) or not 1 <= len(self.topic) <= 80
                or not self.topic.strip()
                or not all(c.isalnum() or c == " " for c in self.topic)
            )
        ):
            raise Problem("mail_filter")
        if self.sender is not None:
            object.__setattr__(self, "sender", mailbox(self.sender))

    def matches(self, sender: str, title: str, received: date, unread: bool) -> bool:
        return (
            (self.sender is None or self.sender == sender)
            and (self.topic is None or self.topic.casefold() in title.casefold())
            and (self.since is None or self.since <= received)
            and (self.before is None or received < self.before)
            and (self.unread is None or self.unread == unread)
        )


@dataclass(frozen=True, repr=False)
class MailHit:
    """Private metadata only. The reference is scoped to this connection."""
    ref: str
    sender: str
    subject: str
    received: date
    unread: bool
    sender_name: str = ""
    moment: datetime | None = None  # The day above is in UTC.


def google_id(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(_GOOGLE_ID, value):
        raise Problem("mail_error")
    return value


def locator(provider: str, value: str) -> tuple[str, str]:
    pattern = (
        rf"({_GOOGLE_ID}):({_GOOGLE_ID})" if provider == "google"
        else rf"({_UID}):({_UID})"
    )
    match = re.fullmatch(pattern, value)
    if not match:
        raise Problem("mail_stale")
    return match[1], match[2]


def _check_thread(parent: str, refs: list[str]) -> None:
    if (
        not re.fullmatch(_ID, parent) or parent in refs or len(refs) > _MAX_PRIOR_IDS
        or any(not re.fullmatch(_ID, item) for item in refs)
    ):
        raise Problem("mail_stale")


def draft_targets(p: Proposal) -> Recipients:
    """Accept only marked built-in drafts with the exact reviewed format."""
    if (
        not p.builtin or p.conflicts or mailbox(p.source) != p.source
        or subject(p.title) != p.title or body(p.content) != p.content
    ):
        raise Problem("mail_stale")
    targets = Recipients.parse(p.destination)
    if p.resource:
        if p.action != MAIL_REPLY or len(targets.to) != 1:
            raise Problem("mail_stale")
        location, *refs = p.revision.split(" ")
        locator(p.provider, location)
        _check_thread(p.resource, refs)
    elif p.action != MAIL_SEND or p.revision != "1":
        raise Problem("mail_stale")
    return targets


def draft_values(p: Proposal) -> dict:
    targets = draft_targets(p)
    values = {"cc": list(targets.cc), "bcc": list(targets.bcc), "body": p.content}
    if p.action == MAIL_SEND:
        return {**values, "to": list(targets.to), "subject": p.title}
    return {**values, "recipient": targets.to[0]}


def _parse(data: bytes, *, receipt=False) -> EmailMessage:
    if (
        len(data) > MAX_HEADERS or not data.endswith((b"\n\n", b"\r\n\r\n"))
        or re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)", data)
    ):
        raise Problem("mail_error")
    # Gmail may supply decoded text and IMAP may carry UTF-8 headers. Leave
    # ASCII encoded words intact for the header registry and its defect checks.
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Problem("mail_error") from None
    msg = HeaderParser(policy=policy.default).parsestr(text)
    if msg.defects or msg.get_payload():
        raise Problem("mail_error")
    for name, value in msg.raw_items():
        limit = _RECEIPT_LIMITS.get(name.lower(), 2048) if receipt else 2048
        if len(value) > limit:
            raise Problem("mail_error")
    return msg


def _single(msg, key):
    values = msg.get_all(key, [])
    if len(values) > 1 or values and values[0].defects:
        raise Problem("mail_stale")
    return values[0] if values else None


def _id_header(msg, key):
    """Require literal message IDs even when the parser decodes encoded words."""
    header = _single(msg, key)
    if header is None:
        return ""
    raw = next(v for k, v in msg.raw_items() if k.lower() == key.lower())
    if raw.split() != str(header).split():
        raise Problem("mail_stale")
    return str(header)


# Match one wire mailbox at a time, keeping commas inside quoted names.
# The header registry supplies the decoded name and rejects syntax defects.
_RAW_ADDRESS = re.compile(
    r'(?:(?P<name>(?:[^"<>,]|"(?:[^"\\]|\\.)*")*)<(?P<angle>[^<>,]+)>'
    r'|(?P<bare>[^<>, \t]+))[ \t]*(?=,|\Z)'
)


def _addresses(msg, key):
    header = _single(msg, key)
    if header is None:
        return ()
    if (
        not header.addresses or any(g.display_name is not None for g in header.groups)
        or len(header.addresses) > 10
    ):
        raise Problem("mail_stale")
    raw = next(v for k, v in msg.raw_items() if k.lower() == key.lower())
    raw = re.sub(r"\r?\n(?=[ \t])", "", raw)
    values = []
    for item in header.addresses:
        raw = raw.lstrip(" \t")
        match = _RAW_ADDRESS.match(raw)
        if not match or (match["angle"] or match["bare"]).strip(" \t") != item.addr_spec:
            raise Problem("mail_stale")
        name = (match["name"] or "").strip(" \t")
        if "@" in name or "@" in item.display_name:
            # Only a literal quoted copy may repeat the address. Encoded
            # words can supply an ordinary name, never a hidden mailbox.
            if (
                name != f'"{item.display_name}"'
                or mailbox(item.display_name) != mailbox(item.addr_spec)
            ):
                raise Problem("mail_stale")
        values.append(item.addr_spec)
        raw = raw[match.end():]
        if raw.startswith(","):
            raw = raw[1:]
            if not raw:
                raise Problem("mail_stale")
    if raw:
        raise Problem("mail_stale")
    return _group(values)


@dataclass(frozen=True, repr=False)
class Message:
    location: str
    received: date
    unread: bool
    headers: bytes
    moment: datetime | None = None

    def hit(
        self, binding: str, query: Query | None = None, *, subject_preview=None, ref=None,
    ) -> MailHit | None:
        if ref is not None and self._ref(binding) != ref:
            raise Problem("mail_stale")
        msg = _parse(self.headers)
        senders = _addresses(msg, "From")
        if len(senders) != 1:
            raise Problem("mail_stale")
        sender = senders[0]
        title = str(_single(msg, "Subject") or "")
        if query is not None and not query.matches(sender, title, self.received, self.unread):
            return None
        if subject_preview is None:
            preview = "".join(c if c.isprintable() else " " for c in title[:200])
        else:
            preview = subject_preview(title)
        name = " ".join(_single(msg, "From").addresses[0].display_name.split())
        return MailHit(
            self._ref(binding), sender, preview, self.received, self.unread,
            # A repeated address is no name. The domain still tells who wrote.
            name if name and "@" not in name else sender.rpartition("@")[2],
            self.moment,
        )

    def _ref(self, binding):
        stamp = digest(f"{binding}:{self.location}:{self.headers.hex()}")
        return f"{self.location}/{stamp}"

    def reply(self, recipient: str, binding="", ref=None) -> tuple[str, str, str]:
        """Never expand a reply from the received envelope or message text."""
        if ref is not None and self._ref(binding) != ref:
            raise Problem("mail_stale")
        msg = _parse(self.headers)
        if _addresses(msg, "From") != (recipient,) or _addresses(msg, "Reply-To") not in (
            (), (recipient,),
        ):
            raise Problem("mail_stale")
        parent = _id_header(msg, "Message-ID")
        refs = (_id_header(msg, "References") or _id_header(msg, "In-Reply-To")).split()
        _check_thread(parent, refs)
        title = subject(str(_single(msg, "Subject") or ""))
        return title, parent, " ".join([self.location, *refs])

    def receipt(self, key: str, proposal: Proposal, targets: Recipients) -> bool:
        msg = _parse(self.headers, receipt=True)
        return (
            _id_header(msg, "Message-ID") == operation_id(key)
            and _addresses(msg, "From") == (proposal.source,)
            and _addresses(msg, "To") == targets.to
            and _addresses(msg, "Cc") == targets.cc
            and _addresses(msg, "Bcc") in ((), targets.bcc)
            and str(_single(msg, "Subject") or "") == proposal.title
            and _id_header(msg, "In-Reply-To") == proposal.resource
            and (
                "References" not in msg
                or _id_header(msg, "References").split() == _refs(proposal)
            )
        )


def _refs(p: Proposal) -> list[str]:
    return [*p.revision.split()[1:], p.resource] if p.resource else []


def operation_id(key: str) -> str:
    if not re.fullmatch("[0-9a-f]{32}", key):
        raise Problem("mail_error")
    return f"<secretary.{key}@secretary.invalid>"


def wire_message(key: str, p: Proposal, targets: Recipients) -> bytes:
    """Generate plain text only. Preserve the exact reviewed line endings."""
    msg = EmailMessage(policy=policy.SMTP)
    msg["Message-ID"] = operation_id(key)
    msg["Date"] = format_datetime(datetime.now(UTC))
    msg["From"] = p.source
    msg["To"] = ", ".join(targets.to)
    if targets.cc:
        msg["Cc"] = ", ".join(targets.cc)
    blind = targets.bcc if p.provider == "google" else ()
    if blind:
        msg["Bcc"] = ", ".join(blind)
    msg["Subject"] = p.title
    msg["MIME-Version"] = "1.0"
    msg["Content-Type"] = 'text/plain; charset="utf-8"'
    content = p.content.replace("\n", "\r\n").encode("utf-8")
    msg.set_payload(content)
    encoders.encode_base64(msg)
    raw = msg.as_bytes()
    refs = _refs(p)
    if refs:
        # Older email policies encode long unstructured tokens as RFC 2047
        # words. Emit only validated ASCII IDs and fold only between them.
        if len(refs) > _MAX_PRIOR_IDS + 1 or any(not re.fullmatch(_ID, item) for item in refs):
            raise Problem("mail_content")
        thread = f"In-Reply-To: {p.resource}\r\nReferences: " + "\r\n ".join(refs)
        raw = thread.encode("ascii") + b"\r\n" + raw
    if any(len(line) > 998 for line in raw.split(b"\r\n")):
        raise Problem("mail_content")
    # Verify the folded and encoded wire headers, including the Gmail envelope.
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    if (
        parsed.defects or _addresses(parsed, "From") != (p.source,)
        or _addresses(parsed, "To") != targets.to
        or _addresses(parsed, "Cc") != targets.cc
        or _addresses(parsed, "Bcc") != blind
        or str(_single(parsed, "Subject")) != p.title
        or _id_header(parsed, "Message-ID") != operation_id(key)
        or _id_header(parsed, "In-Reply-To") != p.resource
        or _id_header(parsed, "References").split() != refs
        or parsed.get_payload(decode=True) != content
    ):
        raise Problem("mail_content")
    return raw
