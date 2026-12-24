"""Trusted, account-bound contact reads, approved writes and read-only recovery."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from inspect import isawaitable
from typing import Literal
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from . import accounts, contact_google
from .calendars import _session
from .contact_fields import (
    MULTIPLE, NAME_PARTS, SINGLE, ContactBook, ContactCard, ContactChange, ContactKey, ContactReceipt, ContactValue, text,
)
from .contact_review import ContactReview, DISPLAY_FIELDS, Values, deletion_snapshot
from .planner import Problem
from .providers import digest
from .settings import Settings
from .vcard import VCard

__all__ = (
    "ContactBook", "ContactCard", "ContactChange", "ContactKey", "ContactReceipt",
    "ContactResult", "ContactValue", "async_contact_books", "async_read_contact",
    "async_create_contact", "async_update_contact", "async_delete_contact",
    "async_reconcile_contact",
)

_GOOGLE_BOOK = "google-contacts"
Authorize = Callable[[], Awaitable[None] | None]


async def _authorize(guard):
    if isawaitable(check := guard()):
        await check


@dataclass(frozen=True, repr=False)
class ContactResult:
    """A write outcome and the names of any managed fields adjusted after it applied."""

    state: Literal["applied", "unchanged", "uncertain", "read_only"]
    card: ContactCard | None = None
    receipt: ContactReceipt | None = None
    adjusted: tuple[str, ...] = ()
    stored: Values = ()


@dataclass(repr=False)
class _Snapshot:
    card: ContactCard
    data: object


def google_card(key, book, saved):
    """Use the same normalization for lookup results and exact reads."""
    editable = book.editable if saved.source is not None else "no"
    return ContactCard(key, saved.revision, book, editable, deletable=editable, **saved.fields())


def _applied(receipt, snapshot):
    if snapshot is None:
        return ContactResult("applied")
    stored = dict(snapshot.data.strict_fingerprints()) if receipt.sent_fields else {}
    adjusted = tuple(key for key, value in receipt.sent_fields if stored.get(key) != value)
    values = []
    for key in adjusted:
        if key in snapshot.card.unreadable:
            continue
        try:
            if receipt.provider == "google":
                value = snapshot.data.adjusted_value(key)
            elif key in NAME_PARTS and key not in SINGLE:
                value = snapshot.data.adjusted_name(key)
            else:
                value = getattr(snapshot.card, key)
        except (KeyError, Problem):
            continue
        values.append((key, value))
    return ContactResult("applied", snapshot.card, adjusted=adjusted, stored=tuple(values))


def _card_path(book_url, key):
    from .yandex import DAV, safe_path

    path = safe_path(DAV, key)
    parent = book_url.rstrip("/") + "/"
    name = unquote(path.removeprefix(parent))
    if (
        path != key or not path.startswith(parent) or not name or name in (".", "..")
        or any(char in name for char in "/\\%?#") or not name.isprintable()
        or urlsplit(path).path.endswith("/")
    ):
        raise Problem("invalid_contact")
    return path


class _ContactAccess:
    def __init__(self, hass, user_id, account):
        self.hass, self.user_id, self.account = hass, user_id, account
        self.service, self.entry = accounts.connection(hass, account)
        self.runtime = self.entry.runtime_data
        self.options = self.service.options
        self.data = self.entry.data
        self.binding = self.data["binding"]
        self.provider = self.data["provider"]
        self.session = _session(hass)
        self.access = None

    def key(self, key):
        text(key, 2048)
        if not key:
            raise Problem("invalid_contact")
        return ContactKey(self.binding, key)

    def bound_key(self, key):
        if not isinstance(key, ContactKey) or self.key(key.resource) != key:
            raise Problem("no_access")
        return key.resource

    async def current(self, *, write=False):
        await accounts.active_user(self.hass, self.user_id)
        self.verified(write=write)

    def verified(self, *, write=False):
        service, entry = accounts.connection(self.hass, self.account)
        if (
            service is not self.service or entry is not self.entry
            or entry.runtime_data is not self.runtime or service.options is not self.options
            or not accounts.same_grant(self.data, entry.data)
            or not Settings.from_options(service.options).can_read(self.account, self.user_id, "contacts")
        ):
            raise Problem("no_access")
        if self.access is not None and not accounts.operation_available(entry, "contacts_read"):
            raise Problem("no_access")
        if write and not self._can_write():
            raise Problem("no_access")

    async def start(self, *, write=False):
        await self.current()
        self.access = await accounts.async_read_access(
            self.hass, self.account, "contacts_read", self.user_id
        )
        await self.current(write=write)
        if self.access.provider != self.provider:
            raise Problem("no_access")

    def _can_write(self):
        return accounts.operation_available(self.entry, "contacts_write")

    def _google_book(self):
        return ContactBook(self.key(_GOOGLE_BOOK), "", "yes" if self._can_write() else "no")

    def _yandex_book(self, book):
        try:
            name = text(book.name)
        except Problem:
            name = ""
        editable = book.editable("create") if self._can_write() else "no"
        return ContactBook(self.key(book.url), name, editable)

    async def books(self):
        from .yandex import address_books

        return await address_books(
            self.session, self.access.email, self.access.credential, self.current, details=True
        )

    async def destination(self, target):
        resource = self.bound_key(target)
        if self.provider == "google":
            if resource == _GOOGLE_BOOK:
                return None
            raise Problem("invalid_contact")
        for book in await self.books():
            if book.url == resource:
                return book
        raise Problem("invalid_contact")

    async def card_book(self, key):
        self.bound_key(key)
        if self.provider == "yandex":
            candidates = [
                book for book in await self.books()
                if key.resource.startswith(book.url.rstrip("/") + "/")
            ]
            if candidates:
                book = max(candidates, key=lambda target: len(target.url))
                _card_path(book.url, key.resource)
                return book
            raise Problem("invalid_contact")
        contact_google.resource_key(key.resource)
        return None

    async def read(self, key, book, *, full=False):
        await self.current()
        if self.provider == "google":
            payload = await contact_google.request(
                self.session, self.access.credential, key.resource, **({"full": True} if full else {}),
            )
            await self.current()
            if payload is None:
                return None
            if contact_google.returned_key(payload) != key.resource:
                raise Problem("stale_contact")
            saved = contact_google.GoogleContact(payload)
            return _Snapshot(google_card(key, self._google_book(), saved), saved)

        from .yandex import contact_request, strong_etag

        payload = await contact_request(
            self.session, self.access.email, self.access.credential, _card_path(book.url, key.resource)
        )
        await self.current()
        if payload is None:
            return None
        source, etag = payload
        saved = VCard(source)
        conditional = strong_etag(etag)
        revision = etag if conditional else digest(source)
        writable = conditional and self._can_write()
        card = ContactCard(
            key, revision, self._yandex_book(book),
            book.editable() if writable else "no",
            deletable=book.editable("delete") if writable else "no",
            **saved.fields(),
        )
        return _Snapshot(card, saved)

    def cache(self, key, book, snapshot):
        if self.provider != "yandex":
            return
        from .yandex import _card

        # In-flight lookups own the previous mapping. Keep their completed batches
        # and let them finish without allowing them to replace this entry.
        cache = self.runtime.contact_cards
        cards = dict(cache.get(book.url, {}))
        if snapshot is None:
            cards.pop(key.resource, None)
        else:
            cards[key.resource] = (snapshot.card.revision, *_card(snapshot.data.source))
        self.runtime.contact_cards = {**cache, book.url: cards}

    async def verify(self, receipt, book):
        saved = await self.read(receipt.key, book)
        if receipt.action == "delete":
            applied = saved is None or (
                self.provider == "google" and not saved.data.contact_sources
            )
            return applied, None
        if saved is None or saved.card.revision == receipt.revision:
            return False, None
        if self.provider == "google":
            applied = saved.data.matches(receipt.fingerprint)
            if applied and receipt.source_id:
                applied = saved.data.source["id"] == receipt.source_id
        else:
            applied = saved.data.fingerprint() == receipt.fingerprint
        return applied, saved

    async def send(self, receipt, book, body, source, authorize):
        await self.current(write=True)
        await _authorize(authorize)
        self.verified(write=True)
        try:
            if self.provider == "google":
                method = {"create": "POST", "update": "PATCH", "delete": "DELETE"}[receipt.action]
                reply = await contact_google.request(
                    self.session, self.access.credential, receipt.key.resource,
                    method=method, fields=body, source=source,
                )
            else:
                from .yandex import contact_request

                await contact_request(
                    self.session, self.access.email, self.access.credential, receipt.key.resource,
                    method="DELETE" if receipt.action == "delete" else "PUT",
                    body=body, revision=receipt.revision, create=receipt.action == "create",
                )
        except Problem as err:
            if str(err) != "contact_uncertain":
                raise
            self.cache(receipt.key, book, None)
            return ContactResult("uncertain", receipt=receipt)

        try:
            if self.provider == "google" and receipt.action != "delete":
                receipt = replace(receipt, key=self.key(contact_google.returned_key(reply)))
            applied, snapshot = await self.verify(receipt, book)
        except Problem:
            applied, snapshot = False, None
        self.cache(receipt.key, book, snapshot if applied else None)
        if not applied:
            return ContactResult("uncertain", receipt=receipt)
        return _applied(receipt, snapshot)


async def async_contact_books(hass, user_id: str, account: str) -> tuple[ContactBook, ...]:
    """List destinations and their create capabilities under a current read grant."""
    access = _ContactAccess(hass, user_id, account)
    await access.start()
    if access.provider == "google":
        return (access._google_book(),)
    books = await access.books()
    await access.current()
    return tuple(access._yandex_book(book) for book in books)


async def async_read_contact(hass, user_id: str, account: str, key: ContactKey) -> ContactCard:
    """Read a normalized card for a provider resource selected on this binding."""
    access = _ContactAccess(hass, user_id, account)
    access.bound_key(key)
    await access.start()
    snapshot = await access.read(key, await access.card_book(key))
    if snapshot is None:
        raise Problem("stale_contact")
    return snapshot.card


async def async_preview_contact(hass, user_id, account, target, resource, review, reviewed_revision):
    """Compute a private review using the same provider translation as execution."""
    access = _ContactAccess(hass, user_id, account)
    access.bound_key(target)
    await access.start(write=True)
    snapshot = None
    if resource is None:
        destination = await access.destination(target)
        book = access._google_book() if destination is None else access._yandex_book(destination)
        if book.editable != "yes":
            raise Problem("contact_read_only")
        data = contact_google.GoogleContact({}) if destination is None else VCard.new("preview")
        revision = "new"
    else:
        destination = await access.card_book(resource)
        book = access._google_book() if destination is None else access._yandex_book(destination)
        if book.key != target:
            raise Problem("stale_contact")
        snapshot = await access.read(resource, destination, full=review.change is None)
        if snapshot is None or (
            review.change is None and destination is None and not snapshot.data.contact_sources
        ):
            if review.change is None:
                return replace(
                    review, unchanged=True, incomplete=False, before=(), deletion=(), deletion_omitted=0,
                ), "absent"
            raise Problem("stale_contact")
        capability = snapshot.card.deletable if review.change is None else snapshot.card.editable
        if capability != "yes":
            raise Problem("contact_read_only")
        data, revision = snapshot.data, snapshot.card.revision

    card = snapshot.card if snapshot else None
    if review.change is None:
        omitted = 0
        if access.provider == "google":
            details, omitted = await data.deletion_details(access.session, access.access.credential)
            await access.current(write=True)
        else:
            details = data.deletion_details()
        rows, overflow = deletion_snapshot(details)
        name = card.display_name or " ".join(filter(None, (card.given_name, card.family_name)))
        return replace(
            review, name=name[:512], book=book.name, before=(), after=(),
            deletion=rows, deletion_omitted=omitted + overflow, incomplete=False, unchanged=False,
        ), revision

    defaults = {key: () if key in MULTIPLE else "" for key in DISPLAY_FIELDS}
    before = {key: getattr(card, key, default) for key, default in defaults.items()}
    patch = review.change.on_card(card, same_revision=revision == reviewed_revision)
    projected, groups = {}, ()
    if patch is not None:
        if access.provider == "google":
            projected, groups = data.preview(patch)
        else:
            edited = data.edit(patch)
            _vcard_payload(edited)
            if edited != data.source:
                updated = VCard(edited)
                projected, groups = updated.fields(), data.changed_groups(updated)
    unchanged = not projected and not groups
    if resource is None and unchanged:
        raise Problem("invalid_contact")
    after = {**before, **projected}
    for key in MULTIPLE:
        if key in projected and patch.changes_entries(key):
            after[key] = tuple(patch.entries(key, before[key]))
        before[key] = tuple(replace(entry, slot=None) for entry in before[key])
        after[key] = tuple(replace(entry, slot=None) for entry in after[key])
    keys = [key for key in DISPLAY_FIELDS if before[key] != after[key]]
    rendered = projected.keys() - (card.unreadable if card else ())
    changed = set(keys)
    incomplete = not unchanged and (not keys or any(
        not rendered.issuperset(group) or changed.isdisjoint(group)
        for group in groups
    ))

    values = before if card else after
    name = values["display_name"] or " ".join(filter(None, (values["given_name"], values["family_name"])))
    try:
        current = replace(
            review, name=name[:512], book=book.name, incomplete=incomplete, unchanged=unchanged,
            before=tuple((key, before[key]) for key in keys) if card else (),
            after=tuple((key, after[key]) for key in keys) if after else (),
        )
    except ValueError:
        current = replace(review, name=name[:512], book=book.name, before=(), after=(), incomplete=True)
    return current, revision


async def async_create_contact(
    hass, user_id: str, account: str, book: ContactKey, change: ContactChange, *,
    authorize: Authorize,
) -> ContactResult:
    """Create once. The trusted approval adapter supplies its execution guard."""
    if not isinstance(change, ContactChange):
        raise Problem("invalid_contact")
    access = _ContactAccess(hass, user_id, account)
    access.bound_key(book)
    await _authorize(authorize)
    async with access.runtime.contact_lock:
        await access.start(write=True)
        destination = await access.destination(book)
        if access.provider == "google":
            body = contact_google.GoogleContact({}).edit(change)
            if not body:
                raise Problem("invalid_contact")
            receipt = ContactReceipt(
                access.key(_GOOGLE_BOOK), access.provider, "create",
                fingerprint=contact_google.fingerprints(body, change),
                sent_fields=contact_google.strict_fingerprints(body),
            )
        else:
            if destination.editable("create") != "yes":
                raise Problem("contact_read_only")
            uid = str(uuid4())
            card = VCard.new(uid)
            edited = card.edit(change)
            if edited == card.source:
                raise Problem("invalid_contact")
            body = _vcard_payload(edited)
            key = access.key(destination.url.rstrip("/") + "/" + uid + ".vcf")
            _card_path(destination.url, key.resource)
            sent = VCard(edited)
            receipt = ContactReceipt(
                key, access.provider, "create",
                fingerprint=sent.fingerprint(), sent_fields=sent.strict_fingerprints(),
            )
        return await access.send(receipt, destination, body, None, authorize)


def _vcard_payload(edited):
    from .yandex import LIMIT

    body = edited.encode("utf-8")
    if len(body) > LIMIT:
        raise Problem("invalid_contact")
    return body


async def _change_contact(hass, user_id, account, key, revision, change, authorize, *, reviewed=False):
    access = _ContactAccess(hass, user_id, account)
    access.bound_key(key)
    await _authorize(authorize)
    async with access.runtime.contact_lock:
        await access.start(write=True)
        book = await access.card_book(key)
        before = await access.read(key, book)
        if before is None or before.card.revision != revision:
            raise Problem("stale_contact")
        capability = before.card.deletable if change is None else before.card.editable
        if capability != "yes":
            raise Problem("contact_read_only")
        if reviewed and change is not None:
            change = change.on_card(before.card, same_revision=True)
            if change is None:
                return ContactResult("unchanged", before.card)
        body, source, fingerprint, source_id, sent_fields = None, None, "", "", ()
        if change is None:
            action = "delete"
        else:
            action = "update"
            if access.provider == "google":
                body = before.data.edit(change)
                if not body:
                    return ContactResult("unchanged", before.card)
                source = before.data.source
                source_id = source["id"]
                fingerprint = contact_google.fingerprints(body, change)
                sent_fields = contact_google.strict_fingerprints(body)
            else:
                edited = before.data.edit(change)
                if before.data.source == edited:
                    return ContactResult("unchanged", before.card)
                body = _vcard_payload(edited)
                sent = VCard(edited)
                fingerprint = sent.fingerprint()
                sent_fields = sent.strict_fingerprints()
        receipt = ContactReceipt(
            key, access.provider, action, revision, fingerprint, source_id, sent_fields=sent_fields,
        )
        return await access.send(receipt, book, body, source, authorize)


async def async_update_contact(
    hass, user_id: str, account: str, key: ContactKey, revision: str, change: ContactChange, *,
    authorize: Authorize, reviewed=False,
) -> ContactResult:
    """Apply a nonempty patch once after checking the selected revision and approval."""
    if not isinstance(change, ContactChange):
        raise Problem("invalid_contact")
    return await _change_contact(hass, user_id, account, key, revision, change, authorize, reviewed=reviewed)


async def async_delete_contact(
    hass, user_id: str, account: str, key: ContactKey, revision: str, *,
    authorize: Authorize,
) -> ContactResult:
    """Delete once after checking the selected revision and approval."""
    return await _change_contact(hass, user_id, account, key, revision, None, authorize)


async def async_reconcile_contact(
    hass, user_id: str, account: str, receipt: ContactReceipt,
) -> ContactResult:
    """Check an uncertain attempt using reads alone."""
    access = _ContactAccess(hass, user_id, account)
    access.bound_key(receipt.key)
    if receipt.provider != access.provider:
        raise Problem("no_access")
    async with access.runtime.contact_lock:
        await access.start()
        if receipt.key.resource == _GOOGLE_BOOK:
            return ContactResult("uncertain", receipt=receipt)
        try:
            book = await access.card_book(receipt.key)
            applied, snapshot = await access.verify(receipt, book)
        except Problem as err:
            if str(err) in ("no_access", "detached"):
                raise
            applied, snapshot = False, None
        if not applied:
            return ContactResult("uncertain", receipt=receipt)
        access.cache(receipt.key, book, snapshot)
        return _applied(receipt, snapshot)
