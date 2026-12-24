"""Bounded private contact cards and changes shared by both providers."""

from dataclasses import dataclass, fields
from itertools import product
import re
from typing import Literal

from .planner import Problem, folded, literal_address

Editable = Literal["yes", "no", "unknown"]
SINGLE = (
    "given_name", "family_name", "display_name", "nickname", "organization", "job_title", "note",
)
MULTIPLE = ("emails", "phones")
MAX_ENTRIES = 100

# Positions in vCard N: family, given, additional, prefix, suffix.
GIVEN_FIRST = (3, 1, 2, 0, 4)
_NAME_ORDERS = (GIVEN_FIRST, (3, 0, 1, 2, 4), (3, 0, 2, 1, 4))
_ENTRY_TYPES = {"home": "home", "work": "work", "cell": "mobile", "mobile": "mobile", "fax": "fax"}


def format_name(parts, order=GIVEN_FIRST):
    return " ".join(part for index in order if (part := parts[index].strip()))


def derived_name_order(value, parts):
    """Find the order and optional components used by a generated display name."""
    wanted = folded(value)
    if not wanted:
        return None
    for order in _NAME_ORDERS:
        for include in product((True, False), repeat=3):
            omitted = {index for index, keep in zip((2, 3, 4), include, strict=True) if not keep}
            candidate = tuple(index for index in order if index not in omitted)
            if folded(format_name(parts, candidate)) == wanted:
                return candidate
    return None


def entry_fingerprint(entries):
    """Compare value and recognized types, retaining duplicate entries."""
    return sorted(
        (value, sorted({_ENTRY_TYPES[kind] for kind in map(str.lower, types) if kind in _ENTRY_TYPES}))
        for value, types in entries
    )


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
        if not text(self.value) or not isinstance(self.types, tuple) or len(self.types) > 20:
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
        seen = {_comparison(field, entry.value) for entry in kept}
        for entry in getattr(self, f"add_{field}"):
            value = literal_address(entry.value) if field == "emails" else entry.value
            identity = _comparison(field, value)
            if identity not in seen:
                seen.add(identity)
                kept.append(ContactValue(value, types=entry.types))
        if len(kept) > MAX_ENTRIES:
            raise Problem("invalid_contact")
        return kept


def _comparison(field, value):
    return value.casefold() if field == "emails" else value.removeprefix("tel:")
