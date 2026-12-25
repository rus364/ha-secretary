"""Private, durable notebooks for Secretary's proactive checks."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import accounts, schedule
from .planner import DOMAIN, Problem
from .providers import digest
from .settings import Settings

DATA_WATCH = f"{DOMAIN}.watch"
DATA_WATCH_SETTLEMENTS = f"{DATA_WATCH}.settlements"
_CLEANUP_KEY = f"{DATA_WATCH}.pending_report_cleanup"
BUILTIN_TASK = "0" * 32
REPORT_LIMIT = 50
OUTCOME_REPORT_SENT = "report_sent"
OUTCOME_REPORT_QUEUED = "report_queued"
OUTCOME_NOTHING_NEW = "nothing_new"
OUTCOME_NOTHING_TO_REPORT = "nothing_to_report"
OUTCOME_CALL_LIMIT = "call_limit"
OUTCOME_MESSAGE_LIMIT = "message_limit"
OUTCOME_FAILED = "failed"
OUTCOME_NOT_RUN = "not_run"
OUTCOME_REPORT_WAITING = "report_waiting"
LAST_CHECK_OUTCOMES = frozenset({
    OUTCOME_REPORT_SENT, OUTCOME_REPORT_QUEUED, OUTCOME_NOTHING_NEW,
    OUTCOME_NOTHING_TO_REPORT, OUTCOME_MESSAGE_LIMIT, OUTCOME_FAILED,
})
MAX_TASKS = 20
MAX_TEXT = 500
MAX_WISHES = 4000
_HISTORY = 10
_EDIT_DRAFT_LIMIT = 20
_EDIT_DRAFT_AGE = timedelta(days=1)
_LOGGER = logging.getLogger(__name__)
_STORE_KEY = re.compile(
    rf"{re.escape(DATA_WATCH)}\.([a-zA-Z0-9_-]+)\.([0-9a-f]{{64}})(?:\.corrupt\.[0-9T:.+-]+)?"
)


def checked_text(field: str, value: object) -> str:
    """Validate notebook text without echoing personal content in errors."""
    limit = MAX_WISHES if field == "wishes" else MAX_TEXT
    if isinstance(value, str) and len(value) <= limit:
        value = value.replace("\r\n", "\n")
        if all(char == "\n" or char.isprintable() for char in value):
            cleaned = value.strip()
            if cleaned or field == "wishes":
                return cleaned
    raise Problem("invalid_wishes" if field == "wishes" else "invalid_watch_text")


def append_wish(wishes: str, rule: str) -> str:
    """Build wishes with one new preference within the notebook's limits."""
    if not rule or any(rule.casefold() == line.strip().casefold() for line in wishes.splitlines()):
        raise Problem("watch_wishes_same")
    updated = f"{wishes}\n{rule}" if wishes else rule
    if len(updated) > MAX_WISHES:
        raise Problem("watch_wishes_limit")
    return updated


def _store(hass, key):
    from homeassistant.helpers.storage import Store

    return Store(hass, 1, key, private=True, atomic_writes=True)


def _upcoming(text: str, zone: str) -> str | None:
    tz = ZoneInfo(zone)
    run = schedule.moment(text, tz) or schedule.upcoming(text, datetime.now(UTC), tz)
    return run.isoformat() if run is not None else None


def _clear_follow_ups(state, before, after):
    current = {task["id"]: task for task in after}
    obsolete = {
        task["id"] for task in before
        if (updated := current.get(task["id"])) is None or updated["paused"]
        or updated["schedule"] != task["schedule"]
    }
    if obsolete and "reminders" in state:
        state["reminders"] = [
            reminder for reminder in state["reminders"]
            if reminder["kind"] != "check" or reminder.get("task_id", BUILTIN_TASK) not in obsolete
        ]


def _edit_target(data, operation, fields):
    """Identify the reviewed settings without binding to check progress."""
    if operation == "set_wishes":
        return digest(data["wishes"])
    if operation in ("change", "remove"):
        for task in data["tasks"]:
            if task["id"] == fields["task"]:
                return digest(json.dumps([task[field] for field in ("text", "schedule", "paused")]))
        raise Problem("watch_task_missing")
    return None


def _files(directory: str) -> dict[str, tuple[str, str]]:
    try:
        return {
            path.name: (match[1], match[2]) for path in Path(directory).iterdir()
            if (match := _STORE_KEY.fullmatch(path.name)) and path.is_file()
        }
    except FileNotFoundError:
        return {}


