"""Secretary diagnostics contain only allowlisted metadata."""

from .accounts import summary


async def async_get_config_entry_diagnostics(hass, entry):
    return summary(entry)
