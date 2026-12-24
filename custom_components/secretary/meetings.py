"""Trusted scheduling API and one private review handler per bound connection."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
import json
import re
import time

from . import accounts, calendar_api, calendars, meeting_api as api, people
from .approvals import PREVIOUS, Handler, Meeting, Outcome, Proposal
from .calendar_api import CalendarRef, Occurrence
from .mail_model import mailbox
from .planner import (
    DOMAIN, MAX_WINDOW, EditFormatError, Problem, address, instant, literal_address, local, provider_datetime,
)
from .providers import digest, organizer_key, permissions, uses_caldav
from .settings import Account
from .telegram import get_reviews, register_builtin
from .telegram_ui import Listing, Menu, MenuAction, Row, button_label

_NAME_SECONDS = 10
_NAME_CACHE_SECONDS = 900
_EVENTS_SECONDS = 40


@dataclass(frozen=True, repr=False)
class Target:
    """Keep this selection inside trusted code, including the full original snapshot."""

    user_id: str
    via: CalendarRef
    binding: str
    scope: str
    event: api.Event | None


@dataclass(frozen=True)
class Preparation:
    status: str
    request_id: str | None = None
    alternatives: tuple[tuple[str, str], ...] = ()
    unchecked: tuple[str, ...] = ()
    calendar_name: str = ""


def _adapter(hass, user, via):
    if not isinstance(via, CalendarRef) or not via.account or not via.calendar:
        raise Problem("choose_calendar")
    service, entry = accounts.connection(hass, via.account)
    adapter = entry.runtime_data.meetings
    if not adapter or not service.runtime_data.can_read(
        via.account, user, "calendars", calendar=via.calendar
    ):
        raise Problem("choose_calendar")
    adapter.current()
    return adapter


@asynccontextmanager
async def _deadline():
    try:
        async with asyncio.timeout(55):
            yield
    except TimeoutError:
        raise Problem("unavailable") from None


async def async_select(
    hass, user_id: str, via: CalendarRef, *, scope: str,
    event_id: str = "", original: str = "",
) -> Target:
    """Select a new event or one explicit agenda source. Never expand to a series."""
    if (
        scope not in ("single", "instance") or (scope == "instance") != bool(original)
        or (original and not event_id) or not isinstance(event_id, str)
        or not isinstance(original, str)
    ):
        raise Problem("invalid_meeting")
    adapter = _adapter(hass, user_id, via)
    async with _deadline():
        info = await adapter.calendar(user_id, via, create=not event_id)
        event = None
        if event_id:
            event = await adapter.read(user_id, via, event_id, original, info)
    return Target(user_id, via, adapter.profile.binding, scope, event)


def _interval(start, minutes, name):
    tz = api.zone(name)
    if (
        type(minutes) is not int or not 1 <= minutes <= 1440
        or instant(start).microsecond
    ):
        raise Problem("bad_interval")
    return start.astimezone(tz), (instant(start) + timedelta(minutes=minutes)).astimezone(tz)


def _duration(start, end):
    seconds = (instant(end) - instant(start)).total_seconds()
    if seconds % 60 or not 60 <= seconds <= 86400:
        raise Problem("bad_interval")
    return int(seconds // 60)


def _wall_time(day, clock, tz):
    stamp = local(datetime.fromisoformat(f"{day}T{clock}"), tz)
    if stamp.replace(fold=0).utcoffset() != stamp.replace(fold=1).utcoffset():
        raise Problem("edit_bad_time")
    return stamp


def _edited_interval(p, text):
    """Interpret a duration or wall times in the draft's time zone."""
    match = re.fullmatch(
        r"(?:(?:([0-9]{4}-[0-9]{2}-[0-9]{2})\s+)?([0-9]{2}:[0-9]{2})"
        r"(?:\s*[-–]\s*([0-9]{2}:[0-9]{2})|\s+([0-9]{1,4}))|([0-9]{1,4}))",
        text.strip(),
    )
    if not match:
        raise EditFormatError("edit_bad_time")
    day, clock, end_clock, minutes, duration = match.groups()
    tz = api.zone(p.time_zone)
    start = provider_datetime(p.start).astimezone(tz)
    if not clock:
        return start, int(duration)
    day = day or start.date().isoformat()
    start = _wall_time(day, clock, tz)
    if end_clock:
        end = _wall_time(day, end_clock, tz)
        return start, _duration(start, end)
    return start, int(minutes)


def _calendar_name(info):
    """Providers repeat the ID if there is no name."""
    name = info.name
    return name if isinstance(name, str) and name.strip() and name != info.id else ""


