"""Serialize private reviews and keep every external write behind a single gate."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
import secrets
import time
from typing import TYPE_CHECKING

from . import accounts
from .approvals import (
    LIFETIME,
    MAX_PENDING,
    SECTIONS,
    Book,
    Handler,
    Outcome,
    Proposal,
    Request,
)
from .planner import Problem
from .providers import digest
from .telegram_ui import COMMAND, DECIDE, PAGE, PREFIX, VIEW

if TYPE_CHECKING:
    from homeassistant.core import Event

    from .telegram import Telegram


def _now() -> int:
    return int(time.time())


@dataclass(frozen=True)
class Refreshed:
    """Only reusable within the queue operation that verified this proposal."""

    proposal: Proposal
    handler: Handler
    unchanged: Callable[[], bool] | None

    def verifies(self, proposal: Proposal, handler: Handler | None) -> bool:
        """Only release the exact meeting verified during this interaction."""
        return (
            self.handler is handler and self.proposal == proposal and not proposal.conflicts
            and self.unchanged is not None and self.unchanged()
        )


@dataclass(frozen=True)
class Card:
    """Capabilities are scoped to a single delivered message for one request."""

    message_id: int
    buttons: dict[str, str]
    handler: Handler | None
    edit_code: str = ""


@dataclass(frozen=True)
class Page:
    """Only the latest delivered browse screen can advance to a new target."""

    message_id: int
    section: str
    buttons: dict[str, int]


class Reviews:
    def __init__(self, channel: Telegram, book: Book) -> None:
        self._channel = channel
        self._settings = channel.settings
        self._owner = channel.binding.owner_id
        self._book = book
        self._cards: dict[str, Card] = {}
        self._page: Page | None = None
        self._lock = asyncio.Lock()
        self._executing: Request | None = None
        self._execution = None

    @property
    def executing(self) -> Request | None:
        """Expose the current reservation only while the selected chat is live."""
        return self._executing if self._channel.live() else None

    def execution_request(self, key, proposal, execute) -> Request:
        """Only the original dispatch task can act on this reservation."""
        request = self.executing
        handler = self._handler(request) if request else None
        if (
            not request or not self._execution
            or self._execution[0] is not asyncio.current_task()
            or self._execution[1] is not handler or not handler or handler.execute != execute
            or self._book.pending.get(key) is not request or request.id != key
            or request.proposer != self._execution[2] or request.proposal != proposal
            or proposal != self._execution[3] or not request.uncertain
        ):
            raise Problem("no_access")
        return request

    async def claim_execution(self, key, proposal, execute):
        """Consume the current registration's write permission after adapter I/O."""
        users = await self._channel.users()
        request = self.execution_request(key, proposal, execute)
        if request.expires <= _now() or not self._allowed(request, users):
            raise Problem("no_access")
        self._execution = None

    async def meeting_status(self, account, calendar, proposer, key):
        """Return only the authenticated proposer's decision on this connection."""
        async with self._lock:
            users = await self._channel.users()
            request = self._book.pending.get(key)
            if (
                self._owner not in users or proposer not in users
                or self._channel.handler(account, "calendars", meeting=True) is None
                or not accounts.calendar_review_available(
                    self._channel.hass, self._settings, account,
                    recovery=bool(request and request.uncertain and request.proposal.meeting),
                )
                or not self._settings.can_read(account, proposer, "calendars", calendar=calendar)
                or not self._settings.can_read(account, self._owner, "calendars", calendar=calendar)
                or not self._settings.can_propose(account, proposer, "calendars", calendar=calendar)
            ):
                raise Problem("no_access")
            if request:
                p = request.proposal
                if (
                    p.meeting and request.proposer == proposer and p.account == account
                    and p.calendar == calendar and p.matches(self._settings)
                ):
                    if request.uncertain:
                        return "uncertain"
                    return "expired" if request.expires <= _now() else "pending"
            for decision in self._book.history:
                if (
                    decision.meeting_key == digest(key + proposer)
                    and decision.account == account and decision.calendar == calendar
                    and decision.matches(self._settings)
                ):
                    return decision.status
            raise Problem("no_access")

    async def close(self) -> None:
        self._channel.closed = True
        async with self._lock:
            self._cards.clear()
            self._page = None

    async def invalidate(self) -> None:
        """A changed bot subentry requires a new binding and fresh proposals."""
        if not self._channel.closed:
            self._channel.closed = True
            async with self._lock:
                self._cards.clear()
                self._page = None
                await self._channel.discard(self._book)

    async def expire(self) -> None:
        async with self._lock:
            if not self._channel.closed:
                await self._expire()

    async def _expire(self) -> None:
        now = _now()
        expired = [
            r for r in self._book.pending.values()
            if not r.uncertain and r.expires <= now
        ]
        for request in expired:
            self._cards.pop(request.id, None)
            self._book.finish(request, "expired", now)
        if expired:
            await self._channel.save(self._book)

    def _allowed(self, request: Request, users: set[str]) -> bool:
        """Require both grants even after saving the uncertain reservation."""
        return (
            self._owner in users
            and request.proposer in users
            and request.proposal.permitted(
                self._settings, request.proposer, self._owner
            )
        )

    def _visible(self, request: Request, users: set[str], *, recovery=True) -> bool:
        p = request.proposal
        if p.feature == "calendars" and self._handler(request) is None:
            return False
        if p.meeting and not accounts.calendar_review_available(
            self._channel.hass, self._settings, p.account, recovery=recovery,
        ):
            return False
        if request.uncertain:
            return self._owner in users and request.proposal.readable(
                self._settings, self._owner
            )
        return self._allowed(request, users)

    def _handler(self, request: Request) -> Handler | None:
        p = request.proposal
        return self._channel.handler(p.account, p.feature, meeting=p.meeting is not None)

    async def _can_proceed(
        self, request: Request, handler: Handler, refreshed: Refreshed | None = None
    ) -> bool:
        return (
            self._allowed(request, await self._channel.users())
            and self._handler(request) is handler
            and (
                not request.proposal.meeting or refreshed is None
                or refreshed.verifies(request.proposal, handler)
            )
        )

    async def _refresh(self, handler: Handler, proposal: Proposal) -> Refreshed | None:
        """Require an authoritative snapshot with verified conflicts and revision."""
        try:
            current = await handler.refresh(proposal)
        except Exception:
            return None
        if (
            type(current) is not Proposal
            or not current.valid_fields()
            or current.account != proposal.account
            or not current.matches(self._settings)
            or current.feature != proposal.feature
            or (current.meeting is None) != (proposal.meeting is None)
            or current.source != proposal.source
            or current.destination != proposal.destination
            or current.resource != proposal.resource
            or current.action != proposal.action
        ):
            return None
        guard = None
        if current.meeting:
            try:
                guard = accounts.calendar_review_guard(
                    self._channel.hass, current.account, current.destination,
                    create=current.action == "create",
                )
            except Problem:
                return None
        return Refreshed(current, handler, guard)

    async def _lookup(
        self, handler: Handler, key: str, proposal: Proposal
    ) -> tuple[Outcome, set[str]]:
        """Revalidate the caller and adapter after the read-only provider call."""
        try:
            result = await handler.reconcile(key, proposal)
        except Exception:
            result = Outcome.UNKNOWN
        users = await self._channel.users()
        if self._channel.handler(
            proposal.account, proposal.feature, meeting=proposal.meeting is not None
        ) is not handler:
            result = Outcome.UNKNOWN
        return result, users

    def _discard_retries(self, proposal: Proposal) -> None:
        """Older stores can contain an open retry of a now confirmed write."""
        for key, other in list(self._book.pending.items()):
            if (
                not other.uncertain
                and (other.proposal.meeting is None) == (proposal.meeting is None)
                and other.proposal.same_write(proposal)
            ):
                self._cards.pop(key, None)
                del self._book.pending[key]

    async def _check_previous(self, handler: Handler, request: Request) -> None:
        """A binding change cannot turn an ambiguous attempt into a safe retry."""
        for other in self._book.pending.values():
            if not other.proposal.same_write(request.proposal):
                continue
            if (other.proposal.meeting is None) != (request.proposal.meeting is None):
                raise Problem("unavailable")
            if request.proposal.meeting and other.proposer != request.proposer:
                raise Problem("unavailable")
            if other.uncertain:
                # Active attempts belong to the owner's Check result flow.
                raise Problem("uncertain")
        for key, prior in list(self._book.unresolved.items()):
            if not prior.same_write(request.proposal):
                continue
            # Equivalent writes can block a retry across adapters. They cannot
            # establish who owns a receipt, even after a change of connection.
            if (prior.meeting is None) != (request.proposal.meeting is None):
                raise Problem("unavailable")
            private = request.proposal.meeting is not None and (
                self._book.meeting_callers.get(key) != digest(key + request.proposer)
            )
            if not prior.identity or not prior.binding:
                # No evidence that the current adapter owns this legacy attempt.
                raise Problem("unavailable" if private else "uncertain")
            # Never forward another connection's revision or conflict details.
            lookup = (
                prior
                if prior.account == request.proposal.account
                and prior.matches(self._settings)
                else request.proposal
            )
            result, users = await self._lookup(handler, key, lookup)
            if not self._allowed(request, users):
                raise Problem("unavailable")
            if result is not Outcome.APPLIED and result is not Outcome.NOT_APPLIED:
                raise Problem("unavailable" if private else "uncertain")
            del self._book.unresolved[key]
            self._book.meeting_callers.pop(key, None)
            if result is Outcome.APPLIED:
                self._discard_retries(prior)
            await self._channel.save(self._book)
            if not await self._can_proceed(request, handler):
                raise Problem("unavailable")
            if result is Outcome.APPLIED:
                raise Problem("unavailable" if private else "applied")

    async def _intake(self, proposer, proposal, execute):
        if self._channel.closed:
            raise Problem("unavailable")
        await self._expire()
        request = Request(proposer, proposal, _now() + LIFETIME)
        if not self._allowed(request, await self._channel.users()):
            raise Problem("no_access")
        handler = self._handler(request)
        if handler is None or (execute is not None and handler.execute != execute):
            raise Problem("unavailable")
        # A successful deletion or insert can invalidate the original selection.
        await self._check_previous(handler, request)
        return request, handler

    async def check_meeting(self, proposer: str, proposal: Proposal, execute) -> None:
        """Check before availability. Enqueue repeats intake under the same lock."""
        async with self._lock:
            await self._intake(proposer, proposal, execute)

    async def propose(self, proposer: str, proposal: Proposal, *, execute=None) -> str:
        """Persist a proposal from a trusted HA caller. Never execute at intake."""
        async with self._lock:
            request, handler = await self._intake(proposer, proposal, execute)
            refreshed = await self._refresh(handler, proposal)
            if refreshed is None or not await self._can_proceed(request, handler):
                raise Problem("unavailable")
            current = request.proposal = refreshed.proposal
            if current != proposal:
                await self._check_previous(handler, request)
            if not self._channel.menu.can_display(request):
                raise Problem("too_long")
            for prior in self._book.pending.values():
                if not prior.proposal.same_write(current):
                    continue
                if (
                    prior.proposer != proposer
                    or prior.proposal.account != current.account
                ):
                    raise Problem("unavailable")
                if prior.proposal == current:
                    await self._show(prior, refreshed=refreshed)
                else:
                    await self._revise(prior, refreshed)
                return prior.id
            if len(self._book.pending) + len(self._book.unresolved) >= MAX_PENDING:
                raise Problem("unavailable")
            self._book.pending[request.id] = request
            await self._channel.save(self._book)
            await self._show(request, refreshed=refreshed)
            return request.id

    async def _show(
        self, request: Request, notice: str = "", *, refreshed: Refreshed | None = None
    ) -> None:
        self._cards.pop(request.id, None)
        if not self._visible(request, await self._channel.users()):
            return
        p = request.proposal
        handler = self._handler(request)
        menu = self._channel.menu
        if not request.uncertain and p.meeting:
            # Never reuse a refresh across callbacks, even for the same draft.
            if refreshed is None and handler:
                refreshed = await self._refresh(handler, p)
                if (
                    not self._visible(request, await self._channel.users())
                    or self._handler(request) is not handler
                ):
                    return
            if request.expires <= _now():
                await self._expire()
                return
            verified = refreshed is not None and refreshed.verifies(p, handler)
        else:
            verified = True

        if not verified:
            # Keep stale requests dismissible without exposing the old copy.
            screen = menu.back(menu.label("unavailable"))
            verbs = ("reject", "defer")
        else:
            screen = menu.detail(request, notice)
            if request.uncertain:
                verbs = ("check",)
            elif p.meeting and p.action != "create":
                verbs = ("approve", "reject", "defer")
            else:
                verbs = ("approve", "reject", "edit", "defer")
        if not screen.fits():
            await self._channel.send(menu.back(menu.label("too_long")))
            return
        buttons = {DECIDE + secrets.token_urlsafe(18): verb for verb in verbs}
        screen.rows[:0] = [
            f"{menu.label(verb)}:{data}" for data, verb in buttons.items()
        ]
        if message_id := await self._channel.send(screen):
            self._cards[request.id] = Card(message_id, buttons, handler)

    async def _pending(self, notice: str = "") -> None:
        users = await self._channel.users()
        if users:
            visible = [
                r for r in self._book.pending.values() if self._visible(r, users)
            ]
            await self._channel.send(self._channel.menu.pending(visible, notice))

    def _targets(self, feature: str):
        for account, profile in self._settings.accounts.items():
            calendars = profile.calendars if feature == "calendars" else (None,)
            for calendar in calendars:
                if self._settings.can_read(
                    account, self._owner, feature, calendar=calendar
                ):
                    yield account, calendar

    async def _browse(self, section: str, index: int = 0) -> None:
        self._page = None
        feature = SECTIONS[section]
        targets = list(self._targets(feature))
        if not 0 <= index < len(targets) or not await self._channel.users():
            return
        account, calendar = targets[index]
        handler = self._channel.handler(account, feature)
        result = None
        if handler and handler.browse:
            try:
                result = await handler.browse(section, calendar)
            except Exception:
                result = None
        if (
            not await self._channel.users()
            or self._channel.handler(account, feature) is not handler
        ):
            return
        menu = self._channel.menu
        screen = menu.target(section, account, calendar, result, index, len(targets))
        buttons = {}
        for label, target in (("next", index + 1), ("previous", index - 1)):
            if 0 <= target < len(targets):
                token = PAGE + secrets.token_urlsafe(18)
                buttons[token] = target
                screen.rows.insert(0, f"{menu.label(label)}:{token}")
        if message_id := await self._channel.send(screen):
            self._page = Page(message_id, section, buttons)

    async def receive(self, event: Event) -> None:
        """Authenticate even navigation. Only a current capability can decide."""
        incoming = self._channel.incoming(event)
        if incoming is None:
            return
        value, message_id = incoming
        async with self._lock:
            if not self._channel.live():
                return
            await self._expire()
            if message_id is not None:
                if not await self._channel.users():
                    return
                await self._channel.answer(event.data["id"])
            users = await self._channel.users()
            if not users:
                return
            menu = self._channel.menu
            if value == COMMAND:
                self._page = None
                sections = [
                    key for key, feature in SECTIONS.items()
                    if any(self._targets(feature))
                ]
                await self._channel.send(menu.home(sections))
            elif value == PREFIX + "pending":
                await self._pending()
            elif value == PREFIX + "recent":
                decisions = [
                    d for d in self._book.history
                    if d.matches(self._settings)
                    and (d.feature != "calendars" or self._channel.handler(
                        d.account, d.feature, meeting=bool(d.meeting_key)
                    ) is not None)
                    and (not d.meeting_key or accounts.calendar_review_available(
                        self._channel.hass, self._settings, d.account
                    ))
                    and self._settings.can_read(
                        d.account, self._owner, d.feature, calendar=d.calendar
                    )
                ]
                await self._channel.send(menu.recent(decisions))
            elif value.startswith(VIEW):
                if request := self._book.pending.get(value[len(VIEW):]):
                    await self._show(request)
            elif value.startswith(PREFIX) and value[len(PREFIX):] in SECTIONS:
                await self._browse(value[len(PREFIX):])
            elif value.startswith(PAGE):
                page = self._page
                if page and message_id == page.message_id and value in page.buttons:
                    await self._browse(page.section, page.buttons[value])
            elif value.startswith(DECIDE) or value.startswith("sec-"):
                await self._consume(value, message_id, users)

    async def _consume(
        self, value: str, message_id: int | None, users: set[str]
    ) -> None:
        for key, card in self._cards.items():
            if message_id is None:
                code, space, content = value.partition(" ")
                if code != card.edit_code or not space or not content.strip():
                    continue
                verb = "replace"
            elif card.message_id == message_id and value in card.buttons:
                verb = card.buttons[value]
            else:
                continue
            request = self._book.pending[key]
            del self._cards[key]
            if not self._visible(request, users, recovery=verb in ("reject", "defer", "check")):
                return
            if self._handler(request) is not card.handler:
                # A provider reload requires reopening the retained request.
                return
            if request.uncertain:
                if verb == "check":
                    await self._reconcile(request)
                return
            if request.expires <= _now():
                await self._expire()
                return
            if verb == "defer":
                await self._pending()
            elif verb == "reject":
                self._book.finish(request, "rejected", _now())
                await self._channel.save(self._book)
                await self._pending("rejected")
            elif verb == "edit":
                await self._prompt(request)
            elif verb == "replace":
                await self._edit(request, content)
            elif verb == "approve":
                await self._approve(request)
            return

    async def _prompt(self, request: Request) -> None:
        handler = self._handler(request)
        if request.proposal.meeting:
            if not handler:
                return
            refreshed = await self._refresh(handler, request.proposal)
            if (
                not refreshed or not await self._can_proceed(request, handler, refreshed)
                or request.expires <= _now()
            ):
                await self._pending("unavailable")
                return
        code = "sec-" + secrets.token_urlsafe(18)
        menu = self._channel.menu
        prompt = menu.back(f"{menu.label('edit_prompt')}\n<code>{code}</code>")
        if message_id := await self._channel.send(prompt):
            self._cards[request.id] = Card(message_id, {}, handler, code)

    async def _edit(self, request: Request, content: str) -> None:
        handler = self._handler(request)
        if handler:
            draft = replace(request.proposal, content=content)
            refreshed = await self._refresh(handler, draft)
            if (
                refreshed is not None
                and refreshed.proposal.content == content
                and await self._can_proceed(replace(request, proposal=draft), handler, refreshed)
            ):
                await self._revise(request, refreshed)
                return
        await self._pending("unavailable")

    def _duplicate(self, request: Request, current: Proposal) -> bool:
        return any(
            p.same_write(current) for p in self._book.unresolved.values()
        ) or any(
            r is not request and r.proposal.same_write(current)
            for r in self._book.pending.values()
        )

    async def _revise(self, request: Request, refreshed: Refreshed) -> None:
        current = refreshed.proposal
        if self._duplicate(request, current):
            await self._pending("unavailable")
            return
        revised = replace(request, proposal=current)
        if not self._channel.menu.can_display(revised):
            await self._pending("too_long")
            return
        self._book.pending[request.id] = revised
        await self._channel.save(self._book)
        await self._show(revised, "changed", refreshed=refreshed)

    async def _approve(self, request: Request) -> None:
        handler = self._handler(request)
        if handler is None or self._duplicate(request, request.proposal):
            await self._pending("unavailable")
            return
        refreshed = await self._refresh(handler, request.proposal)
        if refreshed is None or not await self._can_proceed(request, handler, refreshed):
            await self._pending("unavailable")
            return
        if request.expires <= _now():
            await self._expire()
            return
        if refreshed.proposal != request.proposal:
            await self._revise(request, refreshed)
            return

        # A crash or cancellation from this point leaves only a status check.
        request.uncertain = True
        await self._channel.save(self._book)
        if not await self._can_proceed(request, handler, refreshed) or request.expires <= _now():
            request.uncertain = False
            await self._channel.save(self._book)
            await self._expire()
            await self._pending("unavailable")
            return
        # Let adapters recheck the authenticated requester after provider I/O.
        self._executing = request
        self._execution = (asyncio.current_task(), handler, request.proposer, request.proposal)
        try:
            result = await handler.execute(request.id, request.proposal)
        except Exception:
            result = Outcome.UNKNOWN
        finally:
            self._executing = None
            self._execution = None
        if request.proposal.meeting and result is Outcome.NOT_DISPATCHED:
            users = await self._channel.users()
            await self._result(request, Outcome.NOT_APPLIED, checked_users=users)
        else:
            await self._result(request, result)

    async def _reconcile(self, request: Request) -> None:
        handler = self._handler(request)
        if handler is None:
            await self._pending("unavailable")
            return
        result, users = await self._lookup(handler, request.id, request.proposal)
        if self._visible(request, users):
            await self._result(request, result, checked_users=users)

    async def _result(
        self, request: Request, result: Outcome, *, checked_users: set[str] | None = None
    ) -> None:
        if result is Outcome.APPLIED:
            self._book.finish(request, "applied", _now())
            self._discard_retries(request.proposal)
            await self._channel.save(self._book)
            await self._pending("meeting_applied" if request.proposal.meeting else "applied")
        elif checked_users is not None and result is Outcome.NOT_APPLIED:
            if self._allowed(request, checked_users):
                request.uncertain = False
            else:
                self._book.finish(request, "not_applied", _now())
            await self._channel.save(self._book)
            await self._expire()
            await self._pending("not_applied")
        else:
            await self._show(request)
