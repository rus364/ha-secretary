"""Secretary service and independent account lifecycles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import meetings, tasks
from .accounts import Connection, remove
from .planner import DOMAIN
from .settings import Settings

_TODO = f"{DOMAIN}.todo"
TODO_STOP = f"{DOMAIN}.todo_stop"
CALENDAR_ENTRY = f"{DOMAIN}_calendar_entry"
CALENDAR_RESET = f"{DOMAIN}_calendar_reset"
_PLATFORM_KEYS = {"calendar": CALENDAR_ENTRY, "todo": _TODO}

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Expose a static public QR containing only the Yandex device landing page."""
    from .qr import DevicePage

    hass.http.register_view(DevicePage(hass))
    return True


def setup_service(hass, service):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if (
            entry.data.get("service_id") == service.entry_id
            and isinstance(getattr(entry, "runtime_data", None), Connection)
            and "operations" in entry.data
            and entry.state.value in ("loaded", "setup_in_progress")
        ):
            tasks.setup_provider(hass, entry, service=service)
            meetings.setup_provider(hass, entry, service=service)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load one service policy or an independent, lazy provider session."""
    if getattr(entry, "unique_id", DOMAIN) != DOMAIN:
        entry.runtime_data = Connection()

        def invalidate(calendar=None):
            if getattr(hass, "data", {}).get(CALENDAR_ENTRY) == entry.data["service_id"]:
                from homeassistant.helpers.dispatcher import async_dispatcher_send

                async_dispatcher_send(hass, CALENDAR_RESET, entry.data["profile"], calendar)

        entry.runtime_data.on_calendar_reset = invalidate
        tasks.setup_provider(hass, entry)
        meetings.setup_provider(hass, entry)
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
            if entry.options is options and "telegram" in options:
                from .telegram import async_start

                await async_start(hass, entry)
            if entry.options is options:
                # Include providers loaded during either await. No further awaits
                # before installing the single service options listener.
                setup_service(hass, entry)
                break
        except BaseException:
            try:
                await _async_unload_platforms(hass, entry)
            finally:
                await _async_stop_service(hass, entry)
            raise
        if not await _async_unload_platforms(hass, entry):
            return False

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
            await hass.config_entries.async_reload(updated.entry_id)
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
    from .telegram import async_stop

    await async_stop(hass)
    for child in hass.config_entries.async_entries(DOMAIN):
        if child.data.get("service_id") == entry.entry_id and isinstance(
            getattr(child, "runtime_data", None), Connection
        ):
            child.runtime_data.detach_tasks()
            child.runtime_data.detach_meetings()
            child.runtime_data.reset_calendars()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drain only the work owned by this entry."""
    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, Connection):
        async with runtime.task_lock, runtime.meeting_lock, runtime.lock:
            runtime.detach_tasks()
            runtime.detach_meetings()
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
        from .telegram import async_remove

        await async_remove(hass, entry.entry_id)
    elif "operations" in entry.data:
        from .task_data import store

        await store(hass, entry).async_remove()
        await meetings.receipt_store(hass, entry).async_remove()
