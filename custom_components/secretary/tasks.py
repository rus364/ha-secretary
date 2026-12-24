"""Bound task lists, read-only searches and owner-reviewed task operations."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from unicodedata import normalize
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import accounts, task_data
from .approvals import BUILTIN_ACTIONS, Handler, Outcome, Proposal
from .planner import Problem
from .providers import digest, permissions
from .settings import Account, Settings
from .task_data import Task, day, identifier
from .telegram import get_reviews, register_builtin
from .telegram_ui import Listing, MenuAction, Row, plain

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


# How many tasks of one source the bot shows.
_MENU_TASKS = 20


def _order(task: Task):
    return task.done, task.due or "9999-12-31", task.title.casefold(), task.id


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
    title_preview: Callable[[str], str] | None = None,
) -> list[Match]:
    """Use an explicit local day for due and overdue comparisons.

    A custom preview receives the full task title.
    """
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
        results.append(task)
    return [
        Match(
            task.id, task.revision,
            title_preview(task.title) if title_preview is not None else _short(task.title, 160),
            _short(task.notes, 160), task.scheduled, task.deadline, task.done, task.assigned,
        )
        for task in results[window]
    ]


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
    elif action in ("edit", "complete", "delete"):
        identifier(task_id)
        identifier(revision)
        if action != "edit" and any(
            v is not None for v in (title, notes, scheduled, deadline)
        ):
            raise Problem("invalid_task")
    else:
        raise Problem("invalid_task")
    await adapter.can_propose(user_id, target.source)
    reviews = adapter.reviews()
    current = Task("", "new", "", "", "", "", False)
    if task_id:
        current = await adapter.item(adapter.owner, target.source, target.list_id, task_id)
        if current.revision != revision or (current.done and action != "delete") or current.assigned:
            raise Problem("stale_task")
    task_fields = tuple(name for name, value in (("title", title), ("notes", notes)) if value is not None)
    title = current.title if title is None else title
    notes = current.notes if notes is None else notes
    scheduled = current.scheduled if scheduled is None else scheduled
    deadline = current.deadline if deadline is None else deadline
    task_data.validate_fields(title, notes, scheduled, deadline, allow_blank_title=action == "delete")
    p = Proposal(
        account=adapter.name, provider=adapter.profile.provider,
        binding=adapter.profile.binding, identity=adapter.profile.identity,
        feature="tasks", builtin=True, action=action,
        source=target.source, destination=target.list_id,
        title=title, content=notes, scheduled=scheduled, deadline=deadline,
        resource=task_id, revision=current.revision, conflicts=(),
    )
    return await reviews.propose(user_id, p, task_fields=task_fields)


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
        self.handler = Handler(self.refresh, self.execute, self.reconcile, self.browse)
        self.unregister = register_builtin(
            hass, self.name, "tasks", self.handler, profile=self.profile
        )

    def current(self):
        service, entry = accounts.connection(self.hass, self.name)
        if (
            service is not self.service or service.options is not self.options
            or entry is not self.entry or entry.runtime_data is not self.runtime
            or self.runtime.tasks is not self
            or Account.from_options(service.options["accounts"][self.name]) != self.profile
        ):
            raise Problem("detached")

    def reviews(self):
        """Private views and writes require this registration and its current owner."""
        self.current()
        reviews = get_reviews(self.hass, account=self.name)
        if not reviews or not reviews.serving(
            self.name, "tasks", self.handler, owner=self.owner, builtin=True
        ):
            raise Problem("unavailable")
        return reviews

    def label(self, key):
        return self.settings.message(key, self.hass.config.language)

    @property
    def owner(self):
        binding = self.settings.telegram_for(self.settings.owner_for(self.name))
        if binding is None:
            raise Problem("no_access")
        return binding.owner_id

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

    def _verified(self, data, source, *, write=False):
        """Reject stale responses and revoked operations even before HA reloads."""
        self.current()
        if (
            not accounts.same_grant(data, self.entry.data)
            or self.runtime.status not in ("ready", "partial")
        ):
            raise Problem("no_access")
        if source == "google":
            required = {"tasks_read", "tasks_write"} if write else {"tasks_read"}
            if (
                not required.issubset(self.runtime.granted)
                or not required.issubset(permissions(data, None))
            ):
                raise Problem("no_access")

    async def _get(self, user, endpoint, params=None):
        token = await self._read(user, "google")
        data = self.entry.data
        result = await task_data.request(self.hass, token, endpoint, params=params)
        await self._check_read(user, data, "google")
        return result

    async def _check_read(self, user, verified, source):
        await accounts.active_user(self.hass, user)
        self._verified(verified, source)

    async def _stored(self, user, source):
        verified = self.entry.data
        data = await task_data.load(self.hass, self.entry)
        await self._check_read(user, verified, source)
        return data

    @property
    def local_id(self):
        return task_data.local_list_id(self.profile.binding)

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
        if any(not isinstance(row.get("title"), str) for row in rows):
            raise Problem("invalid_response")
        # Compare what the owner sees, without invisible characters or other codes of a letter.
        names = [normalize("NFKC", plain(row["title"])).casefold() for row in rows]
        return [
            TaskList(
                self.name, self.profile.binding, source, row["id"],
                # A review has to tell lists of the same name apart.
                f"{_short(row['title'], 60)} #{digest(row['id'])[:4]}"
                if names.count(name) > 1 else row["title"],
            ) for row, name in zip(rows, names, strict=True)
        ]

    async def resolve(self, user, source, list_id):
        for target in await self.lists(user, source):
            if target.list_id == list_id:
                return target
        raise Problem("invalid_task")

    async def _local(self, user, list_id):
        if list_id != self.local_id:
            raise Problem("invalid_task")
        await self._read(user, "local")
        return await self._stored(user, "local")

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
            not p.builtin or p.feature != "tasks" or p.account != self.name
            or not p.matches(self.settings)
            or p.action not in BUILTIN_ACTIONS["tasks"]
            or p.source not in self.sources or p.conflicts or not p.fields_match_feature()
        ):
            raise Problem("invalid_task")
        task_data.validate_fields(
            p.title, p.content, p.scheduled, p.deadline, allow_blank_title=p.action == "delete",
        )
        target = await self.resolve(self.owner, p.source, identifier(p.destination))
        before = None
        if p.action == "create":
            if p.resource or p.revision != "new":
                raise Problem("invalid_task")
            if p.source == "local":
                # Refresh before reservation. Execution supplies its locked store snapshot.
                if data is None:
                    data = await self._stored(self.owner, p.source)
                if len(data["items"]) >= _LOCAL_TASK_LIMIT:
                    raise Problem("unavailable")
        else:
            before = await self.item(
                self.owner, p.source, target.list_id, identifier(p.resource)
            )
            if (before.done and p.action != "delete") or before.assigned or p.revision != before.revision:
                raise Problem("stale_task")
            if p.action == "complete" and (
                p.title != before.title or p.scheduled != before.scheduled
                or p.deadline != before.deadline
            ):
                raise Problem("invalid_task")
        if p.source == "google" and (
            "tasks_write" not in self.runtime.granted
            or "tasks_write" not in permissions(self.entry.data, None)
        ):
            raise Problem("no_access")
        after = Task(
            p.resource, p.revision, p.title, p.content, p.scheduled, p.deadline,
            p.action == "complete",
        )
        if p.action == "delete":
            if replace(after, done=before.done, completed=before.completed) != before:
                raise Problem("invalid_task")
            return replace(p, list_title=target.label), before, None
        if before == after:
            raise Problem("invalid_task")
        previous = {
            "previous_" + field: getattr(before, key)
            if before is not None and getattr(before, key) != getattr(after, key) else None
            for field, key in (
                ("title", "title"), ("scheduled", "scheduled"), ("deadline", "deadline"),
                ("content", "notes"),
            )
        }
        return replace(p, list_title=target.label, **previous), before, after

    async def refresh(self, p):
        try:
            async with asyncio.timeout(40):
                _, guard = self.reviews().handler_guard(self.handler, p, None)
                current, _, _ = await self._snapshot(p)
                guard()
                return current
        except TimeoutError:
            return None

    def _write_dispatch(self, key, p):
        if not isinstance(key, str) or not key:
            raise Problem("no_access")
        reviews = self.reviews()
        proposer, guard = reviews.handler_guard(self.handler, p, key)
        return reviews, proposer, guard

    async def _authorize_write(self, p, reviews, proposer, guard):
        await self.can_propose(proposer, p.source)
        verified = self.entry.data

        async def check():
            users = {
                u.id for u in await self.hass.auth.async_get_users()
                if u.is_active and not u.system_generated
            }
            guard()
            self._verified(verified, p.source, write=True)
            if get_reviews(self.hass, account=self.name) is not reviews or not {self.owner, proposer} <= users:
                raise Problem("no_access")

        await check()
        token = verified["token"]["access_token"] if p.source == "google" else None
        return token, check

    async def execute(self, key, p):
        """Called only while Reviews holds a durable, single-use reservation."""
        # Reject calls outside execution before fetching any private state.
        reviews, proposer, guard = self._write_dispatch(key, p)
        async with asyncio.timeout(60), self.runtime.task_lock:
            guard()
            self.current()
            data = await task_data.load(self.hass, self.entry)
            if key in data["receipts"]:
                return Outcome.UNKNOWN
            current, before, after = await self._snapshot(p, data=data)
            if current != p:
                return Outcome.UNKNOWN
            rejections = data.get("rejections", {})
            if key in rejections:
                # A fresh approval can reuse the ID. Clear the previous attempt's
                # evidence before a new response can be lost.
                del rejections[key]
                await task_data.save(self.hass, self.entry, data)
            token, check = await self._authorize_write(p, reviews, proposer, guard)
            if p.source == "local" and p.action == "delete":
                del data["items"][p.resource]
            elif p.source == "local":
                item_id = p.resource or uuid4().hex
                row = {**after.fields(), "id": item_id, "etag": uuid4().hex}
                if after.done:
                    row["completed"] = datetime.now(UTC).isoformat()
                data["items"][item_id] = row
            else:
                body = None
                if after is not None:
                    fields = after.fields()
                    previous = before.fields() if before else {}
                    body = {k: v for k, v in fields.items() if v != previous.get(k)}
                try:
                    result = await task_data.request(
                        self.hass, token, task_data.path(p.destination, p.resource),
                        body=body, revision=before.revision if before else None, delete=after is None,
                    )
                except Problem as err:
                    if str(err) != "precondition_failed":
                        raise
                    data.setdefault("rejections", {})[key] = task_data.rejection_signature(p)
                    await task_data.save(self.hass, self.entry, data)
                    return Outcome.UNKNOWN
                if after is not None:
                    saved = Task.parse(result)
                    if (
                        (before and (saved.id != before.id or saved.revision == before.revision))
                        or saved.fields() != fields
                    ):
                        return Outcome.UNKNOWN
            # Record a verified Google write under the original entry and lock
            # even if access changed in flight. Recheck before reporting success.
            # Local items and their receipts still commit in one guarded save.
            data["receipts"][key] = [p.source, p.destination, p.resource]
            await task_data.save(self.hass, self.entry, data)
            await check()
            return Outcome.APPLIED

    async def reconcile(self, key, p):
        if (
            not p.builtin or p.feature != "tasks" or not p.fields_match_feature()
            or not p.matches(self.settings) or p.account != self.name
        ):
            return Outcome.UNKNOWN
        async with asyncio.timeout(20), self.runtime.task_lock:
            reviews = self.reviews()
            await self._read(self.owner, p.source)
            data = await self._stored(self.owner, p.source)
            if self.reviews() is not reviews:
                return Outcome.UNKNOWN
            if task_data.has_receipt(data, key, p):
                return Outcome.APPLIED
            rejection = data.get("rejections", {}).get(key)
            if rejection is not None and rejection == task_data.rejection_signature(p):
                return Outcome.NOT_APPLIED
            return Outcome.UNKNOWN

    async def menu_actions(self, target, task):
        if task.assigned:
            return ()
        try:
            await self.can_propose(self.owner, target.source)
        except Problem:
            return ()
        propose = partial(
            async_propose, self.hass, self.owner, target, task_id=task.id, revision=task.revision,
        )

        async def remove(_):
            await propose(action="delete")

        delete = MenuAction("menu_delete", remove)
        if task.done:
            return (delete,)

        async def rename(title):
            await propose(action="edit", title=title)

        rename_or_delete = (MenuAction("menu_rename", rename, "menu_title_prompt"), delete)
        if not task.title.strip():
            return rename_or_delete

        async def complete(_):
            await propose(action="complete")

        async def postpone(value):
            try:
                chosen = day(value)
            except Problem:
                chosen = None
            if not chosen:
                raise Problem("menu_bad_day")
            if value == (task.scheduled or task.deadline):
                raise Problem("invalid_task")
            key = "deadline" if task.deadline and not task.scheduled else "scheduled"
            await propose(action="edit", **{key: value})

        async def shortcut(_, *, days):
            today = datetime.now(ZoneInfo(self.hass.config.time_zone)).date()
            await postpone((today + timedelta(days=days)).isoformat())

        return (
            MenuAction("menu_finish", complete),
            MenuAction("menu_tomorrow", partial(shortcut, days=1)),
            MenuAction("menu_next_week", partial(shortcut, days=7)),
            MenuAction("menu_choose_day", postpone, "menu_day_prompt"),
            *rename_or_delete,
        )

    def menu_add(self, target):
        async def create(title):
            await async_propose(self.hass, self.owner, target, action="create", title=title)

        return target.label, MenuAction("menu_add", create, "menu_title_prompt")

    async def browse(self, section, calendar):
        if section != "tasks" or calendar is not None:
            raise Problem("no_access")
        reviews = self.reviews()
        entries, notes, writable = [], [], []
        if self.profile.provider == "yandex":
            notes.append(self.label("task_yandex"))
        for source in self.sources:
            store = self.label("task_" + source)
            try:
                async with asyncio.timeout(30):
                    targets = await self.lists(self.owner, source)
                    try:
                        await self.can_propose(self.owner, source)
                    except Problem:
                        can_add = False
                    else:
                        can_add = True
                    if can_add and source == "google":
                        writable.extend(targets)
                    rows = []
                    for target in targets[:10]:
                        items = await self.items(self.owner, target)
                        if can_add and source == "local" and len(items) < _LOCAL_TASK_LIMIT:
                            writable.append(target)
                        rows.extend((target, task) for task in items)
                    # Keep the most urgent tasks, then show them list by list.
                    rows.sort(key=lambda pair: _order(pair[1]))
                    shown = rows[:_MENU_TASKS]
                    for target in dict.fromkeys(target for target, _ in shown):
                        entries.extend(
                            Row(
                                task.title, day(task.scheduled),
                                group=f"{target.label} · {store}",
                                marked=task.done, deadline=day(task.deadline),
                                item=partial(self.menu_actions, target, task),
                            ) for place, task in shown if place == target
                        )
                    if len(rows) > _MENU_TASKS or len(targets) > 10:
                        notes.append(self.label("task_more"))
            except (Problem, TimeoutError):
                notes.append(f"{store}: {self.label('telegram_unavailable')}")
        if self.reviews() is not reviews:
            raise Problem("no_access")
        if default := self.profile.default_task_list:
            matches = [target for target in writable if target.list_id == default]
            if len(matches) == 1:
                writable = matches
        return Listing(tuple(entries), notes=tuple(notes), add=tuple(map(self.menu_add, writable)))


def setup_provider(hass, service, entry, profile):
    """Register the explicitly enabled task sources for this bound profile."""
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
        entry.runtime_data.tasks = TaskAdapter(hass, service, entry, tuple(sources))
