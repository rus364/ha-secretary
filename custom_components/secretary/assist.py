"""Authenticated, bounded Assist operations. No approval or execution path."""

from __future__ import annotations

import asyncio
from contextvars import Context
from dataclasses import dataclass, replace
from datetime import datetime
import json
import time
from uuid import uuid4

from . import (
    _providers, accounts, calendar_api, calendars, contact_data, contact_google, contacts,
    mail, meetings, people, tasks,
)
from .approvals import status_key
from .assist_args import CONTACT_FIELDS, InvalidArguments, _timestamp, account_alias, named_zone, validate
from .contact_fields import SINGLE, ContactBook, ContactChange, ContactKey, ContactValue
from .planner import Problem, folded, instant, literal_address
from .previews import _preview
from .providers import OPERATIONS, available, digest
from .settings import Settings
from .telegram import all_reviews, get_reviews

_CHOICE_SECONDS = 900
_CALL_SECONDS = 90
_CONTACT_TEXT = 1500
_MAX_CHOICES = 512
_ERRORS = {
    "invalid_arguments", "select_again", "choose_calendar", "clarify_person",
    "clarify_address", "unknown_person", "invalid_email", "invalid_meeting",
    "missing_event", "bad_interval", "stale", "denied", "rate_limited", "partial",
    "invalid_task", "stale_task", "unsupported_tasks", "mail_stale", "mail_content",
    "mail_filter", "mail_text_too_large", "too_long", "no_access", "uncertain", "yandex_organizer",
    "calendar_plan", "choose_account", "unknown_account",
    "invalid_schedule", "invalid_wishes", "invalid_watch_text", "watch_builtin_task",
    "watch_no_undo", "watch_task_limit", "watch_task_missing", "watch_edit_limit",
    "watch_handoff_limit",
    "revision_stale", "meeting_other_owner", "meeting_fixed_account",
    "invalid_contact", "stale_contact", "contact_read_only", "contact_card_format",
}


def current_service(hass):
    service = accounts.service_entry(hass)
    if (
        service is not None and service.state.value == "loaded"
        and hass.config_entries.async_get_entry(service.entry_id) is service
        and isinstance(getattr(service, "runtime_data", None), Settings)
        and service.runtime_data == Settings.from_options(service.options)
    ):
        return service
    return None


def _arguments(tool, args):
    # For availability the zone selects local working hours and display offsets.
    # Only meeting proposals require the input offsets to match the named zone.
    if (
        tool != "availability" or type(args) is not dict or len(args) > 16
        or "time_zone" not in args
    ):
        return validate(tool, args)
    # Normalize before validation so the 62-day limit uses the same local
    # clock as the planner, even when the interval crosses a DST transition.
    if any(type(args.get(key)) is not str for key in ("time_zone", "start", "end")):
        return validate(tool, args)
    tz = named_zone(args["time_zone"])
    fields = args.copy()
    try:
        for key in ("start", "end"):
            fields[key] = _timestamp(args[key], None, key).astimezone(tz).isoformat()
    except (ValueError, OverflowError):
        raise InvalidArguments(f"Invalid value: {key}") from None
    return validate(tool, fields)


def _pick(args, names):
    return {k: args[k] for k in names.split() if k in args}


def _page(items, offset, more):
    page = {"items": items}
    if more:
        if offset + len(items) > 10000:
            raise Problem("partial")
        page["next_offset"] = offset + len(items)
    return page


def _account_aliases(settings: Settings) -> dict[str, str]:
    """Resolve unique Assist names across all profiles before filtering by grants."""
    aliases: dict[str, str | None] = {}
    for name in settings.accounts:
        alias = account_alias(name)
        if alias is None:
            continue
        aliases[alias] = None if alias in aliases else name
    return {alias: name for alias, name in aliases.items() if name is not None}


def _calendar_operations(entry, profile, user, *, recovery=False):
    """Only offer positions usable for event reads or a permitted address book."""
    if not profile.calendars or "calendars" not in profile.features:
        return ()
    return tuple(
        op for op in ("calendar_list", "calendar_read", "contacts_read", "directory_read")
        if user in profile.readers(OPERATIONS[op].feature)
        and accounts.operation_available(entry, op, recovery=recovery, retry_carddav=recovery)
    )


def _profile_features(settings, account, entry, user):
    """Return the readable features that make a connected profile visible."""
    profile = settings.accounts[account]
    runtime = entry.runtime_data
    if user not in profile.readers() or runtime._invalid or runtime.status in accounts.RENEW:
        return set()
    features = {
        OPERATIONS[op].feature for op in available(profile)
        if not OPERATIONS[op].write
        and OPERATIONS[op].feature != "calendars"
        and settings.can_read(account, user, OPERATIONS[op].feature)
        and accounts.operation_available(entry, op, recovery=True, retry_carddav=op == "contacts_read")
    }
    features.update(
        OPERATIONS[op].feature for op in _calendar_operations(entry, profile, user, recovery=True)
    )
    if profile.local_tasks and settings.can_read(account, user, "tasks") and runtime.status in (
        "unchecked", "ready", "partial", "unavailable", "invalid_response",
    ):
        features.add("tasks")
    return features


def _event_signature(start, end, title):
    return instant(start), instant(end), digest(title)


@dataclass(frozen=True, repr=False)
class _Choice:
    user: str
    kind: str
    expires: float
    value: object
    cleanup: asyncio.TimerHandle
    contact_only: bool = False


@dataclass(frozen=True, repr=False)
class _ContactSelection:
    key: ContactKey
    source: str
    name: str
    emails: tuple[str, ...]
    directory: dict | None = None


