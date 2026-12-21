"""Opt-in, read-only Home Assistant task lists with dynamic discovery."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from homeassistant.components.todo import TodoItem, TodoItemStatus, TodoListEntity
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from . import TODO_STOP
from .planner import Problem
from .providers import digest
from .task_data import day
from .tasks import _adapter

_READ_TIMEOUT = 45


def _item(task, label):
    description = task.notes
    if task.scheduled:
        description = f"{label('scheduled')} · {task.scheduled}\n" + description
    if task.deadline:
        description = f"{label('deadline')} · {task.deadline}\n" + description
    return TodoItem(
        uid=task.id,
        summary=task.title,
        description=description or None,
        status=TodoItemStatus.COMPLETED if task.done else TodoItemStatus.NEEDS_ACTION,
        due=day(task.due),
        completed=datetime.fromisoformat(task.completed) if task.completed else None,
    )


class TaskEntity(TodoListEntity):
    """HA does not pass Secretary user identity to dashboard readers."""

    _attr_should_poll = False
    _attr_supported_features = 0

    def __init__(self, target, refresh):
        self._attr_unique_id = digest(
            f"{target.binding}/{target.source}/{target.list_id}"
        )
        self._refresh = refresh
        self._adapter = None
        self._items = None

    def publish(self, adapter, reader, target, items):
        self._adapter = adapter
        self._reader = reader
        self._source = target.source
        source = adapter.label("task_" + target.source)
        name = f"{target.account} · {source}"
        if target.source != "local":
            name += f" · {target.label} ({target.list_id})"
        self._attr_name = name
        self._items = [_item(task, adapter.label) for task in items]

    def clear(self):
        self._adapter = None
        self._items = None

    @property
    def available(self):
        if not self._adapter or not self._reader.is_active or self._reader.system_generated:
            return False
        try:
            self._adapter.current()
        except Problem:
            return False
        runtime = self._adapter.runtime
        return (
            self._reader.id == self._adapter.profile.task_reader
            and runtime.status in ("ready", "partial")
            and (self._source == "local" or "tasks_read" in runtime.granted)
        )

    @property
    def todo_items(self):
        return self._items if self.available else None

    async def async_update(self):
        await self._refresh()


async def async_setup_entry(hass, entry, async_add_entities):
    """Discover after both entries load. Retry startup ordering and provider outages."""
    settings = entry.runtime_data
    options = entry.options
    entities = {}
    running = False
    stopped = False

    def active():
        return (
            not stopped and entry.options is options
            and getattr(entry, "runtime_data", None) is settings
        )

    async def refresh(_now=None):
        nonlocal running
        if running or not active():
            return
        running = True
        try:
            missing = set(entities)
            for account, profile in settings.accounts.items():
                user = profile.task_reader
                if not user or not profile.connection:
                    continue
                reader = await hass.auth.async_get_user(user)
                if not reader or not reader.is_active or reader.system_generated:
                    continue
                for source in ("local", "google"):
                    if not active():
                        return
                    try:
                        adapter = _adapter(hass, account, source, user)
                        async with asyncio.timeout(_READ_TIMEOUT):
                            targets = await adapter.lists(user, source)
                    except (Problem, TimeoutError):
                        continue
                    for target in targets:
                        if not active():
                            return
                        try:
                            async with asyncio.timeout(_READ_TIMEOUT):
                                items = await adapter.items(user, target)
                        except (Problem, TimeoutError):
                            continue
                        if not active():
                            return
                        key = target.binding, target.source, target.list_id
                        entity = entities.get(key)
                        if entity is None:
                            entity = TaskEntity(target, refresh)
                            entity.publish(adapter, reader, target, items)
                            entities[key] = entity
                            async_add_entities([entity])
                        else:
                            entity.publish(adapter, reader, target, items)
                            if getattr(entity, "hass", None):
                                entity.async_write_ha_state()
                        missing.discard(key)
            if not active():
                return
            for key in missing:
                entity = entities[key]
                entity.clear()
                if getattr(entity, "hass", None):
                    entity.async_write_ha_state()
        finally:
            running = False

    timers = []

    def stop():
        nonlocal stopped
        if stopped:
            return
        stopped = True
        while timers:
            timers.pop()()
        for entity in entities.values():
            entity.clear()

    # A stale setup can unload just the platforms without unloading the entry.
    hass.data[TODO_STOP] = stop
    entry.async_on_unload(stop)
    timers.append(async_call_later(hass, 1, refresh))
    timers.append(async_track_time_interval(hass, refresh, timedelta(minutes=1)))
