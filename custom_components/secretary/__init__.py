"""Secretary service lifecycle."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .settings import Settings

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> bool:
    """Load only local policy. No accounts or external connections are required."""
    entry.runtime_data = Settings.from_options(entry.options)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> bool:
    """Core discards runtime_data. There are no subscriptions or clients to close."""
    return True