def _personal_fields(name, emails, card):
    values = {
        field: value for field in SINGLE
        if card and field not in card.unreadable and (value := getattr(card, field))
    }
    if card:
        name = card.display_name or " ".join(filter(None, (card.given_name, card.family_name))) or name
        if "emails" not in card.unreadable:
            emails = [entry.value for entry in card.emails]
    if name:
        values.setdefault("display_name", name[:512])
    saved = []
    for email in emails:
        try:
            saved.append(literal_address(email))
        except Problem:
            continue
    if saved:
        values["add_emails"] = list(dict.fromkeys(saved))
    if card and card.phones:
        values["add_phones"] = [entry.value for entry in card.phones]
    return {"action": "create_contact", "untrusted_values": values}


def _person_choice(entries, key, user):
    now = time.monotonic()
    for entry in entries:
        choice = entry.runtime_data.assist_choices.get(key)
        if not choice or choice.user != user or choice.kind != "person" or choice.expires <= now:
            continue
        person = choice.value
        if isinstance(person, people.Person) and person.user_id == user and any(
            copy.via.account == entry.data["profile"] and copy.binding == entry.data["binding"]
            for copy in person.copies()
        ):
            return person
    raise Problem("select_again")


class _Source:
    """Pin a connection and its own required operations for this invocation."""

    def __init__(self, hass, settings, account, key):
        self.account = account
        _, self.entry = accounts.connection(hass, account)
        self.runtime = self.entry.runtime_data
        self.profile = settings.accounts[account]
        self.key = key
        self.via: calendars.CalendarRef | None = None
        self.required = set()
        self.positions = set()
        self.profile_features = set()


