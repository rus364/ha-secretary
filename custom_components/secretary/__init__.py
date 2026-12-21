"""Secretary service and independent account lifecycles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .accounts import Connection, remove
from .planner import DOMAIN
from .settings import Settings

CALENDAR_ENTRY = f"{DOMAIN}_calendar_entry"
CALENDAR_RESET = f"{DOMAIN}_calendar_reset"

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Expose a static public QR containing only the Yandex device landing page."""
    from .qr import DevicePage

    hass.http.register_view(DevicePage(hass))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Load one service policy or an independent, lazy provider session."""
    if getattr(entry, "unique_id", DOMAIN) != DOMAIN:
        entry.runtime_data = Connection()

        def invalidate(calendar=None):
            if getattr(hass, "data", {}).get(CALENDAR_ENTRY) == entry.data["service_id"]:
                from homeassistant.helpers.dispatcher import async_dispatcher_send

                async_dispatcher_send(hass, CALENDAR_RESET, entry.data["profile"], calendar)

        entry.runtime_data.on_calendar_reset = invalidate
        return True

    # A binding can change during platform setup or an approval Store read.
    # Start Telegram last. It only installs listeners for a current snapshot.
    while True:
        options = entry.options
        entry.runtime_data = settings = Settings.from_options(options)
        if any(profile.published for profile in settings.accounts.values()):
            await hass.config_entries.async_forward_entry_setups(entry, ["calendar"])
            # set_binding can replace runtime_data before we unload the platform.
            hass.data[CALENDAR_ENTRY] = entry.entry_id
        try:
            if entry.options is options and "telegram" in options:
                from .telegram import async_start

                await async_start(hass, entry)
        except BaseException:
            await _async_unload_calendar(hass, entry)
            raise
        if entry.options is options:
            break
        if not await _async_unload_calendar(hass, entry):
            return False

    # Both the options flow and accounts.set_binding replace the service options.
    # Core serializes reloads and drains this entry before starting its successor.
    active = True

    async def options_updated(hass: HomeAssistant, updated: ConfigEntry) -> None:
        nonlocal active
        if (
            not active
            or updated.options is options
            or updated.state.value != "loaded"
            or hass.config_entries.async_get_entry(updated.entry_id) is not updated
        ):
            return
        active = False
        await hass.config_entries.async_reload(updated.entry_id)

    unsubscribe = entry.add_update_listener(options_updated)

    def detach() -> None:
        nonlocal active
        active = False
        unsubscribe()

    entry.async_on_unload(detach)
    return True


async def _async_unload_calendar(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Release only a platform that this service actually forwarded."""
    if hass.data.get(CALENDAR_ENTRY) != entry.entry_id:
        return True
    if not await hass.config_entries.async_unload_platforms(entry, ["calendar"]):
        return False
    hass.data.pop(CALENDAR_ENTRY)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drain only the work owned by this entry."""
    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, Connection):
        async with runtime.lock:
            runtime.reset_calendars()
    elif isinstance(runtime, Settings):
        from .telegram import async_stop

        if not await _async_unload_calendar(hass, entry):
            return False
        await async_stop(hass)
        for child in hass.config_entries.async_entries(DOMAIN):
            if child.data.get("service_id") == entry.entry_id and isinstance(
                getattr(child, "runtime_data", None), Connection
            ):
                child.runtime_data.reset_calendars()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Detach one connection, or remove all children and the service's queue."""
    await remove(hass, entry)
    if entry.unique_id == DOMAIN:
        from .telegram import async_remove

        await async_remove(hass, entry.entry_id)
