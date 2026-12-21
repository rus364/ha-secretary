"""Serialize private reviews and keep every external write behind a single gate."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
import secrets
import time
from typing import TYPE_CHECKING

from .approvals import (
    LIFETIME,
    MAX_PENDING,
    SECTIONS,
    Book,
    Handler,
    Outcome,
    Proposal,
    Registration,
    Request,
)
from .mail_model import body
from .planner import Problem
from .telegram_ui import COMMAND, DECIDE, PAGE, PREFIX, VIEW

if TYPE_CHECKING:
    from homeassistant.core import Event

    from .telegram import Telegram


def _now() -> int:
    return int(time.time())


@dataclass(frozen=True)
class Card:
    """Capabilities are scoped to a single delivered message for one request."""

    message_id: int
    buttons: dict[str, str]
    registration: Registration | None
    edit_code: str = ""


@dataclass(frozen=True)
class Page:
    """Only the latest delivered browse screen can advance to a new target."""

    message_id: int
    section: str
    buttons: dict[str, int]


@dataclass(frozen=True)
class _Dispatch:
    """The queue lock allows one refresh or one reserved execution at a time."""

    request: Request
    registration: Registration
    task: asyncio.Task | None
    key: str | None


class Reviews:
    def __init__(self, channel: Telegram, book: Book) -> None:
        self._channel = channel
        self._settings = channel.settings
        self._owner = channel.binding.owner_id
        self._book = book
        self._cards: dict[str, Card] = {}
        self._page: Page | None = None
        self._lock = asyncio.Lock()
        self._dispatch: _Dispatch | None = None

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

    def _visible(self, request: Request, users: set[str]) -> bool:
        if request.uncertain or request.proposal.builtin is None:
            return self._owner in users and request.proposal.readable(
                self._settings, self._owner
            )
        return self._allowed(request, users)

    def _registration(self, p: Proposal) -> Registration | None:
        """Only a known owner can receive a proposal, even for read-only lookup."""
        registration = self._channel.registration(p.account, p.feature)
        if registration and registration.builtin is p.builtin:
            return registration
        return None

    async def _can_proceed(self, request: Request, registration: Registration) -> bool:
        return (
            self._allowed(request, await self._channel.users())
            and self._registration(request.proposal) is registration
        )

    def serving(
        self, account: str, feature: str, handler: Handler | None = None,
        *, owner: str | None = None, builtin: bool | None = None,
    ) -> bool:
        """Check the current channel and registration without acquiring the queue lock."""
        current = self._channel.registration(account, feature)
        return (
            self._channel.live() and current is not None
            and (handler is None or current.handler is handler)
            and (builtin is None or current.builtin is builtin)
            and (owner is None or owner == self._owner)
        )

    def _reserved(self, request: Request, key: str) -> bool:
        return (
            isinstance(key, str) and bool(key) and request.id == key
            and request.uncertain and self._book.pending.get(key) is request
        )

    def handler_guard(
        self, handler: Handler, proposal: Proposal, key: str | None
    ) -> tuple[str, Callable[[], None]]:
        """Only the dispatched callback may acquire a guard for this snapshot."""
        dispatch = self._dispatch
        if (
            dispatch is None or dispatch.task is None
            or dispatch.task is not asyncio.current_task()
            or dispatch.registration.handler is not handler or dispatch.key != key
        ):
            raise Problem("no_access")
        request = dispatch.request

        def check() -> None:
            # SMTP also checks from a separate task scheduled on the HA loop.
            if (
                self._dispatch is not dispatch or request.proposal is not proposal
                or request.expires <= _now() or not self._channel.live()
                or self._registration(request.proposal) is not dispatch.registration
                or (request.uncertain if key is None else not self._reserved(request, key))
            ):
                raise Problem("no_access")

        check()
        return request.proposer, check

    async def _refresh(
        self, registration: Registration, request: Request
    ) -> Proposal | None:
        """Require an authoritative snapshot with verified conflicts and revision."""
        proposal = request.proposal
        self._dispatch = _Dispatch(request, registration, asyncio.current_task(), None)
        try:
            current = await registration.handler.refresh(proposal)
        except Exception:
            return None
        finally:
            self._dispatch = None
        if (
            type(current) is not Proposal
            or not current.dispatchable()
            or current.account != proposal.account
            or not current.matches(self._settings)
            or current.feature != proposal.feature
            or current.builtin != proposal.builtin
            or current.source != proposal.source
            or current.destination != proposal.destination
            or current.resource != proposal.resource
            or current.action != proposal.action
        ):
            return None
        return current

    async def _receipt_owner(self, key: str, proposal: Proposal) -> Proposal:
        """Only a receipt on the original connection can identify a legacy task."""
        if proposal.builtin is not None:
            return proposal
        registration = self._channel.registration(proposal.account, proposal.feature)
        if (
            registration and registration.builtin
            and proposal.readable(self._settings, self._owner)
            and await self._channel.has_task_receipt(key, proposal)
            and self._owner in await self._channel.users()
            and self._channel.registration(proposal.account, proposal.feature) is registration
        ):
            # Still require the adapter's normal authorized readback.
            return replace(proposal, builtin=True)
        return proposal

    async def _lookup(
        self, registration: Registration, key: str, proposal: Proposal
    ) -> tuple[Outcome, set[str]]:
        """Revalidate the caller and adapter after the read-only provider call."""
        try:
            result = await registration.handler.reconcile(key, proposal)
        except Exception:
            result = Outcome.UNKNOWN
        users = await self._channel.users()
        if self._channel.registration(proposal.account, proposal.feature) is not registration:
            result = Outcome.UNKNOWN
        return result, users

    def _discard_retries(self, proposal: Proposal) -> None:
        """Older stores can contain an open retry of a now confirmed write."""
        for key, other in list(self._book.pending.items()):
            if other.uncertain:
                continue
            match = other.proposal.retry_match(proposal, uncertain=False)
            if match is not False:
                # Require fresh review even for an ambiguous draft we keep.
                self._cards.pop(key, None)
            if match is True:
                del self._book.pending[key]

    async def _check_previous(self, registration: Registration, request: Request) -> None:
        """A binding change cannot turn an ambiguous attempt into a safe retry."""
        if any(
            r.uncertain and r.proposal.blocks_retry(request.proposal)
            for r in self._book.pending.values()
        ):
            # Active attempts belong to the owner's Check result flow.
            raise Problem("uncertain")
        ambiguous = False
        for key, prior in list(self._book.unresolved.items()):
            if not prior.blocks_retry(request.proposal):
                continue
            unknown_owner = prior.builtin is None
            if (
                unknown_owner and registration.builtin
                and prior.account == request.proposal.account
            ):
                prior = await self._receipt_owner(key, prior)
                if not await self._can_proceed(request, registration):
                    raise Problem("unavailable")
            if (
                not prior.identity or not prior.binding or not prior.dispatchable()
                or not prior.same_write(request.proposal)
            ):
                # A near match blocks resubmission but must not hide a later
                # exact receipt. Never forward this record to the adapter.
                ambiguous = True
                continue
            # Never forward another connection's revision or conflict details.
            lookup = (
                prior
                if prior.account == request.proposal.account
                and prior.matches(self._settings)
                else request.proposal
            )
            result, users = await self._lookup(registration, key, lookup)
            if not self._allowed(request, users):
                raise Problem("unavailable")
            if result is not Outcome.APPLIED and (
                unknown_owner or result is not Outcome.NOT_APPLIED
            ):
                raise Problem("uncertain")
            del self._book.unresolved[key]
            if result is Outcome.APPLIED:
                self._discard_retries(prior)
            await self._channel.save(self._book)
            if not await self._can_proceed(request, registration):
                raise Problem("unavailable")
            if result is Outcome.APPLIED:
                raise Problem("applied")
        if ambiguous:
            raise Problem("uncertain")

    async def propose(self, proposer: str, proposal: Proposal) -> str:
        """Persist a proposal from a trusted HA caller. Never execute at intake."""
        async with self._lock:
            if self._channel.closed:
                raise Problem("unavailable")
            await self._expire()
            request = Request(proposer, proposal, _now() + LIFETIME)
            if not self._allowed(request, await self._channel.users()):
                raise Problem("no_access")
            registration = self._registration(request.proposal)
            if registration is None:
                raise Problem("unavailable")
            # A successful deletion can make refresh impossible. Check its ID first.
            await self._check_previous(registration, request)
            current = await self._refresh(registration, request)
            if current is None or not await self._can_proceed(request, registration):
                raise Problem("unavailable")
            request.proposal = current
            if current != proposal:
                await self._check_previous(registration, request)
            if not self._channel.menu.can_display(request):
                raise Problem("too_long")
            for prior in self._book.pending.values():
                if not prior.proposal.blocks_retry(current, uncertain=prior.uncertain):
                    continue
                if (
                    not prior.proposal.dispatchable()
                    or not prior.proposal.same_write(current)
                    or prior.proposer != proposer
                    or prior.proposal.account != current.account
                ):
                    raise Problem("unavailable")
                if prior.proposal == current:
                    await self._show(prior)
                else:
                    await self._revise(prior, current)
                return prior.id
            if len(self._book.pending) + len(self._book.unresolved) >= MAX_PENDING:
                raise Problem("unavailable")
            self._book.pending[request.id] = request
            await self._channel.save(self._book)
            await self._show(request)
            return request.id

    async def _show(self, request: Request, notice: str = "") -> None:
        self._cards.pop(request.id, None)
        if not self._visible(request, await self._channel.users()):
            return
        menu = self._channel.menu
        screen = menu.detail(request, notice)
        verbs = ("reject", "defer")
        if request.uncertain:
            # A retained attempt needs a read-only way out even if labels grew.
            if not screen.fits():
                screen = menu.back(menu.label("uncertain"))
            verbs = ("check",)
        elif not screen.fits() or not menu.can_display(request):
            # Apply the same size limits to reopened drafts as to new proposals.
            screen = menu.back(menu.label("too_long"))
        elif request.proposal.builtin is not None:
            verbs = ("approve", "reject", "edit", "defer")
        buttons = {DECIDE + secrets.token_urlsafe(18): verb for verb in verbs}
        screen.rows[:0] = [
            f"{menu.label(verb)}:{data}" for data, verb in buttons.items()
        ]
        # Even a reject-only card expires when the registration changes.
        p = request.proposal
        registration = self._channel.registration(p.account, p.feature)
        if message_id := await self._channel.send(screen):
            self._cards[request.id] = Card(message_id, buttons, registration)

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
        registration = self._channel.registration(account, feature)
        result = None
        if registration and registration.handler.browse:
            try:
                result = await registration.handler.browse(section, calendar)
            except Exception:
                result = None
        if (
            not await self._channel.users()
            or self._channel.registration(account, feature) is not registration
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
            if not self._visible(request, users):
                return
            del self._cards[key]
            p = request.proposal
            if card.registration is not self._channel.registration(p.account, p.feature):
                return
            if request.uncertain:
                if verb == "check":
                    await self._reconcile(request)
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
        code = "sec-" + secrets.token_urlsafe(18)
        menu = self._channel.menu
        prompt = menu.back(f"{menu.label('edit_prompt')}\n<code>{code}</code>")
        p = request.proposal
        registration = self._channel.registration(p.account, p.feature)
        if message_id := await self._channel.send(prompt):
            self._cards[request.id] = Card(message_id, {}, registration, code)

    async def _edit(self, request: Request, content: str) -> None:
        registration = self._registration(request.proposal)
        if registration:
            if request.proposal.feature == "mail" and request.proposal.builtin:
                try:
                    content = body(content)
                except Problem:
                    await self._pending("mail_content")
                    return
            draft = replace(request.proposal, content=content)
            if draft.feature == "mail" and self._duplicate(request, draft):
                await self._pending("unavailable")
                return
            current = await self._refresh(registration, replace(request, proposal=draft))
            if (
                current is not None
                and current.content == content
                and await self._can_proceed(request, registration)
            ):
                await self._revise(request, current)
                return
        await self._pending("unavailable")

    def _duplicate(self, request: Request, current: Proposal) -> bool:
        return any(
            p.blocks_retry(current) for p in self._book.unresolved.values()
        ) or any(
            r is not request and r.proposal.blocks_retry(current, uncertain=r.uncertain)
            for r in self._book.pending.values()
        )

    async def _revise(self, request: Request, current: Proposal) -> None:
        if self._duplicate(request, current):
            await self._pending("unavailable")
            return
        revised = replace(request, proposal=current)
        if not self._channel.menu.can_display(revised):
            await self._pending("too_long")
            return
        self._book.pending[request.id] = revised
        await self._channel.save(self._book)
        await self._show(revised, "changed")

    async def _approve(self, request: Request) -> None:
        registration = self._registration(request.proposal)
        if registration is None or self._duplicate(request, request.proposal):
            await self._pending("unavailable")
            return
        current = await self._refresh(registration, request)
        if current is None or not await self._can_proceed(request, registration):
            await self._pending("unavailable")
            return
        if current != request.proposal:
            await self._revise(request, current)
            return

        # A crash or cancellation from this point leaves only a status check.
        request.uncertain = True
        await self._channel.save(self._book)
        if (
            not await self._can_proceed(request, registration)
            or not self._reserved(request, request.id) or request.expires <= _now()
        ):
            await self._release(request, "unavailable")
            return
        self._dispatch = _Dispatch(request, registration, asyncio.current_task(), request.id)
        try:
            result = await registration.handler.execute(request.id, request.proposal)
        except Exception:
            result = Outcome.UNKNOWN
        finally:
            self._dispatch = None
        if result is Outcome.NOT_SUBMITTED and request.proposal.feature != "tasks":
            await self._release(request, "not_submitted")
            return
        if result is Outcome.APPLIED and not await self._can_proceed(request, registration):
            result = Outcome.UNKNOWN
        await self._result(request, result)

    async def _release(self, request: Request, notice: str) -> None:
        """Persist a stopped attempt before offering a fresh manual decision."""
        request.uncertain = False
        await self._channel.save(self._book)
        await self._expire()
        await self._pending(notice)

    async def _reconcile(self, request: Request) -> None:
        proposal = await self._receipt_owner(request.id, request.proposal)
        registration = self._registration(proposal)
        if registration is None:
            await self._pending("unavailable")
            return
        result, users = await self._lookup(registration, request.id, proposal)
        if self._visible(request, users):
            if request.proposal.builtin is None:
                if result is not Outcome.APPLIED:
                    await self._show(request)
                    return
                request.proposal = proposal
            await self._result(request, result, checked_users=users)

    async def _result(
        self, request: Request, result: Outcome, *, checked_users: set[str] | None = None
    ) -> None:
        if result is Outcome.APPLIED:
            self._book.finish(request, "applied", _now())
            self._discard_retries(request.proposal)
            await self._channel.save(self._book)
            await self._pending("applied")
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