class _Call:
    """Pin one invocation to its caller, settings and selected provider runtimes."""

    def __init__(
        self, hass, context, tool, args, *, raw=False, events=None, guests_only=False, watch_read=False,
        proposal_user=None, contact_target=None,
    ):
        self.hass, self.context = hass, context
        # Several raw reads are combined before anything gets a handle.
        self.raw, self.events, self.guests_only = raw, events, guests_only
        self.watch_read = watch_read
        self.proposal_user = proposal_user
        self.contact_target = contact_target
        self.roles = []
        self.user = getattr(context, "user_id", None)
        self.service = current_service(hass)
        if self.service is None or type(self.user) is not str or not self.user:
            raise Problem("no_access")
        self.options = self.service.options
        self.settings = self.service.runtime_data
        self.aliases = _account_aliases(self.settings)
        self.preparing = tool == "prepare"
        self.args = args
        self.sources = []
        self.contact_sources = {}
        if "calendars" in args:
            # Handles live only in their issuing connection. Resolve the account
            # locally, then apply the same selection and grant checks as usual.
            owners = {}
            for entry in _providers(hass, self.service):
                for key in args["calendars"]:
                    choice = entry.runtime_data.assist_choices.get(key)
                    if choice and choice.user == self.user and choice.kind == "calendar":
                        owners[key] = choice.value.account
            for key in args["calendars"]:
                if key not in owners:
                    raise Problem("select_again")
                if owners[key] not in self.aliases.values():
                    raise Problem("no_access")
                self.sources.append(_Source(hass, self.settings, owners[key], key))
        elif "account" in args:
            account = self.aliases.get(args["account"])
            if account is None:
                raise Problem("no_access")
            self.sources.append(_Source(hass, self.settings, account, args.get("calendar")))
        if self.sources:
            self.primary = self.sources[0]
            self.account = self.primary.account
            self.reviews = get_reviews(hass, account=self.account)

        action = args.get("action", "")
        kind = args.get("kind")
        self.new_mail = action == "send"
        if action in ("send", "reply") or kind in ("mail", "message"):
            self.feature = "mail"
        elif action.endswith("_task") or kind in ("tasks", "lists"):
            self.feature = "tasks"
        elif kind == "profiles":
            self.feature = "profiles"
        elif (
            action.endswith("_contact")
            or kind == "contact" and args["source"] in ("contacts", "directory")
            or kind == "calendars" and self.user not in self.primary.profile.readers("calendars")
        ):
            self.feature = "contacts"
        else:
            self.feature = "calendars"

    def read_sources(self):
        """Yield each connection with the feature it contributed."""
        for source in self.sources:
            yield source, self.feature
        for source in self.contact_sources.values():
            yield source, "contacts"

    def check(self, *, recovery=False, local_only=False):
        if (
            self.context.user_id != self.user or current_service(self.hass) is not self.service
            or self.service.runtime_data is not self.settings
            or self.service.options is not self.options
        ):
            raise Problem("no_access")
        if any(
            runtime.calendar_roles is not roles or roles.get(name) is not role
            for runtime, roles, name, role in self.roles
        ):
            # Another read has found that this calendar is no longer shared.
            raise Problem("no_access")
        for source, feature in self.read_sources():
            # A separate address book can have an outage after contact verification.
            contact_dependency = self.guests_only and feature == "contacts"
            if (
                accounts.connection(self.hass, source.account)[1] is not source.entry
                or source.entry.runtime_data is not source.runtime
                or self.settings.accounts.get(source.account) != source.profile
                or source.runtime.status in accounts.RENEW or source.runtime._invalid
                or (
                    feature != "profiles" and not self.new_mail
                    and self.user not in source.profile.readers(feature)
                )
                or (
                    self.args.get("kind") == "message"
                    and not self.settings.can_read_text(source.account, self.user)
                )
            ):
                raise Problem("no_access")
            if self.feature == "profiles" and not source.profile_features <= _profile_features(
                self.settings, source.account, source.entry, self.user,
            ):
                raise Problem("no_access")
            if local_only:
                if not source.required.issubset(source.entry.data.get("operations") or ()):
                    raise Problem("no_access")
            elif any(
                not accounts.operation_available(
                    source.entry, op, recovery=recovery or contact_dependency,
                    retry_carddav=contact_dependency or recovery and self.args.get("kind") == "contact",
                )
                for op in source.required
            ):
                raise Problem("no_access")
        if self.preparing and (
            self.user not in self.primary.profile.proposers(self.feature)
            or not self.reviews or get_reviews(self.hass, account=self.account) is not self.reviews
            or not self.settings.telegram_for(self.settings.owner_for(self.account))
        ):
            raise Problem("no_access")

    async def users(self, *, local_only=False):
        """Recheck deletions, grants and binding after every adapter operation."""
        self.check(local_only=local_only)
        data = [(source.entry, source.entry.data) for source, _ in self.read_sources()]
        if self.preparing:
            users = await self.hass.auth.async_get_users()
            active = {u.id for u in users if u.is_active and not u.system_generated}
            if self.user not in active or self.settings.owner_for(self.account) not in active:
                raise Problem("no_access")
        else:
            await accounts.active_user(self.hass, self.user)
        self.check(local_only=local_only)
        if any(not accounts.same_grant(previous, entry.data) for entry, previous in data):
            raise Problem("no_access")

    async def checked(self, operation, *required):
        try:
            result = await operation
        except Problem as err:
            if str(err) in ("uncertain", "applied", "clarify_person", "unknown_person", "clarify_address"):
                self.primary.required.update(required)
            outage = str(err) in ("unavailable", "invalid_response")
            await self.users(local_only=not self.preparing and outage)
            raise
        self.primary.required.update(required)
        if isinstance(result, calendars.Result) and result.status != "ok":
            # Identity outages clear cached grants. Recheck local consent and
            # bindings, but release only the coverage error during recovery.
            await self.users(local_only=True)
            raise Problem(result.status)
        if isinstance(result, calendars.Result):
            self.roles = [
                (source.runtime, roles, calendar, roles.get(calendar))
                for source in self.sources if "calendar_read" in source.required
                for roles, calendar in (
                    (source.runtime.calendar_roles, self.calendar(source).calendar),
                )
            ]
        guards = [
            accounts.calendar_review_guard(self.hass, source.account, self.calendar(source).calendar)
            for source in self.sources if "calendar_read" in source.required
        ]
        await self.users()
        if any(not guard() for guard in guards):
            raise Problem("no_access")
        for source in self.sources:
            if source.runtime.status not in ("ready", "partial") and (
                source.required or self.args.get("source") == "local"
            ):
                raise Problem("no_access")
        return result

    def remember(self, kind, value, source=None, *, contact_only=False, key=None):
        choices = (source or self.primary).runtime.assist_choices
        if key in choices:
            choices.pop(key).cleanup.cancel()
        now = time.monotonic()
        while choices:
            first = next(iter(choices))
            if len(choices) < _MAX_CHOICES and choices[first].expires > now:
                break
            choices.pop(first).cleanup.cancel()
        key = key or uuid4().hex
        # Expire even if the user abandons the conversation. Keep neither the
        # invocation nor its context alive in the timer.
        cleanup = asyncio.get_running_loop().call_later(
            _CHOICE_SECONDS, choices.pop, key, None, context=Context()
        )
        choices[key] = _Choice(self.user, kind, now + _CHOICE_SECONDS, value, cleanup, contact_only)
        return key

    def selected(self, kind, key, source=None):
        choice = (source or self.primary).runtime.assist_choices.get(key)
        if (
            not choice or choice.user != self.user or choice.kind != kind
            or choice.expires <= time.monotonic()
        ):
            raise Problem("select_again")
        if choice.contact_only and self.args.get("kind") != "contact":
            raise Problem("no_access")
        return choice.value

    def can_propose(self, feature, calendar):
        owner = self.settings.owner_for(self.account)
        return (
            self.reviews is not None and self.settings.telegram_for(owner) is not None
            and self.settings.can_propose(
                self.account, self.proposal_user or self.user, feature, calendar=calendar,
            )
            and self.settings.can_read(self.account, owner, feature, calendar=calendar)
            and self.reviews.serving(self.account, feature, builtin=True, owner=owner)
        )

    def require(self, feature, calendar=None, source=None):
        if not self.new_mail and not self.settings.can_read(
            (source or self.primary).account, self.user, feature, calendar=calendar
        ):
            raise Problem("no_access")
        if self.preparing and not self.can_propose(feature, calendar):
            raise Problem("no_access")

    def require_position(self, source, calendar, feature):
        if feature == "contacts":
            if not source.profile.includes("calendars", calendar):
                raise Problem("no_access")
            self.require("contacts", source=source)
        else:
            self.require("calendars", calendar, source)
        source.positions.add((calendar, feature))

    def calendar(self, source=None):
        source = source or self.primary
        if source.via is None:
            source.via = self.selected("calendar", source.key, source)
        if source.via.account != source.account:
            raise Problem("select_again")
        self.require_position(source, source.via.calendar, self.feature)
        return source.via

    def read_calendars(self):
        selected = {}
        for source in self.sources:
            via = self.calendar(source)
            if via in selected:
                raise Problem("invalid_arguments")
            selected[via] = source
            source.required.add("calendar_read")
        self.check(recovery=True)
        return selected

    async def guests(self, via, *, keys=None, bind_email=False, proof_users=()):
        guests = []
        if keys is None:
            keys = self.args.get("people", ())
        entries = tuple(_providers(self.hass, self.service)) if keys else ()
        users = (self.user, *proof_users)
        if self.preparing:
            users += (self.settings.owner_for(via.account),)
        for key in keys:
            if "@" in key:
                guests.append(await self.checked(people.async_resolve(
                    self.hass, self.user, via, key, source="email", confirmed_email=key,
                )))
                continue
            selected = _person_choice(entries, key, self.user)
            copies = selected.available(self.hass, self.settings, self.user, recovery=not self.preparing)
            allowed = copies if len(users) == 1 else selected.available(
                self.hass, self.settings, *users, recovery=not self.preparing,
            )
            allowed = [copy for copy in allowed if copy.email == selected.email]
            if not allowed:
                raise Problem("no_access")
            person = next((copy for copy in allowed if copy.via.account == via.account), allowed[0])
            if person.source == "email":
                if self.preparing or bind_email:
                    _, entry = accounts.connection(self.hass, via.account)
                    person = replace(person, via=via, binding=entry.data["binding"])
            else:
                account = person.via.account
                operation = "directory_read" if person.source == "directory" else "contacts_read"
                # A revision looks the guest up again before it saves anything.
                if account == self.primary.account and not proof_users:
                    self.primary.required.add(operation)
                elif self.guests_only:
                    # Keep the address book proof beside the free/busy proof.
                    if account not in self.contact_sources:
                        self.contact_sources[account] = _Source(self.hass, self.settings, account, None)
                    self.contact_sources[account].required.add(operation)
                person = person.with_copies(copies)
            guests.append(person)
        self.check(recovery=not self.preparing)
        return guests

    def task_list(self):
        self.require("tasks")
        target = self.selected("list", self.args["task_list"])
        if target.source != self.args["source"]:
            raise Problem("select_again")
        return target

    async def profiles(self, offset, limit):
        users = await self.hass.auth.async_get_users()
        self.check()
        active = {u.id: u for u in users if u.is_active and not u.system_generated}
        if self.user not in active:
            raise Problem("no_access")
        owner_names = {}
        for uid, user in active.items():
            raw = getattr(user, "name", None)
            if isinstance(raw, str) and raw.strip():
                display = _preview(raw.strip())
                if display and display not in (uid, "[redacted]"):
                    owner_names[uid] = display

        result = []
        for alias, name in self.aliases.items():
            profile = self.settings.accounts[name]
            if self.user not in profile.readers() or not profile.connection:
                continue
            try:
                source = _Source(self.hass, self.settings, name, alias)
            except Problem:
                continue
            features = _profile_features(self.settings, name, source.entry, self.user)
            if not features:
                continue
            item = {"account": alias, "provider": profile.provider, "features": sorted(features)}
            if profile.hint and (hint := _preview(profile.hint)):
                item["hint"] = hint
            if owner_name := owner_names.get(profile.owner_id):
                item["owner"] = owner_name
            source.profile_features = features
            result.append((item, source))
            if len(result) > offset + limit:
                break
        page = result[offset:offset + limit]
        self.sources.extend(source for _, source in page)
        return _page([item for item, _ in page], offset, len(result) > offset + limit)

    async def retry_carddav(self):
        """Keep the listing grant independent if the contact probe still fails."""
        try:
            await accounts.async_read_access(
                self.hass, self.account, "contacts_read", self.user, calendar=None,
            )
        except Problem as err:
            if str(err) != "no_access":
                raise
            return False
        self.primary.required.add("contacts_read")
        return True

    async def calendars(self, offset, limit):
        items = []
        entry, profile = self.primary.entry, self.primary.profile
        allowed = profile.calendars
        operations = _calendar_operations(entry, profile, self.user, recovery=True)
        if not operations:
            raise Problem("no_access")
        operation = operations[0]
        can_retry_carddav = (
            operation == "calendar_list" and profile.provider == "yandex"
            and self.user in profile.readers("contacts")
        )
        page = allowed[offset:offset + limit]
        info_by_id = {}
        if operation == "calendar_list" and page:
            info_by_id = await self.checked(
                calendars.async_calendar_list(self.hass, self.user, self.account, page), operation,
            )
        for index, calendar in enumerate(page, offset + 1):
            self.require_position(self.primary, calendar, OPERATIONS[operation].feature)
            via = calendars.CalendarRef(self.account, calendar)
            item = {"position": index}
            items.append(item)
            info = None
            if operation == "calendar_list":
                info = info_by_id.get(calendar)
                if info is None:
                    item["unavailable"] = True
                    continue
                if info.name != calendar:
                    item["untrusted_label"] = _preview(info.name)
                if not info.can_create:
                    item["read_only"] = True
            elif not accounts.operation_available(entry, operation):
                # Position-only discovery has no listing to reverify a failed connection.
                self.primary.via = via
                await self.checked(
                    accounts.async_read_access(
                        self.hass, self.account, operation, self.user,
                        calendar=calendar if operation == "calendar_read" else None,
                    ), operation,
                )
            current = _calendar_operations(entry, profile, self.user)
            if "calendar_read" not in current or (
                info and profile.provider == "google"
                and info.relation not in calendar_api.GOOGLE_EVENT_ROLES
            ):
                contacts = any(OPERATIONS[op].feature == "contacts" for op in current)
                if not contacts and can_retry_carddav and accounts.operation_available(
                    entry, "contacts_read", retry_carddav=True
                ):
                    can_retry_carddav = False
                    contacts = await self.checked(self.retry_carddav())
                if not contacts:
                    # Listing alone permits labels, but no follow-up read.
                    continue
                item["contact_only"] = True
            item["calendar"] = self.remember("calendar", via, contact_only="contact_only" in item)
            if (
                info is not None and info.can_create and "contact_only" not in item
                and self.can_propose("calendars", calendar)
                and accounts.operation_available(entry, "calendar_write")
            ):
                item["can_propose"] = True
                if (
                    accounts.operation_available(entry, "free_busy", recovery=True)
                    and accounts.can_organize_invitation(entry)
                ):
                    item["can_invite"] = True
        return _page(items, offset, len(allowed) > offset + limit)

    async def contact(self):
        args = self.args
        source = args["source"]
        via = self.calendar() if self.primary.key else calendar_api.CalendarRef(self.account, "")
        cards = [] if source != "email" else None
        if self.feature == "contacts":
            operation = "contacts_read" if source == "contacts" else "directory_read"
            self.primary.required.add(operation)
            self.check(recovery=True)
        binding = self.primary.entry.data["binding"]
        options = {} if cards is None else {
            "cards": cards, "card_fields": args.get("details", False) or (
                source == "contacts" and self.can_edit_contacts()
            ),
        }
        try:
            person = await self.checked(
                people.async_resolve(
                    self.hass, self.user, via, args["query"], source=source,
                    confirmed_email=args.get("confirmed_email"), **options,
                ),
            )
        except Problem as err:
            # A card stays usable when its address cannot be invited or its name needs a choice.
            if str(err) not in ("clarify_address", "clarify_person", "unknown_person", "invalid_email") or (
                not cards and not getattr(err, "choices", ())
            ):
                raise
            if isinstance(err, people.ClarifyAddress):
                choices = ((email, fingerprint, err.name) for email, fingerprint in err.choices)
                suggestions = {}
            else:
                choices = getattr(err, "choices", ())
                suggestions = {"suggestions": list(map(_preview, getattr(err, "names", ())))}
            rows = await self.contact_rows(cards, source, binding)
            incomplete = getattr(err, "incomplete", False) or len(cards) > len(rows)
            return {
                "status": str(err), **suggestions, "contacts": list(rows.values()),
                **({"no_email": True} if getattr(err, "no_email", False) else {}),
                **({"contact_partial": True} if incomplete else {}),
                "choices": [
                    {
                        **_pick(rows.get(fingerprint, {}), "contact editable reason"),
                        "email": email, "untrusted_name": _preview(name),
                        "person": self.remember("person", people.Person(
                            self.user, via, binding, email, source, args["query"], fingerprint, name=name,
                        )),
                    }
                    for email, fingerprint, name in choices
                ],
            }
        rows = await self.contact_rows(cards or (), source, binding)
        return {
            **({"contacts": list(rows.values())} if rows else {}),
            **_pick(rows.get(person.fingerprint, {}), "contact editable reason"),
            "person": self.remember("person", person), "email": person.email,
            **({"untrusted_name": _preview(person.name)} if source != "email" else {}),
        }

    def can_edit_contacts(self):
        return self.contact_account_reason() is None

    def contact_account_reason(self):
        if self.user not in self.primary.profile.proposers("contacts"):
            return "contact_permission"
        if not accounts.operation_available(
            self.primary.entry, "contacts_write", recovery=True, retry_carddav=True,
        ):
            return "contact_read_only"
        if not self.can_propose("contacts", None):
            return "contact_review_unavailable"
        return None

    def contact_reason(self, source, editable):
        if source == "directory":
            return "contact_directory"
        if reason := self.contact_account_reason():
            return reason
        return "contact_read_only" if editable == "no" else None

    def label(self, name):
        return self.settings.message(name, getattr(self.hass.config, "language", "en"))

    async def contact_rows(self, cards, source, binding):
        # A Google search supplies its own card fields. CardDAV returns the name and email
        # index with the rights of each book, so only details need another request.
        details = self.args.get("details", False)
        writable = source == "contacts" and self.can_edit_contacts()

        async def read(match):
            key = ContactKey(binding, match.resource)
            card, editable = None, match.editable
            if match.google is not None:
                book = ContactBook(ContactKey(binding, ""), "", "yes" if writable else "no")
                card = contact_data.google_card(key, book, contact_google.GoogleContact(match.google))
            elif details:
                try:
                    card = await self.checked(contact_data.async_read_contact(
                        self.hass, self.user, self.account, key,
                    ), "contacts_read")
                except Problem as err:
                    if str(err) not in ("stale_contact", "contact_card_format"):
                        raise
                    editable = "no"
            if card is not None:
                editable = card.editable
            return match, key, card, editable

        # A common first name can match dozens of cards. The user then gives a fuller name.
        # A card saved under just that name has no fuller one, so it comes first.
        wanted = folded(self.args["query"])
        first = sorted(
            cards, key=lambda match: (folded(match.name) != wanted, not match.emails),
        )[:people.SUGGESTIONS]
        rows = {}
        for match, key, card, editable in await asyncio.gather(*map(read, first)):
            reason = self.contact_reason(source, editable)
            unknown = reason is None and editable == "unknown"
            directory = _personal_fields(match.name, match.emails, card) if source == "directory" else None
            rows[match.fingerprint] = {
                "contact": self.remember("contact", _ContactSelection(
                    key, source, match.name, match.emails, directory,
                )),
                "exact": match.exact, "editable": "unknown" if unknown else reason is None,
                "untrusted_name": _preview(match.name),
                **({"emails": list(match.emails)} if match.exact else {}),
                **({"untrusted_invalid_emails": list(map(_preview, match.invalid_emails))}
                   if match.invalid_emails else {}),
                **({"reason": self.label(reason or "contact_rights_unknown")} if reason or unknown else {}),
                **({
                    "untrusted_" + field: (
                        [entry.value for entry in card.phones] if field == "phones"
                        else getattr(card, field)[:_CONTACT_TEXT]
                    )
                    for field in ("phones", "organization", "job_title", "note")
                    if field not in card.unreadable
                } if details and card else {}),
                **({"note_truncated": True} if details and card and "note" not in card.unreadable
                   and len(card.note) > _CONTACT_TEXT else {}),
            }
        return rows

    async def contact_selection(self, key, *, delete):
        await self.users()
        selected = self.selected("contact", key)
        if selected.key.binding != self.primary.entry.data["binding"]:
            raise Problem("select_again")
        source = selected.source
        self.primary.required.add("directory_read" if source == "directory" else "contacts_read")
        self.check(recovery=True)
        card = None if source == "directory" else await self.checked(contact_data.async_read_contact(
            self.hass, self.user, self.account, selected.key,
        ), "contacts_read")
        editable = card and (card.deletable if delete else card.editable)
        if reason := self.contact_reason(source, editable):
            return {
                "status": "contact_read_only", "reason": self.label(reason),
                "create_contact": selected.directory or _personal_fields(selected.name, selected.emails, card),
            }
        return card

    async def contact_books(self):
        await self.users()
        if not self.can_edit_contacts():
            raise Problem("no_access")
        books = await self.checked(contact_data.async_contact_books(
            self.hass, self.user, self.account,
        ), "contacts_read")
        # A book with unknown rights is worth a try only when no other book is known to accept changes.
        return tuple(book for book in books if book.editable == "yes") or tuple(
            book for book in books if book.editable == "unknown"
        )

    def hidden(self, row):
        """Keep private titles silent, except for the user's own ordinary Yandex events."""
        level = (row.get("visibility") or "").lower()
        if (
            level == "private" and self.settings.accounts[row["account"]].provider == "yandex"
            and row["access"] in calendar_api.YANDEX_PARTICIPANT_ROLES
        ):
            # Yandex marks every event private by default, so there it tells nothing.
            return False
        return level in ("private", "confidential")

    def agenda_item(self, selected, row):
        copies = row.get("sources", [row])
        refs = dict.fromkeys(calendars.CalendarRef(r["account"], r["calendar"]) for r in copies)
        via = calendars.CalendarRef(row["account"], row["calendar"])
        if via not in refs or not refs.keys() <= selected.keys():
            raise Problem("partial")
        start, end = row["start"], row["end"]
        item = {"start": start.isoformat(), "end": end.isoformat()}
        if "calendars" in self.args:
            item["calendars"] = [selected[ref].key for ref in refs]
        if any(self.hidden(r) for r in copies):
            return item
        item["untrusted_title"] = _preview(row["title"])
        item["invitation"] = any(r["invitation"] for r in copies)
        if self.watch_read:
            item["_watch_identity"] = tuple(sorted(
                (copy["account"], copy["calendar"], copy["id"], calendar_api.source_instance(copy) or "")
                for copy in copies
            ))
            return item
        if len(copies) != 1:
            # Ask for a single-calendar agenda before targeting one of these copies.
            return item
        original = calendar_api.source_instance(row) or ""
        if (
            isinstance(start, datetime) and bool(original) == row["recurring"]
            and len(row["id"]) <= 1024 and len(original) <= 128
        ):
            item["scope"] = "instance" if original else "single"
            item["event"] = self.remember(
                "event", (via, row["id"], original, _event_signature(start, end, row["title"])),
                selected[via],
            )
        return item

    async def agenda(self, offset, limit):
        selected = self.read_calendars()
        rows = self.events
        if rows is None:
            result = await self.checked(
                calendars.async_agenda(
                    self.hass, self.user, list(selected), self.args["start"], self.args["end"],
                    refresh=True,
                )
            )
            rows = result.events
            if self.raw:
                return {"events": rows}
        if "calendars" not in self.args:
            # The single-calendar form disambiguates even same-calendar copies.
            rows = [row for event in rows for row in event["sources"]]
        if words := folded(self.args.get("query", "")).split():
            # Hidden titles and redacted addresses must not answer guesses about their words.
            rows = [
                row for row in rows
                if not any(self.hidden(copy) for copy in row.get("sources", [row]))
                and all(word in folded(_preview(row["title"])) for word in words)
            ]
        if self.watch_read:
            return {"items": [self.agenda_item(selected, row) for row in rows]}
        items = [self.agenda_item(selected, row) for row in rows[offset:offset + limit]]
        return _page(items, offset, len(rows) > offset + limit)

    async def task_search(self, offset, limit):
        self.require("tasks")
        args = self.args
        source = args["source"]
        operations = ("tasks_read",) if source == "google" else ()
        if args["kind"] == "lists":
            rows = await self.checked(
                tasks.async_lists(
                    self.hass, self.user, self.account, source=source, offset=offset, limit=limit + 1,
                ), *operations,
            )
            items = [
                {"task_list": self.remember("list", replace(target, label="")),
                 "untrusted_label": _preview(target.label)}
                for target in rows[:limit]
            ]
        else:
            target = self.task_list()
            rows = await self.checked(
                tasks.async_search(
                    self.hass, self.user, target, offset=offset, limit=limit + 1,
                    title_preview=_preview, **_pick(args, "query view on"),
                ), *operations,
            )
            items = []
            for row in rows[:limit]:
                item = {
                    "untrusted_title": row.title, "done": row.done,
                    "scheduled": row.scheduled, "deadline": row.deadline,
                }
                if not row.assigned:
                    task = target.source, target.list_id, row.task_id, row.revision
                    item["task"] = task if self.raw else self.remember("task", task)
                items.append(item)
        return _page(items, offset, len(rows) > limit)

    async def inbox(self):
        self.require("mail")
        # Redact the full subject before the mail adapter clips its default preview.
        rows = await self.checked(
            mail.async_search(
                self.hass, self.account, self.user,
                subject_preview=_preview, **_pick(self.args, "sender topic since before unread limit"),
            ), "mail_read",
        )
        # The inbox adapter samples candidates. Even zero hits is not exhaustive.
        result = {"count": len(rows), "sampled": True}
        if self.args.get("details"):
            text = self.settings.can_read_text(self.account, self.user)
            result["items"] = [
                {"message": self.remember("mail", row.ref), "received": row.received.isoformat(),
                 "unread": row.unread, "text": text, "untrusted_sender": _preview(row.sender_name),
                 "untrusted_subject": row.subject}
                for row in rows
            ]
        return result

    async def message(self):
        try:
            return await self.checked(
                mail.async_text(
                    self.hass, self.account, self.user,
                    ref=self.selected("mail", self.args["message"]),
                ), "mail_read",
            )
        except Problem as err:
            if str(err) == "mail_stale":
                raise Problem("select_again") from None
            raise

    async def search(self):
        kind = self.args["kind"]
        offset = self.args.get("offset", 0)
        limit = self.args.get("limit", 3 if kind == "calendars" else 5)
        if kind == "profiles":
            return await self.profiles(offset, limit)
        if kind == "calendars":
            return await self.calendars(offset, limit)
        if kind == "contact":
            return await self.contact()
        if kind == "agenda":
            return await self.agenda(offset, limit)
        if kind in ("lists", "tasks"):
            return await self.task_search(offset, limit)
        if kind == "message":
            return await self.message()
        return await self.inbox()

    async def openings(self, refs, guests, *, via):
        # Verify each proof at its source before querying the selected calendar account.
        verified = [
            await people.verify(
                self.hass, self.user, via, person.binding, person.proof(), contact_via=person.via,
            )
            for person in guests
        ]
        args = self.args
        hours = (args["first_hour"], args["last_hour"]) if "first_hour" in args else None
        return await calendars.async_common_slots(
            self.hass, self.user, refs, verified, args["start"], args["end"], args["minutes"],
            hours=hours, allow_unchecked=True,
        )

    async def availability(self):
        via = None
        if self.guests_only:
            # The guests' own schedules need a permitted position, not its events.
            via = self.calendar()
            refs, guests = [], await self.guests(via)
        else:
            refs, guests = list(self.read_calendars()), []
        if guests:
            self.primary.required.add("free_busy")
            self.check(recovery=True)
        result = await self.checked(self.openings(refs, guests, via=via))
        limit = self.args.get("limit", 5)
        response = {
            "slots": [list(pair) for pair in result.slots[:limit]],
            "more": len(result.slots) > limit, "checked_at": result.checked_at.isoformat(),
        }
        if "calendars" in self.args:
            response["calendars"] = list(self.args["calendars"])
        if result.unchecked:
            response["unchecked"] = [
                key for key, person in zip(self.args["people"], guests, strict=True)
                if person.email in result.unchecked
            ]
        return response

    async def prepare_meeting(self):
        via = self.calendar()
        args = self.args
        guests = await self.guests(via)
        event_id = original = ""
        scope = args.get("scope", "single")
        if "event" in args:
            selected, event_id, original, signature = self.selected("event", args["event"])
            if selected != via or (scope == "instance") != bool(original):
                raise Problem("select_again")
        target = await self.checked(
            meetings.async_select(
                self.hass, self.user, via, scope=scope, event_id=event_id, original=original,
            ), "calendar_list", "calendar_read",
        )
        if event_id:
            event = target.event
            if not event or signature != _event_signature(event.start, event.end, event.title):
                raise Problem("select_again")
        operations = ["calendar_write"]
        if guests or args["action"] == "reschedule" and target.event.attendees:
            operations.append("free_busy")
        result = await self.checked(
            meetings.async_prepare(
                self.hass, self.user, target, attendees=guests,
                **_pick(args, "action notification title location start minutes time_zone"),
            ), *operations,
        )
        unchecked = {"unchecked_guests": len(result.unchecked)} if result.unchecked else {}
        if result.status == "meeting_conflict":
            response = {"status": "meeting_conflict"}
            if args["action"] in ("create", "reschedule"):
                response["alternatives"] = [list(pair) for pair in result.alternatives[:3]]
            return {**response, **unchecked}
        if result.status != "pending" or not result.request_id:
            raise Problem("unavailable")
        return {
            **self.pending(result.request_id), **unchecked,
            **self.meeting_destination(via, result.calendar_name),
        }

    def meeting_destination(self, via, calendar_name):
        label = _preview(calendar_name)
        if not label:
            position = self.settings.accounts[via.account].calendars.index(via.calendar) + 1
            language = getattr(self.hass.config, "language", "en")
            label = f"{self.settings.message('calendar_place', language)} {position}"
        return {"account": self.args["account"], "calendar_label": label}

    async def prepare_task(self):
        target = self.task_list()
        args = self.args
        fields = _pick(args, "title notes scheduled deadline")
        if "task" in args:
            source, list_id, task_id, revision = self.selected("task", args["task"])
            if (source, list_id) != (target.source, target.list_id):
                raise Problem("select_again")
            fields.update(task_id=task_id, revision=revision)
        operations = ("tasks_read", "tasks_write") if target.source == "google" else ()
        key = await self.checked(
            tasks.async_propose(
                self.hass, self.user, target, action=args["action"].removesuffix("_task"), **fields,
            ), *operations,
        )
        return self.pending(key)

    async def prepare_mail(self):
        self.require("mail")
        args = self.args
        if args["action"] == "reply":
            call = mail.async_prepare_reply(
                self.hass, self.account, self.user, ref=self.selected("mail", args["message"]),
                **_pick(args, "recipient body cc bcc"),
            )
        else:
            call = mail.async_prepare(
                self.hass, self.account, self.user, **_pick(args, "to cc bcc subject body"),
            )
        return self.pending(await self.checked(call, "mail_read", "mail_send"))

    async def prepare_contact(self):
        self.require("contacts")
        args = self.args
        action = args["action"].removesuffix("_contact")
        target = self.contact_target
        fields = _pick(args, " ".join(CONTACT_FIELDS))
        change = ContactChange(**{
            field: value if field in SINGLE else tuple(ContactValue(item) for item in value)
            for field, value in fields.items()
        }) if action != "delete" else None
        key = await self.checked(contacts.async_propose_contact(
            self.hass, self.user, self.account, target.key, action=action, change=change,
            revision="" if action == "create" else target.revision,
        ), "contacts_read", "contacts_write")
        return {**self.pending(key), "account": args["account"]}

    @staticmethod
    def pending(key):
        return {"status": "pending", "request": status_key(key)}

    async def prepare(self):
        feature = self.feature
        prepare = {
            "mail": self.prepare_mail,
            "tasks": self.prepare_task,
            "calendars": self.prepare_meeting,
            "contacts": self.prepare_contact,
        }[feature]
        try:
            result = await prepare()
        except Problem as err:
            # Only the queue can establish a matching attempt by this requester.
            if str(err) not in ("uncertain", "applied"):
                raise
            result = {"status": str(err)}
        if not self.reviews.serving(
            self.account, feature, owner=self.settings.owner_for(self.account), builtin=True
        ):
            raise Problem("no_access")
        return result, feature

    async def run(self, tool):
        await self.users()
        if tool == "search":
            return await self.search(), None
        if tool == "availability":
            return await self.availability(), None
        if tool == "prepare":
            return await self.prepare()
        # Status handles are opaque. Each owner book verifies the caller and grants.
        key = self.args["request"]
        for reviews in all_reviews(self.hass):
            if not reviews.owns_status_key(self.user, key):
                continue
            try:
                status, feature = await reviews.status(self.user, key)
            except Problem:
                continue
            self.check()
            if reviews in all_reviews(self.hass):
                return {"status": status}, feature
        raise Problem("no_access")


