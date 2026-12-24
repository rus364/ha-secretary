"""Trusted multi-account reads. No HA entities, credentials or HTTP data in results."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import accounts, calendar_api
from .bounded import read_json, single_attempt
from .calendar_api import CalendarInfo, CalendarRef, LostCalendar
from .planner import Problem, free, instant, literal_address, local, merge, window

FRESH = timedelta(seconds=60)
CACHE_SIZE = 8


@dataclass(frozen=True)
class VerifiedPerson:
    """Trusted caller's resolved, authorized address, scoped to one grant."""

    user_id: str
    via: CalendarRef
    email: str


@dataclass(frozen=True)
class Result:
    """Only ok has complete coverage. checked_at is the oldest contributing read."""

    status: str
    checked_at: datetime | None = None
    events: tuple[dict, ...] = ()
    slots: tuple[tuple[str, str], ...] = ()
    unchecked: tuple[str, ...] = ()  # Only with allow_unchecked. Never treat them as free.


def _status(error):
    code = str(error)
    if code in ("denied", "no_access", "reauth_required", "expired", "identity_error", "hidden", "app_blocked"):
        return "denied"
    if code in ("partial", "stale", "rate_limited", "calendar_plan"):
        return code
    return "unavailable"


def _fresh(when):
    return timedelta() <= datetime.now(UTC) - when < FRESH


def _session(hass):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    return async_get_clientsession(hass)


def check_cooldown(runtime):
    if time.monotonic() < runtime.retry_at:
        raise Problem("rate_limited")


def rate_limited(runtime):
    if time.monotonic() >= runtime.retry_at:
        runtime.retry_at = time.monotonic() + 60


async def _http(hass, access, url, params, body, on_denied=None, *, event=False):
    return await _transport(
        hass, access.provider, access.credential, url, params, body,
        on_denied=on_denied, event_method="GET" if event else None,
    )


async def _transport(
    hass, provider, token, url, params, body, *, event_method=None, etag=None, on_denied=None,
):
    """Use one bounded, non-redirecting transport for calendar and event calls."""
    google = provider == "google"
    headers = {"Authorization": ("Bearer " if google else "OAuth ") + token}
    if etag is not None:
        headers["If-Match"] = etag
    expected = 204 if event_method == "DELETE" else (
        201 if event_method == "POST" and not google else 200
    )
    options = single_attempt() if event_method == "DELETE" else {}
    failure = "unavailable"
    try:
        async with asyncio.timeout(12 if event_method else 20):
            async with _session(hass).request(
                event_method or ("GET" if body is None else "POST"),
                url,
                headers=headers,
                params=params,
                json=body,
                allow_redirects=False,
                **options,
            ) as response:
                status = response.status
                if status == expected:
                    return None if expected == 204 else await read_json(response)
                if event_method and status in (404, 410):
                    failure = "missing_event"
                elif status == 412 and google and etag is not None:
                    failure = "precondition_failed"
                elif status in (401, 403, 404):
                    # Keep the denial even if decoding or the outer timeout interrupts us.
                    failure = "denied"
                    if status == 403 and google:
                        errors = (await read_json(response))["error"]["errors"]
                        if isinstance(errors, list) and errors and all(
                            isinstance(e, dict)
                            and e.get("reason") in calendar_api.RATE_LIMIT_REASONS
                            for e in errors
                        ):
                            failure = "rate_limited"
                elif status == 402 and not google:
                    failure = "calendar_plan"
                elif status == 429:
                    failure = "rate_limited"
                elif status == 410:
                    failure = "reset_sync"
                elif status == 206:
                    failure = "partial"
    except asyncio.CancelledError:
        if failure == "denied" and on_denied:
            with suppress(Problem):
                on_denied()
        raise
    except Exception:
        # Client errors may contain a URL, a cursor or request data.
        pass
    raise Problem(failure)


