"""Bounded private contact cards and changes shared by both providers."""

from dataclasses import dataclass, fields, replace
from itertools import groupby, pairwise
import json
import re
from typing import Literal
from unicodedata import category

from .planner import Problem, folded, literal_address
from .providers import digest

Editable = Literal["yes", "no", "unknown"]
SINGLE = (
    "given_name", "family_name", "display_name", "nickname", "organization", "job_title", "note",
)
MULTIPLE = ("emails", "phones")
MAX_ENTRIES = 100

# Positions in vCard N: family, given, additional, prefix, suffix.
NAMES = ("display_name", "given_name", "family_name", "nickname")
NAME_PARTS = ("family_name", "given_name", "middle_name", "honorific_prefix", "honorific_suffix")
_GIVEN_FIRST = (3, 1, 2, 0, 4)
_NAME_ORDERS = (_GIVEN_FIRST, (3, 0, 1, 2, 4), (3, 0, 2, 1, 4))
_ENTRY_TYPES = {"home": "home", "work": "work", "cell": "mobile", "mobile": "mobile", "fax": "fax"}


def format_name(parts, order=_GIVEN_FIRST):
    return " ".join(part for index in order if (part := parts[index].strip()))


def _token_kind(char):
    if char.isalnum() or char == "_" or category(char).startswith("M"):
        return "word"
    return "space" if char.isspace() else None


def _name_tokens(value):
    """Keep original offsets even when folding changes the text length."""
    start = 0
    for kind, chars in groupby(value, _token_kind):
        token = "".join(chars)
        if kind is None:
            for char in token:
                yield char, start
                start += 1
        else:
            yield token, start
            start += len(token)


def _name_spans(display, part):
    tokens = list(_name_tokens(display))
    keys = [folded(token) for token, _ in tokens]
    wanted = [folded(token) for token, _ in _name_tokens(part)]
    count = len(wanted)
    for index in range(len(tokens) - count + 1):
        if keys[index:index + count] != wanted:
            continue
        _, start = tokens[index]
        last, end = tokens[index + count - 1]
        end += len(last)
        if (start and _token_kind(display[start - 1]) == "word") or (
            end < len(display) and _token_kind(display[end]) == "word"
        ):
            continue
        yield start, end


def _name_span(display, part):
    spans = list(_name_spans(display, part))
    matches = [(start, end) for start, end in spans if display[start:end] == part] or spans
    return matches[0] if len(matches) == 1 else None


def update_display_name(display, parts, replacements):
    """Replace unambiguous name parts in the stored display text.

    A text stays as it is if the found words can belong to a part that does not change.
    """
    updated = tuple(replacements.get(index, part) for index, part in enumerate(parts))
    if not display:
        return format_name(updated) if None not in updated else display

    matches = {
        index: span for index in replacements
        if parts[index] and (span := _name_span(display, parts[index])) is not None
    }
    edits = sorted((*span, replacements[index]) for index, span in matches.items())
    if any(left[1] > right[0] for left, right in pairwise(edits)):
        return display
    if edits and any(
        start < kept_end and kept_start < end
        for index, part in enumerate(parts) if part and index not in replacements
        for word, _ in _name_tokens(part) if _token_kind(word[0]) == "word"
        for kept_start, kept_end in _name_spans(display, word)
        for start, end, _ in edits
    ):
        return display
    if None not in parts and any(parts[index] == "" for index in replacements):
        for order in _NAME_ORDERS:
            if display == format_name(parts, order):
                return format_name(tuple(
                    updated[index] if not part or index in matches else part
                    for index, part in enumerate(parts)
                ), order)

    pieces, cursor = [], 0
    for (start, end, value), (next_start, _, _) in pairwise([*edits, (len(display), 0, "")]):
        before = display[cursor:start]
        if not value:
            if end < next_start and display[end] == " ":
                end += 1
            elif before.endswith(" "):
                before = before[:-1]
        pieces.extend((before, value))
        cursor = end
    return "".join([*pieces, display[cursor:]])


def entry_fingerprint(entries):
    """Compare value and recognized types, retaining duplicate entries."""
    return sorted(
        (value, sorted({_ENTRY_TYPES[kind] for kind in map(str.lower, types) if kind in _ENTRY_TYPES}))
        for value, types in entries
    )


def field_fingerprints(values):
    """Hash each field separately, preserving list order and duplicates."""
    return tuple((key, digest(json.dumps(value, sort_keys=True))) for key, value in sorted(values.items()))


def text(value, limit=512, *, multiline=False):
    if not isinstance(value, str):
        raise Problem("invalid_contact")
    if multiline:
        value = value.replace("\r\n", "\n")
    printable = value.replace("\n", "") if multiline else value
    if len(value) > limit or (printable and not printable.isprintable()):
        raise Problem("invalid_contact")
    return value


def note_text(value):
    return text(value, 4096, multiline=True)


@dataclass(frozen=True, repr=False)
class ContactKey:
    binding: str
    resource: str


@dataclass(frozen=True, repr=False)
class ContactReceipt:
    """Private verification evidence and bounded digests of the sent managed fields."""

    key: ContactKey
    provider: str
    action: Literal["create", "update", "delete"]
    revision: str = ""
    fingerprint: str | tuple[tuple[str, str], ...] = ""
    source_id: str = ""
    sent_fields: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        text(self.key.binding, 128)
        text(self.key.resource, 2048)
        text(self.revision)
        text(self.source_id)
        if self.provider not in ("google", "yandex") or self.action not in ("create", "update", "delete"):
            raise ValueError("Invalid contact receipt")
        if isinstance(self.fingerprint, str):
            if self.fingerprint and not re.fullmatch("[0-9a-f]{64}", self.fingerprint):
                raise ValueError("Invalid contact fingerprint")
            proof = ()
        else:
            proof = self.fingerprint
        for pairs in (proof, self.sent_fields):
            if not isinstance(pairs, tuple) or len(pairs) > 32:
                raise ValueError("Invalid contact fingerprint")
            for key, value in pairs:
                if not re.fullmatch("[A-Za-z_.]{1,32}", key) or not re.fullmatch("[0-9a-f]{64}", value):
                    raise ValueError("Invalid contact fingerprint")


