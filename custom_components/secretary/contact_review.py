"""Private review snapshots for contact changes."""

from dataclasses import asdict, dataclass, replace
import json
import re

from .contact_fields import (
    MAX_ENTRIES, MULTIPLE, NAME_PARTS, SINGLE, ContactChange, ContactKey, ContactReceipt, ContactValue,
    entry_identity, entry_value, format_name, note_text, text,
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

    def retry_key(self, *, create=False):
        """Compare what a write submits. Provider selection slots are local to a revision."""
        if self.change is None:
            return None
        patch = asdict(self.change)
        for key in ENTRY_EDITS.values():
            action, field = key.split("_", 1)
            entries = [{
                "value": _spelling(field, entry.value), "types": entry.types,
                # The label selects an entry to remove. It is not written with a new one.
                **({"label": entry.label} if action == "remove" else {}),
            } for entry in getattr(self.change, key)]
            if create:
                # Repeated entries are sent once.
                unique = {}
                for entry in entries:
                    unique.setdefault(entry_identity(field, entry["value"]), entry)
                entries = list(unique.values())
            patch[key] = entries
        if create:
            patch.update({name: patch[name] or None for name in SINGLE})
            # An address book fills an omitted display name from these values.
            generated = format_name((patch["family_name"] or "", patch["given_name"] or "", "", "", "")) or next(
                filter(None, (
                    patch["organization"], patch["nickname"],
                    *(entry["value"] for field in MULTIPLE for entry in patch[f"add_{field}"]),
                )), None,
            )
            if patch["display_name"] == generated:
                patch["display_name"] = None
        return patch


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


def revise_contact(review, changes):
    patch = review.change
    values = {}
    for name, value in changes.items():
        if name in SINGLE:
            values[name] = value
            continue
        key = ENTRY_EDITS[name]
        action, field = key.split("_", 1)
        other = ("remove_" if action == "add" else "add_") + field
        identity = entry_identity(field, value)
        # Replacing an address can change only its spelling, so an addition cancels an exact removal.
        same = _spelling if action == "add" else entry_identity
        # The other half of a replacement in this revision stays, whatever the field order.
        cancelled = [entry for entry in getattr(patch, other) if same(field, entry.value) == same(field, value)]
        if cancelled:
            values[other] = tuple(
                entry for entry in values.get(other, getattr(patch, other)) if entry not in cancelled
            )
        else:
            entries = values.get(key, getattr(patch, key))
            if not any(entry_identity(field, entry.value) == identity for entry in entries):
                values[key] = (*entries, ContactValue(value))
    try:
        return replace(review, change=replace(patch, **values))
    except ValueError:
        raise Problem("too_long") from None
