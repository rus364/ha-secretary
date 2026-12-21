"""Private approval contracts and the data saved in the entry's HA Store."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from typing import Any
from uuid import uuid4

from .settings import PROVIDERS, Settings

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
class Proposal:
    """The complete, immutable write. All identifiers must be non-secret."""

    account: str
    provider: str
    feature: str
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
        for key in ("attendees", "conflicts"):
            values[key] = tuple(values[key])
        return cls(**values)

    def same_write(self, other: Proposal) -> bool:
        """Changes in verification evidence alone cannot bypass reconciliation."""
        return replace(self, revision=other.revision, conflicts=other.conflicts) == other

    @property
    def calendar(self) -> str | None:
        return self.destination if self.feature == "calendars" else None

    def permitted(self, settings: Settings, proposer: str, owner: str) -> bool:
        profile = settings.accounts.get(self.account)
        return (
            profile is not None
            and profile.provider == self.provider
            and settings.can_propose(
                self.account, proposer, self.feature, calendar=self.calendar
            )
            and settings.can_read(
                self.account, owner, self.feature, calendar=self.calendar
            )
        )


class Outcome(Enum):
    """Only definitive evidence permits resolving an uncertain attempt."""

    APPLIED = "applied"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"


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


@dataclass(frozen=True)
class Decision:
    account: str
    provider: str
    feature: str
    calendar: str | None
    action: str
    status: str
    when: int


@dataclass
class Book:
    """One binding's queue. Button capabilities are deliberately process-local."""

    pending: dict[str, Request] = field(default_factory=dict)
    history: list[Decision] = field(default_factory=list)
    unresolved: dict[str, Proposal] = field(default_factory=dict)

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
        return book

    def disconnect(self) -> None:
        """Keep only lookup information for attempts that may have succeeded."""
        for request in self.pending.values():
            if request.uncertain:
                self.unresolved[request.id] = request.proposal
        self.pending.clear()
        self.history.clear()

    def dump(self) -> dict[str, Any]:
        return {
            "pending": [asdict(r) for r in self.pending.values()],
            "history": [asdict(d) for d in self.history],
            "unresolved": {key: asdict(p) for key, p in self.unresolved.items()},
        }

    def finish(self, request: Request, status: str, now: int) -> None:
        del self.pending[request.id]
        p = request.proposal
        self.history.insert(
            0,
            Decision(p.account, p.provider, p.feature, p.calendar, p.action, status, now),
        )
        del self.history[MAX_HISTORY:]
