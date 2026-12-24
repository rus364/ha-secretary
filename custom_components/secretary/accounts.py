"""Bind local profiles to individual HA OAuth sessions and gate adapter access."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from .planner import DOMAIN, Problem
from .providers import (
    EMAIL,
    OPERATIONS,
    available,
    mail_credential,
    organizer_key,
    password_session,
    permissions,
    uses_caldav,
    uses_passwords,
    validate_session,
)
from .settings import PROVIDERS, Settings

RENEW = {"expired", "reauth_required", "identity_error", "app_blocked"}


def service_entry(hass):
    return next(
        (
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.unique_id == DOMAIN
        ),
        None,
    )


def bound(service, entry) -> bool:
    if service is None or service.entry_id != entry.data.get("service_id"):
        return False
    data = entry.data
    profiles = service.options.get("accounts", {})
    profile = profiles.get(data.get("profile")) if isinstance(profiles, Mapping) else None
    return (
        isinstance(profile, Mapping)
        and data.get("provider") in PROVIDERS
        and profile.get("provider") == data["provider"]
        and bool(data.get("binding"))
        and profile.get("binding") == data["binding"]
        and bool(entry.unique_id)
        and profile.get("identity") == entry.unique_id
    )


def set_binding(
    hass, service, name: str, *, binding: str | None = None, identity: str | None = None
) -> None:
    """Synchronous with grant invalidation. Replace the mapping for stale dialogs."""
    accounts = dict(service.options["accounts"])
    profile = dict(accounts[name])
    for key in ("binding", "identity", "published"):
        profile.pop(key, None)
    if binding and identity:
        profile.update(binding=binding, identity=identity)
    accounts[name] = {
        **profile, "feature_read": {}, "feature_propose": {}, "mail_text": [], "task_reader": None
    }
    options = {**service.options, "accounts": accounts}
    previous = getattr(service, "runtime_data", None)
    hass.config_entries.async_update_entry(service, options=options)
    # An eager reload may already have forwarded a new snapshot to the platforms.
    if previous is not None and getattr(service, "runtime_data", None) is previous:
        service.runtime_data = Settings.from_options(service.options)


async def remove(hass, entry) -> None:
    if entry.unique_id == DOMAIN:
        for child in list(hass.config_entries.async_entries(DOMAIN)):
            if child.data.get("service_id") == entry.entry_id:
                await hass.config_entries.async_remove(child.entry_id)
        return
    service = service_entry(hass)
    if bound(service, entry):
        set_binding(hass, service, entry.data["profile"])


@dataclass(frozen=True, repr=False)
class ReadAccess:
    """Ephemeral credentials for one trusted adapter call. Never serialize or cache."""

    provider: str
    credential: str
    email: str | None = None
    caldav: bool = False


class Connection:
    """One lock per entry, including manual renewal and HA session refresh."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.calendar_lock = asyncio.Lock()
        self.calendar_cache = {}
        self.calendar_roles = {}
        self.calendar_names = {}
        self.calendar_names_at = 0.0
        self.calendar_primary = None
        self.account_email = None
        self.calendar_settings = None
        self.retry_at = 0.0
        self.on_calendar_reset = None
        self.calendar_organizer = None
        self.calendar_login = None
        self.status = "unchecked"
        self.granted = ()
        self._card_failed = False
        self.contact_cards = {}
        self.contact_lock = asyncio.Lock()
        self.contacts = None
        self._invalid = False
        self.meetings = None
        self.meeting_lock = asyncio.Lock()
        self.tasks = None
        self.unregister_mail = None
        self.task_lock = asyncio.Lock()
        self.assist_choices = {}

    def detach_adapters(self) -> None:
        """Release only registrations owned by this provider runtime."""
        for choice in self.assist_choices.values():
            choice.cleanup.cancel()
        self.assist_choices.clear()
        if self.unregister_mail:
            self.unregister_mail()
            self.unregister_mail = None
        if self.tasks is not None:
            self.tasks.unregister()
            self.tasks = None
        if self.meetings is not None:
            self.meetings.unregister()
            self.meetings = None
        if self.contacts is not None:
            self.contacts.unregister()
            self.contacts = None

    def invalidate_calendar(self, calendar):
        """Discard every range and published projection for one calendar."""
        for key in tuple(self.calendar_cache):
            if key[0] == calendar:
                del self.calendar_cache[key]
        if self.on_calendar_reset:
            self.on_calendar_reset(calendar)

    def invalidate_events(self, *, renewed=False):
        """Discard event data without forgetting Google restrictions on this connection.

        A new cache object also rejects reads in progress. A renewed token needs only
        an empty one.
        """
        if renewed:
            self.calendar_cache.clear()
        else:
            self.calendar_cache = {}
        if self.on_calendar_reset:
            self.on_calendar_reset()

    def reset_calendars(self):
        # A new object also tells finished reads of Yandex calendars, which have no roles.
        self.calendar_roles = {}
        self.calendar_names = {}
        self.calendar_names_at = 0.0
        self.calendar_primary = None
        self.calendar_settings = None
        self.invalidate_events()

    def _current(self, hass, entry):
        service = service_entry(hass)
        if (
            not bound(service, entry)
            or hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or getattr(entry, "runtime_data", None) is not self
        ):
            raise Problem("detached")
        return service

    async def _verify(self, hass, entry):
        from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session

        from .application_credentials import resolve

        self._current(hass, entry)
        if self._invalid:
            raise Problem(self.status)
        data = entry.data
        if uses_passwords(data):
            # Without a session, each provider call proves the address with its password.
            uid, saved = password_session(data.get("login"))
            if uid != entry.unique_id:
                raise Problem("identity_error")
            return saved["login"]
        validate_session(data.get("token"))
        app = await resolve(hass, data)
        self._current(hass, entry)
        if entry.data is not data:
            raise Problem("detached")
        session = OAuth2Session(hass, entry, app)
        await session.async_ensure_token_valid()
        self._current(hass, entry)
        verified = entry.data
        uid, email = await app.verify(session.token)
        self._current(hass, entry)
        if entry.data is not verified:
            raise Problem("detached")
        if uid != entry.unique_id:
            raise Problem("identity_error")
        return email

    async def _check_card(self, hass, entry, email):
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .yandex import verify_contacts

        await verify_contacts(
            async_get_clientsession(hass), email, entry.data["contacts_password"]
        )

    async def _check_calendar(self, hass, entry, email):
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .yandex_calendar import verify_calendar

        await verify_calendar(
            async_get_clientsession(hass), email, entry.data["calendar_password"],
            ZoneInfo(hass.config.time_zone),
        )

    async def _check_mail(self, hass, entry, email):
        from .mail_yandex import verify_mail

        await verify_mail(hass, email, entry.data["mail_password"])

    async def check(
        self, hass, entry, *, check_contacts=True, check_passwords=False
    ) -> tuple[list[str], str | None]:
        """Probe even an unexpired token. Never propagate provider response text."""
        async with self.lock:
            organizer = login = verified_email = None
            try:
                email = await self._verify(hass, entry)
                service = self._current(hass, entry)
                profiles = Settings.from_options(service.options).accounts
                enabled = available(profiles[entry.data["profile"]])
                allowed = [
                    key for key in permissions(entry.data, email) if key in enabled
                ]
                if entry.data["provider"] == "yandex" and "contacts_read" in allowed:
                    if check_contacts:
                        try:
                            await self._check_card(hass, entry, email)
                            self._card_failed = False
                        except Problem:
                            self._card_failed = True
                        self._current(hass, entry)
                    if self._card_failed:
                        allowed = [key for key in allowed if OPERATIONS[key].feature != "contacts"]
                if uses_caldav(entry.data):
                    calendar = {k for k in allowed if OPERATIONS[k].feature == "calendars"}
                    usable = bool(calendar and email)
                    if usable and check_passwords:
                        try:
                            await self._check_calendar(hass, entry, email)
                        except Problem:
                            usable = False
                        self._current(hass, entry)
                    if usable:
                        login = email
                    else:
                        allowed = [key for key in allowed if key not in calendar]
                if check_passwords and uses_passwords(entry.data) and "mail_read" in allowed:
                    try:
                        await self._check_mail(hass, entry, email)
                    except Problem:
                        allowed = [k for k in allowed if OPERATIONS[k].feature != "mail"]
                    self._current(hass, entry)
                if "calendar_read" in self.granted and "calendar_read" not in allowed:
                    self.invalidate_events()
                self.granted = tuple(allowed)
                self.status = (
                    "ready" if len(allowed) == len(entry.data["operations"]) else "partial"
                )
                if (
                    entry.data["provider"] == "yandex" and "calendar_read" in allowed
                    and EMAIL in entry.data["token"]["scope"].split()
                ):
                    try:
                        organizer = organizer_key(entry.data["binding"], email)
                    except Problem:
                        # Only new invitations require a usable default address.
                        pass
                verified_email = email
                return allowed, email
            except asyncio.CancelledError:
                self.granted = ()
                self.invalidate_events()
                self.status = "unavailable"
                raise
            except Problem as err:
                self.granted = ()
                self.invalidate_events()
                self.status = str(err)
                if self.status in RENEW and not self._invalid:
                    self._invalid = True
                    entry.async_start_reauth(hass)
                raise
            except Exception:
                self.granted = ()
                self.invalidate_events()
                self.status = "unavailable"
                raise Problem("unavailable") from None
            finally:
                self.calendar_organizer = organizer
                self.calendar_login = login
                self.account_email = verified_email