async def _stored(hass) -> dict[str, tuple[str, str]]:
    if not hasattr(getattr(hass, "config", None), "path") or not hasattr(hass, "async_add_executor_job"):
        return {}
    return await hass.async_add_executor_job(_files, hass.config.path(".storage"))


async def _remove_matching(hass, matches):
    keys = {key for key, (entry, owner) in (await _stored(hass)).items() if matches(entry, owner)}
    failed = False
    for key in sorted(keys):
        try:
            await _store(hass, key).async_remove()
        except OSError:
            failed = True
    if failed or keys and keys.intersection(await _stored(hass)):
        raise Problem("unavailable")


class Notebook:
    """One lock serializes reads, edits, undo and check progress for an owner."""

    def __init__(self, runtime: WatchRuntime, owner: str) -> None:
        self.runtime = runtime
        self.owner = owner
        self.lock = asyncio.Lock()
        self.key = f"{DATA_WATCH}.{runtime.entry.entry_id}.{digest(owner)}"

    def _check(self, caller: str | None, enabled_only: bool, *, settle_claim=False) -> None:
        if not self.runtime.paired(self.owner, settle_claim=settle_claim) or (
            caller is not None and self.runtime.owner_for(caller, enabled_only=enabled_only) != self.owner
        ):
            raise Problem("no_access")

    async def _next_run(self, text: str, paused: bool) -> str | None:
        if paused:
            return None
        hass = self.runtime.hass
        return await hass.async_add_executor_job(_upcoming, text, hass.config.time_zone)

    async def _load(self, *, create=True):
        data = await _store(self.runtime.hass, self.key).async_load()
        if data is not None:
            for task in data["tasks"]:
                self._load_task(task)
            state = data["state"]
            self._load_last_check(state)
            queued = set()
            for delivery in state.get("pending_reports") or ():
                queued.add(delivery["report"]["id"])
                if "general" not in delivery:
                    # Older releases charged general reports while they were queued.
                    day = delivery.get("day")
                    delivery["general"] = day is not None
                    saved = state.get("counts", {})
                    if day is not None and saved.get("day") == day:
                        saved["messages"] = max(0, saved["messages"] - 1)
            if queued:
                # Older notebooks recorded queued reports in history, too.
                if "reports" in state:
                    state["reports"] = [report for report in state["reports"] if report["id"] not in queued]
                for reminder in state.get("reminders", ()):
                    if reminder["kind"] == "check" and reminder.get("report_id") in queued:
                        reminder.pop("reason", None)
            if staged := state.pop("staged_reports", None):
                reports = state.setdefault("reports", [])
                retained = {report["id"] for report in reports} | queued
                for report in staged:
                    if report["id"] in retained:
                        continue
                    # Use generation time to place legacy claims without reordering deliveries.
                    at = datetime.fromisoformat(report["at"])
                    index = len(reports)
                    while index and datetime.fromisoformat(reports[index - 1]["at"]) > at:
                        index -= 1
                    reports.insert(index, {**report, "staged": True})
                    retained.add(report["id"])
            if "reports" in state:
                del state["reports"][:-REPORT_LIMIT]
            return data, False
        if not create:
            return None, False
        text = "every 30m"
        builtin = {
            "id": BUILTIN_TASK, "text": "Check the accounts", "schedule": text,
            "paused": False, "builtin": True, "completed": False,
            "next_run": await self._next_run(text, False),
        }
        return {"wishes": "", "tasks": [builtin], "state": {}, "history": []}, True

    @staticmethod
    def _load_last_check(state):
        last = state.get("last_check")
        if last is None:
            return
        valid = (
            isinstance(last, dict) and set(last) == {"at", "outcome"}
            and isinstance(last["at"], str)
            and isinstance(last["outcome"], str) and last["outcome"] in LAST_CHECK_OUTCOMES
        )
        if valid:
            try:
                valid = datetime.fromisoformat(last["at"]).utcoffset() is not None
            except ValueError:
                valid = False
        if not valid:
            state.pop("last_check", None)

    def _load_task(self, task):
        if "completed" not in task:
            # Older paused one-time tasks could have a null next run before execution.
            task["completed"] = (
                task["next_run"] is None and not task["paused"]
                and schedule.moment(task["schedule"], self.runtime.runner.zone) is not None
            )

    async def _save(self, data, caller=None, enabled_only=True, guard=None, *, settle_claim=False):
        async def persist():
            hass = self.runtime.hass
            self._check(caller, enabled_only, settle_claim=settle_claim)
            if guard:
                guard()
            await _store(hass, self.key).async_save(data)
            # Core logs write failures without raising. Check the committed copy.
            if await _store(hass, self.key).async_load() != data:
                raise Problem("unavailable")

        task = asyncio.create_task(persist())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Keep the lock until an in-flight atomic write finishes.
            await task
            raise

    async def async_read(
        self, *, caller: str | None = None, enabled_only: bool = True, create: bool = True,
    ) -> dict | None:
        """Read a detached snapshot, including the checks' private state."""
        async with self.lock:
            self._check(caller, enabled_only)
            data, new = await self._load(create=create)
            self._check(caller, enabled_only)
            if data is None:
                return None
            if new:
                await self._save(data, caller, enabled_only)
                self._check(caller, enabled_only)
            snapshot = {key: deepcopy(data[key]) for key in ("wishes", "tasks", "state")}
            history = data["history"]
            snapshot["change_id"] = history[-1]["change_id"] if history else None
            return snapshot

    async def async_clear_pending_reports(self):
        """Discard unsent reports from an existing notebook for this pairing."""
        async with self.lock:
            self._check(None, False, settle_claim=True)
            data, _ = await self._load(create=False)
            if data is not None and "pending_reports" in data["state"]:
                data["state"].pop("pending_reports")
                await self._save(data, enabled_only=False, settle_claim=True)

    async def async_latest_change_id(self, *, caller: str, enabled_only: bool = True) -> str | None:
        """Read the ID of the latest undoable edit without creating a notebook."""
        async with self.lock:
            self._check(caller, enabled_only)
            data, _ = await self._load()
            self._check(caller, enabled_only)
            history = data["history"]
            return history[-1]["change_id"] if history else None

    async def async_edit(
        self, operation: str | None = None, *, caller: str | None = None, enabled_only: bool = True,
        change_id: str | None = None, notify: bool = True, feedback_id: str | None = None,
        edit_id: str | None = None, expected_audience: str | None = None, guard=None, **fields,
    ) -> dict:
        """Commit a notebook edit and return a record for notification or undo."""
        async with self.lock:
            self._check(caller, enabled_only)
            data, new = await self._load()
            self._check(caller, enabled_only)
            history = data["history"]
            previous = {key: deepcopy(data[key]) for key in ("wishes", "tasks")}
            draft = self._take_edit_draft(data["state"], edit_id) if edit_id is not None else None
            feedback = (
                self._take_feedback(data["state"], feedback_id)
                if operation == "set_wishes" and feedback_id is not None else None
            )
            try:
                if draft is not None:
                    operation, fields, change_id = draft["operation"], draft["fields"], draft["change_id"]
                    if _edit_target(data, operation, fields) != draft["target"]:
                        raise Problem("watch_edit_changed")
                if operation == "undo":
                    self._undo(data, change_id, expected_audience)
                    details = {}
                else:
                    if feedback is not None:
                        fields["wishes"] = append_wish(data["wishes"], feedback["rule"])
                    details = await self._edit(data, operation, fields)
            except Problem:
                if draft is not None or feedback is not None:
                    await self._save(data, caller, enabled_only, guard=guard)
                raise
            self._check(caller, enabled_only)
            result = {"operation": operation, "change_id": None, **details}
            if operation != "undo":
                if all(data[key] == value for key, value in previous.items()):
                    if new or draft is not None:
                        await self._save(data, caller, enabled_only, guard=guard)
                        self._check(caller, enabled_only)
                    return result
                result["change_id"] = uuid4().hex
                history.append({
                    "change_id": result["change_id"], "before": previous,
                    "audience": self.runtime.runner.audience(self.owner),
                })
                del history[:-_HISTORY]
            state = data["state"]
            _clear_follow_ups(state, previous["tasks"], data["tasks"])
            if isinstance(failures := state.get("failures"), dict):
                for task_id in failures.keys() - {task["id"] for task in data["tasks"]}:
                    del failures[task_id]
                if not failures:
                    state.pop("failures")
            if notify:
                notice = self.runtime.runner.chat.edit_notice(self.owner, result, previous, data)
                notices = state.setdefault("pending_notices", [])
                notices.append(notice)
                if len(notices) > _HISTORY:
                    retained = {edit["change_id"] for edit in history}
                    oldest = next(index for index, item in enumerate(notices) if item["change_id"] not in retained)
                    del notices[oldest]
            await self._save(data, caller, enabled_only, guard=guard)
            self._check(caller, enabled_only)
        if notify:
            await self.runtime.runner.chat.flush_notices(self.owner)
        return deepcopy(result)

    def _undo(self, data, change_id=None, expected_audience=None):
        history = data["history"]
        if (
            not history or change_id is not None and change_id != history[-1]["change_id"]
            or expected_audience is not None and expected_audience != history[-1].get("audience")
        ):
            raise Problem("watch_no_undo")
        before = history[-1]["before"]

        def run_key(task):
            spec = task["schedule"]
            once = schedule.moment(spec, self.runtime.runner.zone) is not None
            return task["id"], spec, None if once else task["paused"]

        current_runs = {run_key(task): task for task in data["tasks"]}
        for task in before["tasks"]:
            self._load_task(task)
            if not task["completed"] and (current := current_runs.get(run_key(task))) is not None:
                task.update(next_run=current["next_run"], completed=current["completed"])
        history.pop()
        data.update(before)

    async def async_draft_edit(self, operation, *, caller, guard, **fields):
        """Validate and save a proposal without changing wishes, tasks or history."""
        async with self.lock:
            self._check(caller, True)
            data, _ = await self._load()
            self._check(caller, True)
            guard()
            change_id = None
            task = None
            proposed = deepcopy({key: data[key] for key in ("wishes", "tasks")})
            if operation == "undo":
                proposed["history"] = deepcopy(data["history"][-1:])
                self._undo(proposed)
                change_id = data["history"][-1]["change_id"]
            else:
                task = (await self._edit(proposed, operation, fields)).get("task")
                if operation in ("add", "change") and "schedule" in fields:
                    fields["schedule"] = task["schedule"]
            text = self.runtime.runner.chat.edit_preview(operation, data, proposed, task)
            key = uuid4().hex
            now = datetime.now(UTC)
            audience = self.runtime.runner.audience(self.owner)
            drafts = [
                draft for draft in data["state"].get("edit_drafts", ())
                if draft["audience"] == audience and datetime.fromisoformat(draft["expires"]) > now
            ]
            drafts.append({
                "id": key, "operation": operation, "fields": fields, "audience": audience,
                "expires": (now + _EDIT_DRAFT_AGE).isoformat(), "change_id": change_id,
                "target": _edit_target(data, operation, fields),
            })
            data["state"]["edit_drafts"] = drafts[-_EDIT_DRAFT_LIMIT:]
            await self._save(data, caller, guard=guard)
            return key, text

    def _take_edit_draft(self, state, key):
        drafts = state.get("edit_drafts", [])
        draft = next((item for item in drafts if item["id"] == key), None)
        if (
            draft is None or draft["audience"] != self.runtime.runner.audience(self.owner)
            or datetime.fromisoformat(draft["expires"]) <= datetime.now(UTC)
        ):
            raise Problem("stale")
        drafts.remove(draft)
        if not drafts:
            state.pop("edit_drafts")
        return draft

    async def async_cancel_edit(self, key, *, guard):
        def cancel(state, _tasks):
            self._take_edit_draft(state, key)
            return {}

        await self.async_update_checks(cancel, guard=guard)

    def _take_feedback(self, state, key):
        drafts = state.get("feedback_drafts", [])
        draft = next((item for item in drafts if item["id"] == key), None)
        if draft is None or self.runtime.runner.report_for(self.owner, state, draft["report_id"]) is None:
            raise Problem("stale")
        drafts.remove(draft)
        if not drafts:
            state.pop("feedback_drafts")
        return draft

    async def async_cancel_feedback(self, key, *, guard):
        def cancel(state, _tasks):
            self._take_feedback(state, key)
            return {}

        await self.async_update_checks(cancel, guard=guard)

    async def _edit(self, data, operation, fields):
        if operation == "set_wishes":
            data["wishes"] = checked_text("wishes", fields.get("wishes"))
            return {}
        tasks = data["tasks"]
        if operation == "add":
            if len(tasks) >= MAX_TASKS:
                raise Problem("watch_task_limit")
            task = {"id": uuid4().hex, "builtin": False}
        else:
            task = next((task for task in tasks if task["id"] == fields.get("task")), None)
            if task is None:
                raise Problem("watch_task_missing")
        if operation == "remove":
            if task["builtin"]:
                raise Problem("watch_builtin_task")
            tasks.remove(task)
            return {"task": task}
        if operation not in ("add", "change"):
            raise Problem("invalid_arguments")

        text = (
            checked_text("text", fields.get("text"))
            if operation == "add" or "text" in fields else task["text"]
        )
        if task["builtin"] and text != task["text"]:
            raise Problem("watch_builtin_task")
        spec = task.get("schedule")
        if "schedule" in fields:
            spec = await self.runtime.hass.async_add_executor_job(schedule.parse, fields["schedule"])
        paused = fields.get("paused", task.get("paused", False))
        if spec is None or type(paused) is not bool:
            raise Problem("invalid_arguments")
        once = schedule.moment(spec, self.runtime.runner.zone) is not None
        schedule_changed = spec != task.get("schedule")
        completed = task.get("completed", False) and not schedule_changed
        if (
            schedule_changed
            or once and not completed and task["paused"] and not paused and task["next_run"] is None
            or not once and paused != task["paused"]
        ):
            task["next_run"] = await self._next_run(spec, paused and not once)
        task.update(text=text, schedule=spec, paused=paused, completed=completed)
        if operation == "add":
            tasks.append(task)
        return {"task": task}

    async def async_update_checks(self, update, *, guard=None, enabled_only=True, settle_claim=False):
        """Update check state and next runs together without recording a notebook edit.

        The synchronous callback receives the state and current task snapshots. It
        returns a mapping of task IDs to their new UTC datetimes or None. It may
        leave a task's schedule progress untouched by omitting its ID.
        Clearing a one-time task's next run records its completion.
        Internal report claim bookkeeping may use the saved pairing while
        the old runtime is draining.
        """
        caller = None if settle_claim else self.owner
        async with self.lock:
            self._check(caller, enabled_only, settle_claim=settle_claim)
            data, _ = await self._load(create=not settle_claim)
            self._check(caller, enabled_only, settle_claim=settle_claim)
            if data is None:
                return
            if guard:
                guard()
            runs = update(data["state"], deepcopy(data["tasks"]))
            for task in data["tasks"]:
                if task["id"] in runs:
                    run = runs[task["id"]]
                    if run is not None and run.utcoffset() != timedelta(0):
                        raise ValueError("Check progress requires UTC timestamps")
                    task["next_run"] = run.isoformat() if run is not None else None
                    if run is None and schedule.moment(task["schedule"], self.runtime.runner.zone) is not None:
                        task["completed"] = True
            await self._save(data, caller, enabled_only, guard=guard, settle_claim=settle_claim)


