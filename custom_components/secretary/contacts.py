"""Account-bound contact proposals and their private approval adapter."""

import asyncio
from dataclasses import replace

from . import accounts, contact_data
from .approvals import Handler, Outcome, Proposal
from .contact_fields import ContactChange, ContactKey, text
from .contact_review import ACTIONS, ContactReview
from .planner import Problem
from .settings import Account, Settings
from .telegram import get_reviews, register_builtin


async def async_propose_contact(
    hass, user_id: str, account: str, target: ContactKey, *,
    action: str, change: ContactChange | None = None, revision: str = "",
) -> str:
    """Queue a contact selected by an authenticated caller. Create targets a book."""
    _, entry = accounts.connection(hass, account)
    adapter = entry.runtime_data.contacts
    if adapter is None:
        raise Problem("no_access")
    if (
        not isinstance(target, ContactKey) or target.binding != adapter.profile.binding
        or action not in ACTIONS or (change is None) != (action == "delete")
        or change is not None and not isinstance(change, ContactChange)
        or not text(target.resource, 2048) or not isinstance(revision, str)
        or (action == "create") != (revision == "")
        or action == "create" and (change.remove_emails or change.remove_phones)
    ):
        raise Problem("invalid_contact")
    reviews = adapter.reviews()
    profile = adapter.profile
    if not adapter.settings.can_read(account, user_id, "contacts"):
        raise Problem("no_access")
    async with asyncio.timeout(40):
        await adapter.can_propose(user_id)
        card = None
        if action != "create":
            card = await contact_data.async_read_contact(hass, user_id, account, target)
            if card.revision != revision:
                raise Problem("stale_contact")
        name = (card.display_name or " ".join(filter(None, (card.given_name, card.family_name)))) if card else ""
        try:
            review = ContactReview(change=change, selected_name=name[:512])
        except ValueError:
            raise Problem("too_long") from None
        proposal = Proposal(
            account=account, binding=profile.binding, identity=profile.identity, provider=profile.provider,
            feature="contacts", builtin=True, action=action, source=profile.provider, content="",
            destination=card.book.key.resource if card else target.resource,
            resource=target.resource if card else "", revision=revision or "new", conflicts=(),
            contact=review,
        )
        if adapter.reviews() is not reviews:
            raise Problem("detached")
        return await reviews.propose(user_id, proposal)


class ContactAdapter:
    """One registration per bound connection with a selected write operation."""

    def __init__(self, hass, service, entry, profile):
        self.hass = hass
        self.service = service
        self.options = service.options
        self.settings = Settings.from_options(self.options)
        self.entry = entry
        self.runtime = entry.runtime_data
        self.name = entry.data["profile"]
        self.profile = profile
        self.handler = Handler(self.refresh, self.execute, self.reconcile)
        self.unregister = register_builtin(
            hass, self.name, "contacts", self.handler, profile=profile,
        )

    @property
    def owner(self):
        owner = self.settings.owner_for(self.name)
        if self.settings.telegram_for(owner) is None:
            raise Problem("no_access")
        return owner

    def current(self, *, write=False):
        service, entry = accounts.connection(self.hass, self.name)
        if (
            service is not self.service or service.options is not self.options
            or entry is not self.entry or entry.runtime_data is not self.runtime
            or self.runtime.contacts is not self
            or Account.from_options(service.options["accounts"][self.name]) != self.profile
        ):
            raise Problem("detached")
        if write and not accounts.operation_available(entry, "contacts_write"):
            raise Problem("no_access")

    def reviews(self):
        self.current()
        reviews = get_reviews(self.hass, account=self.name)
        if not reviews or not reviews.serving(
            self.name, "contacts", self.handler, owner=self.owner, builtin=True,
        ):
            raise Problem("unavailable")
        return reviews

    async def can_propose(self, user_id, *, retry_carddav=False):
        self.current()
        await accounts.async_check_proposal(
            self.hass, self.name, "contacts_write", user_id, retry_carddav=retry_carddav,
        )
        self.current(write=True)

    async def refresh(self, proposal):
        async with asyncio.timeout(40):
            reviews = self.reviews()
            proposer, guard = reviews.handler_guard(self.handler, proposal, None)
            await self.can_propose(proposer, retry_carddav=True)
            review, revision = await contact_data.async_preview_contact(
                self.hass, self.owner, self.name, ContactKey(proposal.binding, proposal.destination),
                ContactKey(proposal.binding, proposal.resource) if proposal.resource else None,
                proposal.contact, proposal.revision,
            )
            guard()
            self.current(write=True)
            return replace(proposal, contact=review, revision=revision)

    async def execute(self, key, proposal):
        reviews = self.reviews()
        proposer, guard = reviews.handler_guard(self.handler, proposal, key)
        if proposal.contact.incomplete or proposal.contact.unchanged:
            return Outcome.NOT_SUBMITTED
        calls, dispatched = 0, False

        async def authorize():
            nonlocal calls, dispatched
            users = {
                user.id for user in await self.hass.auth.async_get_users()
                if user.is_active and not user.system_generated
            }
            guard()
            self.current(write=True)
            if self.reviews() is not reviews or not {self.owner, proposer} <= users:
                raise Problem("no_access")
            calls += 1
            # Contact writes check at entry and again at the provider boundary.
            dispatched = calls >= 2

        context = (self.hass, self.owner, self.name)
        try:
            async with asyncio.timeout(60):
                await self.can_propose(proposer)
                if proposal.action == "create":
                    return await contact_data.async_create_contact(
                        *context, ContactKey(proposal.binding, proposal.destination),
                        proposal.contact.change, authorize=authorize,
                    )
                resource = ContactKey(proposal.binding, proposal.resource)
                if proposal.action == "edit":
                    return await contact_data.async_update_contact(
                        *context, resource, proposal.revision, proposal.contact.change,
                        authorize=authorize, reviewed=True,
                    )
                return await contact_data.async_delete_contact(
                    *context, resource, proposal.revision, authorize=authorize,
                )
        except (Problem, TimeoutError) as err:
            if str(err) == "contact_read_only":
                return contact_data.ContactResult("read_only")
            if not dispatched or str(err) == "stale_contact":
                return Outcome.NOT_SUBMITTED
            return Outcome.UNKNOWN

    async def reconcile(self, key, proposal):
        receipt = proposal.contact.receipt
        if (
            receipt is None or not proposal.readable(self.settings, self.owner)
            or receipt.action != ("update" if proposal.action == "edit" else proposal.action)
            or proposal.action != "create" and (
                receipt.key.resource != proposal.resource or receipt.revision != proposal.revision
            )
        ):
            return Outcome.UNKNOWN
        self.current()
        async with asyncio.timeout(40):
            result = await contact_data.async_reconcile_contact(self.hass, self.owner, self.name, receipt)
        self.current()
        return result


def setup_provider(hass, service, entry, profile: Account):
    # A later search can repair a failed CardDAV check. Every proposal and write checks access again.
    if accounts.operation_available(entry, "contacts_write", recovery=True, retry_carddav=True):
        entry.runtime_data.contacts = ContactAdapter(hass, service, entry, profile)