def calendar_credentials(entry) -> ReadAccess:
    """Pick the route after a successful check. Only calendar transports may use this."""
    provider = entry.data["provider"]
    if not uses_caldav(entry.data):
        return ReadAccess(provider, entry.data["token"]["access_token"])
    if not (login := entry.runtime_data.calendar_login):
        raise Problem("no_access")
    return ReadAccess(provider, entry.data["calendar_password"], login, caldav=True)


def same_grant(before, after) -> bool:
    """HA replaces the entry data to store a refreshed token. The consent stays the same."""
    if before is after:
        return True
    if before is None or after is None:
        return False
    old, new = before.get("token"), after.get("token")
    if not isinstance(old, Mapping) or not isinstance(new, Mapping):
        return False
    scopes = [token.get("scope") for token in (old, new)]
    return (
        all(isinstance(scope, str) for scope in scopes)
        and set(scopes[0].split()) == set(scopes[1].split())
        and {**before, "token": None} == {**after, "token": None}
    )


def connection(hass, name: str):
    service = service_entry(hass)
    if service and service.state.value == "loaded":
        for entry in hass.config_entries.async_entries(DOMAIN):
            if (
                entry.data.get("profile") == name
                and entry.state.value == "loaded"
                and bound(service, entry)
            ):
                return service, entry
    raise Problem("detached")


