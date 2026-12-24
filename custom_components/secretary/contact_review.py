"""Private review snapshots for contact changes."""

from dataclasses import asdict, dataclass, replace
import json
import re

from .contact_fields import (
    MAX_ENTRIES, MULTIPLE, NAME_PARTS, NAMES, SINGLE, ContactChange, ContactKey, ContactReceipt,
    ContactValue, entry_identity, entry_value, note_text, text,
)
from .planner import Problem
from .providers import digest

ACTIONS = ("create", "edit", "delete")
ENTRY_EDITS = {
    f"{verb}_{label}": f"{verb}_{field}"
    for field, label in (("emails", "email"), ("phones", "phone"))
    for verb in ("add", "remove")
}
EDIT_FIELDS = (*SINGLE, *ENTRY_EDITS)
DISPLAY_FIELDS = (*SINGLE, *MULTIPLE, *[part for part in NAME_PARTS if part not in SINGLE], "other")
DELETION_KINDS = frozenset((*DISPLAY_FIELDS, "address", "birthday", "website", "relation",
                            "event", "messenger", "group", "photo", "cover_photo", "sound", "logo", "key"))
ChangeValue = str | tuple[ContactValue, ...]
Values = tuple[tuple[str, ChangeValue], ...]
DeletionRows = tuple[tuple[str, str, str | None], ...]


def deletion_snapshot(details):
    """Keep a bounded set of complete rows, with addresses and numbers first."""
    first, others = {}, []
    for row in details:
        kind, _, value = row
        if kind in MULTIPLE and value and kind not in first and len(value) <= 512:
            first[kind] = row
        else:
            others.append(row)
    rows, omitted, budget = [], 0, 49152
    for kind, label, value in (*first.values(), *sorted(others, key=lambda row: row[0] not in MULTIPLE)):
        if value is not None:
            value = value.replace("\r\n", "\n")
        row = (kind, label, value)
        try:
            size = len(json.dumps(row, ensure_ascii=False).encode())
        except UnicodeError:
            row = (kind, "", None)
            size = len(json.dumps(row).encode())
        if size + 2 > budget or len(label) + len(value or "") > 4096:
            omitted += 1
            continue
        rows.append(row)
        budget -= size + 2
    return tuple(rows), omitted


def _entries(value):
    if not isinstance(value, (list, tuple)) or len(value) > MAX_ENTRIES:
        raise ValueError("Invalid contact entries")
    if any(not isinstance(row, dict) or not isinstance(row.get("types"), (tuple, list)) for row in value):
        raise ValueError("Invalid contact entries")
    return tuple(ContactValue(**{**row, "types": tuple(row["types"])}) for row in value)


def _values(rows):
    if not isinstance(rows, (tuple, list)) or len(rows) > len(DISPLAY_FIELDS):
        raise ValueError("Invalid contact fields")
    return tuple((key, _entries(value) if key in MULTIPLE else value) for key, value in rows)


