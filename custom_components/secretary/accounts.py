"""Bind local profiles to individual HA OAuth sessions and gate adapter access."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .planner import DOMAIN, Problem
from .providers import (
    OPERATIONS,
    available,
    permissions,
    validate_session,
)
from .settings import PROVIDERS, Settings

RENEW = {"expired", "reauth_required", "identity_error"}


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


def set_binding(hass, service, name: str, **binding: str) -> None:
    """Synchronous with grant invalidation. Replace the mapping for stale dialogs."""
    accounts = dict(service.options["accounts"])
    profile = dict(accounts[name])
    for key in ("binding", "identity"):
        profile.pop(key, None)
    accounts[name] = {
        **profile, "read_users": [], "propose_users": [], "task_reader": None, **binding
    }
    options = {**service.options, "accounts": accounts}
    hass.config_entries.async_update_entry(service, options=options)
    if hasattr(service, "runtime_data"):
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


class Connection:
    """One lock per entry, including manual renewal and HA session refresh."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.status = "unchecked"
        self.granted = ()
        self._card_failed = False
        self._invalid = False
        self.tasks = None
        self.unregister_mail = None
        self.task_lock = asyncio.Lock()

    def detach_adapters(self) -> None:
        """Release only registrations owned by this provider runtime."""
        if self.unregister_mail:
            self.unregister_mail()
            self.unregister_mail = None
        if self.tasks:
            self.tasks.unregister()
            self.tasks = None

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
        validate_session(entry.data.get("token"))
        app = await resolve(hass, entry.data)
        self._current(hass, entry)
        session = OAuth2Session(hass, entry, app)
        await session.async_ensure_token_valid()
        self._current(hass, entry)
        uid, email = await app.verify(session.token)
        if uid != entry.unique_id:
            raise Problem("identity_error")
        return email

    async def _check_card(self, hass, entry, email):
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .yandex import verify_contacts

        await verify_contacts(
            async_get_clientsession(hass), email, entry.data["contacts_password"]
        )

    async def check(
        self, hass, entry, *, check_contacts=True
    ) -> tuple[list[str], str | None]:
        """Probe even an unexpired token. Never propagate provider response text."""
        async with self.lock:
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
                        allowed.remove("contacts_read")
                self.granted = tuple(allowed)
                self.status = (
                    "ready" if len(allowed) == len(entry.data["operations"]) else "partial"
                )
                return allowed, email
            except Problem as err:
                self.granted = ()
                self.status = str(err)
                if self.status in RENEW and not self._invalid:
                    self._invalid = True
                    entry.async_start_reauth(hass)
                raise
            except Exception:
                self.granted = ()
                self.status = "unavailable"
                raise Problem("unavailable") from None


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


async def _authorize(
    hass, name, operation, user_id, calendar, *, proposal, local=False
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
    user = await hass.auth.async_get_user(user_id)
    if not user or not user.is_active or user.system_generated:
        raise Problem("no_access")
    if connection(hass, name)[1] is not entry or service.options is not options:
        raise Problem("no_access")
    allowed, email = await entry.runtime_data.check(
        hass, entry, check_contacts=operation == "contacts_read"
    )
    if (
        connection(hass, name)[1] is not entry
        or options is not service.options
        or not permitted()
        or not user.is_active
        or (not local and operation not in allowed)
    ):
        raise Problem("no_access")
    return entry, email


async def async_check_local_tasks(hass, name, user_id, *, proposal: bool) -> None:
    """Verify the connected identity and HA grant without releasing credentials."""
    await _authorize(
        hass, name, "tasks_write" if proposal else "tasks_read", user_id, None,
        proposal=proposal, local=True,
    )


async def async_check_proposal(
    hass, name: str, operation: str, user_id: str, *, calendar: str | None = None
) -> None:
    """Check proposal eligibility. Never release write credentials or approve a write."""
    await _authorize(hass, name, operation, user_id, calendar, proposal=True)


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
    return ReadAccess(
        provider,
        entry.data["token"]["access_token"],
        email if operation == "mail_read" else None,
    )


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