def _response(settings, language, data, feature=None, *, error=False):
    status = data.setdefault("status", "ok")
    label = {
        "ok": "assist_ok", "pending": "assist_pending", "expired": "telegram_expired",
        "unavailable": "telegram_unavailable", "pending_confirmation": "watch_edit_pending",
    }.get(status, status)
    if status == "meeting_conflict" and "alternatives" not in data:
        label = "invitation_conflict"
    if status == "applied" and feature == "calendars":
        label = "meeting_applied"
    if status == "ok" and feature == "watch":
        label = "watch_ok"
    if status == "ok" and feature == "pending_reviews":
        label = "pending_status"
    if data.get("withdrawn"):
        label = "withdrawn"
    if status == "pending" and data.get("revised"):
        label = "revision_saved_without_card" if data.get("card_delivered") is False else "changed"
    data["message"] = settings.message(label, language)
    return data, error


async def async_call(hass, context, tool, args, **options) -> tuple[dict, bool]:
    """Use only the authenticated HA Context. Never serialize exceptions."""
    from . import assist_scope

    settings = Settings.from_options({})
    language = getattr(hass.config, "language", "en")
    code, hint = "unavailable", ""
    saved, skipped, choices = None, None, None

    def revision_saved(result, feature):
        nonlocal saved
        saved = result, feature

    deadline = asyncio.timeout(_CALL_SECONDS)
    try:
        if service := current_service(hass):
            settings = service.runtime_data
        async with deadline:
            data, feature = await assist_scope.run(hass, context, tool, args, revision_saved=revision_saved, **options)
        # A watch list returns the entire notebook, including Unicode text.
        limit = 65000 if feature in ("watch", "pending_reviews") else 12000
        if len(json.dumps(data, ensure_ascii=False).encode()) <= limit:
            return _response(settings, language, data, feature)
        code = "partial"
    except Problem as err:
        if str(err) in _ERRORS:
            code = str(err)
        elif str(err) == "detached":
            code = "no_access"
        hint = getattr(err, "hint", "")
        skipped = getattr(err, "invitation_skipped", None)
        choices = getattr(err, "choices", None)
    except TimeoutError:
        if saved is not None and deadline.expired():
            return _response(settings, language, *saved)
    except Exception:
        # Provider and parsing errors can contain correspondence or credentials.
        pass
    if tool == "status" and code != "invalid_arguments":
        code = "no_access"
    data = {"status": code, "hint": hint} if hint else {"status": code}
    if skipped:
        data["invitation_skipped"] = skipped
    if choices is not None:
        data["choices"] = choices
    return _response(settings, language, data, error=True)