@dataclass(frozen=True, repr=False)
class ContactReview:
    """The requested patch and the exact values visible on the owner's card."""

    change: ContactChange | None = None
    name: str = ""
    book: str = ""
    selected_name: str = ""
    before: Values = ()
    after: Values = ()
    incomplete: bool = False
    unchanged: bool = False
    receipt: ContactReceipt | None = None
    deletion: DeletionRows = ()
    deletion_omitted: int = 0

    def __post_init__(self):
        for value in (self.name, self.book, self.selected_name):
            text(value)
        if (
            self.change is not None and type(self.change) is not ContactChange
            or self.receipt is not None and type(self.receipt) is not ContactReceipt
            or type(self.incomplete) is not bool or type(self.unchanged) is not bool
            or type(self.deletion_omitted) is not int or self.deletion_omitted < 0
            or not isinstance(self.deletion, tuple)
            or self.change is not None and (self.deletion or self.deletion_omitted)
        ):
            raise ValueError("Invalid contact review")
        for values in (self.before, self.after):
            if (
                not isinstance(values, tuple) or len(values) > len(DISPLAY_FIELDS)
                or len(dict(values)) != len(values)
            ):
                raise ValueError("Invalid contact fields")
            for key, value in values:
                if key not in DISPLAY_FIELDS:
                    raise ValueError("Unknown contact field")
                if key in MULTIPLE:
                    if (
                        not isinstance(value, tuple) or len(value) > MAX_ENTRIES
                        or any(type(entry) is not ContactValue for entry in value)
                    ):
                        raise ValueError("Invalid contact entries")
                elif key in ("note", "other"):
                    note_text(value)
                else:
                    text(value)
        for kind, label, value in self.deletion:
            if (
                kind not in DELETION_KINDS or not isinstance(label, str)
                or value is not None and not isinstance(value, str)
            ):
                raise ValueError("Invalid contact deletion field")
        if len(json.dumps(asdict(self), ensure_ascii=False).encode()) > 65536:
            raise ValueError("Contact review exceeds storage limit")

    @classmethod
    def load(cls, row):
        try:
            if not isinstance(row, dict):
                raise ValueError("Invalid contact review")
            row = dict(row)
            if (change := row.get("change")) is not None:
                for key in change.keys() & ENTRY_EDITS.values():
                    change = {**change, key: _entries(change[key])}
                row["change"] = ContactChange(**change)
            for key in ("before", "after"):
                if key in row:
                    row[key] = _values(row[key])
            if "deletion" in row:
                row["deletion"] = tuple(tuple(value) for value in row["deletion"])
            if (receipt := row.get("receipt")) is not None:
                receipt = {**receipt, "key": ContactKey(**receipt["key"])}
                for key in ("fingerprint", "sent_fields"):
                    if key in receipt and not isinstance(receipt[key], str):
                        receipt[key] = tuple(tuple(pair) for pair in receipt[key])
                row["receipt"] = ContactReceipt(**receipt)
            return cls(**row)
        except (Problem, TypeError, KeyError, AttributeError):
            raise ValueError("Invalid contact review") from None

    def draft_key(self, *, slots):
        """Tell separate drafts apart. Selection slots are local to a provider revision."""
        if self.change is None:
            return None
        patch = asdict(self.change)
        for key in ENTRY_EDITS.values():
            _, field = key.split("_", 1)
            for entry in patch[key]:
                entry["value"] = _spelling(field, entry["value"])
                if not slots:
                    entry.pop("slot")
        return patch

    def retry_keys(self):
        """Describe the write by its request and its result. A match in either can be a repeated write."""
        patch = self.draft_key(slots=False)
        if patch is None:
            return [None]
        for key in ENTRY_EDITS.values():
            action, field = key.split("_", 1)
            if action == "remove":
                # A label or type only helps to select the entry.
                patch[key] = [entry_identity(field, entry["value"]) for entry in patch[key]]
        result = [
            (key, [asdict(entry) for entry in value] if key in MULTIPLE else value) for key, value in self.after
        ]
        return [patch, result] if result else [patch]


def _spelling(field, value):
    try:
        return entry_value(field, value)
    except Problem:
        # Removal can target a provider value that is not a simple address.
        return value


def _author_key(name, value):
    return digest(json.dumps((name, value), separators=(",", ":")))


def valid_author(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def authored_values(change, names=EDIT_FIELDS):
    """Only input strings can be exposed to a delegated requester."""
    if change is None:
        return
    for name in names:
        if name in SINGLE:
            value = getattr(change, name)
            if value is not None:
                yield name, value
        else:
            for entry in getattr(change, ENTRY_EDITS[name]):
                yield name, entry.value


def author_keys(change, names=EDIT_FIELDS):
    return {_author_key(name, value) for name, value in authored_values(change, names)}


def visible_values(change, known):
    values = {}
    for name, value in authored_values(change):
        if known is None or _author_key(name, value) in known:
            if name in SINGLE:
                values[name] = value
            else:
                values.setdefault(name, []).append(value)
    return values


def revise_contact(review, changes, *, create=False):
    patch = review.change
    values = {name: value for name, value in changes.items() if name in SINGLE}
    entries_by_field = {
        ENTRY_EDITS[name]: (value,) if isinstance(value, str) else value
        for name, value in changes.items() if name not in SINGLE
    }
    for key, entries in entries_by_field.items():
        action, field = key.split("_", 1)
        other = ("remove_" if action == "add" else "add_") + field
        for value in entries:
            _revise_entry(patch, values, entries_by_field, key, other, action, field, value)
    try:
        review = replace(review, change=replace(patch, **values))
    except ValueError:
        raise Problem("too_long") from None
    # Contacts are found by name, so a new one without a name could not be changed later.
    if create and not any(getattr(review.change, name) for name in NAMES):
        raise Problem("contact_name")
    return review


def _revise_entry(patch, values, updates, key, other, action, field, value):
    opposite = values.get(other, getattr(patch, other))
    identity = entry_identity(field, value)
    # Both halves of an explicit change in spelling stay, whatever the field order.
    replacement = any(
        entry_identity(field, half) == identity and _spelling(field, half) != _spelling(field, value)
        for half in updates.get(other, ())
    )
    if not replacement:
        same = _spelling if action == "add" else entry_identity
        remaining = tuple(entry for entry in opposite if same(field, entry.value) != same(field, value))
        if remaining != opposite:
            values[other] = remaining
            return
    entries = list(values.get(key, getattr(patch, key)))
    matches = [index for index, entry in enumerate(entries) if entry_identity(field, entry.value) == identity]
    if not matches:
        entries.append(ContactValue(value))
    elif action == "add":
        # The latest spelling replaces the earlier ones and keeps the type.
        entries[matches[0]] = replace(entries[matches[0]], value=value)
        for index in reversed(matches[1:]):
            del entries[index]
    values[key] = tuple(entries)
