"""Trusted, account-bound contact resolution for scheduling."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from itertools import takewhile
import json
from unicodedata import normalize

from . import accounts, calendars
from .bounded import read_json
from .calendar_api import CalendarRef, _complete, _items
from .contact_google import CONTACT_MASK
from .planner import Problem, folded, literal_address
from .providers import digest

_PEOPLE = "https://people.googleapis.com/v1/people:"
_MASK = "names,nicknames,emailAddresses"
_STEM_TIMEOUT = 3
SUGGESTIONS = 5


@dataclass(frozen=True, repr=False)
class Person:
    """Private contact selection for one authenticated caller."""

    user_id: str
    via: CalendarRef
    binding: str
    email: str
    source: str
    query: str
    fingerprint: str
    name: str = field(default="", compare=False)
    alternatives: tuple[Person, ...] = field(default=(), compare=False)

    def copies(self):
        return (self, *self.alternatives)

    def with_copies(self, copies):
        return replace(self, alternatives=tuple(copy for copy in copies if copy is not self))

    def available(self, hass, settings, *users, recovery=False):
        """Keep only copies whose original connections and grants still hold."""
        if self.source == "email":
            _, entry = accounts.connection(hass, self.via.account)
            if self.binding != entry.data["binding"]:
                raise Problem("select_again")
            return (self,)
        found = []
        for copy in self.copies():
            if book_available(
                hass, settings, copy.via.account, copy.binding, copy.source, *users, recovery=recovery,
            ):
                found.append(copy)
        return tuple(found)

    def candidate_rows(self):
        if not self.alternatives:
            return ()
        return tuple(dict.fromkeys(
            (self.email, copy.via.account, copy.binding, copy.source) for copy in self.copies()
        ))

    def proof(self):
        return self.email, self.source, self.query, self.fingerprint

    def proof_for(self, target_account):
        proof = self.proof()
        if self.source != "email" and self.via.account != target_account:
            return (*proof, self.via.account)
        return proof


@dataclass(frozen=True, repr=False)
class ContactMatch:
    """A provider result that can identify a card independently of an address."""

    resource: str
    name: str
    emails: tuple[str, ...]
    exact: bool
    fingerprint: str
    editable: str
    google: dict | None = None
    invalid_emails: tuple[str, ...] = ()


def book_available(hass, settings, account, binding, source, *users, recovery=False):
    if not all(settings.can_read(account, user, "contacts") for user in users):
        return False
    try:
        _, entry = accounts.connection(hass, account)
    except Problem:
        return False
    operation = "directory_read" if source == "directory" else "contacts_read"
    return (
        entry.data["binding"] == binding
        and accounts.operation_available(entry, operation, recovery=recovery, retry_carddav=recovery)
    )


def _fold(value):
    if not isinstance(value, str) or not value.isprintable():
        raise Problem("contact_server")
    return " ".join(normalize("NFC", value).casefold().split())


class UnknownPerson(Problem):
    """No exact match with an email address. Names can help the caller clarify."""

    def __init__(self, names: tuple[str, ...] = (), *, no_email: bool = False):
        super().__init__("unknown_person")
        self.names = names
        self.no_email = no_email


class ClarifyPerson(Problem):
    def __init__(self, names: tuple[str, ...], choices: tuple[tuple[str, str, str], ...] = (), *, incomplete=False):
        super().__init__("clarify_person")
        self.names = names
        self.choices = choices
        self.incomplete = incomplete


class ClarifyAddress(Problem):
    def __init__(self, choices: tuple[tuple[str, str], ...], *, name: str = ""):
        super().__init__("clarify_address")
        self.choices = choices
        self.name = name


def _display_name(names):
    """Prefer the first full name. Providers list nicknames after the name itself."""
    return next((name for name in names if len(name.split()) > 1), names[0])


def _related(word, part):
    if part.startswith(word) or (len(part) >= 3 and word.startswith(part)):
        return True
    shortest = min(len(word), len(part))
    if shortest < 4:
        return False
    common = sum(1 for _ in takewhile(lambda pair: pair[0] == pair[1], zip(word, part)))
    return common >= max(4, shortest - 2) and common * 10 >= shortest * 7


def _similar(query, people):
    """Offer a few people whose names share words or stems with the query."""
    words = {word for word in folded(query).split() if len(word) > 2}
    scores = {}
    for names in people:
        for name in names:
            parts = folded(name).split()
            score = sum(
                2 if word in parts else any(_related(word, part) for part in parts)
                for word in words
            )
            if score:
                best = _display_name(names)
                scores[best] = max(scores.get(best, 0), score)
    top = max(scores.values(), default=0)
    found = sorted(name for name, score in scores.items() if score == top)
    return tuple(found) if len(found) <= SUGGESTIONS else ()


def _match(query, rows, *, selected_email=None, selected_fingerprint=None):
    matches, without_email = [], []
    for key, names, emails in rows:
        if not isinstance(key, str) or not key.strip():
            raise Problem("contact_server")
        # Saved proposals keep a digest of these labels, so their form must not change.
        labels = sorted({_fold(n) for n in names})
        if folded(query) not in map(folded, labels):
            continue
        if emails is None:
            raise Problem("invalid_email")
        values = sorted({
            literal_address(value) for value in emails if not isinstance(value, str) or value.strip()
        })
        name = _display_name(names)
        if values:
            matches.append((name, values, _fingerprint(key, labels, values)))
        else:
            without_email.append(name)
    if selected_fingerprint is not None:
        for name, values, fingerprint in matches:
            if fingerprint == selected_fingerprint and selected_email in values:
                return selected_email, fingerprint, name
        raise Problem("clarify_person")
    if not matches:
        raise UnknownPerson(
            tuple(dict.fromkeys(without_email))[:SUGGESTIONS], no_email=bool(without_email),
        )
    if len(matches) + len(without_email) > 1:
        names = [name for name, _, _ in matches] + without_email
        choices = ()
        if sum(len(values) for _, values, _ in matches) <= SUGGESTIONS:
            choices = tuple(
                (email, fingerprint, name)
                for name, values, fingerprint in matches for email in values
            )
        raise ClarifyPerson(tuple(dict.fromkeys(names))[:SUGGESTIONS], choices)
    name, values, fingerprint = matches[0]
    if len(values) == 1:
        return values[0], fingerprint, name
    if selected_email in values:
        return selected_email, fingerprint, name
    raise ClarifyAddress(
        tuple((email, fingerprint) for email in values) if len(values) <= SUGGESTIONS else (),
        name=name,
    )


def _fingerprint(key, labels, emails):
    return digest(json.dumps([key, labels, emails]))


def _card_matches(query, rows, payloads, *, suggestions=(), exact=True):
    wanted = folded(query)
    for key, names, emails, editable in rows:
        if not names:
            continue
        labels = sorted({_fold(name) for name in names})
        name = _display_name(names)
        matched = exact and wanted in map(folded, labels)
        if matched or name in suggestions:
            values, invalid = set(), []
            for value in emails or ():
                try:
                    if not isinstance(value, str) or value.strip():
                        values.add(literal_address(value))
                except Problem:
                    invalid.append(str(value))
            values = sorted(values)
            yield ContactMatch(key, name, tuple(values), matched, _fingerprint(key, labels, values),
                               editable, payloads.get(key), tuple(invalid) if matched else ())


def _google_rows(page, directory, query, *, payloads=None, candidates=None):
    _complete(page)
    field = "people" if directory else "results"
    items = _items(page, field) if field in page else []
    # searchContacts has a hard cap and does not prove completeness at the cap.
    incomplete = (
        len(items) >= 30 or page.get("nextPageToken") or page.get("has_more")
        or page.get("totalSize", len(items)) != len(items)
        or page.get("total", len(items)) != len(items)
    )
    exact, other = {}, {}
    for row in items:
        try:
            person = row if directory else row["person"]
            _complete(person)
            labels = person.get("names", [])
            names = [
                name[k] for name in labels
                for k in ("displayName", "givenName", "familyName") if k in name
            ]
            names.extend(n["value"] for n in person.get("nicknames", []))
            emails = [e["value"] for e in person.get("emailAddresses", [])]
            key = person["resourceName"]
        except (KeyError, TypeError):
            raise Problem("contact_server") from None
        if payloads is not None:
            payloads[key] = person
            candidates.append((key, names, emails, "unknown"))
        if not incomplete:
            yield key, names, emails
            continue
        if not isinstance(key, str) or not key.strip():
            raise Problem("contact_server")
        matched = folded(query) in {folded(_fold(name)) for name in names}
        for email in emails:
            if not isinstance(email, str) or email.strip():
                literal_address(email)
        if names:
            display_names = [name["displayName"] for name in labels if "displayName" in name]
            (exact if matched else other)[_display_name(display_names or names)] = None
    if incomplete:
        raise ClarifyPerson(tuple(exact | other)[:SUGGESTIONS], incomplete=True)


async def _google(session, access, query, directory, *, mask=_MASK):
    params = {"readMask": mask, "pageSize": 30, "query": query}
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
    if not isinstance(via, CalendarRef) or not via.account or (feature != "contacts" and not via.calendar):
        raise Problem("choose_calendar")
    service, entry = accounts.connection(hass, via.account)
    settings = service.runtime_data
    calendar = via.calendar
    if feature == "contacts":
        profile = settings.accounts.get(via.account)
        if not profile or (calendar and not profile.includes("calendars", calendar)):
            raise Problem("no_access")
        calendar = None
    if not settings.can_read(via.account, user_id, feature, calendar=calendar):
        raise Problem("no_access")
    return service, entry


async def async_resolve(
    hass, user_id: str, via: CalendarRef, query: str, *,
    source: str = "contacts", confirmed_email: str | None = None, selected_email: str | None = None,
    selected_fingerprint: str | None = None, cards: list[ContactMatch] | None = None,
    card_fields: bool = False,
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
            payloads, candidates = {}, []
            collect = {"payloads": payloads, "candidates": candidates} if cards is not None else {}
            mask = {"mask": CONTACT_MASK} if card_fields else {}
            if grant.provider == "google":
                if not directory:
                    await _google(session, grant, "", False)
                    grant = await access()
                page = await _google(session, grant, query, directory, **mask)
                try:
                    rows = list(_google_rows(page, directory, query, **collect))
                except ClarifyPerson as err:
                    await current()
                    if cards is not None:
                        cards.extend(_card_matches(query, candidates, payloads, suggestions=err.names))
                    raise
                everyone = [names for _, names, _ in rows]
                if not directory and not rows:
                    word = max(query.split(), key=len, default="")
                    if len(word) >= 5:
                        await current()
                        try:
                            stem = word[:max(4, len(word) - 3)]
                            async with asyncio.timeout(_STEM_TIMEOUT):
                                page = await _google(session, grant, stem, False, **mask)
                            everyone = [names for _, names, _ in _google_rows(page, False, stem, **collect)]
                        except Exception:
                            pass  # Fallback results cannot prove a guest address.
            elif grant.provider == "yandex" and not directory:
                from .yandex import contacts

                everyone = []
                rows = await contacts(
                    session, grant.email, grant.credential, query,
                    authorize=current, cache=runtime.contact_cards, everyone=everyone,
                    **({"candidates": candidates} if cards is not None else {}),
                )
            else:
                raise Problem("no_access")
            await current()
            exact = any(folded(query) in map(folded, names) for _, names, _ in rows)
            suggestions = () if exact else _similar(query, everyone)
            if cards is not None:
                cards.extend(_card_matches(query, candidates, payloads, suggestions=suggestions, exact=exact))
            if not exact:
                raise UnknownPerson(suggestions)
            email, fingerprint, name = _match(
                query, rows, selected_email=selected_email, selected_fingerprint=selected_fingerprint,
            )
            return Person(user_id, via, binding, email, source, query, fingerprint, name=name)
    except Problem:
        raise
    except Exception:
        raise Problem("contact_server") from None


async def verify(hass, user_id, via, binding, proof, *, contact_via=None):
    """Repeat the authorized lookup before checking availability on the target calendar."""
    email, source, query, fingerprint = proof
    # Address book lookups check Contacts. Scheduling also needs calendar access
    # before the lookup and when releasing the verified selection.
    if source != "email":
        _profile(hass, user_id, via)
    try:
        selected = await async_resolve(
            hass, user_id, contact_via or via, query, source=source,
            confirmed_email=email if source == "email" else None,
            selected_email=email if source != "email" else None,
            selected_fingerprint=fingerprint if source != "email" else None,
        )
    except (UnknownPerson, ClarifyAddress, ClarifyPerson):
        raise Problem("clarify_person") from None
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