async def _caldav(hass, access, calendar, url, params, body, **write):
    """The CalDAV counterpart of _transport, for one authorized call."""
    from .yandex_calendar import CalDAV

    client = CalDAV(
        _session(hass), access.email, access.credential, calendar,
        ZoneInfo(hass.config.time_zone),
    )
    try:
        async with asyncio.timeout(40):
            return await client(url, params, body, **write)
    except TimeoutError:
        raise Problem("unavailable") from None


@dataclass(frozen=True)
class _Projection:
    """Identity changes even if access is reduced and then restored."""

    role: str

    @property
    def readable(self):
        return self.role in calendar_api.GOOGLE_EVENT_ROLES

    @property
    def denied(self):
        return self.role in ("none", "lost")


class _Reader:
    """One operation on one binding. Recheck after awaits and before releasing data."""

    def __init__(
        self, hass, name, calendar, operation, user_id, *, managed=False, event_role=None,
    ):
        if (not managed and not user_id) or (
            not calendar and not (managed and operation == "calendar_list")
        ):
            raise Problem("denied")
        self.hass = hass
        self.name = name
        self.calendar = calendar
        self.operation = operation
        self.user_id = user_id
        self.managed = managed
        self.event_role = event_role
        service, self.entry = accounts.connection(hass, name)
        self.options = service.options
        self.settings = service.runtime_data
        self.runtime = self.entry.runtime_data
        self.google = self.entry.data["provider"] == "google"
        self.data = self.entry.data
        self.cache = self.runtime.calendar_cache
        self.projection = None
        self.requested = False
        self.upgrades: dict[str, _Projection | None] = {}

    def check(self, *, starting=False):
        service, entry = accounts.connection(self.hass, self.name)
        if (
            service.options is not self.options
            or service.runtime_data is not self.settings
            or entry is not self.entry
            or entry.runtime_data is not self.runtime
            or not accounts.same_grant(self.data, entry.data)
            or self.cache is not self.runtime.calendar_cache
            or (not starting and self.runtime.calendar_settings is not self.settings)
            or (
                not starting and self.operation == "calendar_read"
                and self.projection is not self.runtime.calendar_roles.get(self.calendar)
            )
        ):
            raise Problem("denied")

    def observe(self, calendar, role):
        """Apply a Google role under the account lock, even on an empty page."""
        if calendar not in self.settings.accounts[self.name].calendars:
            return
        if role not in calendar_api.GOOGLE_EVENT_ROLES:
            # Without a role, the read was interrupted. That is no denial.
            role = "interrupted" if role is None else "none"
            # A conflicting entry on this or a later page cannot undo a denial.
            self.upgrades[calendar] = None
        roles = self.runtime.calendar_roles
        old = roles.get(calendar)
        if old and role == old.role:
            return
        if old and old.role == "interrupted" and role == "none":
            # The events are gone already. Only keep the reason.
            roles[calendar] = _Projection(role)
            if self.operation == "calendar_read":
                self.projection = roles[calendar]
            return
        if old and not old.readable:
            # Require a complete read before lifting a previous restriction.
            self.upgrades.setdefault(calendar, _Projection(role))
            return
        roles[calendar] = _Projection(role)
        if self.operation == "calendar_read":
            self.projection = roles[calendar]
        if old:
            self.runtime.invalidate_calendar(calendar)

    def denied(self, err=None):
        """An API denial invalidates past reads, never a person's busy lookup."""
        if self.operation == "free_busy":
            return
        self.check()
        if not self.google:
            if self.operation != "calendar_read":
                return
            if isinstance(err, LostCalendar):
                # Yandex has no roles. A new object only marks earlier reads as outdated.
                self.runtime.calendar_roles[self.calendar] = _Projection("lost")
                self.runtime.invalidate_calendar(self.calendar)
            else:
                self.runtime.reset_calendars()
            return
        roles = self.runtime.calendar_roles
        # The list endpoint covers the whole account even for a filtered caller.
        affected = tuple(roles) if self.operation == "calendar_list" else (self.calendar,)
        for calendar in affected:
            self.observe(calendar, "none")

    async def access(self):
        self.check()
        if self.managed:
            access = await accounts._calendar_access(
                self.hass, self.name, publication=self.calendar
            )
        else:
            access = await accounts.async_read_access(
                self.hass, self.name, self.operation, self.user_id, calendar=self.calendar
            )
        # A lost event scope clears snapshots during authorization. An
        # independently authorized list or busy lookup still has its binding.
        # A full reset clears calendar_settings until the next reader takes the lock.
        if (
            self.operation != "calendar_read"
            and "calendar_read" not in self.runtime.granted
            and self.runtime.calendar_settings is self.settings
        ):
            self.cache = self.runtime.calendar_cache
        # HA can replace the token mapping during the authorized refresh.
        if self.entry.data is not self.data:
            if self.cache is not self.runtime.calendar_cache:
                raise Problem("denied")
            # A new token of the same grant keeps the calendars already read by one request.
            self.runtime.invalidate_events(renewed=accounts.same_grant(self.data, self.entry.data))
            self.cache = self.runtime.calendar_cache
            self.data = self.entry.data
        self.check()
        if access.provider != self.data["provider"]:
            raise Problem("denied")
        return access

    async def request(self, url, *, params=None, body=None):
        check_cooldown(self.runtime)
        data = self.data
        access = await self.access()
        if data is not self.data and params and "syncToken" in params:
            # Token rotation discarded the base snapshot. Restart this range.
            raise Problem("reset_sync")
        self.requested = True
        if access.caldav:
            result = await _caldav(self.hass, access, self.calendar, url, params, body)
            self.check()
            return result
        if self.event_role is not None:
            # Events.get has no accessRole. Require the exact readable projection
            # established by CalendarList, even after waiting for another reader.
            if self.google and (
                not self.projection or not self.projection.readable
                or self.projection.role != self.event_role
            ):
                raise Problem("denied")
            result = await _http(
                self.hass, access, url, params, body, self.denied, event=True
            )
            self.check()
            return result
        result = await _http(self.hass, access, url, params, body, self.denied)
        self.check()
        if self.google and self.operation == "calendar_read" and isinstance(result, dict):
            # A narrower role also invalidates other ranges if this page later
            # fails validation or forces a full sync.
            self.observe(self.calendar, result.get("accessRole"))
            if not self.projection.readable and not self.upgrades.get(self.calendar):
                raise Problem("denied")
        return result

    async def _event_request(self, url, *, params=None, body=None):
        # A connection or HTTP denial revokes cached reads. After a successful
        # GET, a restricted event or participant can only reject this selection.
        try:
            result = await self.request(url, params=params, body=body)
        except Problem as err:
            if str(err) == "denied":
                self.denied()
            raise
        calendar_api._complete(result)
        return result

    async def run(self, action, *args):
        async with self.runtime.calendar_lock:
            if accounts.same_grant(self.data, self.entry.data):
                # A reader that held the lock may have refreshed the token. This one
                # has no event data yet, so it starts from the current state.
                self.data = self.entry.data
                self.cache = self.runtime.calendar_cache
            self.check(starting=True)
            if self.runtime.calendar_settings is not self.settings:
                if self.runtime.calendar_settings is not None:
                    self.runtime.reset_calendars()
                    self.cache = self.runtime.calendar_cache
                self.runtime.calendar_settings = self.settings
            # A queued reader has no event data yet. Bind it to the latest role.
            self.projection = self.runtime.calendar_roles.get(self.calendar)
            request = self.request if self.event_role is None else self._event_request
            try:
                result = await action(request, self.google, *args)
            except Problem as err:
                if self.event_role is None and str(err) == "denied":
                    self.denied(err)
                if str(err) == "rate_limited":
                    rate_limited(self.runtime)
                if str(err) in ("missing_time", "bad_interval"):
                    raise Problem("partial") from None
                raise
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                raise Problem("partial") from None
            self.check()
            for calendar, projection in self.upgrades.items():
                if projection:
                    self.runtime.calendar_roles[calendar] = projection
                    if calendar == self.calendar:
                        self.projection = projection
            return result

    async def snapshot(self, request, google, start, end, tz, refresh, for_slots):
        ref = CalendarRef(self.name, self.calendar)
        key = (self.calendar, instant(start), instant(end), str(tz))
        cache = self.runtime.calendar_cache
        # Filtered Yandex reads can neither consume nor replace the full agenda.
        opaque_only = for_slots and not google
        previous = None if opaque_only else cache.get(key)
        projection = self.projection
        if previous and not refresh and _fresh(previous.checked_at):
            await self.access()
            if (
                self.runtime.calendar_cache is cache and cache.get(key) is previous
                and _fresh(previous.checked_at)
            ):
                cache[key] = cache.pop(key)
                return previous
            previous = None
        # Never offer the old range again after an incomplete sync.
        if not opaque_only:
            cache.pop(key, None)
        try:
            snapshot = await calendar_api.events(
                request, google, ref, start, end, tz, previous, opaque_only=opaque_only
            )
            self.check()
            if not _fresh(snapshot.checked_at):
                raise Problem("stale")
        except (Exception, asyncio.CancelledError) as err:
            if (
                google and self.requested and cache is self.runtime.calendar_cache
                and projection is not None and projection is self.projection
                and projection.readable
            ):
                # An interrupted read cannot leave an older projection on the dashboard
                # or release it through an in-flight combined read.
                self.observe(self.calendar, None)
            elif (
                isinstance(err, Problem) and str(err) == "no_access" and previous is not None
                and cache is self.runtime.calendar_cache
                and projection is self.runtime.calendar_roles.get(self.calendar)
            ):
                cache[key] = previous
            raise
        if opaque_only:
            return snapshot
        cache = self.runtime.calendar_cache
        if len(cache) >= CACHE_SIZE:
            cache.pop(next(iter(cache)))
        cache[key] = snapshot
        return snapshot


