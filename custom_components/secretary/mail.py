"""Private mail search and proposal intake. No HA service or Assist write path."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date

from . import accounts
from .approvals import Handler, Outcome, Proposal
from .mail_access import Gate
from .mail_model import (
    MailHit,
    Query,
    Recipients,
    body,
    locator,
    operation_id,
    subject,
    wire_message,
)
from .planner import Problem
from .settings import Account, Settings
from .telegram import get_reviews, register_handler

_SEND = "Send email"
_REPLY = "Reply to email"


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


def _filter(messages, binding, query):
    hits = []
    for message in messages:
        try:
            hit = message.hit(binding)
        except Exception:
            # A malformed or ambiguous message cannot supply a reply target.
            continue
        if query.matches(hit):
            hits.append(hit)
    return hits


async def _hits(gate, query, section):
    messages = await gate.client.search(query, section)
    return await gate.parse(_filter, messages, gate.profile.binding, query)


async def async_search(
    hass, account: str, user_id: str, *, sender: str | None = None,
    topic: str | None = None, since: date | None = None, before: date | None = None,
    unread: bool | None = None, limit: int = 5,
) -> list[MailHit]:
    """Return private, bounded inbox metadata for one authenticated reader."""
    async with _bounded():
        query = Query(sender, topic, since, before, unread, limit)
        gate = Gate(hass, account, reader=_caller(user_id))
        return await _hits(gate, query, "mail")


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
            identity=profile.identity, feature="mail", action=_REPLY if ref else _SEND,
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
            or p.conflicts or p.attendees or p.start or p.end or p.time_zone
            or subject(p.title) != p.title or body(p.content) != p.content
        ):
            raise Problem("mail_stale")
        targets = Recipients.parse(p.destination)
        if p.resource:
            if p.action != _REPLY or len(targets.to) != 1:
                raise Problem("mail_stale")
            locator(p.provider, p.revision.split()[0])
        elif p.action != _SEND or p.revision != "1":
            raise Problem("mail_stale")
        return targets

    def _dispatch(self, p, key=None):
        reviews = get_reviews(self.hass)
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
        if key is None:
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
            hits = await _hits(gate, Query(limit=5), section)
            settings = Settings.from_options(gate.options)
            unread = settings.message("mail_unread", self.hass.config.language)
            return "\n".join(
                f"{hit.received} · {unread + ' · ' if hit.unread else ''}"
                f"{hit.sender} · {hit.subject[:80]}"
                for hit in hits
            )


def setup(hass, entry):
    """Register without contacting the provider, including on cold startup."""
    service = accounts.service_entry(hass)
    if not accounts.bound(service, entry):
        return
    name = entry.data["profile"]
    profile = Account.from_options(service.options["accounts"][name])
    adapter = _Adapter(hass, name, profile, entry.runtime_data)
    entry.async_on_unload(register_handler(
        hass, name, "mail", adapter.handler, profile=profile
    ))
