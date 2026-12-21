"""Secretary service and independent account lifecycles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .accounts import Connection, remove
from .planner import DOMAIN
from .settings import Settings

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
        entry.runtime_data = Settings.from_options(entry.options)
    else:
        entry.runtime_data = Connection()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drain an in-flight refresh before Core discards runtime_data."""
    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, Connection):
        async with runtime.lock:
            pass
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete attached HA credentials or detach this profile and clear its grants."""
    await remove(hass, entry)