class WatchRuntime:
    """Share notebooks while the service is using this saved options snapshot."""

    def __init__(self, hass, entry) -> None:
        from .watch_runner import WatchRunner

        self.hass, self.entry = hass, entry
        self.options, self.settings = entry.options, entry.runtime_data
        self.users = {}
        self.books: dict[str, Notebook] = {}
        self._pending_report_cleanup: set[tuple[str, str]] = hass.data.setdefault(_CLEANUP_KEY, set())
        self.closed = False
        self.unsubscribe = None
        self.runner = WatchRunner(self)

    def _active(self, user: str) -> bool:
        account = self.users.get(user)
        return bool(account and account.is_active and not account.system_generated)

    def paired(self, owner: str, *, settle_claim=False) -> bool:
        binding = self.settings.telegram_for(owner)
        if (
            binding is None or not self._active(owner) or self.entry.runtime_data is not self.settings
            or accounts.service_entry(self.hass) is not self.entry
        ):
            return False
        if not settle_claim:
            return (
                not self.closed and not getattr(self.hass, "is_stopping", False)
                and self.entry.options is self.options
            )
        if self.entry.options is self.options:
            return True
        current = Settings.from_options(self.entry.options)
        fresh = current.telegram_for(owner)
        return (
            fresh is not None and current.telegram_bot.bot_id == self.settings.telegram_bot.bot_id
            and (fresh.chat_id, fresh.nonce) == (binding.chat_id, binding.nonce)
        )

    def owner_for(self, user: str | None, *, enabled_only: bool = True) -> str | None:
        owner = self.settings.watch_owner_for(user, enabled_only=enabled_only)
        if owner is not None and self._active(user) and self.paired(owner):
            return owner
        return None

    def watch_config(self, owner: str):
        """Use saved options even while the previous runtime drains a report claim."""
        settings = self.settings if self.entry.options is self.options else Settings.from_options(self.entry.options)
        return settings.watch_for(owner)

    def notebook(self, owner: str, *, settle_claim=False) -> Notebook:
        if not self.paired(owner, settle_claim=settle_claim):
            raise Problem("no_access")
        if owner not in self.books:
            self.books[owner] = Notebook(self, owner)
        return self.books[owner]

    def needs_report_cleanup(self, owner: str) -> bool:
        return (self.entry.entry_id, owner) in self._pending_report_cleanup

    async def async_clear_pending_reports(self, owner: str) -> bool:
        """Block old reports across reloads until cleanup is confirmed."""
        if not self.paired(owner, settle_claim=True):
            return False
        key = (self.entry.entry_id, owner)
        self._pending_report_cleanup.add(key)
        try:
            await self.notebook(owner, settle_claim=True).async_clear_pending_reports()
        except (Problem, OSError):
            _LOGGER.warning("Secretary could not clear pending Watch reports")
            return False
        self._pending_report_cleanup.discard(key)
        return True

    async def async_notebook_for(self, caller: str | None, *, enabled_only: bool = True) -> Notebook:
        owner = self.owner_for(caller, enabled_only=enabled_only)
        if owner is None:
            raise Problem("no_access")
        await accounts.active_user(self.hass, caller)
        if caller != owner:
            await accounts.active_user(self.hass, owner)
        if owner != self.owner_for(caller, enabled_only=enabled_only):
            raise Problem("no_access")
        return self.notebook(owner)

    async def user_removed(self, event):
        user = event.data.get("user_id")
        if (
            self.closed or not isinstance(user, str) or user not in self.users
            or await self.hass.auth.async_get_user(user) is not None
        ):
            return
        self.users.pop(user, None)
        if self.closed or self.settings.telegram_for(user) is None:
            return
        # Drain edits already in progress before deleting the owner's files.
        book = self.books.get(user) or Notebook(self, user)
        async with book.lock:
            await self._cleanup(lambda entry, owner: (entry, owner) == (self.entry.entry_id, digest(user)))

    async def _cleanup(self, matches):
        try:
            await _remove_matching(self.hass, matches)
        except (OSError, Problem):
            _LOGGER.warning("Secretary could not remove all detached watch notebooks")