def _proposal(
    adapter, via, action, before, *, notification, start, minutes, time_zone, title,
    location, proofs, contact_candidates=(),
):
    google = adapter.google
    if (
        action not in api.ACTIONS or (action == "create") != (before is None)
        or notification != ("all" if google else "provider")
    ):
        raise Problem("invalid_meeting")
    release = action in ("cancel", "decline")
    original = resource = previous_start = previous_end = responding_as = ""
    previous_zones = ()
    organizer = via.calendar
    revision = "new"
    if before:
        if (
            proofs or title is not None or location is not None
            or before.host == (action in api.RESPONSES)
            or (action in api.RESPONSES and before.decision == api.RESPONSES[action])
        ):
            raise Problem("invalid_meeting")
        original = before.original
        resource = api.resource(google, before.event_id, original)
        organizer, responding_as = before.organizer, before.self_email
        revision, attendees = before.revision, before.attendees
        title, location = before.title, before.location
        previous_start, previous_end = before.start.isoformat(), before.end.isoformat()
        if before.time_zone != before.end_time_zone:
            previous_zones = (before.time_zone, before.end_time_zone)
    else:
        location = "" if location is None else location
        attendees = tuple(row[0] for row in proofs)
    attendee_keys = tuple(map(address, attendees))
    if not before and google and organizer.lower() in attendee_keys:
        raise Problem("clarify_person")
    if action in ("create", "reschedule"):
        start, end = _interval(start, minutes, time_zone)
        api.times(google, start, end, time_zone)
        if before and instant(start) == instant(before.start) and instant(end) == instant(before.end):
            raise Problem("invalid_meeting")
    else:
        if start is not None or minutes is not None or time_zone is not None:
            raise Problem("invalid_meeting")
        start, end, time_zone = before.start, before.end, before.time_zone
        if release:
            api.zone(time_zone)
            if instant(start) >= instant(end):
                raise Problem("bad_interval")
        else:
            _duration(start, end)
    if (
        not isinstance(title, str) or not isinstance(location, str)
        or (action == "create" and (not title.strip() or (location and not location.strip())))
        or (not release and len(attendees) > 25)
        or tuple(sorted(set(attendee_keys))) != attendee_keys
        or any(literal_address(a) != a for a in attendees)
    ):
        raise Problem("invalid_meeting")
    return Proposal(
        feature="calendars", builtin=True, account=via.account, provider=adapter.profile.provider,
        binding=adapter.profile.binding, identity=adapter.profile.identity,
        action=action, source=organizer, destination=via.calendar, resource=resource,
        revision=revision, title=title, content=location, attendees=attendees,
        start=start.isoformat(), end=end.isoformat(), time_zone=time_zone, conflicts=(),
        meeting=Meeting(
            scope="instance" if original else "single", original=original,
            notification=notification, organizer=organizer, responding_as=responding_as,
            previous_start=previous_start, previous_end=previous_end,
            previous_zones=previous_zones, proofs=proofs, contact_candidates=contact_candidates,
        ),
    )


async def async_prepare(
    hass, user_id: str, target: Target, *, action: str, notification: str,
    attendees=(), title=None, location=None, start=None, minutes=None, time_zone=None,
) -> Preparation:
    """Queue a full review or return verified alternate windows. Never perform a write."""
    if not isinstance(target, Target) or target.user_id != user_id:
        raise Problem("no_access")
    via = target.via
    adapter = _adapter(hass, user_id, via)
    if (
        target.binding != adapter.profile.binding
        or target.scope != ("instance" if target.event and target.event.original else "single")
    ):
        raise Problem("invalid_meeting")
    proofs = []
    for person in attendees:
        if (
            not isinstance(person, people.Person) or person.user_id != user_id
            or (person.source == "email" and person.via != via)
        ):
            raise Problem("no_access")
        _, entry = accounts.connection(hass, person.via.account)
        if person.binding != entry.data["binding"]:
            raise Problem("no_access")
        proofs.append(person.proof_for(via.account))
    p = _proposal(
        adapter, via, action, target.event, notification=notification, start=start,
        minutes=minutes, time_zone=time_zone, title=title, location=location,
        proofs=tuple(sorted(proofs, key=lambda proof: address(proof[0]))),
        contact_candidates=tuple(row for person in attendees for row in person.candidate_rows()),
    )
    reviews = get_reviews(hass, account=via.account)
    if not reviews or not p.permitted(adapter.settings, user_id, adapter.owner):
        raise Problem("no_access")
    p, info, verified, contact_grants = await adapter.prepare_snapshot(user_id, p)
    if reviews is not get_reviews(hass, account=via.account):
        raise Problem("unavailable")
    registration = await reviews.check_meeting(user_id, p, adapter.handler)
    conflict = await adapter.prepare_availability(user_id, p, info, verified, contact_grants)
    if conflict is not None:
        return conflict
    adapter.current()
    if reviews is not get_reviews(hass, account=via.account):
        raise Problem("unavailable")
    key = await reviews.propose(user_id, p, expected=registration)
    return Preparation(
        "pending", key, unchecked=reviews.unchecked_guests(key), calendar_name=p.meeting.calendar_name,
    )


async def async_status(hass, user_id: str, via: CalendarRef, request_id: str) -> str:
    """Return a queue status only to the original authorized requester."""
    adapter = _adapter(hass, user_id, via)
    reviews = get_reviews(hass, account=via.account)
    if not reviews or not isinstance(request_id, str) or len(request_id) != 32:
        raise Problem("no_access")
    status = await reviews.meeting_status(via.account, via.calendar, user_id, request_id)
    adapter.current()
    if reviews is not get_reviews(hass, account=via.account):
        raise Problem("no_access")
    return status


def receipt_store(hass, entry):
    from homeassistant.helpers.storage import Store

    return Store(
        hass, 1, f"{DOMAIN}.meetings.{entry.entry_id}", private=True, atomic_writes=True
    )


