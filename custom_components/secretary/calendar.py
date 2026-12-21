"""Read-only Home Assistant projections of explicitly published calendars."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later

from . import CALENDAR_RESET
from .calendar_api import CalendarRef
from .calendars import _fresh, _read
from .planner import Problem, instant, key, local
from .providers import digest

SCAN_INTERVAL = timedelta(seconds=30)


async def async_setup_entry(hass, entry, async_add_entities):
    settings = entry.runtime_data
    refs = tuple(
        CalendarRef(name, cid)
        for name, profile in settings.accounts.items()
        for cid in profile.published
    )
    entities = []
    for ref in refs:
        binding = settings.accounts[ref.account].binding
        entities.append(
            PublishedCalendar(
                entry, (ref,), digest(repr((binding, ref.calendar))),
                f"Secretary · {ref.account} · {ref.calendar}",
            )
        )
    if len(refs) > 1:
        title = settings.message("agenda", hass.config.language)
        entities.append(PublishedCalendar(entry, refs, "combined", f"Secretary · {title}"))
    async_add_entities(entities)


class PublishedCalendar(CalendarEntity):
    """HA has no Secretary caller identity. Never use a user's grant here."""

    _attr_supported_features = 0
    _attr_available = False

    def __init__(self, entry, refs, uid, name):
        self._entry = entry
        self._options = entry.options
        self._settings = entry.runtime_data
        self._refs = refs
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{uid}"
        self._event = None
        self._checked = None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, CALENDAR_RESET, self._invalidate)
        )
        # Setup may precede the service or account reaching LOADED.
        self.async_on_remove(async_call_later(self.hass, 1, self._initial_poll))

    @callback
    def _initial_poll(self, now):
        self.async_schedule_update_ha_state(True)

    @callback
    def _invalidate(self, account, calendar=None):
        if any(
            ref.account == account and (calendar is None or ref.calendar == calendar)
            for ref in self._refs
        ):
            self._attr_available = False
            self._event = self._checked = None
            self.async_write_ha_state()

    def _current(self):
        return (
            self._entry.options is self._options
            and getattr(self._entry, "runtime_data", None) is self._settings
        )

    @property
    def available(self):
        return self._attr_available and self._current()

    @property
    def event(self):
        if self.available and self._checked and _fresh(self._checked):
            return self._event
        return None

    @property
    def extra_state_attributes(self):
        attrs = dict(super().extra_state_attributes or {})
        if self.available and self._checked:
            attrs["checked_at"] = self._checked.isoformat()
        return attrs

    async def _events(self, hass, start, end):
        try:
            if not self._current():
                raise Problem("denied")
            result = await _read(hass, None, self._refs, start, end, managed=True)
        except Problem as err:
            raise HomeAssistantError(
                self._settings.message(str(err), hass.config.language)
            ) from None
        if result.status != "ok":
            raise HomeAssistantError(
                self._settings.message(result.status, hass.config.language)
            )
        fallback = self._settings.message("untitled", hass.config.language)
        return result.checked_at, [
            CalendarEvent(
                start=row["start"], end=row["end"], summary=row["title"] or fallback,
                uid=digest(repr(key(row))),
            )
            for row in result.events
        ]

    async def async_get_events(self, hass, start_date, end_date):
        _, events = await self._events(hass, start_date, end_date)
        return events

    async def async_update(self):
        tz = ZoneInfo(self.hass.config.time_zone)
        now = datetime.now(tz)
        try:
            start = local(now.date(), tz)
            end = local(now.date() + timedelta(days=7), tz)
            checked, events = await self._events(self.hass, start, end)
            self._event = next(
                (e for e in events if instant(local(e.end, tz)) > instant(now)), None
            )
        except (HomeAssistantError, Problem):
            self._attr_available = False
            self._event = self._checked = None
            return
        self._checked = checked
        self._attr_available = True
