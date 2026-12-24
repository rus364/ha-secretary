"""Private approval contracts and the data saved in the entry's HA Store."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
import json
import re
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from . import task_data
from .contact_review import ACTIONS as CONTACT_ACTIONS, ContactReview, valid_author
from .mail_model import (
    MAIL_REPLY,
    MAIL_SEND,
    Recipients,
    draft_targets,
    envelope_match,
    mailbox,
    normalize_newlines,
)
from .meeting_api import ACTIONS as MEETING_ACTIONS
from .planner import Problem, address
from .providers import digest
from .settings import PROVIDERS, Settings, _identifier

if TYPE_CHECKING:
    from .contact_data import ContactResult
    from .telegram_ui import Listing

MAX_PENDING = 20
MAX_HISTORY = 20
LIFETIME = 24 * 60 * 60
BUILTIN_ACTIONS = {
    "calendars": MEETING_ACTIONS,
    "mail": (MAIL_SEND, MAIL_REPLY),
    "tasks": ("create", "edit", "complete", "delete"),
    "contacts": CONTACT_ACTIONS,
}
SECTIONS = {
    "agenda": "calendars",
    "invitations": "calendars",
    "drafts": "mail",
    "mail": "mail",
    "tasks": "tasks",
}
FEATURES = frozenset((*SECTIONS.values(), "contacts"))

# Fields of a proposal that hold the current values of an edited task.
PREVIOUS = ("previous_title", "previous_scheduled", "previous_deadline", "previous_content")
TASK_REQUESTER_FIELDS = {"title": "title", "notes": "content"}
_REQUESTER_FIELDS = {
    "requester_mail_fields": ("to", "cc", "bcc", "subject", "body", "recipient"),
    "requester_task_fields": TASK_REQUESTER_FIELDS,
}


def _stored_fields(items):
    """Keep fields introduced for contacts out of older review shapes."""
    return {
        name: value for name, value in items
        if (name not in _REQUESTER_FIELDS or value is not None)
        and (name != "requester_contact_fields" or value)
        and (name != "contact" or value is not None)
    }


@dataclass(frozen=True, kw_only=True)
class ProfileScope:
    """Unbound legacy records can block a retry but never grant access."""

    account: str
    provider: str
    feature: str
    binding: str = ""
    identity: str = ""

    def matches(self, settings: Settings) -> bool:
        profile = settings.accounts.get(self.account)
        return profile is not None and profile.connection == (
            self.provider, self.binding, self.identity
        )


def _time_key(value: str) -> str | tuple[datetime, str]:
    """Compare offset times as instants and naive times only as wall times."""
    match = re.fullmatch(
        r"\d{4}-?\d\d-?\d\d[Tt ]\d\d:?\d\d(?::?\d\d(?:[.,](\d+))?)?"
        r"(?:[Zz]|[+-]\d\d(?::?[0-5]\d)?)?",
        value,
    )
    if not match:
        return value  # Keep dates, empty fields and legacy text distinct.
    try:
        stamp = datetime.fromisoformat(value.replace("z", "Z"))
    except ValueError:
        return value
    # fromisoformat truncates fractions beyond microseconds.
    return stamp, (match[1] or "")[6:].rstrip("0")


def _time_digest_key(value: str) -> str:
    """Serialize the same instants, wall times and raw values compared by _time_key."""
    key = _time_key(value)
    if isinstance(key, str):
        return f"raw:{key}"
    stamp, extra = key
    if stamp.tzinfo is not None:
        return f"utc:{stamp.astimezone(timezone.utc).isoformat()}|{extra}"
    return f"naive:{stamp.isoformat()}|{extra}"


@dataclass(frozen=True, kw_only=True)
class Meeting:
    """Calendar-only review details. Lookup proofs never select a write target."""

    scope: str
    original: str
    notification: str
    organizer: str
    responding_as: str = ""
    previous_start: str = ""
    previous_end: str = ""
    previous_zones: tuple[str, ...] = ()
    proofs: tuple[tuple[str, str, str, str] | tuple[str, str, str, str, str], ...] = ()
    unchecked: tuple[str, ...] = ()  # The provider hides these guests' availability.
    calendar_name: str = ""  # Only for the reader. The destination is the exact ID.
    # Email, account, binding and source for calendar selection on reset.
    contact_candidates: tuple[tuple[str, str, str, str], ...] = ()

    def contact_proof_accounts(self, default_account: str) -> dict[str, set[str]]:
        required: dict[str, set[str]] = {}
        for _, source, _, _, *provenance in self.proofs:
            if source != "email":
                account = provenance[0] if provenance else default_account
                operation = "directory_read" if source == "directory" else "contacts_read"
                required.setdefault(account, set()).add(operation)
        return required

    def guest_books_readable(self, settings: Settings, account: str, *users: str) -> bool:
        return all(
            settings.can_read(book, user, "contacts")
            for book in self.contact_proof_accounts(account)
            for user in users
        )


@dataclass(frozen=True, kw_only=True)
class Proposal(ProfileScope):
    """The complete, immutable write. All identifiers must be non-secret."""

    action: str
    source: str
    destination: str
    content: str
    revision: str
    conflicts: tuple[str, ...]
    title: str = ""
    resource: str = ""
    attendees: tuple[str, ...] = ()
    start: str = ""
    end: str = ""
    time_zone: str = ""
    list_title: str = ""
    scheduled: str = ""
    deadline: str = ""
    # What an edited task has until then. None for a field that stays the same.
    previous_title: str | None = None
    previous_scheduled: str | None = None
    previous_deadline: str | None = None
    previous_content: str | None = None
    meeting: Meeting | None = None
    contact: ContactReview | None = field(default=None, repr=False)
    builtin: bool | None = False  # None only for legacy tasks with unknown ownership.

    def __post_init__(self) -> None:
        required = (
            self.account,
            self.action,
            self.source,
            self.destination,
            self.revision,
        )
        if (
            (
                type(self.builtin) is not bool
                and not (self.feature == "tasks" and self.builtin is None)
            )
            or self.provider not in PROVIDERS
            or self.feature not in FEATURES
            or any(not isinstance(s, str) or not s.strip() for s in required)
            or any(
                not isinstance(s, str)
                for s in (
                    self.content,
                    self.title,
                    self.resource,
                    self.start,
                    self.end,
                    self.time_zone,
                    self.list_title,
                    self.scheduled,
                    self.deadline,
                )
            )
            or any(
                s is not None and not isinstance(s, str)
                for s in (getattr(self, name) for name in PREVIOUS)
            )
            or any(
                not isinstance(items, tuple)
                or any(not isinstance(s, str) or not s.strip() for s in items)
                for items in (self.attendees, self.conflicts)
            )
            or (
                self.feature == "calendars"
                and not (self.start.strip() and self.end.strip())
            )
            or ((self.start or self.end) and not self.time_zone.strip())
        ):
            raise ValueError("Incomplete proposal")

    @classmethod
    def load(cls, row: dict[str, Any]) -> Proposal:
        values = dict(row)
        for key in ("binding", "identity"):
            if not _identifier(values.get(key)):
                values[key] = ""
        for key in ("attendees", "conflicts"):
            values[key] = tuple(values[key])
        if values.get("meeting") is not None:
            details = dict(values["meeting"])
            details["proofs"] = tuple(tuple(row) for row in details["proofs"])
            details["contact_candidates"] = tuple(tuple(row) for row in details.get("contact_candidates", ()))
            for key in ("previous_zones", "unchecked"):
                details[key] = tuple(details.get(key, ()))
            values["meeting"] = Meeting(**details)
            if values["feature"] == "calendars":
                values.setdefault("builtin", True)
        if values.get("contact") is not None:
            values["contact"] = ContactReview.load(values["contact"])
        proposal = cls(**values)
        # Pre-marker mail was always custom. Task shape can rule out the old
        # built-in, but a custom handler could produce any matching snapshot.
        if (
            "builtin" not in values and proposal.action != "delete"
            and proposal._possible_builtin_task()
        ):
            return replace(proposal, builtin=None)
        return proposal

    def dump(self) -> dict[str, Any]:
        """Use the same field layout for the Store and provider receipts."""
        return asdict(self, dict_factory=_stored_fields)

    def _possible_builtin_task(self) -> bool:
        if (
            self.feature != "tasks" or self.action not in BUILTIN_ACTIONS["tasks"]
            or self.conflicts or not self.fields_match_feature()
        ):
            return False
        if self.source == "local":
            if self.binding and self.destination != task_data.local_list_id(self.binding):
                return False
        elif self.source != "google" or self.provider != "google":
            return False
        try:
            task_data.validate_fields(self.title, self.content, self.scheduled, self.deadline)
            task_data.identifier(self.destination)
            if self.action == "create":
                return not self.resource and self.revision == "new"
            task_data.identifier(self.resource)
            task_data.etag(self.revision)
        except Problem:
            return False
        return True

    def _foreign_fields(self):
        if self.feature != "calendars":
            yield from ("attendees", "start", "end", "time_zone", "meeting")
        if self.feature != "tasks":
            yield from ("list_title", "scheduled", "deadline", *PREVIOUS)
        if self.feature != "contacts":
            yield "contact"

    def fields_match_feature(self) -> bool:
        """Keep legacy snapshots loadable without authorizing mixed fields."""
        if self.meeting is not None and type(self.meeting) is not Meeting:
            return False
        if self.contact is not None and type(self.contact) is not ContactReview:
            return False
        return not any(getattr(self, name) for name in self._foreign_fields())

    def dispatchable(self) -> bool:
        """Validate the stored fields for the adapter that owns the proposal."""
        return self.builtin is not None and self._valid_snapshot()

    def _valid_snapshot(self) -> bool:
        if not self.fields_match_feature():
            return False
        if self.feature == "calendars":
            if self.builtin != (self.meeting is not None):
                return False
            if self.meeting is None:
                return True
            return self.action in MEETING_ACTIONS and all(
                isinstance(row, tuple) and len(row) == 4
                and all(isinstance(value, str) for value in row)
                and row[0] in self.attendees and _identifier(row[1]) and _identifier(row[2])
                and row[3] in ("contacts", "directory")
                for row in self.meeting.contact_candidates
            ) and all(
                isinstance(proof, tuple) and len(proof) in (4, 5)
                and all(isinstance(value, str) for value in proof)
                and proof[1] in ("email", "contacts", "directory")
                and (len(proof) == 4 or (
                    proof[1] != "email" and _identifier(proof[4]) and proof[4] != self.account
                ))
                for proof in self.meeting.proofs
            )
        if self.feature == "mail" and self.builtin:
            try:
                draft_targets(self)
            except Problem:
                return False
        if self.feature == "contacts":
            contact = self.contact
            return (
                self.builtin is True and contact is not None and self.action in CONTACT_ACTIONS
                and self.source == self.provider and not (self.title or self.content or self.conflicts)
                and len(self.destination) <= 2048 and self.destination.isprintable()
                and len(self.resource) <= 2048 and (not self.resource or self.resource.isprintable())
                and len(self.revision) <= 512 and self.revision.isprintable()
                and bool(self.resource) == (self.action != "create")
                and (self.action != "create" or self.revision == "new")
                and (contact.change is None) == (self.action == "delete")
                and (self.action != "create" or not (
                    contact.change.remove_emails or contact.change.remove_phones
                ))
            )
        return True

    def blocks_retry(self, other: Proposal, *, uncertain: bool = True) -> bool:
        """Block possible duplicates without treating them as interchangeable."""
        if not uncertain and not self._same_contact_draft(other):
            return False
        match = self.retry_match(other, uncertain=uncertain)
        if (
            match is None and not uncertain and self.feature == "mail"
            and not self.builtin and not other.builtin
        ):
            # Separate custom reviews can coexist. Once one is attempted, its
            # opaque keys cannot rule out a retry or authorize deleting another.
            return (
                self.action == other.action and self.resource == other.resource
                and envelope_match(self, other, compare_opaque=True) is not False
            )
        return match is not False

    def confirmed_digests(self) -> frozenset[str]:
        """Non-reversible duplicate keys for confirmed private writes."""
        if not self.identity or self.builtin is None or not self.dispatchable():
            return frozenset()
        operation = [self.provider, self.identity, self.builtin, self.action]
        write = [*operation, self.source, self.destination, self.resource, self.title, self.content]
        payloads = []
        if self.feature == "calendars":
            payloads.append([
                "v1", "calendars", *write, self.time_zone,
                _time_digest_key(self.start), _time_digest_key(self.end),
                sorted(self._attendee_key()),
            ])
        elif self.feature == "tasks":
            payloads.append(["v1", "tasks", *write, self.scheduled, self.deadline])
        elif self.contact:
            payloads.extend(["v1", "contacts", *write, key] for key in self.contact.retry_keys())
        elif self.feature == "mail":
            revision = self.revision if self.builtin else ""
            payloads.append(["v1", "mail:exact", *write, revision])
            try:
                sender = mailbox(self.source)
                recipients = Recipients.retry_key(self.destination)
            except Problem:
                pass  # Opaque custom envelopes prove only an exact write.
            else:
                payloads.append([
                    "v1", "mail:proven", *operation, sender, recipients,
                    self.resource, self.title, normalize_newlines(self.content), revision,
                ])
        return frozenset(digest(json.dumps(payload, separators=(",", ":"))) for payload in payloads)

    def _same_contact_draft(self, other: Proposal) -> bool:
        """Contact drafts that wait for a decision stay separate unless they ask for the same change."""
        if not self.contact or not other.contact:
            return True
        if self.action == other.action == "create" and self.contact.after and other.contact.after:
            # The card shows the whole new contact, including generated names.
            return self.contact.after == other.contact.after
        slots = self.revision == other.revision
        return self.contact.draft_key(slots=slots) == other.contact.draft_key(slots=slots)

    def retry_match(self, other: Proposal, *, uncertain: bool) -> bool | None:
        """Only True proves a retry. None blocks while submission is uncertain."""
        if self.feature != other.feature:
            return False
        changes = {}
        if uncertain and not self.fields_match_feature():
            # The incoming proposal has already passed fields_match_feature.
            changes.update({name: getattr(other, name) for name in self._foreign_fields()})
        match = True
        if self.builtin != other.builtin:
            changes["builtin"] = other.builtin
            match = None
        if self.feature == "mail":
            if normalize_newlines(self.content) != normalize_newlines(other.content):
                return False
            envelope = envelope_match(self, other)
            if envelope is False:
                return False
            if envelope is None:
                match = None
            changes.update(
                source=other.source, destination=other.destination, content=other.content
            )
            # Only two built-in drafts give action and resource a shared meaning
            # (new message vs reply to a particular parent). Custom IDs are opaque.
            if self.action != other.action or self.resource != other.resource:
                if (
                    self.builtin and other.builtin
                    and self.dispatchable() and other.dispatchable()
                ):
                    return False
                match = None
                changes.update(action=other.action, resource=other.resource)
            # Built-in reply revisions include the provider locator and References.
            if self.builtin and other.builtin and self.revision != other.revision:
                match = None
        if (
            not self.identity or not other.identity
            or not self.dispatchable() or not other.dispatchable()
        ):
            match = None
        if not self._same_contact_draft(other):
            match = None
        candidate = replace(self, **changes) if changes else self
        return match if candidate._compatible_write(other) else False

    def _attendee_key(self) -> set[str]:
        """Compare attendee sets only for calendar retries."""
        attendees = set()
        for value in self.attendees:
            try:
                attendees.add(address(value))
            except Problem:
                attendees.add(value)  # Keep opaque identifiers verbatim.
        return attendees

    def same_write(self, other: Proposal) -> bool:
        """Require identity proof before reusing a review or looking up a receipt."""
        return (
            bool(self.identity and other.identity)
            and self.builtin is not None
            and (self.feature != "mail" or not self.builtin or self.revision == other.revision)
            and self._compatible_write(other)
        )

    def _compatible_write(self, other: Proposal) -> bool:
        """A new local name, connection or revision cannot undo a provider write."""
        # An older attempt with no identity proof must still block a possible retry.
        if self.identity and other.identity and self.identity != other.identity:
            return False
        if self.feature != other.feature:
            return False
        candidate = self
        if self.feature == "calendars":
            if (
                _time_key(self.start) != _time_key(other.start)
                or _time_key(self.end) != _time_key(other.end)
                or self._attendee_key() != other._attendee_key()
            ):
                return False
            candidate = replace(
                self, start=other.start, end=other.end, attendees=other.attendees,
                # The resource already includes the exact occurrence. A different
                # contact lookup or earlier event snapshot cannot permit a resend.
                meeting=other.meeting,
            )
        elif self.feature == "tasks":
            candidate = replace(
                self, list_title=other.list_title,
                **{name: getattr(other, name) for name in PREVIOUS},
            )
        elif self.feature == "contacts":
            if self.contact is None or other.contact is None:
                return False
            keys = other.contact.retry_keys()
            if not any(key in keys for key in self.contact.retry_keys()):
                return False
            candidate = replace(self, contact=other.contact)
        return replace(
            candidate,
            account=other.account,
            binding=other.binding,
            identity=other.identity,
            revision=other.revision,
            conflicts=other.conflicts,
        ) == other

    @property
    def calendar(self) -> str | None:
        return self.destination if self.feature == "calendars" else None

    def readable(self, settings: Settings, owner: str) -> bool:
        return (
            self._valid_snapshot()
            and self.matches(settings)
            and settings.can_read(
                self.account, owner, self.feature, calendar=self.calendar
            )
        )

    def permitted(self, settings: Settings, proposer: str, owner: str) -> bool:
        if settings.owner_for(self.account) != owner:
            return False
        if self.meeting is not None:
            if not self.readable(settings, proposer):
                return False
            if not self.meeting.guest_books_readable(settings, self.account, proposer, owner):
                return False
        if self.contact is not None and not self.readable(settings, proposer):
            return False
        return (
            self.builtin is not None
            and self.readable(settings, owner)
            and settings.can_propose(
                self.account, proposer, self.feature, calendar=self.calendar
            )
        )


class Outcome(Enum):
    """Only definitive evidence permits resolving an uncertain attempt."""

    APPLIED = "applied"
    NOT_APPLIED = "not_applied"  # Reconciliation only
    NOT_SUBMITTED = "not_submitted"  # Execution stopped before any possible write
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Handler:
    """One trusted account/feature adapter. Only execute may perform a write."""

    refresh: Callable[[Proposal], Awaitable[Proposal | None]]
    execute: Callable[[str, Proposal], Awaitable[Outcome | ContactResult]]
    reconcile: Callable[[str, Proposal], Awaitable[Outcome | ContactResult]]
    browse: Callable[[str, str | None], Awaitable[str | Listing]] | None = None
    calendar_names: Callable[[], Mapping[str, str]] | None = None
    refresh_calendar_names: Callable[[], Awaitable[None]] | None = None


@dataclass(frozen=True, eq=False)
class Registration:
    """A new registration invalidates old buttons even for a reused handler."""

    handler: Handler
    builtin: bool = False


def status_key(request_id: str) -> str:
    """An opaque Assist selection, distinct from the Telegram VIEW identifier."""
    return digest("assist:" + request_id)[:32]


def decision_key(proposer: str, selection: str) -> str:
    """Check a presented selection together with its authenticated requester."""
    return digest(f"decision:{selection}:{proposer}")


@dataclass
class Request:
    proposer: str
    proposal: Proposal
    expires: int
    id: str = field(default_factory=lambda: uuid4().hex)
    uncertain: bool = False
    # Older drafts have no proof of which fields the requester wrote.
    requester_mail_fields: tuple[str, ...] | None = None
    requester_task_fields: tuple[str, ...] | None = None
    requester_contact_fields: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class Decision(ProfileScope):
    calendar: str | None
    action: str
    status: str
    when: int
    # Keep the Store v1 shape readable on rollback. A prefix records the task
    # source for access checks or identifies a solo calendar creation.
    meeting_key: str = ""

    @property
    def caller_key(self) -> str:
        return self.meeting_key.rpartition(":")[2]

    @property
    def task_source(self) -> str:
        return self.meeting_key.rpartition(":")[0]

    @property
    def calendar_solo(self) -> bool:
        return self.feature == "calendars" and self.meeting_key.rpartition(":")[0] == "solo"


@dataclass
class Book:
    """Service queue. Button capabilities are deliberately process-local."""

    pending: dict[str, Request] = field(default_factory=dict)
    history: list[Decision] = field(default_factory=list)
    unresolved: dict[str, Proposal] = field(default_factory=dict)
    meeting_callers: dict[str, str] = field(default_factory=dict)
    # Confirmed private writes block duplicates without occupying queue slots.
    blocked: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def is_blocked(self, proposal: Proposal) -> bool:
        digests = proposal.confirmed_digests()
        return bool(digests) and any(
            not digests.isdisjoint(saved) for saved in self.blocked.values()
        )

    @classmethod
    def load(cls, data: dict[str, Any]) -> Book:
        book = cls()
        for row in data["pending"]:
            saved = {**row, "proposal": Proposal.load(row["proposal"])}
            for key, allowed in _REQUESTER_FIELDS.items():
                fields = row.get(key)
                if fields is not None:
                    if not isinstance(fields, (tuple, list)) or not all(
                        isinstance(name, str) and name in allowed for name in fields
                    ):
                        raise ValueError("Invalid draft field authorship")
                    saved[key] = tuple(fields)
            known = saved.pop("requester_contact_fields", ())
            if not isinstance(known, (tuple, list)) or len(known) > 407 or not all(map(valid_author, known)):
                raise ValueError("Invalid contact field authorship")
            saved["requester_contact_fields"] = tuple(known)
            request = Request(**saved)
            book.pending[request.id] = request
        book.history = [Decision(**d) for d in data["history"][:MAX_HISTORY]]
        book.unresolved = {
            key: Proposal.load(p) for key, p in data.get("unresolved", {}).items()
        }
        blocked = data.get("blocked", {})
        if not isinstance(blocked, dict):
            raise ValueError("Invalid private confirmation index")
        for key, digests in blocked.items():
            if (
                not isinstance(key, str) or not key
                or not isinstance(digests, list) or not digests
                or not all(
                    isinstance(item, str) and re.fullmatch("[0-9a-f]{64}", item)
                    for item in digests
                )
            ):
                raise ValueError("Invalid private confirmation")
            book.blocked[key] = tuple(digests)
        book.meeting_callers = {
            key: value for key, value in data.get("meeting_callers", {}).items()
            if key in book.unresolved
        }
        return book

    def prune(self, settings: Settings, retained: set[str]) -> bool:
        """Keep visible records only for unchanged owner channels and connections."""
        changed = False
        for key, request in list(self.pending.items()):
            if request.proposal.account in retained and request.proposal.matches(settings):
                continue
            if request.uncertain:
                self.unresolved[key] = request.proposal
                # Older detached records without a caller cannot disclose an outcome.
                self.meeting_callers[key] = digest(key + request.proposer)
            del self.pending[key]
            changed = True
        history = [
            d for d in self.history if d.account in retained and d.matches(settings)
        ]
        if len(history) != len(self.history):
            self.history = history
            changed = True
        return changed

    def dump(self) -> dict[str, Any]:
        return {
            "pending": [asdict(r, dict_factory=_stored_fields) for r in self.pending.values()],
            "history": [asdict(d) for d in self.history],
            "unresolved": {key: p.dump() for key, p in self.unresolved.items()},
            **(
                {"blocked": {key: list(digests) for key, digests in self.blocked.items()}}
                if self.blocked else {}
            ),
            **({"meeting_callers": dict(self.meeting_callers)} if self.meeting_callers else {}),
        }

    def finish(self, request: Request, status: str, now: int) -> None:
        del self.pending[request.id]
        p = request.proposal
        key = decision_key(request.proposer, status_key(request.id)) if p.builtin else ""
        if key and p.feature == "tasks":
            key = f"{p.source}:{key}"
        elif key and p.feature == "calendars" and p.action == "create" and not p.attendees:
            key = f"solo:{key}"
        self.history.insert(
            0,
            Decision(
                account=p.account,
                provider=p.provider,
                binding=p.binding,
                identity=p.identity,
                feature=p.feature,
                calendar=p.calendar,
                action=p.action,
                status=status,
                when=now,
                meeting_key=key,
            ),
        )
        del self.history[MAX_HISTORY:]