class MeetingAdapter:
    def __init__(self, hass, service, entry):
        self.hass = hass
        self.service = service
        self.options = service.options
        self.settings = service.runtime_data
        self.entry = entry
        self.runtime = entry.runtime_data
        self.name = entry.data["profile"]
        self.profile = self.settings.accounts[self.name]
        self.google = self.profile.provider == "google"
        self.caldav = uses_caldav(entry.data)
        self.handler = Handler(
            self.refresh, self.execute, self.reconcile, self.browse,
            self.menu_names, self.refresh_menu_names,
        )
        self._name_refresh: tuple[str, asyncio.Task] | None = None
        self.unregister = register_builtin(
            hass, self.name, "calendars", self.handler, profile=self.profile
        )

    def _check_profile(self, service):
        data = self.entry.data
        if (
            service is not self.service or data["profile"] != self.name
            or self.profile.connection != (data["provider"], data["binding"], self.entry.unique_id)
        ):
            raise Problem("detached")

    def current(self):
        service, entry = accounts.connection(self.hass, self.name)
        if (
            service.options is not self.options or service.runtime_data is not self.settings
            or entry is not self.entry or entry.runtime_data is not self.runtime
            or self.runtime.meetings is not self
            or Account.from_options(service.options["accounts"][self.name]) != self.profile
        ):
            raise Problem("detached")
        self._check_profile(service)

    @property
    def owner(self):
        binding = self.settings.telegram_for(self.settings.owner_for(self.name))
        if binding is None:
            raise Problem("no_access")
        return binding.owner_id

    async def calendar(self, user, via, *, create):
        """None requests readback only. All mutation paths specify create or edit."""
        self.current()
        api.endpoint(self.google, via.calendar)
        info = await calendars.async_calendar(self.hass, user, via)
        self.current()
        roles = calendar_api.GOOGLE_EVENT_ROLES if create is None else calendar_api.GOOGLE_WRITERS
        if (
            info.id != via.calendar
            or (self.google and info.relation not in roles)
            or (not self.google and info.relation not in ("OWNER", "SHARED"))
            or (create is not None and not (info.can_create if create else info.can_edit))
        ):
            raise Problem("denied")
        return info

    async def read(self, user, via, eid, original, info, *, readback=False, deleted=False):
        self.current()
        reader = calendars._Reader(
            self.hass, self.name, via.calendar, "calendar_read", user, event_role=info.relation
        )

        async def fetch(get, google):
            if not deleted:
                return await api.read_event(get, google, via, eid, original, info.relation)
            url, params = api.endpoint(google, via.calendar, eid, original)
            try:
                row = await get(url, params=params)
            except Problem as err:
                if str(err) == "missing_event":
                    return True
                raise
            return (
                google and row.get("id") == eid and row.get("status") == "cancelled"
                and (
                    "originalStartTime" not in row
                    or calendar_api._original(row, True, UTC) == original
                )
            )

        result = await reader.run(fetch)
        await accounts.active_user(self.hass, user)
        reader.check()
        self.current()
        if "calendar_read" not in self.runtime.granted:
            raise Problem("no_access")
        # Google marks the attendee for this calendar copy as self, even when
        # the signed-in user is editing another person's calendar.
        if self.google and not deleted and not result.host and (
            info.primary is not True or (not readback and info.relation != "owner")
        ):
            raise Problem("denied")
        return result

    def bind_organizer(self, p):
        """Bind Yandex invitations to the verified account address."""
        if self.google or p.action != "create" or not p.attendees:
            return p
        if not accounts.can_organize_invitation(self.entry):
            raise Problem("yandex_organizer")
        proof = self.runtime.calendar_organizer
        if any(organizer_key(p.binding, guest) == proof for guest in p.attendees):
            raise Problem("clarify_person")
        return p if p.revision == proof else replace(p, revision=proof)

    def _check_organizer(self, p):
        if self.bind_organizer(p) != p:
            raise Problem("stale")

    def _contact_grants(self, p):
        """Pin each proof's connection and consent for the duration of a check."""
        grants = {}
        for account in p.meeting.contact_proof_accounts(p.account):
            _, entry = accounts.connection(self.hass, account)
            grants[account] = (entry, entry.runtime_data, entry.data)
        return grants

    def _check_contact_grants(self, p, grants):
        for account, operations in p.meeting.contact_proof_accounts(p.account).items():
            entry, runtime, data = grants[account]
            if (
                accounts.connection(self.hass, account)[1] is not entry
                or entry.runtime_data is not runtime or not accounts.same_grant(data, entry.data)
                or runtime.status not in ("ready", "partial")
                or not all(accounts.operation_available(entry, op) for op in operations)
            ):
                raise Problem("no_access")

    async def revision_draft(
        self, user, p, via, *, start, minutes, time_zone, notification, title, location, proofs,
        contact_candidates=(),
    ):
        """Keep the selected event and its provider revision bound to a reschedule."""
        self.current()
        same_account = p.account == via.account
        if (
            same_account and not self.google and p.action == "create" and p.attendees
            and self.runtime.calendar_organizer is None
        ):
            await accounts.async_check_proposal(
                self.hass, self.name, "calendar_write", user, calendar=p.destination,
            )
            self.current()
        if same_account:
            self._check_organizer(p)
        if p.action == "create":
            return _proposal(
                self, via, p.action, None, notification=notification, start=start, minutes=minutes,
                time_zone=time_zone, title=title, location=location, proofs=proofs,
                contact_candidates=contact_candidates,
            )
        start, end = _interval(start, minutes, time_zone)
        api.times(self.google, start, end, time_zone)
        return replace(
            p, start=start.isoformat(), end=end.isoformat(), time_zone=time_zone,
            meeting=replace(p.meeting, notification=notification, unchecked=()),
        )

    async def prepare_snapshot(self, user, p):
        """Check the requester's provider grants and resolve the exact guest proofs."""
        contact_grants = self._contact_grants(p)
        await accounts.async_check_proposal(
            self.hass, self.name, "calendar_write", user, calendar=p.destination,
        )
        self.current()
        p = self.bind_organizer(p)
        async with _deadline():
            info, verified = await self.verify_selection(user, p, contact_grants)
        p = replace(p, meeting=replace(p.meeting, calendar_name=_calendar_name(info)))
        return p, info, verified, contact_grants

    async def prepare_availability(self, user, p, info, verified, contact_grants):
        async with _deadline():
            before = await self.snapshot(user, p, info)
            result = await self.availability(user, p, before, verified)
            self._check_contact_grants(p, contact_grants)
            if result is None or result.slots:
                return None
            if p.action not in ("create", "reschedule"):
                return Preparation("meeting_conflict")
            alternatives = await self.availability(user, p, before, verified, alternatives=True)
            self._check_contact_grants(p, contact_grants)
            return Preparation(
                "meeting_conflict", alternatives=alternatives.slots[:3],
                unchecked=alternatives.unchecked,
            )

    def edit_draft(self, p: Proposal, field: str, text: str) -> Proposal:
        """Rebuild a new-event draft using the ordinary proposal rules."""
        self.current()
        self._check_organizer(p)
        title, location, proofs = p.title, p.content, p.meeting.proofs
        if field == "title":
            title = text.strip()
            if not title or len(title) > 1024 or not title.isprintable():
                raise Problem("edit_bad_title")
        elif field == "location":
            if not text.strip():
                raise Problem("menu_empty_reply")
            location = text
        elif field == "clear_location":
            location = ""
        elif field == "add_guest":
            try:
                email = mailbox(text.strip())
            except Problem as err:
                raise EditFormatError("invalid_email") from err
            if address(email) in map(address, p.attendees):
                raise Problem("edit_guest_duplicate")
            if len(p.attendees) >= 25:
                raise Problem("edit_guest_limit")
            proofs = tuple(sorted(
                (*proofs, (email, "email", email, "")), key=lambda proof: address(proof[0]),
            ))
        elif field == "clear_guests":
            proofs = ()
        elif field != "time":
            raise Problem("unavailable")

        start = provider_datetime(p.start)
        minutes = _duration(start, provider_datetime(p.end))
        kept_emails = {proof[0] for proof in proofs}
        try:
            if field == "time":
                start, minutes = _edited_interval(p, text)
            draft = self.bind_organizer(_proposal(
                self, CalendarRef(p.account, p.destination), p.action, None,
                notification=p.meeting.notification, start=start, minutes=minutes,
                time_zone=p.time_zone, title=title, location=location, proofs=proofs,
                contact_candidates=tuple(row for row in p.meeting.contact_candidates if row[0] in kept_emails),
            ))
        except (OverflowError, ValueError) as err:
            if field == "time":
                raise Problem("edit_bad_time") from err
            raise
        except Problem as err:
            if field == "time" and str(err) in ("bad_interval", "partial"):
                raise Problem("edit_bad_time") from err
            if field == "add_guest" and str(err) == "clarify_person":
                raise Problem("edit_guest_self") from err
            raise
        return replace(draft, meeting=replace(
            draft.meeting, calendar_name=p.meeting.calendar_name,
            unchecked=p.meeting.unchecked if proofs == p.meeting.proofs and field != "time" else (),
        ))

    async def verify_selection(self, user, p, contact_grants):
        """Verify this caller's source and contact proofs even for a matching retry."""
        self.current()
        if (
            p.feature != "calendars" or p.account != self.name or not p.meeting
            or not p.builtin or not p.dispatchable() or not p.matches(self.settings)
            or not p.readable(self.settings, user) or p.action not in api.ACTIONS
        ):
            raise Problem("invalid_meeting")
        via = CalendarRef(self.name, p.destination)
        info = await self.calendar(user, via, create=p.action == "create")
        self._check_organizer(p)
        verified = []
        if p.action == "create":
            for proof in p.meeting.proofs:
                if len(proof) == 4:
                    verified.append(await people.verify(self.hass, user, via, p.binding, proof))
                else:
                    account = proof[4]
                    profile = self.settings.accounts[account]
                    if not profile.calendars:
                        raise Problem("no_access")
                    contact_via = CalendarRef(account, profile.default_calendar or profile.calendars[0])
                    binding = contact_grants[account][2]["binding"]
                    verified.append(await people.verify(
                        self.hass, user, via, binding, proof[:4], contact_via=contact_via,
                    ))
        self.current()
        self._check_contact_grants(p, contact_grants)
        if not {"calendar_read", "calendar_write"}.issubset(self.runtime.granted):
            raise Problem("no_access")
        return info, verified

    async def snapshot(self, user, p, info):
        self.current()
        via = CalendarRef(self.name, p.destination)
        before = None
        if p.action != "create":
            before = await self.read(user, via, api.event_id(p), p.meeting.original, info)
            if before.revision != p.revision:
                raise Problem("stale")
        moving = p.action in ("create", "reschedule")
        start, end = provider_datetime(p.start), provider_datetime(p.end)
        current = _proposal(
            self, via, p.action, before, notification=p.meeting.notification,
            start=start if moving else None, minutes=_duration(start, end) if moving else None,
            time_zone=p.time_zone if moving else None, title=p.title if not before else None,
            location=p.content if not before else None, proofs=p.meeting.proofs,
            contact_candidates=p.meeting.contact_candidates,
        )
        current = replace(
            current, meeting=replace(
                current.meeting, unchecked=p.meeting.unchecked,
                calendar_name=p.meeting.calendar_name,
            )
        )
        if self.bind_organizer(current) != p:
            raise Problem("stale")
        if "calendar_write" not in self.runtime.granted:
            raise Problem("no_access")
        return before

    async def availability(self, user, p, before, verified, *, alternatives=False):
        if p.action in ("cancel", "decline"):
            return None
        via = CalendarRef(self.name, p.destination)
        tz = api.zone(p.time_zone)
        start, end = (provider_datetime(s).astimezone(tz) for s in (p.start, p.end))
        minutes = _duration(start, end)
        replacing = None
        if before:
            if p.action == "reschedule":
                # Existing attendees come from the fully read selected event.
                verified = [calendars.VerifiedPerson(user, via, a) for a in before.attendees]
            replacing = Occurrence(
                via, before.event_id, before.original or None,
                instant(before.start), instant(before.end),
            )
        result = await calendars.async_common_slots(
            self.hass, user, [via], verified, start,
            (instant(end) + timedelta(days=7)).astimezone(tz) if alternatives else end,
            minutes, replacing=replacing, allow_unchecked=True,
        )
        self.current()
        if result.status != "ok":
            raise Problem(result.status)
        self._check_organizer(p)
        if self.google:
            projection = self.runtime.calendar_roles.get(via.calendar)
            if not projection or projection.role not in calendar_api.GOOGLE_WRITERS:
                raise Problem("denied")
        return result

    def _check_access(self, p, info, data, projection, contact_grants):
        """Keep the listing and grants valid through later reads and awaits."""
        self.current()
        required = {"calendar_list", "calendar_read", "calendar_write"}
        if p.action in ("create", "reschedule") and p.attendees:
            required.add("free_busy")
        if (
            not accounts.same_grant(data, self.entry.data)
            or self.runtime.status not in ("ready", "partial")
            or self.runtime._invalid or not required.issubset(data["operations"])
            or not required.issubset(self.runtime.granted)
            or not required.issubset(permissions(data, None))
            or self.runtime.calendar_settings is not self.settings
            or (self.google and (
                not projection or projection.role != info.relation
                or projection is not self.runtime.calendar_roles.get(p.destination)
            ))
        ):
            raise Problem("no_access")
        self._check_contact_grants(p, contact_grants)

    async def _check(self, p):
        """Recheck the review as owner and pin contact grants through dispatch."""
        contact_grants = self._contact_grants(p)
        info, verified = await self.verify_selection(self.owner, p, contact_grants)
        data = self.entry.data
        projection = self.runtime.calendar_roles.get(p.destination)
        before = await self.snapshot(self.owner, p, info)
        result = await self.availability(self.owner, p, before, verified)
        self._check_access(p, info, data, projection, contact_grants)
        if result is not None and not result.slots:
            raise Problem("meeting_conflict")
        unchecked = set(result.unchecked) if result else set()
        return before, unchecked - set(p.meeting.unchecked), _calendar_name(info), contact_grants

    async def refresh(self, p):
        try:
            async with asyncio.timeout(55):
                reviews = get_reviews(self.hass, account=self.name)
                if not reviews:
                    raise Problem("no_access")
                _, guard = reviews.handler_guard(self.handler, p, None)
                try:
                    _, unchecked, name, _ = await self._check(p)
                except Problem as err:
                    if str(err) == "meeting_conflict":
                        guard()
                    raise
                guard()
                if not unchecked and name == p.meeting.calendar_name:
                    return p
                # The queue shows the changed review again before any approval counts.
                if unchecked:
                    unchecked = tuple(sorted(unchecked.union(p.meeting.unchecked)))
                return replace(p, meeting=replace(
                    p.meeting, unchecked=unchecked or p.meeting.unchecked, calendar_name=name,
                ))
        except TimeoutError:
            return None

    @asynccontextmanager
    async def _authorize(self, reviews, user, guard, p, before, contact_grants):
        via = CalendarRef(self.name, p.destination)
        if not p.permitted(self.settings, user, self.owner):
            raise Problem("no_access")
        await accounts.async_check_proposal(
            self.hass, self.name, "calendar_write", user, calendar=via.calendar
        )
        guard()
        self.current()
        self._check_organizer(p)
        info = await self.calendar(self.owner, via, create=before is None)
        guard()
        if before:
            latest = await self.read(
                self.owner, via, before.event_id, before.original, info
            )
            if latest != before:
                raise Problem("stale")
        data = self.entry.data
        # Finish reads before taking the transport lock. Recheck both users
        # together, then the exact reservation and session without another await.
        projection = self.runtime.calendar_roles.get(via.calendar)
        async def check():
            users = {
                u.id for u in await self.hass.auth.async_get_users()
                if u.is_active and not u.system_generated
            }
            guard()
            self._check_access(p, info, data, projection, contact_grants)
            self._check_organizer(p)
            if reviews is not get_reviews(self.hass, account=self.name) or not {self.owner, user} <= users:
                raise Problem("no_access")

        async with self.runtime.calendar_lock:
            await check()
            calendars.check_cooldown(self.runtime)
            yield accounts.calendar_credentials(self.entry), info.relation, check

    async def _acknowledged(self, p, key, before, reply, role):
        """Validate the actual write response before retaining a recovery handle."""
        if p.action == "cancel":
            return before.event_id
        if self.google:
            eid = before.event_id if before else api.insert_id(key)

            async def response(url, *, params):
                return reply

            event = await api.read_event(
                response, True, CalendarRef(self.name, p.destination), eid,
                p.meeting.original, role,
            )
            if not self._matches(p, event) or (before and event.etag == before.etag):
                raise Problem("partial")
            return eid
        if p.action in api.RESPONSES:
            if (
                reply.get("decision") != api.RESPONSES[p.action].upper()
                or reply.get("participation_type") != "ATTENDEE"
                or address(reply.get("email")) != address(p.meeting.responding_as)
            ):
                raise Problem("partial")
            return before.event_id
        eid = api.identifier(reply.get("event_id"))
        if before and eid != before.event_id:
            raise Problem("partial")
        return eid

    def _matches(self, p, event):
        if not self.google and p.action == "create" and p.attendees:
            # Older receipts predate the organizer proof. They still require
            # the provider's ORGANIZER relation and the exact guest set.
            proof = self.runtime.calendar_organizer if p.revision == "new" else p.revision
            if proof and proof != organizer_key(p.binding, event.organizer):
                return False
        zones = (p.time_zone, p.time_zone)
        if p.action in api.RESPONSES and p.meeting.previous_zones:
            zones = p.meeting.previous_zones
        if self.caldav:
            # Yandex renames zones, such as Europe/Kiev to Europe/Kyiv. The local
            # times and offsets below must still agree.
            zones = (event.time_zone, event.end_time_zone)
        return (
            event.revision != p.revision
            and event.title == p.title and event.location == p.content
            and tuple(map(address, event.attendees)) == tuple(map(address, p.attendees))
            and event.original == p.meeting.original
            and event.host == (p.action not in api.RESPONSES)
            and (p.action == "create" or event.organizer == p.meeting.organizer)
            and (
                address(event.self_email) == address(p.meeting.responding_as)
                if p.action in api.RESPONSES else event.self_email == p.meeting.responding_as
            )
            and (p.action not in api.RESPONSES or event.decision == api.RESPONSES[p.action])
            and event.start.isoformat() == p.start and event.end.isoformat() == p.end
            and (event.time_zone, event.end_time_zone) == zones
        )

    async def _confirmed(self, p, eid):
        via = CalendarRef(self.name, p.destination)
        info = await self.calendar(self.owner, via, create=None)
        if p.action != "cancel":
            event = await self.read(self.owner, via, eid, p.meeting.original, info, readback=True)
            return self._matches(p, event)
        # Absence is meaningful only after an acknowledged delete and a complete
        # fresh range read with the original account's event access intact.
        start, end = (instant(provider_datetime(s)) for s in (p.start, p.end))
        if start >= end:
            return False
        while start < end:
            stop = start + min(MAX_WINDOW, end - start)
            agenda = await calendars.async_agenda(
                self.hass, self.owner, [via], start, stop, refresh=True
            )
            self.current()
            if agenda.status != "ok" or any(
                row["id"] == eid and (calendar_api.source_instance(row) or "") == p.meeting.original
                for event in agenda.events for row in event["sources"]
            ):
                return False
            start = stop
        return await self.read(
            self.owner, via, eid, p.meeting.original, info, deleted=True
        )

    @staticmethod
    def _signature(p):
        snapshot = asdict(p)
        # The meeting payload predates the shared adapter marker and some fields of tasks.
        for key in ("builtin", *PREVIOUS):
            del snapshot[key]
        del snapshot["meeting"]["calendar_name"]
        del snapshot["meeting"]["contact_candidates"]
        # Older receipts predate these fields. Keep their exact digest.
        for key in ("previous_zones", "unchecked"):
            if not snapshot["meeting"][key]:
                del snapshot["meeting"][key]
        return digest(json.dumps(snapshot, sort_keys=True))

    def _negative(self, p, receipt) -> bool:
        # Google and CalDAV compare the reviewed version before an edit. Only
        # their refusal is a definitive negative receipt.
        # The review ID survives a revised snapshot, whose digest can differ.
        return (
            (self.google or self.caldav)
            and p.action in ("reschedule", "cancel", *api.RESPONSES)
            and isinstance(receipt, list) and len(receipt) == 2 and receipt[1] is None
            and isinstance(receipt[0], str) and re.fullmatch("[0-9a-f]{64}", receipt[0]) is not None
        )

    async def _save_receipts(self, receipts):
        # A service reload can retire the review while the provider is replying.
        # The meeting lock protects the original entry through provider unload.
        self._check_profile(self.runtime._current(self.hass, self.entry))
        saved = dict(list(receipts.items())[-100:])
        await receipt_store(self.hass, self.entry).async_save(saved)
        if await receipt_store(self.hass, self.entry).async_load() != saved:
            raise Problem("unavailable")

    async def execute(self, key, p):
        """Only the currently dispatching private approval can consume this write."""
        reviews = get_reviews(self.hass, account=self.name)
        if not reviews or not isinstance(key, str) or not key:
            raise Problem("no_access")
        user, guard = reviews.handler_guard(self.handler, p, key)
        async with self.runtime.meeting_lock, asyncio.timeout(60):
            # End the provider work first, so the outcome can still be recorded.
            deadline = asyncio.get_running_loop().time() + 55
            try:
                async with asyncio.timeout_at(deadline):
                    receipts = await receipt_store(self.hass, self.entry).async_load()
            except TimeoutError:
                # Nothing was sent. The next attempt checks the receipt first again.
                return Outcome.NOT_SUBMITTED
            if receipts is None:
                receipts = {}
            if not isinstance(receipts, dict):
                return Outcome.UNKNOWN
            if key in receipts:
                if not self._negative(p, receipts[key]):
                    return Outcome.UNKNOWN
                # A fresh private decision reached execution. Remove the previous
                # rejection durably before it could mask a lost second response.
                del receipts[key]
                await self._save_receipts(receipts)

            dispatched = False

            try:
                async with asyncio.timeout_at(deadline):
                    guard()
                    before, unchecked, _, contact_grants = await self._check(p)
                    if unchecked:
                        raise Problem("stale")
                    guard()
                    method, url, params, body = api.mutation(p, key, before)
                    async with self._authorize(
                        reviews, user, guard, p, before, contact_grants,
                    ) as (access, role, check):
                        async def submit():
                            """CalDAV still reads after it is called. Only its writes count as sent."""
                            nonlocal dispatched
                            await check()
                            dispatched = True

                        try:
                            etag = before.etag if before else None
                            if access.caldav:
                                reply = await calendars._caldav(
                                    self.hass, access, p.destination, url, params, body,
                                    method=method, etag=etag, uid=api.insert_id(key), guard=submit,
                                )
                            else:
                                dispatched = True
                                reply = await calendars._transport(
                                    self.hass, p.provider, access.credential, url, params,
                                    body, event_method=method, etag=etag,
                                )
                            if method != "DELETE":
                                calendar_api._complete(reply)
                        finally:
                            self.runtime.reset_calendars()
            except (Problem, TimeoutError) as err:
                if str(err) == "rate_limited":
                    calendars.rate_limited(self.runtime)
                if not dispatched:
                    return Outcome.NOT_SUBMITTED
                if str(err) == "precondition_failed":
                    receipts[key] = [self._signature(p), None]
                    await self._save_receipts(receipts)
                return Outcome.UNKNOWN
            eid = await self._acknowledged(p, key, before, reply, role)
            # Retain authenticated evidence before readback checks the current
            # adapter, settings and live read grants. A missing receipt cannot authorize a resend.
            receipts[key] = [self._signature(p), eid]
            await self._save_receipts(receipts)
            if await self._confirmed(p, eid):
                return Outcome.APPLIED
            return Outcome.UNKNOWN

    async def reconcile(self, key, p):
        """An ambiguous result stays blocked unless the exact effect can be proved."""
        async with self.runtime.meeting_lock, asyncio.timeout(40):
            self.current()
            if (
                p.account != self.name or not p.meeting or p.feature != "calendars" or not p.builtin
                or not p.readable(self.settings, self.owner)
            ):
                return Outcome.UNKNOWN
            await accounts.async_read_access(
                self.hass, self.name, "calendar_read", self.owner, calendar=p.destination
            )
            self.current()
            data = await receipt_store(self.hass, self.entry).async_load() or {}
            receipt = data.get(key)
            if self._negative(p, receipt):
                await self.calendar(self.owner, CalendarRef(self.name, p.destination), create=None)
                if "calendar_read" not in self.runtime.granted:
                    return Outcome.UNKNOWN
                return Outcome.NOT_APPLIED
            if receipt and receipt[0] == self._signature(p):
                eid = api.identifier(receipt[1])
            elif (self.google or self.caldav) and p.action == "create":
                eid = api.insert_id(key)
            else:
                return Outcome.UNKNOWN
            if await self._confirmed(p, eid):
                return Outcome.APPLIED
            return Outcome.UNKNOWN

    async def _run_name_refresh(self, via):
        try:
            async with asyncio.timeout(_NAME_SECONDS):
                return await calendars.async_calendar(self.hass, self.owner, via)
        except (Problem, TimeoutError):
            return None

    def _clear_name_refresh(self, task):
        if self._name_refresh is not None and self._name_refresh[1] is task:
            self._name_refresh = None
        if not task.cancelled():
            task.exception()

    def _start_name_refresh(self, via):
        current = self._name_refresh
        if current is None or current[1].done():
            task = asyncio.create_task(self._run_name_refresh(via))
            current = (via.calendar, task)
            self._name_refresh = current
            task.add_done_callback(self._clear_name_refresh)
        return current

    async def place(self, via):
        """Use the inventory for display names. The agenda verifies event access."""
        names = self.runtime.calendar_names
        fresh = time.monotonic() - self.runtime.calendar_names_at < _NAME_CACHE_SECONDS
        if fresh and via.calendar in names:
            name = self.menu_name(via.calendar, names[via.calendar])
        else:
            target, task = self._start_name_refresh(via)
            await asyncio.wait({task}, timeout=_NAME_SECONDS)
            names = self.runtime.calendar_names
            info = task.result() if task.done() and not task.cancelled() else None
            if info is not None and (target == via.calendar or info.id == via.calendar):
                name = self.menu_name(info.id, info.name)
            elif via.calendar in names:
                name = self.menu_name(via.calendar, names[via.calendar])
            else:
                name = ""
        return name or Menu(self.settings, self.hass.config.language).calendar_label(
            self.name, via.calendar,
        )

    @staticmethod
    def menu_name(calendar, name):
        from .previews import _redact_emails

        if not isinstance(name, str) or name == calendar:
            return ""
        label = button_label(name)
        return label if _redact_emails(label) == label else ""

    def menu_names(self):
        return {
            cid: label for cid, name in self.runtime.calendar_names.items()
            if (label := self.menu_name(cid, name))
        }

    async def refresh_menu_names(self):
        if (
            self.runtime.calendar_names_at
            and time.monotonic() - self.runtime.calendar_names_at >= _NAME_CACHE_SECONDS
        ):
            for cid in self.profile.calendars:
                if self.settings.can_read(self.name, self.owner, "calendars", calendar=cid):
                    _, task = self._start_name_refresh(CalendarRef(self.name, cid))
                    await asyncio.shield(task)
                    break

    async def menu_actions(self, via, row):
        original = calendar_api.source_instance(row) or ""
        if row["recurring"] and not original or not isinstance(row["start"], datetime):
            return ()
        try:
            await accounts.async_check_proposal(
                self.hass, self.name, "calendar_write", self.owner, calendar=via.calendar,
            )
            target = await async_select(
                self.hass, self.owner, via, scope="instance" if original else "single",
                event_id=row["id"], original=original,
            )
        except Problem as err:
            if str(err) in ("no_access", "denied", "invalid_meeting"):
                return ()
            raise
        event = target.event
        if (
            event is None or event.title != row["title"]
            or instant(event.start) != instant(row["start"])
            or instant(event.end) != instant(row["end"])
        ):
            raise Problem("stale")
        notification = "all" if self.google else "provider"

        async def submit(_, action):
            self.current()
            result = await async_prepare(
                self.hass, self.owner, target, action=action, notification=notification,
            )
            if result.status != "pending":
                raise Problem(result.status)

        actions = []
        for action in ("cancel",) if event.host else ("accept", "tentative", "decline"):
            try:
                _proposal(
                    self, via, action, event, notification=notification, start=None,
                    minutes=None, time_zone=None, title=None, location=None, proofs=(),
                )
            except Problem:
                continue
            actions.append(MenuAction("meeting_" + action, partial(submit, action=action)))
        return tuple(actions)

    async def browse(self, section, calendar):
        self.current()
        if section not in ("agenda", "invitations") or not calendar:
            raise Problem("no_access")
        via = CalendarRef(self.name, calendar)
        tz = api.zone(self.hass.config.time_zone)
        start = datetime.now(UTC).astimezone(tz)
        place = await self.place(via)
        self.current()
        roles = self.runtime.calendar_roles
        try:
            async with asyncio.timeout(_EVENTS_SECONDS):
                result = await calendars.async_agenda(
                    self.hass, self.owner, [via], start, start + timedelta(days=7),
                    refresh=True,
                )
        except TimeoutError:
            # A denial can arrive before the time runs out.
            role = roles.get(calendar)
            denied = self.runtime.calendar_roles is not roles or role and role.denied
            result = calendars.Result("denied" if denied else "unavailable")
        self.current()
        if result.status == "calendar_plan":
            return Listing(notes=(
                self.settings.message(result.status, self.hass.config.language),
            ))
        if result.status in ("unavailable", "rate_limited", "partial"):
            # The name tells which calendar failed.
            return Listing(place=place, notes=(
                self.settings.message(result.status, self.hass.config.language),
            ))
        if result.status != "ok":
            raise Problem(result.status)
        rows = []
        for event in result.events:
            for row in event["sources"]:
                if section == "invitations" and not row["invitation"]:
                    continue
                edges = [
                    value.astimezone(tz) if isinstance(value, datetime) else value
                    for value in (row["start"], row["end"])
                ]
                rows.append(Row(row["title"], *edges, item=partial(self.menu_actions, via, row)))
        return Listing(tuple(rows), place=place)