async def _discover_token(
    hass, provider: str, token: str, *, caldav: tuple[str, str] | None = None,
) -> list[CalendarInfo]:
    """List calendars during administrator sign-in, before a connection exists."""
    async def request(url, params=None, body=None):
        if caldav:
            email, password = caldav
            access = accounts.ReadAccess(provider, password, email, caldav=True)
            return await _caldav(hass, access, None, url, params, body)
        return await _transport(hass, provider, token, url, params, body)

    return await calendar_api.calendars(request, provider == "google", None, None)


async def _discover(hass, name) -> list[CalendarInfo]:
    """Private to the HA administrator options flow. Never use for Assist."""
    reader = _Reader(hass, name, None, "calendar_list", None, managed=True)
    return await reader.run(calendar_api.calendars, None, reader.observe)


async def async_calendar(hass, user_id: str, ref: CalendarRef) -> CalendarInfo:
    values = await _calendar_list(hass, user_id, ref.account, (ref.calendar,))
    if len(values) != 1:
        raise Problem("no_access")
    return values[0]


async def async_calendar_list(
    hass, user_id: str, account: str, selected: tuple[str, ...],
) -> dict[str, CalendarInfo]:
    """List the selected, authorized calendars in one provider traversal."""
    rows = await _calendar_list(hass, user_id, account, selected)
    counts = Counter(info.id for info in rows)
    return {info.id: info for info in rows if counts[info.id] == 1}


