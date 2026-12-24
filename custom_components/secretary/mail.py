"""Private mail search and proposal intake. No HA service or Assist write path."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import date

from .approvals import MAIL_REPLY, MAIL_SEND, Handler, Outcome, Proposal
from .mail_access import Gate
from .mail_model import (
    MailHit,
    Query,
    Recipients,
    body,
    draft_targets,
    locator,
    operation_id,
    subject,
    wire_message,
)
from .planner import Problem
from .settings import Account, Settings
from .telegram import get_reviews, register_builtin
from .telegram_ui import Listing, Row, plain

_MENU_MAIL = 7


@asynccontextmanager
async def _bounded():
    try:
        async with asyncio.timeout(45):
            yield
    except Problem:
        raise
    except Exception:
        # Protocol, header and transport exceptions can contain correspondence.
        raise Problem("mail_error") from None


def _caller(user_id):
    if not isinstance(user_id, str) or not user_id:
        raise Problem("no_access")
    return user_id


def _filter(messages, binding, query, subject_preview):
    hits = []
    for message in messages:
        try:
            hit = message.hit(binding, query, subject_preview=subject_preview)
        except Exception:
            # A malformed or ambiguous message cannot supply a reply target.
            continue
        if hit is not None:
            hits.append(hit)
            if len(hits) == query.limit:
                break
    return hits


def _shown_sender(hit):
    """The owner may see an address that has no name. Voice answers get its domain."""
    if hit.sender_name in ("", hit.sender.rpartition("@")[2]):
        return hit.sender
    return hit.sender_name if plain(hit.sender_name) else hit.sender


async def _hits(gate, query, section, subject_preview=None):
    messages = await gate.client.search(query, section)
    return await gate.parse(_filter, messages, gate.profile.binding, query, subject_preview)


async def async_search(
    hass, account: str, user_id: str, *, sender: str | None = None,
    topic: str | None = None, since: date | None = None, before: date | None = None,
    unread: bool | None = None, limit: int = 5,
    subject_preview: Callable[[str], str] | None = None,
) -> list[MailHit]:
    """Return private inbox metadata. Subject formatters receive the full decoded subject."""
    async with _bounded():
        query = Query(sender, topic, since, before, unread, limit)
        gate = Gate(hass, account, reader=_caller(user_id))
        return await _hits(gate, query, "mail", subject_preview)


async def async_text(hass, account: str, user_id: str, *, ref: str) -> dict:
    """Return untrusted text for one selected inbox message."""
    gate = None
    try:
        async with _bounded():
            gate = Gate(hass, account, reader=_caller(user_id), text=True)
            gate.check_local()
            if not isinstance(ref, str) or not 1 <= len(ref) <= 350:
                raise Problem("mail_stale")
            return await gate.client.fetch_text(ref.partition("/")[0], ref)
    except Exception:
        # Prefer a revoked local grant even if the provider failed or timed out.
        if gate is not None:
            gate.check_local()
        raise


async def async_prepare(
    hass, account: str, user_id: str, *, to: list[str] | tuple[str, ...],
    subject: str, body: str, cc=(), bcc=(),
) -> str:
    """Queue a local draft and return only its review ID."""
    return await _prepare(
        hass, account, user_id, Recipients.make(to, cc, bcc), subject, body, None
    )


async def async_prepare_reply(
    hass, account: str, user_id: str, *, ref: str, recipient: str,
    body: str, cc=(), bcc=(),
) -> str:
    """Reply to one selected inbox message and an explicit, matching author."""
    if not isinstance(ref, str) or not 1 <= len(ref) <= 350:
        raise Problem("mail_stale")
    return await _prepare(
        hass, account, user_id, Recipients.make((recipient,), cc, bcc), "", body, ref
    )


async def _prepare(hass, account, user_id, targets, title, content, ref):
    async with _bounded():
        content = body(content)
        gate = Gate(hass, account, proposer=_caller(user_id), reply=ref is not None)
        profile = gate.profile
        resource, revision = "", "1"
        if ref is None:
            title = subject(title)
        else:
            location = ref.partition("/")[0]
            locator(profile.provider, location)
            original = await gate.client.fetch(location)
            title, resource, revision = await gate.parse(
                original.reply, targets.to[0], profile.binding, ref
            )
        source = await gate.client.source()
        proposal = Proposal(
            account=account, provider=profile.provider, binding=profile.binding,
            identity=profile.identity, feature="mail", builtin=True,
            action=MAIL_REPLY if ref else MAIL_SEND,
            source=source, destination=targets.display(), title=title, content=content,
            resource=resource, revision=revision, conflicts=(),
        )
        return await gate.reviews.propose(user_id, proposal)


class _Adapter:
    def __init__(self, hass, name, profile, runtime):
        self.hass = hass
        self.name = name
        self.connection = profile.connection
        self.runtime = runtime
        self.handler = Handler(self.refresh, self.execute, self.reconcile, self.browse)

    def _validate(self, p):
        if (
            p.account != self.name or p.feature != "mail"
            or (p.provider, p.binding, p.identity) != self.connection
            or not p.fields_match_feature()
        ):
            raise Problem("mail_stale")
        return draft_targets(p)

    def _dispatch(self, p, key=None):
        reviews = get_reviews(self.hass, account=self.name)
        if reviews is None:
            raise Problem("unavailable")
        return reviews.handler_guard(self.handler, p, key)

    def _dispatch_gate(self, p, dispatch, *, executing=False):
        gate = Gate(self.hass, self.name, adapter=self, reply=bool(p.resource))
        gate.proposer, gate.guard = dispatch
        gate.write_pending = executing
        return gate

    async def _verified(self, gate, p):
        targets = self._validate(p)
        if p.resource:
            original = await gate.client.fetch(p.revision.split()[0])
            current = await gate.parse(original.reply, targets.to[0])
            if current != (p.title, p.resource, p.revision):
                raise Problem("mail_stale")
        if await gate.client.source() != p.source:
            raise Problem("mail_stale")
        return targets

    async def refresh(self, proposal):
        async with _bounded():
            gate = self._dispatch_gate(proposal, self._dispatch(proposal))
            await self._verified(gate, proposal)
            return proposal

    async def execute(self, key, proposal):
        # Reject direct calls before classifying a reserved attempt.
        if not isinstance(key, str) or not key:
            raise Problem("no_access")
        dispatch = gate = None
        try:
            async with _bounded():
                dispatch = self._dispatch(proposal, key)
                gate = self._dispatch_gate(proposal, dispatch, executing=True)
                targets = await self._verified(gate, proposal)
                raw = await gate.parse(wire_message, key, proposal, targets)
                return await gate.client.submit(proposal, targets, raw)
        except Problem:
            if dispatch is None:
                raise
            # Includes our deadline. Once the provider took the one-shot token,
            # only an explicit result can rule out a late or partial write.
            if gate is None or gate.write_pending:
                return Outcome.NOT_SUBMITTED
            return Outcome.UNKNOWN

    async def reconcile(self, key, p):
        """Only positive, operation-specific evidence can close an attempt."""
        async with _bounded():
            targets = self._validate(p)
            gate = Gate(self.hass, self.name, adapter=self)
            if await gate.client.source() != p.source:
                return Outcome.UNKNOWN
            rows = await gate.client.search(Query(limit=2), "sent", operation_id(key))
            if len(rows) != 1:
                return Outcome.UNKNOWN
            row = rows[0]
            if p.provider == "google" and p.resource:
                thread = locator("google", p.revision.split()[0])[1]
                if locator("google", row.location)[1] != thread:
                    return Outcome.UNKNOWN
            if await gate.parse(row.receipt, key, p, targets):
                return Outcome.APPLIED
            return Outcome.UNKNOWN

    async def browse(self, section, calendar):
        if calendar is not None or section not in ("mail", "drafts"):
            raise Problem("no_access")
        async with _bounded():
            gate = Gate(self.hass, self.name, adapter=self)
            hits = await _hits(gate, Query(limit=_MENU_MAIL), section)
            language = self.hass.config.language
            # Messages with unusable headers are left out, so no hits is no empty folder.
            notes = (Settings.from_options(gate.options).message(
                "mail_more" if hits else "mail_none", language,
            ),)
            return Listing(tuple(
                Row(
                    hit.subject, hit.moment or hit.received, marked=hit.unread,
                    # Every draft has the same sender, the owner.
                    sender=_shown_sender(hit) if section == "mail" else "",
                ) for hit in hits
            ), notes=notes)


def setup(hass, entry, profile: Account):
    """Register for this bound profile without contacting the provider."""
    name = entry.data["profile"]
    adapter = _Adapter(hass, name, profile, entry.runtime_data)
    return register_builtin(hass, name, "mail", adapter.handler, profile=profile)
