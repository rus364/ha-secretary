"""Bound task lists, read-only searches and owner-reviewed task operations."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import time
from uuid import uuid4

from . import accounts, task_data
from .approvals import Handler, Outcome, Proposal
from .planner import DOMAIN, Problem
from .providers import permissions
from .settings import Settings
from .task_data import Task, day, identifier
from .telegram import get_reviews, register_handler

_LOCAL_TASK_LIMIT = 10_000


@dataclass(frozen=True, repr=False)
class TaskList:
    """Use the whole reference. A title alone never selects an account or list."""

    account: str
    binding: str
    source: str
    list_id: str
    label: str


@dataclass(frozen=True, repr=False)
class Match:
    task_id: str
    revision: str
    title: str
    notes_preview: str
    scheduled: str
    deadline: str
    done: bool
    assigned: bool


def _window(offset, limit):
    if (
        type(offset) is not int or not 0 <= offset <= 10000
        or type(limit) is not int or not 1 <= limit <= 20
    ):
        raise Problem("invalid_task")
    return slice(offset, offset + limit)


def _short(text: str, size: int) -> str:
    return text if len(text) <= size else text[:size - 1] + "…"


def _order(task: Task):
    return task.done, task.due or "9999-12-31", task.title.casefold(), task.id


def _fields(title, notes, scheduled, deadline):
    if (
        not isinstance(title, str) or not title.strip() or len(title) > 1024
        or not isinstance(notes, str) or len(notes) > 8192
    ):
        raise Problem("invalid_task")
    day(scheduled)
    day(deadline)


def _adapter(hass, account: str, source: str, user_id: str) -> TaskAdapter:
    if not isinstance(account, str) or not isinstance(user_id, str) or not user_id:
        raise Problem("no_access")
    _, entry = accounts.connection(hass, account)
    adapter = entry.runtime_data.tasks
    if source not in ("google", "local"):
        raise Problem("unsupported_tasks")
    if not adapter or source not in adapter.sources:
        raise Problem("unsupported_tasks")
    adapter.current()
    return adapter


def _resolve(hass, user_id: str, target: TaskList) -> TaskAdapter:
    if not isinstance(target, TaskList):
        raise Problem("invalid_task")
    adapter = _adapter(hass, target.account, target.source, user_id)
    identifier(target.list_id)
    if target.binding != adapter.profile.binding:
        raise Problem("detached")
    return adapter


async def async_lists(
    hass, user_id: str, account: str, *, source: str, offset: int = 0, limit: int = 20
) -> list[TaskList]:
    """Discover one explicitly selected source with the authenticated reader."""
    window = _window(offset, limit)
    adapter = _adapter(hass, account, source, user_id)
    return (await adapter.lists(user_id, source))[window]


async def async_search(
    hass, user_id: str, target: TaskList, *, query: str = "", view: str = "open",
    on: str = "", offset: int = 0, limit: int = 20,
) -> list[Match]:
    """Use an explicit local reference day for due and overdue comparisons."""
    window = _window(offset, limit)
    if (
        not isinstance(query, str) or len(query) > 200
        or view not in ("all", "open", "done", "due", "overdue")
        or (not day(on) if view in ("due", "overdue") else on != "")
    ):
        raise Problem("invalid_task")
    adapter = _resolve(hass, user_id, target)
    await adapter.resolve(user_id, target.source, target.list_id)
    items = await adapter.items(user_id, target)
    needle = query.casefold()
    results = []
    for task in sorted(items, key=_order):
        if view != "all" and task.done != (view == "done"):
            continue
        if view == "due" and task.due != on:
            continue
        if view == "overdue" and not (task.due and task.due < on):
            continue
        if needle not in task.title.casefold() and needle not in task.notes.casefold():
            continue
        results.append(Match(
            task.id, task.revision, _short(task.title, 160), _short(task.notes, 160),
            task.scheduled, task.deadline, task.done, task.assigned,
        ))
    return results[window]


async def async_propose(
    hass, user_id: str, target: TaskList, *, action: str,
    task_id: str = "", revision: str = "", title: str | None = None,
    notes: str | None = None, scheduled: str | None = None, deadline: str | None = None,
) -> str:
    """Prepare a full review. Only the owner sees fields filled from their read."""
    adapter = _resolve(hass, user_id, target)
    if action == "create":
        if task_id != "" or revision != "":
            raise Problem("invalid_task")
    elif action in ("edit", "complete"):
        identifier(task_id)
        identifier(revision)
        if action == "complete" and any(
            v is not None for v in (title, notes, scheduled, deadline)
        ):
            raise Problem("invalid_task")
    else:
        raise Problem("invalid_task")
    await adapter.can_propose(user_id, target.source)
    reviews = get_reviews(hass)
    if reviews is None:
        raise Problem("unavailable")
    current = Task("", "new", "", "", "", "", False)
    if task_id:
        current = await adapter.item(adapter.owner, target.source, target.list_id, task_id)
        if current.revision != revision or current.done or current.assigned:
            raise Problem("stale_task")
    title = current.title if title is None else title
    notes = current.notes if notes is None else notes
    scheduled = current.scheduled if scheduled is None else scheduled
    deadline = current.deadline if deadline is None else deadline
    _fields(title, notes, scheduled, deadline)
    p = Proposal(
        account=adapter.name, provider=adapter.profile.provider,
        binding=adapter.profile.binding, identity=adapter.profile.identity,
        feature="tasks", action=action, source=target.source, destination=target.list_id,
        title=title, content=notes, scheduled=scheduled, deadline=deadline,
        resource=task_id, revision=current.revision, conflicts=(),
    )
    return await reviews.propose(user_id, p)


class TaskAdapter:
    """One registration per eligible, verified connection and settings snapshot."""

    def __init__(self, hass, service, entry, sources):
        self.hass = hass
        self.service = service
        self.options = service.options
        self.settings = Settings.from_options(self.options)
        self.entry = entry
        self.runtime = entry.runtime_data
        self.name = entry.data["profile"]
        self.profile = self.settings.accounts[self.name]
        self.sources = sources
        self.unregister = register_handler(
            hass, self.name, "tasks",
            Handler(self.refresh, self.execute, self.reconcile, self.browse),
            profile=self.profile,
        )

    def current(self):
        service, entry = accounts.connection(self.hass, self.name)
        if (
            service is not self.service or service.options is not self.options
            or entry is not self.entry or entry.runtime_data is not self.runtime
            or self.runtime.tasks is not self
        ):
            raise Problem("detached")

    def label(self, key):
        return self.settings.message(key, self.hass.config.language)

    @property
    def owner(self):
        if not self.settings.telegram:
            raise Problem("no_access")
        return self.settings.telegram.owner_id

    async def can_propose(self, user, source):
        self.current()
        if source == "local":
            await accounts.async_check_local_tasks(self.hass, self.name, user, proposal=True)
        elif source == "google":
            await accounts.async_check_proposal(self.hass, self.name, "tasks_write", user)
        else:
            raise Problem("unsupported_tasks")
        self.current()

    async def _read(self, user, source):
        self.current()
        if source not in self.sources:
            raise Problem("unsupported_tasks")
        if source == "local":
            await accounts.async_check_local_tasks(self.hass, self.name, user, proposal=False)
            self.current()
            return None
        access = await accounts.async_read_access(self.hass, self.name, "tasks_read", user)
        self.current()
        if access.provider != "google":
            raise Problem("no_access")
        return access.credential

    async def _get(self, user, endpoint, params=None):
        token = await self._read(user, "google")
        verified = self.entry.data
        result = await task_data.request(self.hass, token, endpoint, params=params)
        await self._active(user)
        if (
            self.entry.data is not verified
            or "tasks_read" not in self.runtime.granted
            or "tasks_read" not in permissions(verified, None)
        ):
            raise Problem("no_access")
        return result

    async def _active(self, user):
        reader = await accounts.active_user(self.hass, user)
        self.current()
        if self.runtime.status not in ("ready", "partial"):
            raise Problem("no_access")
        return reader

    @property
    def local_id(self):
        return "ha-" + self.profile.binding

    async def lists(self, user, source):
        if source == "local":
            await self._read(user, source)
            rows = [{"id": self.local_id, "title": self.label("task_local")}]
        elif source == "google":
            rows = await task_data.pages(
                lambda path, params: self._get(user, path, params)
            )
        else:
            raise Problem("unsupported_tasks")
        result = []
        for row in rows:
            if not isinstance(row.get("title"), str):
                raise Problem("invalid_response")
            result.append(TaskList(
                self.name, self.profile.binding, source, row["id"], row["title"]
            ))
        return result

    async def resolve(self, user, source, list_id):
        for target in await self.lists(user, source):
            if target.list_id == list_id:
                return target
        raise Problem("invalid_task")

    async def _local(self, user, list_id):
        if list_id != self.local_id:
            raise Problem("invalid_task")
        await self._read(user, "local")
        data = await task_data.load(self.hass, self.entry)
        await self._active(user)
        return data

    async def items(self, user, target):
        if target.source == "local":
            data = await self._local(user, target.list_id)
            rows = data["items"].values()
        elif target.source == "google":
            rows = await task_data.pages(
                lambda path, params: self._get(user, path, params), target.list_id
            )
        else:
            raise Problem("unsupported_tasks")
        return [Task.parse(row) for row in rows]

    async def item(self, user, source, list_id, task_id):
        if source == "local":
            data = await self._local(user, list_id)
            row = data["items"].get(task_id)
        elif source == "google":
            row = await self._get(user, task_data.path(list_id, task_id))
        else:
            raise Problem("unsupported_tasks")
        if not row or row.get("id") != task_id:
            raise Problem("stale_task")
        return Task.parse(row)

    async def _snapshot(self, p, *, data=None):
        if (
            p.feature != "tasks" or p.account != self.name or not p.matches(self.settings)
            or p.action not in ("create", "edit", "complete")
            or p.source not in self.sources or p.conflicts or not p.valid_fields()
        ):
            raise Problem("invalid_task")
        _fields(p.title, p.content, p.scheduled, p.deadline)
        target = await self.resolve(self.owner, p.source, identifier(p.destination))
        before = None
        if p.action == "create":
            if p.resource or p.revision != "new":
                raise Problem("invalid_task")
            if p.source == "local":
                # Refresh before reservation. Execution supplies its locked store snapshot.
                if data is None:
                    data = await task_data.load(self.hass, self.entry)
                    await self._active(self.owner)
                if len(data["items"]) >= _LOCAL_TASK_LIMIT:
                    raise Problem("unavailable")
        else:
            before = await self.item(
                self.owner, p.source, target.list_id, identifier(p.resource)
            )
            if before.done or before.assigned or p.revision != before.revision:
                raise Problem("stale_task")
            if p.action == "complete" and (
                p.title != before.title or p.scheduled != before.scheduled
                or p.deadline != before.deadline
            ):
                raise Problem("invalid_task")
        if p.source == "google" and "tasks_write" not in self.runtime.granted:
            raise Problem("no_access")
        after = Task(
            p.resource, p.revision, p.title, p.content, p.scheduled, p.deadline,
            p.action == "complete",
        )
        if before == after:
            raise Problem("invalid_task")
        return replace(p, list_title=target.label), before, after

    async def refresh(self, p):
        try:
            async with asyncio.timeout(40):
                current, _, _ = await self._snapshot(p)
                return current
        except (Problem, TimeoutError):
            return None

    async def _authorize_write(self, key, p):
        reviews = get_reviews(self.hass)
        request = reviews.executing if reviews else None
        if not request or request.id != key or request.proposal != p or not request.uncertain:
            raise Problem("no_access")
        await self.can_propose(request.proposer, p.source)
        verified = self.entry.data
        owner = await self._active(self.owner)
        await self._active(request.proposer)
        if (
            not owner.is_active or owner.system_generated
            or get_reviews(self.hass) is not reviews or reviews.executing is not request
            or self.entry.data is not verified or request.expires <= time.time()
            or (
                p.source == "google"
                and not {"tasks_read", "tasks_write"}.issubset(
                    set(self.runtime.granted).intersection(permissions(verified, None))
                )
            )
        ):
            raise Problem("no_access")
        if p.source == "google":
            return verified["token"]["access_token"]
        return None

    async def execute(self, key, p):
        """Called only while Reviews holds a durable, single-use reservation."""
        async with self.runtime.task_lock, asyncio.timeout(60):
            self.current()
            data = await task_data.load(self.hass, self.entry)
            if key in data["receipts"]:
                return Outcome.UNKNOWN
            current, before, after = await self._snapshot(p, data=data)
            if current != p:
                return Outcome.UNKNOWN
            token = await self._authorize_write(key, p)
            if p.source == "local":
                item_id = p.resource or uuid4().hex
                row = {**after.fields(), "id": item_id, "etag": uuid4().hex}
                if after.done:
                    row["completed"] = datetime.now(UTC).isoformat()
                data["items"][item_id] = row
            else:
                fields = after.fields()
                previous = before.fields() if before else {}
                body = {k: v for k, v in fields.items() if v != previous.get(k)}
                result = await task_data.request(
                    self.hass, token, task_data.path(p.destination, p.resource),
                    body=body, revision=before.revision if before else None,
                )
                saved = Task.parse(result)
                if (
                    (before and (saved.id != before.id or saved.revision == before.revision))
                    or saved.fields() != fields
                ):
                    return Outcome.UNKNOWN
            # A missing receipt can never authorize a resend. The queue already
            # recorded this attempt before we made the single provider call.
            data["receipts"][key] = [p.source, p.destination, p.resource]
            await task_data.save(self.hass, self.entry, data)
            return Outcome.APPLIED

    async def reconcile(self, key, p):
        if not p.matches(self.settings) or p.account != self.name:
            return Outcome.UNKNOWN
        async with self.runtime.task_lock, asyncio.timeout(20):
            await self._read(self.owner, p.source)
            data = await task_data.load(self.hass, self.entry)
            await self._active(self.owner)
            if data["receipts"].get(key) == [p.source, p.destination, p.resource]:
                return Outcome.APPLIED
            return Outcome.UNKNOWN

    async def browse(self, section, calendar):
        if section != "tasks" or calendar is not None:
            raise Problem("no_access")
        lines = []
        if self.profile.provider == "yandex":
            lines.append(self.label("task_yandex"))
        for source in self.sources:
            lines.append(self.label("task_" + source))
            try:
                async with asyncio.timeout(30):
                    targets = await self.lists(self.owner, source)
                    rows = []
                    for target in targets[:10]:
                        for task in await self.items(self.owner, target):
                            rows.append((target, task))
                    rows.sort(key=lambda pair: _order(pair[1]))
                    for target, task in rows[:6]:
                        status = "✓" if task.done else "○"
                        dates = " ".join(
                            f"{self.label(key)} {value}"
                            for key, value in (
                                ("scheduled", task.scheduled), ("deadline", task.deadline)
                            ) if value
                        )
                        lines.append(
                            f"{status} {_short(target.label, 32)} "
                            f"({_short(target.list_id, 48)}) · "
                            f"{_short(task.title, 60)} {dates}".rstrip()
                        )
                    if not rows:
                        lines.append(self.label("empty"))
                    if len(rows) > 6 or len(targets) > 10:
                        lines.append(self.label("task_more"))
            except (Problem, TimeoutError):
                lines.append(self.label("telegram_unavailable"))
        return " · ".join(lines)


def setup_provider(hass, entry, *, service=None):
    """Register once the service and this provider have both reached setup."""
    if service is None:
        service = accounts.service_entry(hass)
        if service is None or service.state.value != "loaded":
            return  # The service binds all loaded providers after its last await.
    runtime = entry.runtime_data
    runtime.detach_tasks()
    if not accounts.bound(service, entry) or "operations" not in entry.data:
        return
    name = entry.data["profile"]
    profile = Settings.from_options(service.options).accounts.get(name)
    if (
        not profile or not profile.connection or not profile.read_users
        or "tasks" not in profile.features
    ):
        return
    token = entry.data.get("token")
    if not isinstance(token, Mapping) or not isinstance(token.get("scope"), str):
        return
    sources = []
    if profile.local_tasks:
        sources.append("local")
    if (
        profile.provider == "google" and "tasks_read" in entry.data["operations"]
        and "tasks_read" in permissions(entry.data, None)
    ):
        sources.append("google")
    if sources:
        runtime.tasks = TaskAdapter(hass, service, entry, tuple(sources))
        if not runtime.task_hook:
            entry.async_on_unload(runtime.detach_tasks)
            runtime.task_hook = True


def setup_service(hass, service):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if (
            entry.data.get("service_id") == service.entry_id
            and isinstance(getattr(entry, "runtime_data", None), accounts.Connection)
            and "operations" in entry.data
            and entry.state.value in ("loaded", "setup_in_progress")
        ):
            setup_provider(hass, entry, service=service)
