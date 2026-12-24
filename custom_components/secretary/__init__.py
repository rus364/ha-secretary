"""Secretary service and independent account lifecycles."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from . import meetings
from .accounts import Connection, bound, remove, service_entry
from .contacts import setup_provider as setup_contacts
from .planner import DOMAIN
from .settings import Account, Settings
from .tasks import setup_provider as setup_tasks

_TODO = f"{DOMAIN}.todo"
TODO_STOP = f"{DOMAIN}.todo_stop"
CALENDAR_ENTRY = f"{DOMAIN}_calendar_entry"
CALENDAR_RESET = f"{DOMAIN}_calendar_reset"
_PLATFORM_KEYS = {"calendar": CALENDAR_ENTRY, "todo": _TODO}

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Expose a public QR with only the Yandex device landing page, and the briefing action."""
    from . import briefing
    from .qr import DevicePage

    hass.http.register_view(DevicePage(hass))
    briefing.async_register(hass)
    return True


def _providers(hass: HomeAssistant, service: ConfigEntry):
    """Include only provider runtimes owned by this service."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get("service_id") == service.entry_id and isinstance(
            getattr(entry, "runtime_data", None), Connection
        ):
            yield entry


def _bind_adapters(hass: HomeAssistant, service: ConfigEntry, entry: ConfigEntry) -> None:
    """Use the same eligibility checks whichever entry loads first."""
    runtime = entry.runtime_data
    runtime.detach_adapters()
    operations = entry.data.get("operations")
    if not isinstance(operations, list) or not bound(service, entry):
        return
    profile = Account.from_options(service.options["accounts"][entry.data["profile"]])
    if not profile.connection:
        return
    if "mail" in profile.features and "mail_read" in operations:
        from .mail import setup as setup_mail

        runtime.unregister_mail = setup_mail(hass, entry, profile)
    if profile.readers("tasks"):
        setup_tasks(hass, service, entry, profile)
    if profile.readers("contacts"):
        setup_contacts(hass, service, entry, profile)
    if (
        profile.readers("calendars")
        and profile.calendars and "calendar_read" in operations
    ):
        runtime.meetings = meetings.MeetingAdapter(hass, service, entry)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load one service policy or an independent, lazy provider session."""
    if getattr(entry, "unique_id", DOMAIN) != DOMAIN:
        entry.runtime_data = Connection()

        def invalidate(calendar=None):
            if getattr(hass, "data", {}).get(CALENDAR_ENTRY) == entry.data["service_id"]:
                from homeassistant.helpers.dispatcher import async_dispatcher_send

                async_dispatcher_send(hass, CALENDAR_RESET, entry.data["profile"], calendar)

        entry.runtime_data.on_calendar_reset = invalidate
        if "operations" in entry.data:
            entry.async_on_unload(entry.runtime_data.detach_adapters)
            service = service_entry(hass)
            if service is not None and service.state.value == "loaded":
                _bind_adapters(hass, service, entry)
        return True

    # A failed rollback must be drained before forwarding another snapshot.
    if not await _async_unload_platforms(hass, entry):
        return False
    while True:
        options = entry.options
        entry.runtime_data = settings = Settings.from_options(options)
        platforms = []
        if any(p.published for p in settings.accounts.values()):
            platforms.append("calendar")
        if any(p.connection and p.task_reader for p in settings.accounts.values()):
            platforms.append("todo")
        try:
            if platforms:
                # Core can start one platform before another fails. The options
                # and runtime may both be replaced while forwarding the group.
                for platform in platforms:
                    hass.data[_PLATFORM_KEYS[platform]] = entry.entry_id
                await hass.config_entries.async_forward_entry_setups(entry, platforms)
            if entry.options is options:
                from .telegram import async_start

                await async_start(hass, entry)
            if entry.options is options:
                from . import watch

                await watch.async_start(hass, entry)
            if entry.options is options:
                # Include providers loaded during either await. No further awaits
                # before installing the single service options listener.
                for provider in _providers(hass, entry):
                    if "operations" in provider.data and provider.state.value in (
                        "loaded", "setup_in_progress"
                    ):
                        _bind_adapters(hass, entry, provider)
                break
        except BaseException:
            try:
                await _async_unload_platforms(hass, entry)
            finally:
                await _async_stop_service(hass, entry)
            raise
        if not await _async_unload_platforms(hass, entry):
            return False
        from . import watch

        await watch.async_stop(hass)

    # Both the options flow and accounts.set_binding replace the service options.
    # Core serializes reloads and drains this entry before starting its successor.
    active = True
    reloading = False

    async def options_updated(hass: HomeAssistant, updated: ConfigEntry) -> None:
        nonlocal reloading
        if (
            not active or reloading
            or updated.options is options
            or updated.state.value != "loaded"
            or hass.config_entries.async_get_entry(updated.entry_id) is not updated
        ):
            return
        reloading = True
        try:
            from .telegram import async_reload

            await async_reload(hass, updated, options)
        finally:
            # A failed unload can leave this listener on the loaded entry.
            reloading = False

    unsubscribe = entry.add_update_listener(options_updated)

    def detach() -> None:
        nonlocal active
        active = False
        unsubscribe()

    entry.async_on_unload(detach)
    return True


async def _async_unload_platforms(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Use the forwarded group even if the current options no longer select it."""
    platforms = [
        name for name, key in _PLATFORM_KEYS.items()
        if hass.data.get(key) == entry.entry_id
    ]
    if not platforms:
        return True
    if not await hass.config_entries.async_unload_platforms(entry, platforms):
        # Core reports aggregate success. Keep ownership for a teardown retry.
        return False
    if "todo" in platforms and (stop := hass.data.pop(TODO_STOP, None)):
        stop()
    for platform in platforms:
        hass.data.pop(_PLATFORM_KEYS[platform])
    return True


async def _async_stop_service(hass: HomeAssistant, entry: ConfigEntry) -> None:
    from . import watch
    from .telegram import async_stop

    await watch.async_stop(hass)
    await async_stop(hass)
    for child in _providers(hass, entry):
        child.runtime_data.detach_adapters()
        child.runtime_data.reset_calendars()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drain only the work owned by this entry."""
    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, Connection):
        async with runtime.task_lock, runtime.meeting_lock, runtime.contact_lock, runtime.lock:
            runtime.detach_adapters()
            runtime.reset_calendars()
    elif isinstance(runtime, Settings):
        if not await _async_unload_platforms(hass, entry):
            return False
        await _async_stop_service(hass, entry)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Detach one connection, or remove all children and the service's queue."""
    await remove(hass, entry)
    if entry.unique_id == DOMAIN:
        from . import watch
        from .telegram import async_remove

        for result in await asyncio.gather(
            async_remove(hass, entry.entry_id, entry), watch.async_remove(hass, entry.entry_id),
            return_exceptions=True,
        ):
            if isinstance(result, BaseException):
                raise result
    elif "operations" in entry.data:
        from .task_data import store

        await store(hass, entry).async_remove()
        await meetings.receipt_store(hass, entry).async_remove()
