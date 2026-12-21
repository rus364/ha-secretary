"""Private approval contracts and the data saved in the entry's HA Store."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from enum import Enum
import re
from typing import Any
from uuid import uuid4

from .planner import Problem, address
from .providers import digest
from .settings import PROVIDERS, Settings, _identifier

MAX_PENDING = 20
MAX_HISTORY = 20
LIFETIME = 24 * 60 * 60
SECTIONS = {
    "agenda": "calendars",
    "invitations": "calendars",
    "drafts": "mail",
    "mail": "mail",
    "tasks": "tasks",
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
    proofs: tuple[tuple[str, str, str, str], ...] = ()

    @property
    def contact_operations(self) -> set[str]:
        return {
            "directory_read" if source == "directory" else "contacts_read"
            for _, source, _, _ in self.proofs if source != "email"
        }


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
    meeting: Meeting | None = None

    def __post_init__(self) -> None:
        required = (
            self.account,
            self.action,
            self.source,
            self.destination,
            self.revision,
        )
        if (
            self.provider not in PROVIDERS
            or self.feature not in SECTIONS.values()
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
            details["previous_zones"] = tuple(details.get("previous_zones", ()))
            values["meeting"] = Meeting(**details)
        return cls(**values)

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
            candidate = replace(self, list_title=other.list_title)
        return replace(
            candidate,
            account=other.account,
            binding=other.binding,
            identity=other.identity,
            revision=other.revision,
            conflicts=other.conflicts,
        ) == other

    def valid_fields(self) -> bool:
        """Keep legacy records loadable without accepting mixed-feature writes."""
        if self.meeting is not None and type(self.meeting) is not Meeting:
            return False
        if self.feature != "tasks" and (self.list_title or self.scheduled or self.deadline):
            return False
        if self.feature != "calendars" and (
            self.attendees or self.start or self.end or self.time_zone or self.meeting is not None
        ):
            return False
        return True

    @property
    def calendar(self) -> str | None:
        return self.destination if self.feature == "calendars" else None

    def readable(self, settings: Settings, owner: str) -> bool:
        return self.matches(settings) and settings.can_read(
            self.account, owner, self.feature, calendar=self.calendar
        )

    def permitted(self, settings: Settings, proposer: str, owner: str) -> bool:
        if not self.valid_fields():
            return False
        if self.meeting:
            if not self.readable(settings, proposer):
                return False
            if self.meeting.contact_operations and not all(
                settings.can_read(self.account, user, "contacts") for user in (owner, proposer)
            ):
                return False
        return self.readable(settings, owner) and settings.can_propose(
            self.account, proposer, self.feature, calendar=self.calendar
        )


class Outcome(Enum):
    """Only definitive evidence permits resolving an uncertain attempt."""

    APPLIED = "applied"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"
    NOT_DISPATCHED = "not_dispatched"


@dataclass(frozen=True)
class Handler:
    """One trusted account/feature adapter. Only execute may perform a write."""

    refresh: Callable[[Proposal], Awaitable[Proposal | None]]
    execute: Callable[[str, Proposal], Awaitable[Outcome]]
    reconcile: Callable[[str, Proposal], Awaitable[Outcome]]
    browse: Callable[[str, str | None], Awaitable[str]] | None = None


@dataclass
class Request:
    proposer: str
    proposal: Proposal
    expires: int
    id: str = field(default_factory=lambda: uuid4().hex)
    uncertain: bool = False


@dataclass(frozen=True, kw_only=True)
class Decision(ProfileScope):
    calendar: str | None
    action: str
    status: str
    when: int
    meeting_key: str = ""


@dataclass
class Book:
    """One binding's queue. Button capabilities are deliberately process-local."""

    pending: dict[str, Request] = field(default_factory=dict)
    history: list[Decision] = field(default_factory=list)
    unresolved: dict[str, Proposal] = field(default_factory=dict)
    meeting_callers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, data: dict[str, Any]) -> Book:
        book = cls()
        for row in data["pending"]:
            request = Request(**{**row, "proposal": Proposal.load(row["proposal"])})
            book.pending[request.id] = request
        book.history = [Decision(**d) for d in data["history"][:MAX_HISTORY]]
        book.unresolved = {
            key: Proposal.load(p) for key, p in data.get("unresolved", {}).items()
        }
        book.meeting_callers = {
            key: value for key, value in data.get("meeting_callers", {}).items()
            if key in book.unresolved and book.unresolved[key].meeting
        }
        return book

    def prune(self, settings: Settings | None) -> bool:
        """Detach uncertain attempts and forget reviews outside this binding."""
        changed = False
        for key, request in list(self.pending.items()):
            if settings is not None and request.proposal.matches(settings):
                continue
            if request.uncertain:
                self.unresolved[key] = request.proposal
                if request.proposal.meeting:
                    self.meeting_callers[key] = digest(key + request.proposer)
            del self.pending[key]
            changed = True
        history = [
            d for d in self.history if settings is not None and d.matches(settings)
        ]
        if len(history) != len(self.history):
            self.history = history
            changed = True
        return changed

    def dump(self) -> dict[str, Any]:
        return {
            "pending": [asdict(r) for r in self.pending.values()],
            "history": [asdict(d) for d in self.history],
            "unresolved": {key: asdict(p) for key, p in self.unresolved.items()},
            **({"meeting_callers": dict(self.meeting_callers)} if self.meeting_callers else {}),
        }

    def finish(self, request: Request, status: str, now: int) -> None:
        del self.pending[request.id]
        p = request.proposal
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
                meeting_key=digest(request.id + request.proposer) if p.meeting else "",
            ),
        )
        del self.history[MAX_HISTORY:]
