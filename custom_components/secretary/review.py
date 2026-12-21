"""Serialize private reviews and keep every external write behind a single gate."""

from __future__ import annotations

import asyncio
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
    Request,
)
from .planner import Problem
from .telegram_ui import COMMAND, DECIDE, PREFIX, VIEW, quoted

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
    edit_code: str = ""


class Reviews:
    def __init__(self, channel: Telegram, book: Book) -> None:
        self._channel = channel
        self._settings = channel.settings
        self._owner = channel.binding.owner_id
        self._book = book
        self._cards: dict[str, Card] = {}
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        self._channel.closed = True
        async with self._lock:
            self._cards.clear()

    async def invalidate(self) -> None:
        """A changed bot subentry requires a new binding and fresh proposals."""
        if not self._channel.closed:
            self._channel.closed = True
            async with self._lock:
                self._cards.clear()
                self._book.disconnect()
                await self._channel.save(self._book)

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
        return (
            request.proposer in users
            and request.proposal.permitted(
                self._settings, request.proposer, self._owner
            )
        )

    def _handler(self, request: Request) -> Handler | None:
        p = request.proposal
        return self._channel.handler(p.account, p.feature)

    async def _refresh(self, handler: Handler, proposal: Proposal) -> Proposal | None:
        """Require an authoritative snapshot with verified conflicts and revision."""
        try:
            current = await handler.refresh(proposal)
        except Exception:
            return None
        if (
            type(current) is not Proposal
            or current.account != proposal.account
            or current.provider != proposal.provider
            or current.feature != proposal.feature
            or current.source != proposal.source
            or current.destination != proposal.destination
            or current.resource != proposal.resource
            or current.action != proposal.action
        ):
            return None
        return current

    async def _lookup(self, handler: Handler, key: str, proposal: Proposal) -> Outcome:
        try:
            result = await handler.reconcile(key, proposal)
        except Exception:
            return Outcome.UNKNOWN
        if self._channel.handler(proposal.account, proposal.feature) is not handler:
            return Outcome.UNKNOWN
        return result

    async def _check_previous(self, handler: Handler, request: Request) -> None:
        """A binding change cannot turn an ambiguous attempt into a safe retry."""
        for key, prior in list(self._book.unresolved.items()):
            if not prior.same_write(request.proposal):
                continue
            result = await self._lookup(handler, key, prior)
            if result is not Outcome.APPLIED and result is not Outcome.NOT_APPLIED:
                raise Problem("uncertain")
            del self._book.unresolved[key]
            await self._channel.save(self._book)
            if result is Outcome.APPLIED:
                raise Problem("applied")

    async def propose(self, proposer: str, proposal: Proposal) -> str:
        """Persist a proposal from a trusted HA caller. Never execute at intake."""
        async with self._lock:
            if self._channel.closed:
                raise Problem("unavailable")
            await self._expire()
            request = Request(proposer, proposal, _now() + LIFETIME)
            if not self._allowed(request, await self._channel.users()):
                raise Problem("no_access")
            handler = self._handler(request)
            if handler is None:
                raise Problem("unavailable")
            current = await self._refresh(handler, proposal)
            if (
                current is None
                or not self._allowed(request, await self._channel.users())
                or self._handler(request) is not handler
            ):
                raise Problem("unavailable")
            request.proposal = current
            if not self._channel.menu.can_display(request):
                raise Problem("too_long")
            for prior in self._book.pending.values():
                if not prior.proposal.same_write(current):
                    continue
                if prior.uncertain:
                    raise Problem("uncertain")
                if prior.proposer != proposer:
                    raise Problem("unavailable")
                if prior.proposal == current:
                    await self._show(prior)
                else:
                    await self._revise(prior, current)
                return prior.id
            await self._check_previous(handler, request)
            if (
                len(self._book.pending) + len(self._book.unresolved) >= MAX_PENDING
                or not self._allowed(request, await self._channel.users())
                or self._handler(request) is not handler
            ):
                raise Problem("unavailable")
            self._book.pending[request.id] = request
            await self._channel.save(self._book)
            await self._show(request)
            return request.id

    async def _show(self, request: Request, notice: str = "") -> None:
        self._cards.pop(request.id, None)
        if not self._allowed(request, await self._channel.users()):
            return
        menu = self._channel.menu
        screen = menu.detail(request, notice)
        if not screen.fits():
            await self._channel.send(menu.back(menu.label("too_long")))
            return
        verbs = (
            ("check",) if request.uncertain else ("approve", "reject", "edit", "defer")
        )
        buttons = {DECIDE + secrets.token_urlsafe(18): verb for verb in verbs}
        screen.rows[:0] = [
            f"{menu.label(verb)}:{data}" for data, verb in buttons.items()
        ]
        if message_id := await self._channel.send(screen):
            self._cards[request.id] = Card(message_id, buttons)

    async def _pending(self, notice: str = "") -> None:
        users = await self._channel.users()
        if users:
            visible = [
                r for r in self._book.pending.values() if self._allowed(r, users)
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

    async def _browse(self, section: str) -> None:
        menu = self._channel.menu
        feature = SECTIONS[section]
        lines = [menu.label(section)]
        for account, calendar in self._targets(feature):
            handler = self._channel.handler(account, feature)
            result = None
            if handler and handler.browse:
                if not await self._channel.users():
                    return
                try:
                    result = await handler.browse(section, calendar)
                except Exception:
                    result = None
                if self._channel.handler(account, feature) is not handler:
                    return
            lines.append(quoted(account))
            if calendar:
                lines.append(quoted(calendar))
            if not isinstance(result, str):
                lines.append(menu.label("unavailable"))
            else:
                lines.append(quoted(result) if result else menu.label("empty"))
        if len(lines) > 1 and await self._channel.users():
            screen = menu.back("\n".join(lines))
            if not screen.fits():
                screen = menu.back(menu.label("too_long"))
            await self._channel.send(screen)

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
                    if self._settings.can_read(
                        d.account, self._owner, d.feature, calendar=d.calendar
                    )
                    and self._settings.accounts[d.account].provider == d.provider
                ]
                await self._channel.send(menu.recent(decisions))
            elif value.startswith(VIEW):
                if request := self._book.pending.get(value[len(VIEW):]):
                    await self._show(request)
            elif value.startswith(PREFIX) and value[len(PREFIX):] in SECTIONS:
                await self._browse(value[len(PREFIX):])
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
            if not self._allowed(request, users):
                return
            del self._cards[key]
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
            elif verb == "check" and request.uncertain:
                await self._reconcile(request)
            elif verb == "approve" and not request.uncertain:
                await self._approve(request)
            return

    async def _prompt(self, request: Request) -> None:
        code = "sec-" + secrets.token_urlsafe(18)
        menu = self._channel.menu
        prompt = menu.back(f"{menu.label('edit_prompt')}\n<code>{code}</code>")
        if message_id := await self._channel.send(prompt):
            self._cards[request.id] = Card(message_id, {}, code)

    async def _edit(self, request: Request, content: str) -> None:
        handler = self._handler(request)
        if handler:
            draft = replace(request.proposal, content=content)
            current = await self._refresh(handler, draft)
            if (
                current is not None
                and current.content == content
                and self._allowed(request, await self._channel.users())
                and self._handler(request) is handler
            ):
                await self._revise(request, current)
                return
        await self._pending("unavailable")

    async def _revise(self, request: Request, current: Proposal) -> None:
        if any(
            p.same_write(current) for p in self._book.unresolved.values()
        ) or any(
            r is not request and r.proposal.same_write(current)
            for r in self._book.pending.values()
        ):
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
        handler = self._handler(request)
        current = await self._refresh(handler, request.proposal) if handler else None
        if (
            current is None
            or not self._allowed(request, await self._channel.users())
            or self._handler(request) is not handler
        ):
            await self._pending("unavailable")
            return
        if current != request.proposal:
            await self._revise(request, current)
            return

        # A crash or cancellation from this point leaves only a status check.
        request.uncertain = True
        await self._channel.save(self._book)
        if (
            not self._allowed(request, await self._channel.users())
            or self._handler(request) is not handler
            or request.expires <= _now()
        ):
            request.uncertain = False
            await self._channel.save(self._book)
            await self._expire()
            await self._pending("unavailable")
            return
        try:
            result = await handler.execute(request.id, request.proposal)
        except Exception:
            result = Outcome.UNKNOWN
        await self._result(request, result, checked=False)

    async def _reconcile(self, request: Request) -> None:
        handler = self._handler(request)
        if handler is None:
            await self._pending("unavailable")
            return
        result = await self._lookup(handler, request.id, request.proposal)
        await self._result(request, result, checked=True)

    async def _result(
        self, request: Request, result: Outcome, *, checked: bool
    ) -> None:
        if result is Outcome.APPLIED:
            self._book.finish(request, "applied", _now())
            await self._channel.save(self._book)
            await self._pending("applied")
        elif checked and result is Outcome.NOT_APPLIED:
            request.uncertain = False
            await self._channel.save(self._book)
            await self._expire()
            await self._pending("not_applied")
        else:
            await self._show(request)
