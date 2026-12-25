"""Serialize private reviews and keep every external write behind a single gate."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
import time
from typing import TYPE_CHECKING, Never

from . import accounts, calendar_api, task_data, watch
from .approvals import (
    LIFETIME,
    MAX_PENDING,
    SECTIONS,
    TASK_REQUESTER_FIELDS,
    Book,
    BUILTIN_ACTIONS,
    Handler,
    Outcome,
    Proposal,
    Registration,
    Request,
    decision_key,
    status_key,
)
from .assist_args import REVISION_FIELDS
from .contact_data import ContactResult
from .contact_review import EDIT_FIELDS, ENTRY_EDITS, author_keys, revise_contact
from .mail_model import MAIL_REPLY, MAIL_SEND, body, draft_values, subject
from .messages import ENGLISH, RUSSIAN
from .planner import EditFormatError, Problem
from .providers import digest
from .settings import Settings
from .telegram_menu import Page, Pages, Submission
from .telegram_ui import (
    COMMAND, DECIDE, NAV, PAGE, PREFIX, VIEW, WATCH_CALLBACK, MenuAction, Screen,
    callback_token, is_bot_command, parse_callback_token, split_button,
)

if TYPE_CHECKING:
    from .telegram import Telegram
    from .telegram_bot_api import Incoming

_REVISION_CARD_SECONDS = 15
_FIELD_PROMPTS = {
    "edit_title", "edit_time", "edit_location", "edit_add_guest",
    "edit_notes", "edit_subject", "edit_body",
    *("edit_" + name for name in EDIT_FIELDS),
}
_PROMPT_TEXTS = {
    language[key] for language in (ENGLISH, RUSSIAN)
    for key in (
        "edit_prompt", "menu_title_prompt", "menu_day_prompt",
        *(field + "_prompt" for field in _FIELD_PROMPTS),
    )
}


def request_action(p: Proposal) -> str:
    if p.builtin:
        if p.feature == "tasks":
            return p.action + "_task" if p.action in BUILTIN_ACTIONS["tasks"] else "custom"
        if p.contact:
            return p.action + "_contact"
        if p.feature == "mail":
            return "reply" if p.action == MAIL_REPLY else "send"
        return p.action
    return "custom"


def _edit_fields(p: Proposal) -> tuple[str, ...]:
    if not p.builtin:
        return ()
    if p.meeting and p.action == "create":
        return (
            "edit_title", "edit_time", "edit_location",
            *(("edit_clear_location",) if p.content else ()),
            "edit_add_guest", *(("edit_clear_guests",) if p.attendees else ()),
        )
    if p.feature == "tasks" and p.action in ("create", "edit"):
        return "edit_title", "edit_notes"
    if p.contact and p.contact.change is not None:
        return tuple(
            "edit_" + name for name in EDIT_FIELDS
            if p.action != "create" or not name.startswith("remove_")
            or getattr(p.contact.change, ENTRY_EDITS[name].replace("remove_", "add_", 1))
        )
    if p.feature == "mail" and p.action == MAIL_SEND and not p.resource:
        return "edit_subject", "edit_body"
    return ()


def _now() -> int:
    return int(time.time())


def _outcome(result):
    if isinstance(result, ContactResult):
        if result.state == "read_only":
            return Outcome.NOT_SUBMITTED
        return Outcome.APPLIED if result.state in ("applied", "unchanged") else Outcome.UNKNOWN
    return result


@dataclass(frozen=True)
class Refreshed:
    """Only reusable within the queue operation that verified this proposal."""

    proposal: Proposal
    registration: Registration
    unchanged: Callable[[], bool] | None
    conflict: bool = False

    def verifies(
        self, proposal: Proposal, registration: Registration | None, *, allow_conflict=False
    ) -> bool:
        """Only release the exact meeting verified during this interaction.

        Guests whose availability became unknown only add a warning, and a calendar
        can be renamed. Callers show the changed review again before it can be approved.
        """
        if proposal.meeting and self.proposal.meeting:
            proposal = replace(proposal, meeting=replace(
                proposal.meeting, unchecked=self.proposal.meeting.unchecked,
                calendar_name=self.proposal.meeting.calendar_name,
            ))
        return (
            self.registration is registration and self.proposal == proposal
            and not proposal.conflicts and (allow_conflict or not self.conflict)
            and self.unchanged is not None and self.unchanged()
        )


@dataclass(frozen=True)
class Card:
    """Capabilities are scoped to a single delivered message for one request."""

    message_id: int
    buttons: dict[str, str]
    registration: Registration | None


@dataclass(frozen=True)
class Prompt:
    message_id: int
    account: str
    feature: str
    registration: Registration
    request: Request | None = None
    action: MenuAction | None = None
    field: str = ""
    button: str = ""


class _Dispatch:
    """Capture the original principals and snapshot before entering a callback."""

    def __init__(
        self, request: Request, registration: Registration, owner: str, key: str | None
    ) -> None:
        self.request = request
        self.registration = registration
        self.owner = owner
        self.proposer = request.proposer
        self.proposal = request.proposal
        self.task = asyncio.current_task()
        self.key = key
        self.claimed = False

    def matches(self, owner: str) -> bool:
        return (
            self.owner == owner and self.proposer == self.request.proposer
            and self.proposal is self.request.proposal
        )


class Reviews:
    def __init__(self, channel: Telegram, book: Book, lock: asyncio.Lock) -> None:
        self._channel = channel
        self._settings = channel.settings
        self._owner = channel.owner
        self._book = book
        self._screens: dict[int, dict[str, str]] = {}
        self._inflight: frozenset[str] = frozenset()
        self._cards: dict[str, Card] = {}
        self._delivered_cards: dict[int, tuple[str, str | None]] = {}
        # Messages Telegram refused to edit, the ones sent instead and the button behind them.
        self._replaced: dict[int, tuple[int, str]] = {}
        self._pressed = ""
        self._deliveries = 0
        self._seen_media: dict[str, None] = {}
        self._pages = Pages(channel, self._send, self._retire_buttons, self._menu_action)
        self._text_prompt: Prompt | None = None
        self._prompt_messages: deque[int] = deque(maxlen=32)
        self._reply_to: int | None = None
        self._lock = lock
        self._dispatch: _Dispatch | None = None

    async def meeting_status(self, proposer, key):
        """Read a calendar request for the trusted meeting API."""
        status, _ = await self.status(proposer, key, meeting=True)
        return status

    def owns_status_key(self, proposer: str, key: str) -> bool:
        """Skip unrelated queues. The locked status lookup still verifies access."""
        proof = decision_key(proposer, key)
        return any(
            r.proposer == proposer and status_key(r.id) == key
            for r in self._book.pending.values()
        ) or any(d.caller_key == proof for d in self._book.history)

    def has_card(self, key: str) -> bool:
        """Check that the owner's chat shows a current card for this request."""
        return any(status_key(request_id) == key for request_id in self._cards)

    async def status(self, proposer: str, key: str, *, meeting=False) -> tuple[str, str]:
        """Read a single request, never detached attempts or another caller's history."""
        async with self._lock:
            # The Python meeting API receives a raw review ID. Only that API
            # can verify a pre-Assist meeting digest from an older Store.
            selection = status_key(key) if meeting else key
            proofs = {decision_key(proposer, selection)}
            if meeting:
                proofs.add(digest(key + proposer))
            for request in self._book.pending.values():
                if request.proposer != proposer or status_key(request.id) != selection:
                    continue
                record = request.proposal
                if not record.builtin or not record.dispatchable():
                    raise Problem("no_access")
                source = record.source
                status = "expired" if request.expires <= _now() else "pending"
                if request.uncertain:
                    status = "uncertain"
                break
            else:
                for record in self._book.history:
                    if record.caller_key in proofs:
                        status, source = record.status, record.task_source
                        break
                else:
                    raise Problem("no_access")

            account, feature, calendar = record.account, record.feature, record.calendar
            owner = self._settings.owner_for(account)
            if (
                owner != self._owner or not self._channel.selected(owner)
                or proposer not in await self._channel.users(owner)
            ):
                raise Problem("no_access")
            if (
                # A correction can move the meeting, so only its current calendar is checked.
                (meeting and feature != "calendars")
                or not record.matches(self._settings)
                or not self.serving(account, feature, owner=owner, builtin=True)
                or (
                    isinstance(record, Proposal) and status == "pending"
                    and not record.permitted(self._settings, proposer, owner)
                )
                or not self._settings.can_propose(account, proposer, feature, calendar=calendar)
                or not self._settings.can_read(account, owner, feature, calendar=calendar)
                or (
                    (feature != "mail" or record.action != MAIL_SEND)
                    and not self._settings.can_read(account, proposer, feature, calendar=calendar)
                )
            ):
                raise Problem("no_access")
            if not self._provider_available(
                record, source, recovery=feature in ("calendars", "contacts") and status == "uncertain",
            ):
                raise Problem("no_access")
            return status, feature

    def _provider_available(self, record, source, *, recovery=False) -> bool:
        hass = self._channel.hass
        account, feature = record.account, record.feature
        service, entry = accounts.connection(hass, account)
        if (
            service.runtime_data is not self._settings
            or self._settings != Settings.from_options(service.options)
        ):
            return False
        if feature == "calendars":
            return accounts.calendar_review_available(hass, self._settings, account, recovery=recovery)
        if feature == "tasks":
            runtime = entry.runtime_data
            adapter = runtime.tasks
            if not adapter or source not in adapter.sources:
                return False
            if source == "local":
                return not runtime._invalid and (
                    runtime.status in ("unchecked", "ready", "partial")
                    or recovery and runtime.status in ("unavailable", "invalid_response")
                )
            return source == "google" and accounts.operation_available(entry, "tasks_read", recovery=recovery)
        if feature == "contacts":
            return accounts.operation_available(entry, "contacts_read", recovery=recovery, retry_carddav=recovery)
        return feature == "mail" and accounts.operation_available(entry, "mail_read", recovery=recovery)

    def _tool_visible(self, request, caller, users, *, withdrawing=False, recovery=False):
        p = request.proposal
        if (
            caller not in users or caller not in (self._owner, request.proposer)
            or request.expires <= _now() and not request.uncertain
            or not self._visible(request, users, recovery=withdrawing or recovery)
            or (caller != self._owner and (
                not self._allowed(request, users)
                or not withdrawing and (p.feature != "mail" or p.action != MAIL_SEND)
                and not p.readable(self._settings, caller)
            ))
        ):
            return False
        if withdrawing or not p.builtin:
            return True
        try:
            if self._registration(p) is None or not self._provider_available(p, p.source, recovery=recovery):
                return False
            if not request.uncertain:
                hass = self._channel.hass
                _, entry = accounts.connection(hass, p.account)
                if p.meeting:
                    operations = {"calendar_list", "calendar_write"}
                    if p.attendees and p.action in ("create", "reschedule"):
                        operations.add("free_busy")
                    role = entry.runtime_data.calendar_roles.get(p.destination)
                    if p.provider == "google" and role and role.role not in calendar_api.GOOGLE_WRITERS:
                        return False
                elif p.feature == "mail":
                    operations = {"mail_send"}
                elif p.contact:
                    operations = {"contacts_write"}
                else:
                    operations = {"tasks_write"} if p.source == "google" else set()
                if not all(accounts.operation_available(
                    entry, op, recovery=recovery, retry_carddav=recovery and op == "contacts_write",
                ) for op in operations):
                    return False
                if p.meeting:
                    for account, operations in p.meeting.contact_proof_accounts(p.account).items():
                        _, contact_entry = accounts.connection(hass, account)
                        if not all(
                            accounts.operation_available(contact_entry, op, recovery=recovery, retry_carddav=recovery)
                            for op in operations
                        ):
                            return False
        except Problem:
            return False
        return True

    def _tool_review_status(self, request, caller, users):
        if self._tool_visible(request, caller, users):
            return "uncertain" if request.uncertain else "pending"
        if not request.uncertain and self._tool_visible(request, caller, users, withdrawing=True):
            return "withdraw_only"
        return "revision_stale"

    async def pending_for(self, caller) -> tuple[tuple[str, Request], ...]:
        async with self._lock:
            users = await self._channel.users(self._owner)
            return tuple(
                (status, request) for request in reversed(self._book.pending.values())
                if not request.uncertain
                if (status := self._tool_review_status(request, caller, users)) != "revision_stale"
            )

    async def replied_request(
        self, caller, message_id=None, *, handle=None,
    ) -> tuple[str, Request | None, str | None] | None:
        async with self._lock:
            if handle is not None:
                request = next((r for r in self._book.pending.values() if status_key(r.id) == handle), None)
                field = None
            elif target := self._delivered_cards.get(message_id):
                key, field = target
                request = self._book.pending.get(key)
            else:
                return None
            if request is not None:
                users = await self._channel.users(self._owner)
                status = self._tool_review_status(request, caller, users)
                if status != "revision_stale":
                    return status, request, field if status == "pending" else None
            return "revision_stale", None, None

    async def find_pending(self, caller, key, *, withdrawing=False):
        request_id = next((
            r.id for r in self._book.pending.values()
            if caller in (self._owner, r.proposer) and status_key(r.id) == key
        ), None)
        if request_id is None:
            return None
        async with self._lock:
            request = self._book.pending.get(request_id)
            if request is None:
                raise Problem("revision_stale")
            users = await self._channel.users(self._owner)
            if request.expires <= _now() and not request.uncertain:
                raise Problem("revision_stale")
            if not self._tool_visible(request, caller, users, withdrawing=withdrawing, recovery=not withdrawing):
                raise Problem("no_access")
            if request.uncertain:
                raise Problem("uncertain")
            p = request.proposal
            return request, self._channel.registration(p.account, p.feature)

    async def check_current_pending(self, caller, request, registration):
        async with self._lock:
            await self._current_pending(caller, request, registration, recovery=True)

    async def _current_pending(self, caller, request, registration, *, withdrawing=False, recovery=False):
        users = await self._channel.users(self._owner)
        p = request.proposal
        if (
            self._book.pending.get(request.id) is not request or request.uncertain
            or request.expires <= _now() or self._channel.registration(p.account, p.feature) is not registration
        ):
            raise Problem("revision_stale")
        if not self._tool_visible(request, caller, users, withdrawing=withdrawing, recovery=recovery):
            raise Problem("no_access")

    async def revise(self, caller, request, registration, draft, *, changes=(), on_saved=None) -> bool:
        async with self._lock:
            await self._current_pending(caller, request, registration, recovery=True)
            if not registration:
                raise Problem("no_access")
            target = registration
            original = request.proposal
            if draft.account != original.account:
                if not (original.meeting and draft.meeting and draft.action == original.action == "create"):
                    raise Problem("meeting_fixed_account")
                if self._settings.owner_for(draft.account) != self._owner:
                    raise Problem("meeting_other_owner")
                target = self._registration(draft)
                if not target:
                    raise Problem("no_access")
            edited = replace(request, proposal=draft)
            if self._duplicate(request, draft):
                raise Problem("unavailable")
            refreshed = await self._refresh(target, edited, report_errors=True)
            # The refresh checked everything the new draft needs. A removed guest can still have an outage.
            await self._current_pending(caller, request, registration, recovery=True)
            if refreshed is None or not await self._can_proceed(edited, target, refreshed):
                raise Problem("unavailable")
            if request.expires <= _now():
                raise Problem("revision_stale")
            return await self._revise(
                request, refreshed, report_error=True, editor=caller, supplied_fields=changes, on_saved=on_saved,
            )

    async def withdraw(self, caller, request, registration):
        async with self._lock:
            await self._current_pending(caller, request, registration, withdrawing=True)
            await self._reject(request, notice="withdrawn")

    async def close(self) -> None:
        async with self._lock:
            # Let earlier lock waiters return their updates to the paused poller.
            self._channel.closed = True
            self._screens.clear()
            self._cards.clear()
            self._delivered_cards.clear()
            self._pages.retire()
            self._text_prompt = None

    def _retire_buttons(self, screen: Card | Page) -> None:
        # Navigation on the same message can remain valid.
        mapping = self._screens.get(screen.message_id, {})
        for token in screen.buttons:
            mapping.pop(token, None)

    def _retire_card(self, key: str) -> None:
        if card := self._cards.pop(key, None):
            self._retire_buttons(card)
        prompt = self._text_prompt
        if prompt and prompt.request and prompt.request.id == key:
            self._text_prompt = None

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
            self._retire_card(request.id)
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
        if p.feature == "calendars" and self._registration(p) is None:
            return False
        if p.feature == "calendars" and p.meeting and not accounts.calendar_review_available(
            self._channel.hass, self._settings, p.account, recovery=recovery,
        ):
            return False
        if request.uncertain or request.proposal.builtin is None:
            return (
                self._owner in users and self._settings.owner_for(p.account) == self._owner
                and p.readable(self._settings, self._owner)
            )
        return self._allowed(request, users)

    def _registration(self, p: Proposal) -> Registration | None:
        """Only a known owner can receive a proposal, even for read-only lookup."""
        registration = self._channel.registration(p.account, p.feature)
        if registration and registration.builtin is p.builtin and p.dispatchable():
            return registration
        return None

    async def _can_proceed(
        self, request: Request, registration: Registration, refreshed: Refreshed | None = None,
        *, allow_conflict=False,
    ) -> bool:
        return (
            self._allowed(request, await self._channel.users(self._owner))
            and self._registration(request.proposal) is registration
            and (
                not request.proposal.meeting or refreshed is None
                or refreshed.verifies(request.proposal, registration, allow_conflict=allow_conflict)
            )
        )

    def serving(
        self, account: str, feature: str, handler: Handler | None = None,
        *, owner: str | None = None, builtin: bool | None = None,
    ) -> bool:
        """Check the current channel and registration without acquiring the queue lock."""
        current = self._channel.registration(account, feature)
        assigned = self._settings.owner_for(account)
        return (
            current is not None and self._channel.selected(assigned)
            and (handler is None or current.handler is handler)
            and (builtin is None or current.builtin is builtin)
            and (owner is None or owner == assigned)
        )

    def _reserved(self, request: Request, key: str | None) -> bool:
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
            dispatch is None or dispatch.claimed or dispatch.task is None
            or dispatch.task is not asyncio.current_task()
            or dispatch.registration.handler is not handler or dispatch.key != key
            or dispatch.proposal is not proposal
        ):
            raise Problem("no_access")
        request = dispatch.request

        def check() -> None:
            # SMTP also checks from a separate task scheduled on the HA loop.
            if (
                self._dispatch is not dispatch or not dispatch.matches(self._owner)
                or not proposal.permitted(self._settings, dispatch.proposer, dispatch.owner)
                or request.expires <= _now()
                or not self._channel.selected(dispatch.owner)
                or self._registration(request.proposal) is not dispatch.registration
                or (request.uncertain if key is None else not self._reserved(request, key))
            ):
                raise Problem("no_access")

        check()
        dispatch.claimed = True
        return dispatch.proposer, check

    async def _refresh(
        self, registration: Registration, request: Request, *, editing=False, report_errors=False,
        allow_conflict=False,
    ) -> Refreshed | None:
        """Require an authoritative snapshot with verified conflicts and revision."""
        proposal = request.proposal
        dispatch = _Dispatch(request, registration, self._owner, None)
        self._dispatch = dispatch
        conflict = False
        try:
            current = await registration.handler.refresh(proposal)
        except Problem as err:
            if report_errors:
                raise
            if not proposal.meeting or str(err) != "meeting_conflict":
                return None
            if editing:
                raise
            if not allow_conflict or proposal.action != "create" or not dispatch.claimed:
                return None
            current, conflict = proposal, True
        except Exception:
            return None
        finally:
            self._dispatch = None
        if (
            not dispatch.matches(self._owner) or self._registration(proposal) is not registration
            or type(current) is not Proposal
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
        guard = None
        if current.meeting:
            try:
                guard = accounts.calendar_review_guard(
                    self._channel.hass, current.account, current.destination,
                    create=current.action == "create",
                )
            except Problem:
                return None
        return Refreshed(current, registration, guard, conflict)

    async def _receipt_owner(self, key: str, proposal: Proposal) -> Proposal:
        """Only a receipt on the original connection can identify a legacy task."""
        if proposal.builtin is not None:
            return proposal
        registration = self._channel.registration(proposal.account, proposal.feature)
        if (
            registration and registration.builtin
            and proposal.readable(self._settings, self._owner)
            and await self._channel.has_task_receipt(key, proposal)
            and self._owner in await self._channel.users(self._owner)
            and self._channel.registration(proposal.account, proposal.feature) is registration
        ):
            # Still require the adapter's normal authorized readback.
            return replace(proposal, builtin=True)
        return proposal

    def _result_current(self, registration: Registration, proposal: Proposal) -> bool:
        return self._registration(proposal) is registration and (
            not proposal.meeting or accounts.calendar_review_available(
                self._channel.hass, self._settings, proposal.account
            )
        )

    async def _lookup(
        self, registration: Registration, key: str, proposal: Proposal
    ) -> tuple[Outcome, set[str]]:
        """Revalidate the caller and adapter after the read-only provider call."""
        if not self._channel.selected(self._owner):
            return Outcome.UNKNOWN, set()
        try:
            result = await registration.handler.reconcile(key, proposal)
        except Exception:
            result = Outcome.UNKNOWN
        users = await self._channel.users(self._owner)
        if not self._result_current(registration, proposal):
            result = Outcome.UNKNOWN
        return result, users

    def _discard_retries(self, proposal: Proposal) -> bool:
        """Older stores can contain an open retry of a now confirmed write."""
        removed = False
        for key, other in list(self._book.pending.items()):
            if other.uncertain:
                continue
            match = other.proposal.retry_match(proposal, uncertain=False)
            if match is not False:
                # Require fresh review even for an ambiguous draft we keep.
                self._retire_card(key)
            if match is True:
                del self._book.pending[key]
                removed = True
        return removed

    async def _block_private_retry(self, prior: Proposal) -> Never:
        """Keep blocking duplicates when the requester cannot see the confirmed outcome."""
        if self._discard_retries(prior):
            await self._channel.save(self._book)
        raise Problem("unavailable")

    def _receipt_snapshot(self, prior: Proposal, current: Proposal) -> Proposal:
        """Receipt digests can include verification details specific to a connection."""
        if prior.account == current.account and prior.matches(self._settings):
            return prior
        return current

    async def _check_other_owners(self, registration: Registration, request: Request) -> None:
        """Keep another owner's verification details and outcome private."""
        proposal = request.proposal
        matches = self._channel.other_attempts(proposal)
        if matches is None:
            raise Problem("unavailable")
        for owner_key, key, prior in matches:
            if (
                not prior.binding or not prior.dispatchable()
                or prior.builtin != registration.builtin or not prior.same_write(proposal)
            ):
                raise Problem("unavailable")
            # Only a built-in adapter may check the previous owner's exact snapshot.
            lookup = self._receipt_snapshot(prior, proposal) if registration.builtin else proposal
            result, users = await self._lookup(registration, key, lookup)
            result = _outcome(result)
            if (
                not self._allowed(request, users)
                or (result is not Outcome.APPLIED and result is not Outcome.NOT_APPLIED)
                or not await self._can_proceed(request, registration)
            ):
                raise Problem("unavailable")
            await self._channel.clear_elsewhere(
                owner_key, key, prior, block=result is Outcome.APPLIED,
            )
            if result is Outcome.APPLIED:
                await self._block_private_retry(prior)
            if not await self._can_proceed(request, registration):
                raise Problem("unavailable")

    async def _check_previous(self, registration: Registration, request: Request) -> None:
        """A binding change cannot turn an ambiguous attempt into a safe retry."""
        p = request.proposal
        if self._book.is_blocked(p):
            await self._block_private_retry(p)
        for other in self._book.pending.values():
            if not other.proposal.blocks_retry(p, uncertain=other.uncertain):
                continue
            if other.proposer != request.proposer or (
                p.feature == "calendars" and other.proposal.builtin != p.builtin
            ):
                raise Problem("unavailable")
            if other.uncertain:
                # Active attempts belong to the owner's Check result flow.
                raise Problem("uncertain")
        ambiguous = False
        for key, prior in list(self._book.unresolved.items()):
            if not prior.blocks_retry(request.proposal):
                continue
            caller = self._book.meeting_callers.get(key)
            private = (
                (caller is not None and caller != digest(key + request.proposer))
                or (caller is None and prior.builtin is not False)
                or (p.feature == "calendars" and prior.builtin != p.builtin)
            )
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
                if private:
                    raise Problem("unavailable")
                ambiguous = True
                continue
            lookup = self._receipt_snapshot(prior, request.proposal)
            result, users = await self._lookup(registration, key, lookup)
            result = _outcome(result)
            if not self._allowed(request, users):
                raise Problem("unavailable")
            if result is not Outcome.APPLIED and (
                unknown_owner or result is not Outcome.NOT_APPLIED
            ):
                raise Problem("unavailable" if private else "uncertain")
            if result is Outcome.APPLIED:
                self._discard_retries(prior)
                if private:
                    if unknown_owner:
                        # Digest the task with the adapter ownership proven by its receipt.
                        self._book.unresolved[key] = prior
                    await self._channel.save(self._book, resolved=key, block=True)
                    raise Problem("unavailable")
            await self._channel.save(self._book, resolved=key)
            if not await self._can_proceed(request, registration):
                raise Problem("unavailable")
            if result is Outcome.APPLIED:
                raise Problem("applied")
        if ambiguous:
            raise Problem("uncertain")
        await self._check_other_owners(registration, request)

    async def _intake(self, proposer, proposal, expected=None):
        if self._channel.closed:
            raise Problem("unavailable")
        await self._expire()
        if self._settings.owner_for(proposal.account) != self._owner:
            raise Problem("no_access")
        request = Request(proposer, proposal, _now() + LIFETIME)
        if not self._allowed(request, await self._channel.users(self._owner)):
            raise Problem("no_access")
        registration = self._registration(proposal)
        if registration is None or (expected is not None and registration is not expected):
            raise Problem("unavailable")
        # A successful deletion or insert can invalidate the original selection.
        await self._check_previous(registration, request)
        return request, registration

    async def check_meeting(
        self, proposer: str, proposal: Proposal, handler: Handler
    ) -> Registration:
        """Check before availability. Enqueue repeats intake with the same registration."""
        async with self._lock:
            registration = self._registration(proposal)
            if not registration or registration.handler is not handler:
                raise Problem("unavailable")
            await self._intake(proposer, proposal, registration)
            return registration

    def unchecked_guests(self, key: str) -> tuple[str, ...]:
        """The queue refreshes a proposal and records these guests for its owner."""
        request = self._book.pending.get(key)
        return request.proposal.meeting.unchecked if request else ()

    async def propose(self, proposer: str, proposal: Proposal, *, expected=None, task_fields=()) -> str:
        """Persist a proposal from a trusted HA caller. Never execute at intake."""
        async with self._lock:
            if proposal.contact and proposal.contact.receipt is not None:
                raise Problem("invalid_contact")
            request, registration = await self._intake(proposer, proposal, expected)
            refreshed = await self._refresh(registration, request)
            if refreshed is None or not await self._can_proceed(request, registration, refreshed):
                raise Problem("unavailable")
            current = request.proposal = refreshed.proposal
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
                new_task_fields = set(task_fields).difference(prior.requester_task_fields or ())
                if prior.proposal == current and not new_task_fields:
                    await self._show(prior, refreshed=refreshed)
                else:
                    await self._revise(
                        prior, refreshed, editor=proposer if task_fields else None, supplied_fields=task_fields,
                    )
                return prior.id
            if len(self._book.pending) + len(self._book.unresolved) >= MAX_PENDING:
                raise Problem("unavailable")
            if current.builtin and current.feature == "mail":
                request.requester_mail_fields = tuple(draft_values(current))
            if task_fields:
                request.requester_task_fields = task_fields
            if current.contact:
                request.requester_contact_fields = tuple(sorted(author_keys(current.contact.change)))
            self._book.pending[request.id] = request
            await self._channel.save(self._book)
            await self._show(request, refreshed=refreshed)
            return request.id

    def _button_token(self, action: str) -> str:
        """Keep the in-memory action map while adding a non-secret route hint."""
        if action.startswith((DECIDE, PAGE)):
            return action
        if action.startswith(VIEW):
            return callback_token(NAV, "v" + status_key(action[len(VIEW):])[:16])
        if action == COMMAND:
            section = "home"
        elif action.startswith(PREFIX):
            section = action[len(PREFIX):]
            if section not in (*SECTIONS, "pending", "recent", "watch_title"):
                section = "home"
        else:
            section = "home"
        return callback_token(NAV, "s" + section)

    async def _send(self, screen: Screen) -> int | None:
        """Only a callback under the queue lock can replace a delivered screen."""
        target = None if screen.force_reply else self._reply_to
        if target is not None:
            # Invalidate even on fallback. The original keyboard might still be visible.
            if self._pages.current and self._pages.current.message_id == target:
                self._pages.retire()
            for key, card in list(self._cards.items()):
                if card.message_id == target:
                    self._retire_card(key)
        # Revisiting the same menu or request must never revive an old button.
        rows = []
        mapping = {}
        for row in screen.rows:
            buttons = []
            for button in (row,) if isinstance(row, str) else row:
                label, action = split_button(button)
                token = self._button_token(action)
                mapping[token] = action
                buttons.append(f"{label}:{token}")
            rows.append(buttons[0] if isinstance(row, str) else tuple(buttons))

        # Telegram can deliver a tap before we get the message ID back.
        self._inflight = frozenset(mapping)
        try:
            sent = await self._channel.send(replace(screen, rows=rows), target)
            if sent is not None:
                self._deliveries += 1
                # Retire the original keyboard on fallback and renew an edited screen's place.
                if target is not None:
                    self._screens.pop(target, None)
                    self._replaced.pop(target, None)
                    if sent == target:
                        self._delivered_cards.pop(target, None)
                    else:
                        self._replaced[target] = sent, self._pressed
                        if len(self._replaced) > 128:
                            del self._replaced[next(iter(self._replaced))]
                self._screens[sent] = mapping
                if len(self._screens) > 128:
                    del self._screens[next(iter(self._screens))]
            return sent
        finally:
            self._inflight = frozenset()

    async def _show(
        self, request: Request, notice: str = "", *, refreshed: Refreshed | None = None,
        edit_error: bool = False,
    ) -> bool:
        self._retire_card(request.id)
        if not self._visible(request, await self._channel.users(self._owner)):
            return False
        p = request.proposal
        # Even a reject-only card expires when the registration changes.
        registration = self._channel.registration(p.account, p.feature)
        if (refreshed and refreshed.registration is not registration) or (
            edit_error and self._registration(p) is None
        ):
            return False
        menu = self._channel.menu
        verified = True
        conflict = False
        if not request.uncertain and p.meeting:
            # Never reuse a refresh across callbacks, even for the same draft.
            if refreshed is None and registration:
                refreshed = await self._refresh(registration, request, allow_conflict=True)
                if (
                    not self._visible(request, await self._channel.users(self._owner))
                    or self._registration(p) is not registration
                ):
                    return False
            if request.expires <= _now():
                await self._expire()
                return False
            if (
                refreshed and refreshed.proposal != p and refreshed.verifies(p, registration)
                and self._book.pending.get(request.id) is request
            ):
                if not edit_error:
                    return await self._revise(request, refreshed)
                request = replace(request, proposal=refreshed.proposal)
            verified = refreshed is not None and refreshed.verifies(p, registration, allow_conflict=True)
            conflict = verified and refreshed.conflict
        elif not request.uncertain and p.contact and refreshed is None:
            refreshed = await self._refresh(registration, request) if registration else None
            verified = (
                refreshed is not None and await self._can_proceed(request, registration, refreshed)
                and request.expires > _now()
            )
            if verified and refreshed.proposal != p and not edit_error:
                return await self._revise(request, refreshed)
        if edit_error and not verified:
            return False
        screen = (
            menu.detail(request, notice, conflict=conflict) if verified
            else menu.back(menu.label("unavailable"))
        )
        if verified and notice == "telegram_outdated" and not screen.fits():
            # The request and its buttons matter more than this notice.
            screen = menu.detail(request, conflict=conflict)
        verbs = ("reject", "defer")
        if request.uncertain:
            # A retained attempt needs a read-only way out even if labels grew.
            if not screen.fits():
                screen = menu.back(menu.label("uncertain"))
            verbs = ("check",)
        elif conflict:
            verbs = ("edit_fields", "reject", "defer")
        elif verified:
            if not screen.fits() or not menu.can_display(request):
                # Apply the same size limits to reopened drafts as to new proposals.
                if edit_error:
                    return False
                screen = menu.back(menu.label("too_long"))
            elif p.contact and p.contact.incomplete:
                if _edit_fields(p):
                    verbs = ("edit_fields", *verbs)
            elif (p.meeting and p.action != "create") or (
                p.builtin and p.feature == "tasks" and p.action == "delete"
            ) or (p.contact and p.action == "delete"):
                verbs = ("approve", "reject", "defer")
            elif p.builtin is not None:
                edit = "edit_fields" if _edit_fields(p) else "edit"
                verbs = ("approve", "reject", edit, "defer")
        if (conflict or "approve" in verbs or "edit_fields" in verbs) and REVISION_FIELDS.get(request_action(p)):
            runner = self._watch_runner()
            if runner and runner.chat.enabled(self._owner):
                verbs = tuple(verb for verb in verbs if verb not in ("edit", "edit_fields"))
                voice = runner.config(self._owner).voice != "off"
                hint = menu.label("review_reply_voice_hint" if voice else "review_reply_hint")
                hinted = replace(screen, text=f"{screen.text}\n\n{hint}")
                if hinted.fits():
                    screen = hinted
        return await self._send_card(request, registration, screen, verbs)

    async def _send_card(self, request, registration, screen, verbs) -> bool:
        hint = status_key(request.id)[:16]
        buttons = {callback_token(DECIDE, hint, size=18): verb for verb in verbs}
        screen.rows[:0] = [
            self._channel.menu.card_button(verb, data) for data, verb in buttons.items()
        ]
        if message_id := await self._send(screen):
            self._cards[request.id] = Card(message_id, buttons, registration)
            self._remember_reply(message_id, request.id)
            return True
        return False

    def _remember_reply(self, message_id: int, request_id: str, field: str | None = None) -> None:
        self._delivered_cards.pop(message_id, None)
        self._delivered_cards[message_id] = request_id, field
        if len(self._delivered_cards) > 128:
            del self._delivered_cards[next(iter(self._delivered_cards))]

    async def _pending(self, notice: str = "", *, result: Request | None = None) -> None:
        users = await self._channel.users(self._owner)
        if users:
            visible = [
                r for r in self._book.pending.values() if self._visible(r, users)
            ]
            summary = ""
            if (
                result is not None and self._visible(result, users)
                and not (result.uncertain and (result.proposal.meeting or result.proposal.contact))
            ):
                summary = self._channel.menu.request_summary(result, uncertain=False)
            await self._send(self._channel.menu.pending(visible, notice, summary))

    async def _edit_error(self, request: Request, notice: str) -> None:
        if (
            self._book.pending.get(request.id) is request and not request.uncertain
            and request.expires > _now() and await self._show(request, notice, edit_error=True)
        ):
            return
        await self._pending(notice)

    async def _menu_action(self, section, account, registration, action) -> Submission | None:
        feature = SECTIONS[section]
        if action.prompt:
            await self._send_prompt(action.prompt, account, feature, registration, action=action)
            return None
        return partial(self._submit_menu, account, feature, registration, action, "")

    def _stale_section(self, value: str) -> bool:
        if value in (COMMAND, PREFIX + "pending", PREFIX + "recent"):
            return False
        if value == PREFIX + "watch_title":
            runner = self._watch_runner()
            return runner is None or not runner.chat.enabled(self._owner)
        feature = SECTIONS.get(value[len(PREFIX):])
        return not feature or not any(self._pages.targets(feature))

    @staticmethod
    def _valid_hint(hint: str) -> bool:
        return len(hint) == 16 and all(char in "0123456789abcdef" for char in hint)

    def _request_by_hint(self, hint: str) -> Request | None:
        if not self._valid_hint(hint):
            return None
        matches = [
            request for request in self._book.pending.values()
            if status_key(request.id)[:16] == hint
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _section_action(section: str) -> str | None:
        if section == "home":
            return COMMAND
        if section in (*SECTIONS, "pending", "recent", "watch_title"):
            return PREFIX + section
        return None

    async def _show_home(self, *, retire: bool = True):
        if retire:
            self._pages.retire()
        sections = [
            key for key, feature in SECTIONS.items()
            if any(self._pages.targets(feature))
        ]
        runner = self._watch_runner()
        if runner and runner.chat.enabled(self._owner):
            sections.append("watch_title")
        await self._send(self._channel.menu.home(sections))
        return runner

    def _superseded(self, incoming: Incoming) -> bool:
        """Telegram refused to edit this message, and the one sent instead still works."""
        sent, pressed = self._replaced.get(incoming.message_id, (None, ""))
        if sent not in self._screens:
            return False
        if incoming.value == pressed:
            return True
        # Another button of a request card that is no longer on screen must still work.
        parsed = parse_callback_token(incoming.value)
        request = self._request_by_hint(parsed[1] or "") if parsed and parsed[0] == DECIDE else None
        card = self._cards.get(request.id) if request is not None else None
        return request is None or card is not None and card.message_id == sent

    def _immediate_kind(self, incoming: Incoming) -> str | None:
        """Return the answer for a stale press that needs no lock or screen."""
        if self._channel.closed:
            return "closed" if self._channel.active_snapshot(self._owner) else None
        if not self._channel.selected(self._owner) or incoming.value in self._inflight:
            return None
        if incoming.value.startswith(WATCH_CALLBACK):
            return None
        message_id = incoming.message_id
        screens = self._screens.get(message_id) if message_id is not None else None
        value = incoming.value
        if screens is not None and value in screens:
            parsed = parse_callback_token(screens[value])
            if parsed and parsed[0] == DECIDE and parsed[1] and self._valid_hint(parsed[1]):
                request = self._request_by_hint(parsed[1])
                if request is None or (not request.uncertain and request.expires <= _now()):
                    return "decided"
            return None
        parsed = parse_callback_token(value)
        if screens is None:
            if parsed and parsed[0] == DECIDE and parsed[1] and self._valid_hint(parsed[1]):
                request = self._request_by_hint(parsed[1])
                if request is None or (not request.uncertain and request.expires <= _now()):
                    return "decided"
            return "used" if self._superseded(incoming) else None
        if value.startswith(PAGE):
            current = self._pages.current
            return "used" if current is not None and current.message_id == message_id else None
        if parsed is not None and parsed[0] == DECIDE:
            hint = parsed[1]
            if not hint or not self._valid_hint(hint):
                return "used"
            request = self._request_by_hint(hint)
            if request is None or (not request.uncertain and request.expires <= _now()):
                return "decided"
            card = self._cards.get(request.id)
            if card is not None and card.message_id == message_id:
                return "used"
            if message_id not in self._delivered_cards:
                return "used"
            if card is None and request.uncertain and self._lock.locked():
                return "used"
            return None
        return "used"

    def is_known_stale(self, incoming: Incoming) -> bool:
        """Only bypass the queue when this token needs no screen."""
        if incoming.callback_id is None or incoming.chat_id != self._channel.chat_id:
            return False
        if self._channel.closed:
            return self._channel.active_snapshot(self._owner)
        if not self._channel.selected(self._owner) or incoming.value in self._inflight:
            return False
        if incoming.value.startswith(WATCH_CALLBACK):
            return False
        return self._immediate_kind(incoming) is not None

    async def answer_stale(self, incoming: Incoming) -> bool:
        if not self._channel.active_snapshot(self._owner):
            return False
        if incoming.callback_id is None or incoming.chat_id != self._channel.chat_id:
            return True
        users = await self._channel.users(self._owner, allow_closed=self._channel.closed)
        if not users:
            return self._channel.active_snapshot(self._owner)
        kind = "closed" if self._channel.closed else self._immediate_kind(incoming)
        if kind == "used":
            await self._channel.answer(incoming.callback_id, label="telegram_used")
        elif kind == "decided":
            await self._channel.answer(incoming.callback_id, stale=True, label="telegram_decided")
        else:
            await self._channel.answer(
                incoming.callback_id, stale=True, allow_closed=self._channel.closed,
            )
        return True

    async def _answer_callback(
        self, incoming: Incoming, *, alert: str | None = None, label: str | None = None
    ) -> None:
        if incoming.callback_id is None:
            return
        try:
            if alert is not None:
                await self._channel.answer(incoming.callback_id, stale=True, label=alert)
            else:
                await self._channel.answer(incoming.callback_id, label=label)
        except (Problem, TimeoutError):
            pass

    async def _redraw(self, request: Request, notice: str = "") -> None:
        # A refresh can deliver a size warning instead of the card. Keep it.
        before = self._deliveries
        if not await self._show(request, notice) and self._deliveries == before:
            waiting = request.id in self._book.pending
            await self._pending("unavailable" if waiting else "telegram_decided")

    async def _stale_decision(self, incoming: Incoming, hint: str, users: set[str]) -> None:
        request = self._request_by_hint(hint)
        if request is None:
            await self._answer_callback(incoming, alert="telegram_decided")
            return
        users = await self._channel.users(self._owner)
        if not self._visible(request, users):
            await self._answer_callback(incoming, alert="telegram_decided")
            return
        message_id = incoming.message_id
        card = self._cards.get(request.id)
        if (
            card is not None and card.message_id == message_id
            or message_id in self._screens and message_id not in self._delivered_cards
        ):
            await self._answer_callback(incoming, label="telegram_used")
            return
        await self._answer_callback(incoming)
        await self._redraw(request, "telegram_outdated")

    async def _stale_callback(self, incoming: Incoming, users: set[str]) -> None:
        value, message_id = incoming.value, incoming.message_id
        if value.startswith(PAGE):
            if message_id in self._screens:
                current = self._pages.current
                if current is not None and current.message_id == message_id:
                    await self._answer_callback(incoming, label="telegram_used")
                    return
            await self._answer_callback(incoming)
            await self._show_home(retire=False)
            return
        parsed = parse_callback_token(value)
        if parsed is not None and parsed[0] == DECIDE:
            hint = parsed[1]
            if hint and self._valid_hint(hint):
                await self._stale_decision(incoming, hint, users)
                return
        elif (
            message_id not in self._screens and parsed is not None
            and parsed[0] == NAV and parsed[1]
        ):
            hint = parsed[1]
            if hint.startswith("s"):
                logical = self._section_action(hint[1:])
                if logical == COMMAND:
                    await self._answer_callback(incoming)
                    await self._show_home(retire=False)
                    return
                if logical is not None and not self._stale_section(logical):
                    await self._answer_callback(incoming)
                    await self._handle(replace(incoming, value=logical, callback_id=None), users)
                    return
                await self._answer_callback(incoming)
                await self._show_home(retire=False)
                return
            if hint.startswith("v") and self._valid_hint(hint[1:]):
                request = self._request_by_hint(hint[1:])
                if request is not None:
                    fresh = await self._channel.users(self._owner)
                    if self._visible(request, fresh):
                        await self._answer_callback(incoming)
                        await self._redraw(request)
                        return
                await self._answer_callback(incoming)
                await self._pending("telegram_decided")
                return
        if message_id in self._screens:
            await self._answer_callback(incoming, label="telegram_used")
            return
        await self._answer_callback(incoming)
        await self._show_home(retire=False)

    def _watch_runner(self):
        runtime = watch.get_runtime(self._channel.hass)
        if runtime is not None and runtime.entry is self._channel.entry:
            return runtime.runner
        return None

    async def _unsupported(self, incoming: Incoming) -> bool:
        async with self._lock:
            if not self._channel.selected(self._owner):
                return self._channel.closed
            if incoming.chat_id != self._channel.chat_id:
                return True
            runner = self._watch_runner()
            if not runner or not runner.chat.enabled(self._owner):
                return True
            group = incoming.media_group_id
            if group is not None and group in self._seen_media:
                return True
            if not await self._channel.users(self._owner):
                return self._channel.closed or self._channel.selected(self._owner)
            if group is not None:
                self._seen_media[group] = None
                if len(self._seen_media) > 128:
                    del self._seen_media[next(iter(self._seen_media))]
            self._reply_to = None
            try:
                await self._send(Screen(self._channel.menu.label("telegram_unsupported")))
            finally:
                self._reply_to = None
            return True

    async def receive(self, incoming: Incoming) -> bool:
        """Only a superseded registry can retry. A failed owner Store is terminal."""
        if self.is_known_stale(incoming):
            return await self.answer_stale(incoming)
        runner = self._watch_runner()
        if incoming.unsupported:
            if not self._channel.selected(self._owner):
                return self._channel.closed
            if incoming.chat_id != self._channel.chat_id:
                return True
            if not runner or not runner.chat.enabled(self._owner):
                return True
            return await self._unsupported(incoming)
        if incoming.callback_id and incoming.value.startswith(WATCH_CALLBACK):
            if not self._channel.selected(self._owner):
                return await self.answer_stale(incoming)
            if incoming.chat_id != self._channel.chat_id:
                return True
            if runner is None:
                return await self.answer_stale(incoming)
            runner.launch(runner.chat.callback, self._owner, incoming)
            return True
        if (
            incoming.voice is not None or incoming.files or (
                incoming.callback_id is None and incoming.reply_to is None
                and (incoming.forwarded or incoming.value != COMMAND)
            )
        ):
            if not self._channel.selected(self._owner):
                return self._channel.closed
            if incoming.chat_id == self._channel.chat_id and runner and runner.chat.enabled(self._owner):
                runner.chat.enqueue(self._owner, incoming)
            return True
        if (
            incoming.reply_to is not None and not incoming.forwarded and self._channel.selected(self._owner)
            and incoming.chat_id == self._channel.chat_id and runner and runner.chat.awaits_voice(self._owner)
        ):
            # The earlier voice message comes first.
            runner.chat.enqueue(self._owner, incoming, reply=True)
            return True

        return await self._receive_interaction(incoming, runner) is not False

    async def queued_reply_needs_assistant(self, incoming: Incoming) -> bool:
        """Handle an owner reply from the chat queue or continue the current Watch turn."""
        return await self._receive_interaction(incoming, self._watch_runner(), queued=True) is None

    async def _receive_interaction(self, incoming, runner, *, queued=False) -> bool | None:
        """Return None when Watch should continue a queued turn inline."""
        async def converse():
            runner.chat.enqueue(self._owner, incoming)

        async with self._lock:
            if not self._channel.selected(self._owner):
                # A Store write may have failed while this callback waited for the lock.
                if incoming.callback_id is not None:
                    return await self.answer_stale(incoming)
                return self._channel.closed
            if incoming.chat_id != self._channel.chat_id:
                return True
            self._pressed = incoming.value if incoming.callback_id is not None else ""
            if incoming.callback_id is not None:
                if self._text_prompt is not None and incoming.value == self._text_prompt.button:
                    # A double tap must not cancel the prompt that the first tap opened.
                    if not await self._channel.users(self._owner):
                        return self._channel.closed or self._channel.selected(self._owner)
                    await self._answer_callback(incoming, label="telegram_used")
                    return True
                logical = self._screens.get(incoming.message_id, {}).get(incoming.value)
                if logical is not None:
                    incoming = replace(incoming, value=logical)
                else:
                    try:
                        await self._expire()
                    except RuntimeError:
                        return await self.answer_stale(incoming)
                    if not self._channel.selected(self._owner):
                        return await self.answer_stale(incoming)
                    users = await self._channel.users(self._owner)
                    if not users:
                        return self._channel.closed or self._channel.selected(self._owner)
                    if self._superseded(incoming):
                        # An earlier tap sent another message while this one waited for the lock.
                        await self._answer_callback(incoming, label="telegram_used")
                        return True
                    self._reply_to = None if queued else incoming.message_id
                    self._text_prompt = None
                    try:
                        await self._stale_callback(incoming, users)
                    finally:
                        self._reply_to = None
                    return True
            try:
                await self._expire()
            except RuntimeError:
                if incoming.callback_id is not None:
                    return await self.answer_stale(incoming)
                return self._channel.closed
            if not self._channel.selected(self._owner):
                return self._channel.closed
            users = await self._channel.users(self._owner)
            if not users:
                return self._channel.closed or self._channel.selected(self._owner)
            self._reply_to = None if queued else incoming.message_id
            submit = None
            try:
                if incoming.reply_to is not None:
                    watch_enabled = runner and runner.chat.enabled(self._owner)
                    if queued and not watch_enabled:
                        return True
                    if watch_enabled and not queued and not incoming.forwarded and is_bot_command(incoming.value):
                        return True
                    target = self._delivered_cards.get(incoming.reply_to)
                    prompt_reply = (
                        incoming.reply_to in self._prompt_messages
                        or watch_enabled and target is not None and target[1] is not None
                        or incoming.reply_from_bot and incoming.reply_text in _PROMPT_TEXTS
                    )
                    if watch_enabled and (incoming.forwarded or not prompt_reply):
                        submit = converse
                    elif prompt_reply and not incoming.forwarded:
                        submit = await self._receive_reply(
                            incoming, users,
                            converse=converse if watch_enabled and runner.chat.accepts(incoming) else None,
                        )
                elif incoming.callback_id is not None or incoming.value == COMMAND:
                    self._text_prompt = None
                    submit = await self._handle(incoming, users)
            finally:
                self._reply_to = None
        # Chat and menu submissions can both acquire the queue lock.
        if queued and submit is converse:
            return None
        if submit is not None:
            await submit()
        return True

    async def _handle(self, incoming: Incoming, users: set[str]) -> Submission | None:
        value = incoming.value
        if value.startswith(DECIDE):
            await self._consume(incoming, users)
            return None

        menu = self._channel.menu
        if value.startswith(VIEW):
            request = self._book.pending.get(value[len(VIEW):])
            if not request or not self._visible(request, users):
                await self._answer_callback(incoming)
                await self._pending("telegram_decided")
                return None
            await self._answer_callback(incoming)
            if not await self._channel.users(self._owner):
                return None
            await self._show(request)
            return None
        if value.startswith(PAGE):
            if self._pages.stale(incoming.message_id, value):
                await self._answer_callback(incoming)
                await self._show_home()
                return None
            await self._answer_callback(incoming)
            if not await self._channel.users(self._owner):
                return None
            try:
                submit = await self._pages.open(incoming.message_id, value)
            except (Problem, TimeoutError) as err:
                await self._menu_error(err)
                return None
            if self._text_prompt is not None:
                self._text_prompt = replace(self._text_prompt, button=value)
            return submit
        if self._stale_section(value):
            await self._answer_callback(incoming)
            await self._show_home()
            return None
        await self._answer_callback(incoming)
        if not await self._channel.users(self._owner):
            return None
        if value == COMMAND:
            runner = await self._show_home()
            if runner and incoming.callback_id is None:
                runner.launch(runner.chat.flush_notices, self._owner)
        elif value == PREFIX + "watch_title":
            if runner := self._watch_runner():
                runner.launch(runner.chat.show, self._owner)
        elif value == PREFIX + "pending":
            await self._pending()
        elif value == PREFIX + "recent":
            decisions = [
                d for d in self._book.history
                if self._settings.owner_for(d.account) == self._owner
                and d.matches(self._settings)
                and (d.feature != "calendars" or self.serving(
                    d.account, d.feature, builtin=bool(d.meeting_key)
                ))
                and (
                    d.feature != "calendars" or not d.meeting_key
                    or accounts.calendar_review_available(self._channel.hass, self._settings, d.account)
                )
                and self._settings.can_read(
                    d.account, self._owner, d.feature, calendar=d.calendar
                )
            ]
            await self._send(menu.recent(decisions))
        else:
            await self._pages.browse(value[len(PREFIX):])
        return None

    async def _consume(self, incoming: Incoming, users: set[str]) -> None:
        value, message_id = incoming.value, incoming.message_id
        for key, card in list(self._cards.items()):
            if card.message_id != message_id or value not in card.buttons:
                continue
            verb = card.buttons[value]
            request = self._book.pending.get(key)
            self._retire_card(key)
            if request is None:
                await self._stale_callback(incoming, users)
                return
            p = request.proposal
            recovery = verb in ("reject", "defer", "check")
            registration = self._channel.registration(p.account, p.feature)
            if card.registration is not registration:
                fresh = await self._channel.users(self._owner)
                if self._visible(request, fresh, recovery=recovery):
                    await self._answer_callback(incoming)
                    await self._redraw(request, "telegram_outdated")
                else:
                    await self._answer_callback(incoming, alert="telegram_decided")
                return
            if not self._visible(request, users, recovery=recovery):
                await self._answer_callback(incoming, alert="telegram_decided")
                return
            if incoming.callback_id:
                await self._answer_callback(incoming)
                users = await self._channel.users(self._owner)
                if (
                    not self._visible(request, users, recovery=recovery)
                    or card.registration is not self._channel.registration(p.account, p.feature)
                ):
                    return
            if request.uncertain:
                if verb == "check":
                    await self._reconcile(request)
                return
            if request.expires <= _now():
                await self._expire()
                await self._pending("telegram_decided")
                return
            if verb == "defer":
                await self._pending()
            elif verb == "reject":
                await self._reject(request)
            elif verb == "edit":
                await self._prompt(request, button=value)
            elif verb == "edit_fields":
                await self._pick_field(request)
            elif verb == "edit_back":
                await self._show(request)
            elif verb in _FIELD_PROMPTS:
                await self._prompt(request, verb, button=value)
            elif verb in ("edit_clear_guests", "edit_clear_location"):
                await self._edit_field(request, verb, "")
            elif verb == "approve":
                await self._approve(request)
            return
        if incoming.callback_id is not None:
            await self._stale_callback(incoming, users)

    async def _reject(self, request, *, notice: str = "rejected"):
        self._retire_card(request.id)
        self._book.finish(request, "rejected", _now())
        await self._channel.save(self._book)
        await self._pending(notice, result=request)

    async def _pick_field(self, request: Request) -> None:
        p = request.proposal
        registration = self._registration(p)
        if not registration:
            return
        if p.meeting:
            refreshed = await self._refresh(registration, request, allow_conflict=True)
            if (
                not refreshed or not await self._can_proceed(
                    request, registration, refreshed, allow_conflict=True,
                )
                or request.expires <= _now()
            ):
                await self._pending("unavailable")
                return
        await self._send_card(
            request, registration, Screen(self._channel.menu.label("edit_choose")),
            (*_edit_fields(p), "edit_back"),
        )

    async def _prompt(self, request: Request, field: str = "", *, button: str = "") -> None:
        registration = self._registration(request.proposal)
        if not registration:
            return
        p = request.proposal
        await self._send_prompt(
            (field or "edit") + "_prompt", p.account, p.feature, registration,
            request=request, field=field, button=button,
        )

    async def _send_prompt(self, label, account, feature, registration, **details):
        prompt = Screen(self._channel.menu.label(label), force_reply=True)
        if message_id := await self._send(prompt):
            active = self._text_prompt = Prompt(message_id, account, feature, registration, **details)
            self._prompt_messages.append(message_id)
            if active.request is not None:
                field = active.field.removeprefix("edit_") or (
                    "body" if feature == "mail" and active.request.proposal.builtin else "content"
                )
                self._remember_reply(message_id, active.request.id, field)

    async def _receive_reply(self, incoming, users, *, converse: Submission | None = None) -> Submission | None:
        prompt = self._text_prompt
        if prompt is not None and prompt.message_id == incoming.reply_to:
            self._text_prompt = None
            if self._channel.registration(prompt.account, prompt.feature) is prompt.registration:
                if prompt.action:
                    if not incoming.value.strip():
                        await self._menu_error(Problem("menu_empty_reply"))
                        return None
                    return partial(
                        self._submit_menu, prompt.account, prompt.feature, prompt.registration,
                        prompt.action, incoming.value,
                    )
                request = prompt.request
                if (
                    request and self._book.pending.get(request.id) is request
                    and self._visible(request, users, recovery=False)
                ):
                    if prompt.field:
                        return await self._edit_field(request, prompt.field, incoming.value, converse=converse)
                    await self._edit(request, incoming.value)
                    return None
        if converse is not None and (target := self._delivered_cards.get(incoming.reply_to)):
            key, field = target
            request = self._book.pending.get(key)
            if field and request and not request.uncertain and self._visible(request, users, recovery=False):
                return converse
        await self._menu_error(Problem("menu_stale_reply"))
        return None

    async def _submit_menu(self, account, feature, registration, action, text):
        try:
            if (
                not self._channel.selected(self._owner)
                or self._channel.registration(account, feature) is not registration
            ):
                raise Problem("stale")
            await action.submit(text)
        except (Problem, TimeoutError) as err:
            async with self._lock:
                if await self._channel.users(self._owner):
                    await self._menu_error(err)

    async def _menu_error(self, err):
        menu = self._channel.menu
        key = str(err)
        if key in ("stale", "stale_task", "select_again"):
            key = "telegram_stale"
        elif key not in (
            "invalid_task", "menu_bad_day", "menu_empty_reply", "menu_stale_reply",
            "meeting_conflict", "too_long", "uncertain",
        ):
            key = "unavailable"
        await self._send(menu.back(menu.label(key)))

    async def _edit(self, request: Request, content: str) -> None:
        registration = self._registration(request.proposal)
        if registration:
            if not content.strip():
                await self._edit_error(request, "menu_empty_reply")
                return
            if request.proposal.feature == "mail" and request.proposal.builtin:
                try:
                    content = body(content)
                except Problem:
                    await self._edit_error(request, "mail_content")
                    return
            draft = replace(request.proposal, content=content)
            await self._apply_edit(request, registration, draft, "content")
            return
        await self._pending("unavailable")

    def _field_draft(self, p: Proposal, field: str, text: str) -> Proposal:
        if p.meeting:
            _, entry = accounts.connection(self._channel.hass, p.account)
            adapter = entry.runtime_data.meetings
            if adapter is None:
                raise Problem("unavailable")
            return adapter.edit_draft(p, field.removeprefix("edit_"), text)
        if field == "edit_subject":
            return replace(p, title=subject(text))
        if field == "edit_body":
            return replace(p, content=body(text))
        if p.contact:
            value = "" if text == "/clear" else text
            return replace(p, contact=revise_contact(
                p.contact, {field.removeprefix("edit_"): value}, create=p.action == "create",
            ))
        draft = replace(p, title=text) if field == "edit_title" else replace(p, content=text)
        if not text.strip() and field == "edit_notes":
            raise Problem("menu_empty_reply")
        task_data.validate_fields(draft.title, draft.content, draft.scheduled, draft.deadline)
        return draft

    async def _edit_field(
        self, request: Request, field: str, text: str, *, converse: Submission | None = None,
    ) -> Submission | None:
        p = request.proposal
        registration = self._registration(p)
        if not registration or field not in _edit_fields(p):
            await self._pending("unavailable")
            return
        try:
            draft = self._field_draft(p, field, text)
        except Problem as err:
            if converse is not None and isinstance(err, EditFormatError):
                return converse
            key = str(err)
            if key not in (
                "edit_bad_title", "edit_bad_time", "edit_guest_duplicate", "edit_guest_limit",
                "edit_guest_self", "invalid_email", "invalid_task", "invalid_contact", "contact_name", "mail_content",
                "menu_empty_reply", "too_long", "yandex_organizer",
            ):
                key = "unavailable"
            await self._edit_error(request, key)
            return
        attr = "title" if field in ("edit_title", "edit_subject") else "content"
        await self._apply_edit(request, registration, draft, attr, field=field)

    async def _apply_edit(self, request, registration, draft, attr, *, field=""):
        if draft.feature == "mail" and self._duplicate(request, draft):
            await self._edit_error(request, "unavailable")
            return
        edited = replace(request, proposal=draft)
        try:
            refreshed = await self._refresh(registration, edited, editing=True)
        except Problem:
            if await self._can_proceed(edited, registration) and request.expires > _now():
                await self._edit_error(request, "edit_busy")
                return
            refreshed = None
        if (
            refreshed is not None
            and getattr(refreshed.proposal, attr) == getattr(draft, attr)
            and (draft.contact is None or refreshed.proposal.contact.change == draft.contact.change)
            and await self._can_proceed(edited, registration, refreshed)
            and request.expires > _now()
        ):
            await self._revise(
                request, refreshed, from_edit=True, editor=self._owner,
                supplied_fields=(field.removeprefix("edit_"),) if draft.contact else (),
            )
            return
        await self._edit_error(request, "unavailable")

    def _duplicate(self, request: Request, current: Proposal) -> bool:
        return (
            self._channel.blocked_elsewhere(current)
            or self._book.is_blocked(current)
            or any(p.blocks_retry(current) for p in self._book.unresolved.values())
            or any(
                r is not request and r.proposal.blocks_retry(current, uncertain=r.uncertain)
                for r in self._book.pending.values()
            )
        )

    async def _revise(
        self, request: Request, refreshed: Refreshed, *, from_edit=False, report_error=False, editor=None,
        supplied_fields=(), on_saved=None,
    ) -> bool:
        current = refreshed.proposal
        revised = replace(request, proposal=current)
        if self._duplicate(request, current):
            notice = "unavailable"
        elif not self._channel.menu.can_display(revised):
            notice = "too_long"
        else:
            if current.builtin and current.feature == "mail":
                previous = draft_values(request.proposal)
                known = request.requester_mail_fields or ()
                author = self._owner if from_edit else editor
                revised.requester_mail_fields = tuple(
                    name for name, value in draft_values(current).items()
                    if (name in known and previous[name] == value)
                    or (
                        author == request.proposer
                        and (name in supplied_fields or (from_edit and previous[name] != value))
                    )
                )
            elif current.builtin and current.feature == "tasks":
                known = request.requester_task_fields or ()
                revised.requester_task_fields = tuple(
                    name for name, attr in TASK_REQUESTER_FIELDS.items()
                    if (name in known and getattr(request.proposal, attr) == getattr(current, attr))
                    or (editor == request.proposer and name in supplied_fields)
                ) or None
            elif current.contact:
                before = request.proposal.contact.change
                after = current.contact.change
                known = set(request.requester_contact_fields)
                keys = author_keys(after)
                if editor == request.proposer:
                    known.update(author_keys(after, supplied_fields) - author_keys(before, supplied_fields))
                revised.requester_contact_fields = tuple(sorted(keys & known))
            pending = {**self._book.pending, request.id: revised}
            await self._channel.save(replace(self._book, pending=pending))
            self._book.pending = pending
            # The caller can report the saved draft even if its deadline interrupts delivery.
            if on_saved is not None:
                on_saved()
            if report_error:
                try:
                    async with asyncio.timeout(_REVISION_CARD_SECONDS):
                        return await self._show(revised, "changed", refreshed=refreshed)
                except TimeoutError:
                    return False
            return await self._show(revised, "changed", refreshed=refreshed)
        if report_error:
            raise Problem(notice)
        if from_edit:
            await self._edit_error(request, notice)
        elif current.contact and notice == "too_long":
            await self._send_card(
                request, refreshed.registration, self._channel.menu.back(self._channel.menu.label(notice)),
                ("reject", "defer"),
            )
        else:
            await self._pending(notice)
        return False

    async def _approve(self, request: Request) -> None:
        registration = self._registration(request.proposal)
        if registration is None or self._duplicate(request, request.proposal):
            await self._pending("unavailable")
            return
        dispatch = _Dispatch(request, registration, self._owner, request.id)
        refreshed = await self._refresh(registration, request)
        if (
            refreshed is None or not await self._can_proceed(request, registration, refreshed)
            or not dispatch.matches(self._owner)
        ):
            await self._pending("unavailable")
            return
        if request.expires <= _now():
            await self._expire()
            return
        if refreshed.proposal.contact and refreshed.proposal.contact.unchanged:
            await self._result(request, Outcome.APPLIED)
            return
        if refreshed.proposal != request.proposal:
            await self._revise(request, refreshed)
            return
        if request.proposal.contact and (
            request.proposal.contact.incomplete or not self._channel.menu.can_display(request)
        ):
            await self._show(request, refreshed=refreshed)
            return

        # A crash or cancellation from this point leaves only a status check.
        if self._channel.blocked_elsewhere(request.proposal):
            await self._pending("unavailable")
            return
        request.uncertain = True
        await self._channel.save(self._book)
        if (
            not await self._can_proceed(request, registration, refreshed)
            or not dispatch.matches(self._owner)
            or not self._reserved(request, dispatch.key) or request.expires <= _now()
        ):
            await self._release(request, "unavailable")
            return
        self._dispatch = dispatch
        try:
            result = await registration.handler.execute(request.id, request.proposal)
        except Exception:
            result = Outcome.UNKNOWN
        finally:
            self._dispatch = None
        if _outcome(result) is Outcome.NOT_SUBMITTED and request.proposal.feature != "tasks":
            notice = "contact_write_refused" if isinstance(result, ContactResult) else "not_submitted"
            await self._release(request, notice)
            return
        if _outcome(result) is Outcome.APPLIED and (
            not self._allowed(request, await self._channel.users(self._owner))
            or not dispatch.matches(self._owner) or not self._reserved(request, dispatch.key)
            or not self._result_current(registration, request.proposal)
        ):
            result = Outcome.UNKNOWN
        await self._result(request, result)

    async def _release(self, request: Request, notice: str) -> None:
        """Persist a stopped attempt before offering a fresh manual decision."""
        saved = self._book.pending[request.id] = replace(request, uncertain=False)
        await self._channel.save(self._book)
        await self._expire()
        if (
            notice != "contact_write_refused" and request.proposal.contact
            and request.id in self._book.pending and await self._show(saved, notice)
        ):
            return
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
        self, request: Request, result: Outcome | ContactResult, *, checked_users: set[str] | None = None
    ) -> None:
        contact = result if request.proposal.contact and isinstance(result, ContactResult) else None
        if _outcome(result) is Outcome.APPLIED:
            self._book.finish(request, "applied", _now())
            self._discard_retries(request.proposal)
            await self._channel.save(self._book)
            if contact and contact.adjusted:
                target = self._reply_to
                try:
                    for screen in self._channel.menu.contact_result(request, contact):
                        await self._send(screen)
                        self._reply_to = None
                finally:
                    self._reply_to = target
            else:
                await self._pending(
                    "meeting_applied" if request.proposal.meeting else "applied",
                    result=replace(request, uncertain=False),
                )
        elif checked_users is not None and result is Outcome.NOT_APPLIED:
            if self._allowed(request, checked_users):
                self._book.pending[request.id] = replace(request, uncertain=False)
            else:
                self._book.finish(request, "not_applied", _now())
            await self._channel.save(self._book)
            await self._expire()
            await self._pending("not_applied")
        else:
            if contact and contact.receipt and contact.receipt != request.proposal.contact.receipt:
                details = replace(request.proposal.contact, receipt=contact.receipt)
                request.proposal = replace(request.proposal, contact=details)
                await self._channel.save(self._book)
            await self._show(request)