@dataclass(frozen=True, repr=False)
class ContactBook:
    key: ContactKey
    name: str
    editable: Editable


@dataclass(frozen=True, repr=False)
class ContactValue:
    value: str
    label: str = ""
    types: tuple[str, ...] = ()
    slot: int | None = None

    def __post_init__(self):
        if (
            not text(self.value) or not isinstance(self.types, tuple) or len(self.types) > 20
            or self.slot is not None and (type(self.slot) is not int or self.slot < 0)
        ):
            raise Problem("invalid_contact")
        text(self.label, 128)
        for kind in self.types:
            if not text(kind, 128):
                raise Problem("invalid_contact")


@dataclass(frozen=True, repr=False)
class ContactCard:
    key: ContactKey
    revision: str
    book: ContactBook
    editable: Editable
    given_name: str = ""
    family_name: str = ""
    nickname: str = ""
    organization: str = ""
    job_title: str = ""
    note: str = ""
    emails: tuple[ContactValue, ...] = ()
    phones: tuple[ContactValue, ...] = ()
    unreadable: frozenset[str] = frozenset()
    display_name: str = ""
    deletable: Editable = "no"


@dataclass(frozen=True, repr=False)
class ContactChange:
    """None keeps a single field. Empty text clears it or regenerates a display name."""

    given_name: str | None = None
    family_name: str | None = None
    nickname: str | None = None
    organization: str | None = None
    job_title: str | None = None
    note: str | None = None
    add_emails: tuple[ContactValue, ...] = ()
    remove_emails: tuple[ContactValue, ...] = ()
    add_phones: tuple[ContactValue, ...] = ()
    remove_phones: tuple[ContactValue, ...] = ()
    display_name: str | None = None

    def __post_init__(self):
        if all(getattr(self, item.name) is None or getattr(self, item.name) == ()
               for item in fields(self)):
            raise Problem("invalid_contact")
        for field in SINGLE:
            if (value := getattr(self, field)) is not None:
                if field == "note":
                    object.__setattr__(self, field, note_text(value))
                else:
                    text(value)
        for field in MULTIPLE:
            for action in ("add", "remove"):
                entries = getattr(self, f"{action}_{field}")
                if (
                    not isinstance(entries, tuple) or len(entries) > MAX_ENTRIES
                    or any(not isinstance(entry, ContactValue) for entry in entries)
                ):
                    raise Problem("invalid_contact")
            for entry in getattr(self, f"add_{field}"):
                if entry.label or entry.slot is not None or len(entry.types) > 1 or any(
                    not re.fullmatch(r"[A-Za-z0-9-]{1,40}", kind) for kind in entry.types
                ):
                    raise Problem("invalid_contact")
                if field == "emails":
                    literal_address(entry.value)
                elif not entry.value.strip():
                    raise Problem("invalid_contact")

    def singles(self):
        return {key: getattr(self, key) for key in SINGLE if getattr(self, key) is not None}

    def changes_entries(self, field):
        return bool(getattr(self, f"add_{field}") or getattr(self, f"remove_{field}"))

    def entries(self, field, existing):
        """Keep original entries in order and append only genuinely new values."""
        kept = list(existing)
        for entry in getattr(self, f"remove_{field}"):
            if entry not in kept:
                raise Problem("stale_contact")
            kept.remove(entry)
        seen = {entry_identity(field, entry.value) for entry in kept}
        for entry in getattr(self, f"add_{field}"):
            value = entry_value(field, entry.value)
            identity = entry_identity(field, value)
            if identity not in seen:
                seen.add(identity)
                kept.append(ContactValue(value, types=entry.types))
        if len(kept) > MAX_ENTRIES:
            raise Problem("invalid_contact")
        return kept

    def on_card(self, card, *, same_revision=False):
        """Resolve removal intent against a fresh card without trusting stale slots."""
        patch = self.singles()
        touched = set(patch)
        for field in MULTIPLE:
            if not self.changes_entries(field):
                continue
            touched.add(field)
            existing = list(getattr(card, field)) if card else []
            removed = []
            for entry in getattr(self, f"remove_{field}"):
                choices = [
                    item for item in existing
                    if entry_identity(field, item.value) == entry_identity(field, entry.value)
                ]
                if not choices:
                    continue
                if entry.slot is not None or entry.types or entry.label:
                    choices = [
                        item for item in choices if
                        replace(item, slot=None) == replace(entry, slot=None)
                    ]
                if same_revision and entry.slot is not None and entry in choices:
                    choices = [entry]
                if len(choices) != 1:
                    raise Problem("stale_contact")
                removed.append(choices[0])
                existing.remove(choices[0])
            patch[f"remove_{field}"] = tuple(removed)
            patch[f"add_{field}"] = getattr(self, f"add_{field}")
        if card and touched & card.unreadable:
            raise Problem("contact_card_format")
        if any(value != () for value in patch.values()):
            return ContactChange(**patch)
        return None


def entry_value(field, value):
    """Return the spelling used to write a new entry."""
    return literal_address(value) if field == "emails" else value


def entry_identity(field, value):
    """Match entry values without changing their stored spelling."""
    return value.casefold() if field == "emails" else value.removeprefix("tel:")
