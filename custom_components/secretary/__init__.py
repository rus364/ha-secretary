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
    """Defer credentials and network access until this account is used."""
    if getattr(entry, "unique_id", DOMAIN) == DOMAIN:
        entry.runtime_data = settings = Settings.from_options(entry.options)
        if any(profile.published for profile in settings.accounts.values()):
            await hass.config_entries.async_forward_entry_setups(entry, ["calendar"])
            # Binding changes can replace runtime_data before platform unload.
            hass.data[CALENDAR_ENTRY] = entry.entry_id
    else:
        entry.runtime_data = Connection()

        def invalidate(calendar=None):
            if getattr(hass, "data", {}).get(CALENDAR_ENTRY) == entry.data["service_id"]:
                from homeassistant.helpers.dispatcher import async_dispatcher_send

                async_dispatcher_send(hass, CALENDAR_RESET, entry.data["profile"], calendar)

        entry.runtime_data.on_calendar_reset = invalidate
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drain an in-flight refresh before Core discards runtime_data."""
    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, Connection):
        async with runtime.lock:
            runtime.reset_calendars()
    elif isinstance(runtime, Settings) and hass is not None:
        if hass.data.get(CALENDAR_ENTRY) == entry.entry_id:
            if not await hass.config_entries.async_unload_platforms(entry, ["calendar"]):
                return False
            hass.data.pop(CALENDAR_ENTRY)
        for child in hass.config_entries.async_entries(DOMAIN):
            if child.data.get("service_id") == entry.entry_id and isinstance(
                getattr(child, "runtime_data", None), Connection
            ):
                child.runtime_data.reset_calendars()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete attached HA credentials or detach this profile and clear its grants."""
    await remove(hass, entry)
