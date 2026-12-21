"""Secretary service and independent account lifecycles."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .accounts import Connection, remove
from .planner import DOMAIN
from .settings import Settings
from .tasks import setup_provider, setup_service

_TODO = f"{DOMAIN}.todo"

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
        setup_provider(hass, entry)
        return True

    # Account bindings can change while the approval Store is loading. A stale
    # start publishes no listeners, so retry with the latest snapshot.
    while True:
        options = entry.options
        entry.runtime_data = Settings.from_options(options)
        if "telegram" in options:
            from .telegram import async_start

            await async_start(hass, entry)
        if options is entry.options:
            break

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
    settings = entry.runtime_data
    setup_service(hass, settings)
    if any(p.connection and p.task_reader for p in settings.accounts.values()):
        await hass.config_entries.async_forward_entry_setups(entry, ["todo"])
        hass.data[_TODO] = entry.entry_id
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drain only the work owned by this entry."""
    runtime = getattr(entry, "runtime_data", None)
    if isinstance(runtime, Connection):
        async with runtime.task_lock, runtime.lock:
            pass
    elif isinstance(runtime, Settings):
        from .telegram import async_stop

        if _TODO in hass.data and hass.data[_TODO] == entry.entry_id:
            if not await hass.config_entries.async_unload_platforms(entry, ["todo"]):
                return False
            hass.data.pop(_TODO)
        await async_stop(hass)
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
