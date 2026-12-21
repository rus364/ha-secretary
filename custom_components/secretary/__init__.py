"""Secretary service lifecycle."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .settings import Settings

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> bool:
    """Keep the service policy independent of optional approval delivery."""
    entry.runtime_data = Settings.from_options(entry.options)
    if "telegram" in entry.options:
        from .telegram import async_start

        await async_start(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> bool:
    """Drain any in-flight decision before Core completes the unload."""
    if entry.runtime_data.telegram is not None:
        from .telegram import async_stop

        await async_stop(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget local requests and decisions on service removal."""
    from .telegram import async_remove

    await async_remove(hass, entry.entry_id)