async def active_user(hass, user_id):
    user = await hass.auth.async_get_user(user_id)
    if not user or not user.is_active or user.system_generated:
        raise Problem("no_access")
    return user


async def _authorize(
    hass, name, operation, user_id, calendar, *, proposal, local=False, retry_carddav=False,
):
    op = OPERATIONS.get(operation)
    if not op or op.write != proposal:
        raise Problem("no_access")
    service, entry = connection(hass, name)
    options = service.options

    def permitted():
        settings = Settings.from_options(service.options)
        if local and (
            op.feature != "tasks" or not settings.accounts[name].local_tasks
        ):
            return False
        check = settings.can_propose if proposal else settings.can_read
        return check(name, user_id, op.feature, calendar=calendar)

    if not permitted():
        raise Problem("no_access")
    runtime = entry.runtime_data

    def current():
        active_service, active_entry = connection(hass, name)
        return (
            active_service is service and service.options is options
            and active_entry is entry and entry.runtime_data is runtime
            and permitted()
        )

    await active_user(hass, user_id)
    if not current():
        raise Problem("no_access")
    allowed, email = await runtime.check(
        hass, entry, check_contacts=operation == "contacts_read" or (
            operation == "contacts_write" and retry_carddav
            and runtime.status == "partial" and runtime._card_failed
            and operation_available(entry, operation, retry_carddav=True)
        ),
    )
    # A removed user can disappear from HA without mutating the old User object.
    verified = entry.data
    await active_user(hass, user_id)
    if (
        not current()
        or not same_grant(verified, entry.data)
        or runtime.status not in ("ready", "partial")
        or (not local and (
            operation not in allowed or operation not in runtime.granted
            or operation not in permissions(verified, email)
        ))
    ):
        raise Problem("no_access")
    return entry, email


async def async_check_local_tasks(hass, name, user_id, *, proposal: bool) -> None:
    """Verify the connected identity and HA grant without releasing credentials."""
    await _authorize(
        hass, name, "tasks_write" if proposal else "tasks_read", user_id, None,
        proposal=proposal, local=True,
    )


def operation_available(entry, operation: str, *, recovery=False, retry_carddav=False) -> bool:
    """Check local consent and known revocations, never grant provider access."""
    runtime = entry.runtime_data
    data = entry.data
    token = data.get("token")
    if (
        runtime._invalid or not isinstance(token, Mapping)
        or not isinstance(token.get("scope"), str)
        or operation not in data.get("operations", ())
    ):
        return False
    if operation == "contacts_write" and not operation_available(
        entry, "contacts_read", recovery=recovery, retry_carddav=retry_carddav,
    ):
        return False
    # Yandex mail requires a verified address at read time. For local decisions
    # after restart only the selected scopes and cached authorization are known.
    if data["provider"] == "yandex" and operation in ("mail_read", "mail_send"):
        if uses_passwords(data):
            if not data.get("mail_password"):
                return False
        elif not {EMAIL, OPERATIONS[operation].yandex} <= set(token["scope"].split()):
            return False
    elif data["provider"] == "yandex" and operation in ("contacts_read", "contacts_write"):
        if EMAIL not in token["scope"].split() or not data.get("contacts_password"):
            return False
        # Recovery can retry the probe. Only _authorize can release access.
        if (
            retry_carddav and runtime.status == "partial" and runtime._card_failed
        ):
            return True
    elif operation not in permissions(data, None):
        return False
    return (
        runtime.status == "unchecked"
        or (runtime.status in ("ready", "partial") and operation in runtime.granted)
        or (recovery and runtime.status in ("unavailable", "invalid_response"))
    )


