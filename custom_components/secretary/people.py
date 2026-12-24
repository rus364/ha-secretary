"""Trusted, account-bound contact resolution for scheduling."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from unicodedata import normalize

from . import accounts, calendars
from .bounded import read_json
from .calendar_api import CalendarRef, _complete, _items
from .planner import Problem, folded, literal_address
from .providers import digest

_PEOPLE = "https://people.googleapis.com/v1/people:"
_MASK = "names,nicknames,emailAddresses"
SUGGESTIONS = 5


@dataclass(frozen=True, repr=False)
class Person:
    """Private proof for one authenticated caller. Only expose the chosen address."""

    user_id: str
    via: CalendarRef
    binding: str
    email: str
    source: str
    query: str
    fingerprint: str

    def proof(self):
        return self.email, self.source, self.query, self.fingerprint


def _fold(value):
    if not isinstance(value, str) or not value.isprintable():
        raise Problem("contact_server")
    return " ".join(normalize("NFC", value).casefold().split())


class UnknownPerson(Problem):
    """No exact match. Similar names help to ask again and never select anyone."""

    def __init__(self, names=()):
        super().__init__("unknown_person")
        self.names = names


def _similar(query, people):
    """Offer a few people whose names contain or continue the given words."""
    words = {word for word in folded(query).split() if len(word) > 2}
    scores = {}
    for names in people:
        for name in names:
            parts = folded(name).split()
            score = sum(
                2 if word in parts else any(part.startswith(word) for part in parts)
                for word in words
            )
            if score:
                best = max(names, key=lambda n: len(n.split()))
                scores[best] = max(scores.get(best, 0), score)
    top = max(scores.values(), default=0)
    found = sorted(name for name, score in scores.items() if score == top)
    return tuple(found) if len(found) <= SUGGESTIONS else ()


def _match(query, rows):
    matches = []
    for key, names, emails in rows:
        if not isinstance(key, str) or not key.strip():
            raise Problem("contact_server")
        # Saved proposals keep a digest of these labels, so their form must not change.
        labels = sorted({_fold(n) for n in names})
        if folded(query) not in map(folded, labels):
            continue
        values = sorted({literal_address(value) for value in emails})
        if len(values) != 1:
            raise Problem("clarify_address")
        matches.append((values[0], digest(json.dumps([key, labels, values]))))
    if not matches:
        raise Problem("unknown_person")
    if len(matches) != 1:
        raise Problem("clarify_person")
    return matches[0]


def _google_rows(page, directory):
    _complete(page)
    field = "people" if directory else "results"
    items = _items(page, field) if field in page else []
    # searchContacts has a hard cap and does not prove completeness at the cap.
    if (
        len(items) >= 30 or page.get("nextPageToken") or page.get("has_more")
        or page.get("totalSize", len(items)) != len(items)
        or page.get("total", len(items)) != len(items)
    ):
        raise Problem("clarify_person")
    for row in items:
        person = row if directory else row["person"]
        _complete(person)
        names = [
            name[k] for name in person.get("names", [])
            for k in ("displayName", "givenName", "familyName") if k in name
        ]
        names.extend(n["value"] for n in person.get("nicknames", []))
        emails = [e["value"] for e in person.get("emailAddresses", [])]
        yield person["resourceName"], names, emails


async def _google(session, access, query, directory):
    params = {"readMask": _MASK, "pageSize": 30, "query": query}
    if directory:
        params["sources"] = "DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"
    url = _PEOPLE + ("searchDirectoryPeople" if directory else "searchContacts")
    async with session.request(
        "GET", url, params=params, allow_redirects=False, timeout=12,
        headers={"Authorization": "Bearer " + access.credential},
    ) as response:
        if response.status in (401, 403):
            raise Problem("no_access")
        if directory and response.status == 400:
            try:
                error = (await read_json(response)).get("error")
            except (Problem, AttributeError, TypeError, ValueError):
                error = None
            if isinstance(error, dict) and error.get("status") == "FAILED_PRECONDITION":
                # A personal Google account belongs to no organization.
                raise UnknownPerson()
        if response.status != 200:
            raise Problem("contact_server")
        page = await read_json(response)
        _complete(page)
        return page


def _profile(hass, user_id, via, *, feature="calendars"):
    if not isinstance(via, CalendarRef) or not via.account or not via.calendar:
        raise Problem("choose_calendar")
    service, entry = accounts.connection(hass, via.account)
    settings = service.runtime_data
    calendar = via.calendar
    if feature == "contacts":
        profile = settings.accounts.get(via.account)
        if not profile or not profile.includes("calendars", calendar):
            raise Problem("no_access")
        calendar = None
    if not settings.can_read(via.account, user_id, feature, calendar=calendar):
        raise Problem("no_access")
    return service, entry


async def async_resolve(
    hass, user_id: str, via: CalendarRef, query: str, *,
    source: str = "contacts", confirmed_email: str | None = None,
) -> Person:
    """Resolve one exact name or alias, or a separately confirmed literal address."""
    feature = "contacts" if source in ("contacts", "directory") else "calendars"
    service, entry = _profile(hass, user_id, via, feature=feature)
    runtime, options = entry.runtime_data, service.options
    binding = entry.data["binding"]
    if not isinstance(query, str) or not query.strip() or len(query) > 254:
        raise Problem("clarify_person")
    if not query.isprintable() or query.strip() != query:
        raise Problem("clarify_person")
    data = None

    async def current():
        await accounts.active_user(hass, user_id)
        live, connected = _profile(hass, user_id, via, feature=feature)
        if (
            live is not service or connected is not entry or entry.runtime_data is not runtime
            or service.options is not options or entry.data["binding"] != binding
            or (data is not None and not accounts.same_grant(data, entry.data))
        ):
            raise Problem("no_access")

    async def access():
        nonlocal data
        await current()
        result = await accounts.async_read_access(hass, via.account, operation, user_id)
        data = entry.data
        await current()
        return result

    if source == "email":
        if confirmed_email is None:
            raise Problem("clarify_address")
        email = literal_address(query)
        if email != literal_address(confirmed_email):
            raise Problem("clarify_address")
        await current()
        return Person(user_id, via, binding, email, source, email, "")
    if confirmed_email is not None or "@" in query:
        raise Problem("clarify_address")
    if source not in ("contacts", "directory"):
        raise Problem("clarify_person")
    directory = source == "directory"
    operation = "directory_read" if directory else "contacts_read"
    try:
        async with asyncio.timeout(45):
            grant = await access()
            session = calendars._session(hass)
            if grant.provider == "google":
                if not directory:
                    await _google(session, grant, "", False)
                    grant = await access()
                page = await _google(session, grant, query, directory)
                rows = list(_google_rows(page, directory))
                everyone = [names for _, names, _ in rows]
            elif grant.provider == "yandex" and not directory:
                from .yandex import contacts

                everyone = []
                rows = await contacts(
                    session, grant.email, grant.credential, query,
                    authorize=current, cache=runtime.contact_cards, everyone=everyone,
                )
            else:
                raise Problem("no_access")
            await current()
            if not rows or not any(folded(query) in map(folded, names) for _, names, _ in rows):
                raise UnknownPerson(_similar(query, everyone))
            email, fingerprint = _match(query, rows)
            return Person(user_id, via, binding, email, source, query, fingerprint)
    except Problem:
        raise
    except Exception:
        raise Problem("contact_server") from None


async def verify(hass, user_id, via, binding, proof):
    """Repeat the same authorized lookup. Never promote a changed match."""
    email, source, query, _ = proof
    # Address book lookups check Contacts. Scheduling also needs calendar access
    # before the lookup and when releasing the verified selection.
    if source != "email":
        _profile(hass, user_id, via)
    selected = await async_resolve(
        hass, user_id, via, query, source=source,
        confirmed_email=email if source == "email" else None,
    )
    if source != "email":
        _profile(hass, user_id, via)
    if selected.binding != binding or selected.proof() != proof:
        raise Problem("clarify_person")
    return calendars.VerifiedPerson(user_id, via, email)


async def async_openings(hass, user_id, via, people, start, end, minutes, *, hours=None):
    """Search one explicit calendar with a caller's trusted people selections."""
    _, entry = _profile(hass, user_id, via)
    binding = entry.data["binding"]
    verified = []
    for person in people:
        if (
            not isinstance(person, Person) or person.user_id != user_id or person.via != via
            or person.binding != binding
        ):
            raise Problem("no_access")
        verified.append(await verify(hass, user_id, via, binding, person.proof()))
    if not verified:
        raise Problem("clarify_person")
    return await calendars.async_common_slots(
        hass, user_id, [via], verified, start, end, minutes, hours=hours
    )