def get_runtime(hass) -> WatchRuntime | None:
    return hass.data.get(DATA_WATCH)


async def async_start(hass, entry) -> None:
    runtime = WatchRuntime(hass, entry)
    hass.data[DATA_WATCH] = runtime
    if (auth := getattr(hass, "auth", None)) is not None and hasattr(auth, "async_get_users"):
        runtime.users = {user.id: user for user in await auth.async_get_users()}
    if (bus := getattr(hass, "bus", None)) is not None:
        from homeassistant.auth import EVENT_USER_REMOVED

        runtime.unsubscribe = bus.async_listen(EVENT_USER_REMOVED, runtime.user_removed)
    active = {entry.entry_id, *(
        other.entry_id for other in hass.config_entries.async_entries(DOMAIN)
        if getattr(other, "unique_id", None) == DOMAIN
    )}
    owners = {
        digest(owner) for owner in runtime.settings.telegram_channels
        if owner in runtime.users and runtime.settings.telegram_for(owner) is not None
    }
    await runtime._cleanup(lambda key, owner: key not in active or (
        key == entry.entry_id and entry.options is runtime.options and owner not in owners
    ))
    for owner in runtime.settings.telegram_channels:
        config = runtime.settings.watch_for(owner)
        if config is None or not config.enabled or runtime.needs_report_cleanup(owner):
            await runtime.async_clear_pending_reports(owner)
    if runtime.settings.watch and hasattr(hass, "loop"):
        runtime.runner.start()


async def async_stop(hass) -> None:
    if (runtime := hass.data.pop(DATA_WATCH, None)) is None:
        return
    runtime.closed = True
    if runtime.unsubscribe:
        runtime.unsubscribe()
    await runtime.runner.stop()
    for book in runtime.books.values():
        async with book.lock:
            pass


async def async_remove(hass, entry_id: str) -> None:
    hass.data.get(DATA_WATCH_SETTLEMENTS, {}).pop(entry_id, None)
    if cleanup := hass.data.get(_CLEANUP_KEY):
        cleanup.difference_update(key for key in tuple(cleanup) if key[0] == entry_id)
    await _remove_matching(hass, lambda entry, owner: entry == entry_id)