async def _calendar_list(hass, user_id, account, selected):
    if not selected:
        return []
    reader = _Reader(hass, account, selected[0], "calendar_list", user_id)

    def allowed(cid):
        return reader.settings.can_read(account, user_id, "calendars", calendar=cid)

    if not all(map(allowed, selected)):
        raise Problem("no_access")
    names = {}
    primary = []
    values = await reader.run(calendar_api.calendars, set(selected), reader.observe, names, primary)
    await accounts.active_user(hass, user_id)
    reader.check()
    reader.runtime.calendar_names = {
        cid: names[cid] for cid in reader.settings.accounts[account].calendars
        if cid in names and allowed(cid)
    }
    reader.runtime.calendar_names_at = time.monotonic()
    reader.runtime.calendar_primary = primary[0] if primary else None
    return values


async def _read(
    hass, user_id, refs, start, end, *, managed=False, refresh=False, people=(),
    minutes=None, hours=None, replacing=None, allow_unchecked=False,
):
    tz = ZoneInfo(hass.config.time_zone)
    start, end = window({"start": instant(start), "end": instant(end)}, start)
    refs = tuple(dict.fromkeys(refs))
    if not refs and not people:
        return Result("denied")
    if any(
        not isinstance(p, VerifiedPerson) or p.user_id != user_id or not user_id
        for p in people
    ):
        return Result("denied")
    readers = []
    checks = []
    events = []
    busy = []
    unchecked = []
    try:
        for ref in refs:
            reader = _Reader(
                hass, ref.account, ref.calendar, "calendar_read", user_id, managed=managed
            )
            readers.append(reader)
            snapshot = await reader.run(
                reader.snapshot, start, end, tz, refresh, minutes is not None
            )
            checks.append(snapshot.checked_at)
            events.extend(snapshot.rows.values())
        if people:
            # Include time spent waiting for authorization and every busy page.
            checks.append(datetime.now(UTC))
        for person in people:
            ref = person.via
            reader = _Reader(hass, ref.account, ref.calendar, "free_busy", user_id)
            readers.append(reader)
            try:
                busy.extend(
                    await reader.run(
                        calendar_api.busy, literal_address(person.email), start, end,
                        replacing if replacing and replacing.ref == ref else None,
                    )
                )
            except Problem as err:
                if str(err) != "hidden" or not allow_unchecked:
                    raise
                unchecked.append(person.email)
        if not managed:
            await accounts.active_user(hass, user_id)
        for reader in readers:
            reader.check()
        checked = min(checks)
        if not _fresh(checked):
            raise Problem("stale")
    except Problem as err:
        if str(err) == "invalid_email":
            raise
        return Result(_status(err))

    if minutes is None:
        return Result("ok", checked, events=tuple(deepcopy(merge(events, tz))))
    # For availability, every non-declined opaque source must be covered, even
    # when another account's copy disagrees about the latest time or RSVP.
    busy.extend(
        (local(row["start"], tz), local(row["end"], tz))
        for row in events if not row["declined"] and not row["transparent"]
        and (not replacing or replacing != calendar_api.Occurrence(
            CalendarRef(row["account"], row["calendar"]),
            row["id"], calendar_api.source_instance(row),
            instant(local(row["start"], tz)), instant(local(row["end"], tz)),
        ))
    )
    slots = free(start, end, busy, minutes, hours)
    return Result("ok", checked, slots=tuple((a, b) for a, b in slots), unchecked=tuple(unchecked))


async def async_agenda(hass, user_id, refs, start, end, *, refresh=False) -> Result:
    """Read explicitly selected calendars for an authenticated HA user."""
    return await _read(hass, user_id, refs, start, end, refresh=refresh)


async def async_common_slots(
    hass, user_id, refs, people, start, end, minutes, *, hours=None, replacing=None,
    allow_unchecked=False,
) -> Result:
    """Refresh owner calendars and query each authorized person without event reads.

    With allow_unchecked, people whose provider hides their availability are named in
    the result instead of denying it. The openings then say nothing about them.
    """
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise Problem("bad_interval")
    return await _read(
        hass, user_id, refs, start, end, refresh=True, people=tuple(people),
        minutes=minutes, hours=hours, replacing=replacing, allow_unchecked=allow_unchecked,
    )
