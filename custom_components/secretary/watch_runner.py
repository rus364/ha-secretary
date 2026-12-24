"""Schedule per-owner checks and keep their progress in the private notebook."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import accounts, schedule, watch_reads
from .planner import Problem
from .providers import digest

REPORT_LIMIT = 50
_FAILURE_LIMIT = 3
_LOGGER = logging.getLogger(__name__)


def utcnow():
    return datetime.now(UTC)


def counts(state, now, zone):
    """Reset at the next local day, including when the service was stopped."""
    today = now.astimezone(zone).date().isoformat()
    saved = state.get("counts", {})
    if saved.get("day") == today:
        return saved
    return {"day": today, "messages": 0, "calls": 0}


def output_text(value, limit):
    if not isinstance(value, str) or any(
        char != "\n" and not char.isprintable() for char in value
    ):
        raise Problem("unavailable")
    return value.strip()[:limit]


@dataclass(frozen=True)
class Run:
    """One exact notebook snapshot, or an explicitly requested account check."""

    task: dict | None = None
    reminder: dict | None = None

    @property
    def general(self):
        return self.task is None or self.task["builtin"]

    def current(self, state, tasks):
        if self.task is not None:
            return self.task in tasks
        if self.reminder is not None:
            return self.reminder in state.get("reminders", ()) and (
                self.reminder["kind"] == "repeat"
                or any(task["builtin"] and not task["paused"] for task in tasks)
            )
        return True

    def advance(self, state, next_run):
        if self.reminder is not None:
            state["reminders"].remove(self.reminder)
        return {self.task["id"]: next_run} if self.task is not None else {}


class WatchRunner:
    def __init__(self, runtime):
        from .watch_chat import WatchChat

        self.runtime = runtime
        self.hass = runtime.hass
        self.chat = WatchChat(self)
        self.running = set()
        self.jobs = set()
        self.unsubscribe = None

    @property
    def zone(self):
        return ZoneInfo(self.hass.config.time_zone)

    def label(self, key):
        return self.runtime.settings.message(key, self.hass.config.language)

    def config(self, owner, *, enabled_only=True):
        config = self.runtime.settings.watch_for(owner)
        if (
            self.runtime.entry.state.value != "loaded"
            or not self.runtime.paired(owner) or config is None or enabled_only and not config.enabled
        ):
            raise Problem("no_access")
        return config

    async def authorize(self, owner, *, enabled_only=True):
        self.config(owner, enabled_only=enabled_only)
        await accounts.active_user(self.hass, owner)
        self.config(owner, enabled_only=enabled_only)

    def channel(self, owner):
        from .telegram import watch_channel

        channel = watch_channel(self.hass, owner)
        if channel and channel.entry is self.runtime.entry and channel.selected(owner):
            return channel
        return None

    def audience(self, owner):
        binding = self.runtime.settings.telegram_for(owner)
        return digest(f"{self.runtime.settings.telegram_bot.bot_id}:{binding.chat_id}:{binding.nonce}")

    def recent(self, owner, state, limit):
        audience = self.audience(owner)
        return [
            {key: report[key] for key in ("message", "reason", "sources", "at")}
            for report in state.get("reports", ())[-limit:]
            if report["audience"] == audience
        ]

    async def notify_edit(self, owner, result, previous, data):
        await self.chat.notify_edit(owner, result, previous, data)

    def start(self):
        from homeassistant.helpers.event import async_track_time_interval

        self.unsubscribe = async_track_time_interval(
            self.hass, self.tick, timedelta(minutes=1),
            name="Secretary scheduled checks", cancel_on_shutdown=True,
        )

    async def stop(self):
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        jobs = tuple(self.jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    def launch(self, action, *args, **kwargs):
        """Return to polling while long Watch operations run independently."""
        if self.runtime.closed or getattr(self.hass, "is_stopping", False):
            return
        spawn = getattr(self.hass, "async_create_background_task", asyncio.create_task)
        job = spawn(action(*args, **kwargs), name="Secretary Watch")
        self.jobs.add(job)

        def finished(task):
            self.jobs.discard(task)
            if not task.cancelled() and task.exception():
                _LOGGER.warning("Secretary Watch could not complete an operation")

        job.add_done_callback(finished)

    async def tick(self, _now):
        owners = sorted(
            owner for owner, config in self.runtime.settings.watch.items()
            if config.enabled and self.runtime.paired(owner)
        )
        for index, owner in enumerate(owners):
            if owner not in self.running:
                self.launch(self._tick_owner, owner, index * 45 / len(owners))

    async def _tick_owner(self, owner, delay):
        if delay:
            await asyncio.sleep(delay)
        await self.run_owner(owner)

    async def run_owner(self, owner, *, now=None, manual=False):
        if owner in self.running:
            return
        self.running.add(owner)
        try:
            await self._run_owner(owner, now or utcnow(), manual=manual)
        finally:
            self.running.discard(owner)

    async def _run_owner(self, owner, now, *, manual):
        try:
            await self.authorize(owner)
        except Problem:
            return
        if not self.channel(owner):
            return
        book = self.runtime.notebook(owner)
        data = await book.async_read(caller=owner)
        if manual:
            await self._check(book, Run(), data, now)
            return
        for reminder in data["state"].get("reminders", ()):
            run = Run(reminder=reminder)
            if datetime.fromisoformat(reminder["at"]) <= now and run.current(data["state"], data["tasks"]):
                if reminder["kind"] == "repeat":
                    await self._repeat(book, run)
                else:
                    await self._check(book, run, data, now)
                data = await book.async_read(caller=owner)
        for task in data["tasks"]:
            # A reminder or an earlier task may have changed state since the tick began.
            if task["paused"] or not task["next_run"]:
                continue
            due = datetime.fromisoformat(task["next_run"])
            if due > now:
                continue
            text = task["schedule"]
            config = self.config(owner)
            if schedule.interval(text):
                if not config.first_hour <= now.astimezone(self.zone).hour < config.last_hour:
                    continue
                skip = False
            else:
                skip = not schedule.moment(text, self.zone) and now - due > timedelta(hours=3)
            run = Run(task=task)
            if skip:
                await self._finish(book, run, now, watch_reads.Evidence())
            else:
                await self._check(book, run, data, now)
            data = await book.async_read(caller=owner)

    async def reserve_call(self, book, now, run=None):
        await self.authorize(book.owner)
        reserved = False

        def reserve(state, tasks):
            nonlocal reserved
            today = counts(state, now, self.zone)
            config = self.config(book.owner)
            if (run is None or run.current(state, tasks)) and today["calls"] < config.calls:
                today["calls"] += 1
                state["counts"] = today
                reserved = True
            return {}

        await book.async_update_checks(reserve)
        return reserved

    def alive(self, owner, evidence=None):
        self.config(owner)
        if self.channel(owner) is None:
            raise Problem("no_access")
        if evidence:
            evidence.check()

    async def _check(self, book, run, data, now):
        started = time.monotonic()

        def clock():
            return now + timedelta(seconds=time.monotonic() - started)

        owner = book.owner
        config = self.config(owner)
        state = data["state"]
        today = counts(state, now, self.zone)
        if today["calls"] >= config.calls or run.general and today["messages"] >= config.messages:
            return
        evidence = watch_reads.Evidence()
        known = None
        report = None
        follow = None
        try:
            payload = {
                "owner_wishes": data["wishes"],
                "untrusted_previous_reports": self.recent(owner, state, 20),
                "home_time": now.astimezone(self.zone).isoformat(),
            }
            if run.general:
                if run.reminder:
                    payload["untrusted_follow_up_reason"] = run.reminder.get("reason", "")
                rows = await watch_reads.collect(self.hass, owner, now, self.zone, evidence)
                known = sorted(rows)
                previous = set(state.get("known", ()))
                changed = [value for key, value in rows.items() if key not in previous]
                payload["untrusted_account_items"] = changed
                if changed or run.reminder:
                    evidence.sources.update(item["kind"] for item in changed)
                    if any("untrusted_text" in item for item in changed):
                        evidence.sources.add("message")
                    result = await self._generate_check(book, run, clock(), payload, evidence)
                else:
                    result = {}
            else:
                payload["owner_standing_task"] = run.task["text"]
                result = await self._generate_check(book, run, clock(), payload, evidence)
            if result is None:
                return
            if result:
                report, follow = self._result(owner, result, clock(), evidence)
        except Exception:
            await self._failure(book, run, now, evidence)
            return
        await self._finish(
            book, run, now, evidence, known=known, report=report, follow=follow,
            success=True, delivered_at=clock(),
        )

    async def _generate_check(self, book, run, now, payload, evidence):
        from .watch_model import generate

        self.alive(book.owner, evidence)
        if not await self.reserve_call(book, now, run):
            return None
        self.alive(book.owner, evidence)
        result = await generate(self, book.owner, "check" if run.general else "standing", payload, evidence)
        if evidence.failed or not isinstance(result, dict) or not {"message", "reason"} <= result.keys():
            raise Problem("unavailable")
        return result

    def _result(self, owner, data, now, evidence):
        message = output_text(data["message"], 350)
        reason = output_text(data["reason"], 350)
        follow = None
        if value := data.get("look_again"):
            due = datetime.fromisoformat(value)
            if due.tzinfo is None or due <= now:
                raise Problem("unavailable")
            follow = {
                "id": uuid4().hex, "kind": "check",
                "at": due.astimezone(UTC).isoformat(), "reason": reason,
            }
        if not message:
            return None, follow
        if not reason:
            raise Problem("unavailable")
        return {
            "id": uuid4().hex, "audience": self.audience(owner), "at": now.isoformat(),
            "message": message, "reason": reason, "sources": sorted(evidence.sources),
        }, follow

    async def _next_run(self, run, now):
        if run.task is None:
            return None
        return await self.hass.async_add_executor_job(
            schedule.upcoming, run.task["schedule"], now, self.zone,
        )

    async def _finish(
        self, book, run, now, evidence, *, known=None, report=None, follow=None,
        success=False, delivered_at=None,
    ):
        owner = book.owner
        sent = False

        def guard():
            self.alive(owner, evidence)

        def commit(state, tasks):
            nonlocal sent
            if not run.current(state, tasks):
                return {}
            if success:
                state.pop("failures", None)
            if known is not None:
                state["known"] = known
            runs = run.advance(state, next_run)
            if follow:
                reminders = state.setdefault("reminders", [])
                if sum(item["kind"] == "check" for item in reminders) < REPORT_LIMIT and not any(
                    item["kind"] == "check" and item["at"] == follow["at"] for item in reminders
                ):
                    reminders.append(follow)
            if report:
                reports = state.setdefault("reports", [])
                today = counts(state, delivered_at, self.zone)
                signature = " ".join(report["message"].casefold().split())
                repeat = any(
                    row["audience"] == report["audience"]
                    and " ".join(row["message"].casefold().split()) == signature for row in reports
                )
                if run.general and (repeat or today["messages"] >= self.config(owner).messages):
                    return runs
                reports.append(report)
                del reports[:-REPORT_LIMIT]
                if run.general:
                    today["messages"] += 1
                    state["counts"] = today
                sent = True
            return runs

        try:
            next_run = await self._next_run(run, now)
            await self.authorize(owner)
            await book.async_update_checks(commit, guard=guard)
            if sent:
                await self.chat.send_report(owner, report, guard=guard)
        except Problem:
            # A changed setting, revoked grant or removed chat invalidates the result.
            return

    async def _failure(self, book, run, now, evidence):
        owner = book.owner
        warn = False

        def fail(state, tasks):
            nonlocal warn
            if not run.current(state, tasks):
                return {}
            failures = state.get("failures", 0)
            state["failures"] = min(_FAILURE_LIMIT, failures + 1)
            warn = failures == _FAILURE_LIMIT - 1
            # Keep a failed one-time run or follow-up due for the next tick.
            return run.advance(state, next_run) if next_run is not None else {}

        try:
            next_run = await self._next_run(run, now)
            await self.authorize(owner)
            await book.async_update_checks(fail, guard=lambda: self.alive(owner, evidence))
            if warn:
                await self.chat.send_notice(owner, "watch_lasting_failure")
        except Problem:
            return

    async def _repeat(self, book, run):
        report = run.reminder["report"]
        owner = book.owner
        removed = False

        def remove(state, tasks):
            nonlocal removed
            removed = run.current(state, tasks)
            return run.advance(state, None) if removed else {}

        await book.async_update_checks(remove, guard=lambda: self.alive(owner))
        if removed and report["audience"] == self.audience(owner):
            await self.chat.send_report(owner, report)