def can_organize_invitation(entry, *, allow_unverified=False) -> bool:
    """Check whether Yandex consent and its verified organizer allow invitations."""
    if entry.data["provider"] != "yandex":
        return True
    runtime = entry.runtime_data
    return EMAIL in entry.data["token"]["scope"].split() and (
        bool(runtime.calendar_organizer)
        or (allow_unverified and runtime.status in ("unchecked", "unavailable", "invalid_response"))
    )


def calendar_review_available(hass, settings, name: str, *, recovery=False) -> bool:
    """Allow local recovery during an outage, never event details or write access."""
    try:
        service, entry = connection(hass, name)
        runtime = entry.runtime_data
        if runtime.meetings is None:
            return False
        runtime.meetings.current()
    except Problem:
        return False
    return service.runtime_data is settings and operation_available(
        entry, "calendar_read", recovery=recovery
    )


def calendar_review_guard(hass, name: str, calendar: str, *, create=False):
    """Detect invalidation between a live meeting refresh and Telegram delivery."""
    _, entry = connection(hass, name)
    runtime = entry.runtime_data
    data = entry.data
    token = data.get("token")
    if not isinstance(token, Mapping) or not isinstance(token.get("scope"), str):
        raise Problem("no_access")
    scope = token["scope"]
    operations = list(data["operations"])
    granted = runtime.granted
    organizer = runtime.calendar_organizer
    cache = runtime.calendar_cache
    projection = runtime.calendar_roles.get(calendar)

    def unchanged():
        return (
            getattr(entry, "runtime_data", None) is runtime and same_grant(data, entry.data)
            and data.get("token") is token and token.get("scope") == scope
            and data.get("operations") == operations
            and runtime.status in ("ready", "partial") and not runtime._invalid
            and runtime.granted == granted and "calendar_read" in granted
            and (not create or runtime.calendar_organizer == organizer)
            and runtime.calendar_cache is cache and runtime.calendar_roles.get(calendar) is projection
        )

    return unchanged


async def async_check_proposal(
    hass, name: str, operation: str, user_id: str, *, calendar: str | None = None, retry_carddav=False,
) -> None:
    """Check proposal eligibility. Never release write credentials or approve a write."""
    await _authorize(hass, name, operation, user_id, calendar, proposal=True, retry_carddav=retry_carddav)


async def async_read_access(
    hass, name: str, operation: str, user_id: str, *, calendar: str | None = None
) -> ReadAccess:
    """Require the current user's local read grant and a verified provider grant."""
    entry, email = await _authorize(
        hass, name, operation, user_id, calendar, proposal=False
    )
    provider = entry.data["provider"]
    if provider == "yandex" and operation == "contacts_read":
        return ReadAccess(provider, entry.data["contacts_password"], email)
    if OPERATIONS[operation].feature == "calendars":
        return calendar_credentials(entry)
    if operation == "mail_read":
        return ReadAccess(provider, mail_credential(entry.data), email)
    return ReadAccess(provider, entry.data["token"]["access_token"])


async def _calendar_access(hass, name: str, *, publication: str | None) -> ReadAccess:
    """Only for the HA admin list picker or an explicitly published entity."""
    service, entry = connection(hass, name)
    options = service.options
    profile = Settings.from_options(options).accounts[name]
    if "calendars" not in profile.features:
        raise Problem("no_access")
    if publication is None:
        operation = "calendar_list"
    elif publication in profile.published:
        operation = "calendar_read"
    else:
        raise Problem("no_access")
    runtime = entry.runtime_data
    allowed, _ = await runtime.check(hass, entry, check_contacts=False)
    if (
        connection(hass, name)[1] is not entry
        or entry.runtime_data is not runtime
        or service.options is not options
        or operation not in allowed
    ):
        raise Problem("no_access")
    return calendar_credentials(entry)


def summary(entry) -> dict[str, Any]:
    """Report only known operation names and local status, never raw provider data."""
    if entry.unique_id == DOMAIN:
        return {"profiles": len(Settings.from_options(entry.options).accounts)}
    data = entry.data
    runtime = getattr(entry, "runtime_data", None)
    selected = data.get("operations")
    provider = data.get("provider")
    return {
        "provider": provider if provider in PROVIDERS else "unknown",
        "status": runtime.status if isinstance(runtime, Connection) else "unloaded",
        "granted": list(runtime.granted) if isinstance(runtime, Connection) else [],
        "requested": [
            key for key in OPERATIONS if isinstance(selected, list) and key in selected
        ],
    }
