"""Schedule per-owner checks and keep their progress in the private notebook."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import accounts, schedule, watch_reads
from .planner import Problem
from .providers import digest
from .telegram_bot_api import MessageRejected
from .watch import (
    BUILTIN_TASK, DATA_WATCH_SETTLEMENTS, LAST_CHECK_OUTCOMES, OUTCOME_CALL_LIMIT,
    OUTCOME_FAILED, OUTCOME_MESSAGE_LIMIT, OUTCOME_NOTHING_NEW, OUTCOME_NOTHING_TO_REPORT,
    OUTCOME_NOT_RUN, OUTCOME_REPORT_QUEUED, OUTCOME_REPORT_SENT, REPORT_LIMIT,
)

_PENDING_REPORT_LIMIT = 20
_FAILURE_LIMIT = 3
RESERVED = "reserved"
_CRON_LATENESS = timedelta(hours=3)
_LOGGER = logging.getLogger(__name__)


class OutsideActiveHours(Exception):
    """A scheduled report reached the send boundary outside active hours."""


def utcnow():
    return datetime.now(UTC)


def counts(state, now, zone):
    """Reset at the next local day, including when the service was stopped."""
    today = now.astimezone(zone).date().isoformat()
    saved = state.get("counts", {})
    if saved.get("day") == today:
        return saved
    return {"day": today, "messages": 0, "calls": 0}


def _general_delivery(delivery):
    return delivery.get("general", delivery.get("day") is not None)


def output_text(value, limit):
    if not isinstance(value, str) or any(
        char != "\n" and not char.isprintable() for char in value
    ):
        raise Problem("unavailable")
    text = value.strip()
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    end = limit - 1
    if not text[end].isspace():
        while end and not text[end - 1].isspace():
            end -= 1
    return text[:end or limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class Run:
    """One exact notebook snapshot, or an explicitly requested account check."""

    task: dict | None = None
    reminder: dict | None = None

    @property
    def task_id(self):
        return self.task["id"] if self.task is not None else BUILTIN_TASK

    @property
    def general(self):
        return self.task_id == BUILTIN_TASK

    @property
    def respect_hours(self):
        return self.task is not None and (
            self.general or schedule.interval(self.task["schedule"]) is not None
            or self.reminder is not None and self.reminder.get("respect_hours", True)
        )

    def current(self, state, tasks):
        if self.reminder is not None:
            return self.reminder in state.get("reminders", ()) and (
                self.reminder["kind"] == "repeat" or self.task is not None and self.task in tasks
            )
        return self.task is None or self.task in tasks

    def present(self, tasks):
        """Keep a task association after its next run has advanced."""
        return self.task is None or any(item["id"] == self.task["id"] for item in tasks)

    def advance(self, state, next_run):
        if self.reminder is not None:
            state["reminders"].remove(self.reminder)
            return {}
        return {self.task["id"]: next_run} if self.task is not None else {}


class WatchRunner:
    def __init__(self, runtime):
        from .watch_chat import WatchChat

        self.runtime = runtime
        self.hass = runtime.hass
        self.chat = WatchChat(self)
        self.running = set()
        self.pending_manual = set()
        self.jobs = set()
        self._settlements = self.hass.data.setdefault(DATA_WATCH_SETTLEMENTS, {}).setdefault(
            runtime.entry.entry_id, {},
        )
        self.unsubscribe = None

    @property
    def zone(self):
        return ZoneInfo(self.hass.config.time_zone)

    @staticmethod
    def _now():
        return utcnow()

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

    def report_for(self, owner, state, key):
        audience = self.audience(owner)
        return next((
            report for report in state.get("reports", ())
            if report["id"] == key and report["audience"] == audience
        ), None)

    def recent(self, owner, state, limit):
        audience = self.audience(owner)
        recent = [
            {key: report[key] for key in ("message", "reason", "sources", "at")}
            for report in state.get("reports", ())
            if report["audience"] == audience and not report.get("staged")
        ]
        return recent[-limit:]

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
        for owner in tuple(self._settlements):
            try:
                # Use the saved pairing while the old runtime is closed for delivery.
                book = self.runtime.notebook(owner, settle_claim=True)
            except Problem:
                self._settlements.pop(owner, None)
            else:
                await self._flush_settlements(book)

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
            owner for owner in self.runtime.settings.watch if self.runtime.paired(owner)
        )
        for index, owner in enumerate(owners):
            if owner not in self.running:
                self.launch(self._tick_owner, owner, index * 45 / len(owners))

    async def _tick_owner(self, owner, delay):
        if delay:
            await asyncio.sleep(delay)
        await self.run_owner(owner)

    async def run_owner(self, owner, *, now=None, manual=False):
        """Run what is due. A requested check always ends with one answer."""
        if owner in self.running:
            if manual:
                self.pending_manual.add(owner)
            return None
        self.running.add(owner)
        clock = self._now if now is None else lambda: now
        try:
            outcome = await self._run_owner(owner, clock, manual=manual)
            if outcome is None and not manual and owner in self.pending_manual:
                # Only other tasks ran, so the owner's press still needs its own check.
                outcome = await self._run_owner(owner, clock, manual=True)
        except Exception as err:
            if not manual and owner not in self.pending_manual:
                raise
            _LOGGER.warning("Requested Watch check failed (%s)", type(err).__name__)
            outcome = OUTCOME_FAILED
        finally:
            self.running.discard(owner)
            answer = manual or owner in self.pending_manual
            self.pending_manual.discard(owner)
        if answer and outcome != OUTCOME_REPORT_SENT:
            await self._answer_manual(owner, outcome)
        return outcome

    async def _answer_manual(self, owner, outcome):
        next_run = await self._builtin_next_run(owner) if outcome == OUTCOME_FAILED else None
        await self.chat.send_check_outcome(owner, outcome, next_run=next_run)

    async def _builtin_next_run(self, owner):
        try:
            data = await self.runtime.notebook(owner).async_read(caller=owner, create=False)
        except (Problem, OSError):
            return None
        if data is None:
            return None
        task = next((item for item in data["tasks"] if item["id"] == BUILTIN_TASK), None)
        if task is None or task["paused"] or not task["next_run"]:
            return None
        try:
            return datetime.fromisoformat(task["next_run"])
        except ValueError:
            return None

    async def _run_owner(self, owner, clock, *, manual):
        general_outcome = None

        def note(run, outcome):
            nonlocal general_outcome
            if run.general and outcome not in (None, OUTCOME_NOT_RUN):
                if outcome == OUTCOME_REPORT_SENT or general_outcome != OUTCOME_REPORT_SENT:
                    general_outcome = outcome

        config = self.runtime.watch_config(owner)
        if config is None or not config.enabled:
            if self._settlements.get(owner) and self.runtime.paired(owner, settle_claim=True):
                await self._flush_settlements(self.runtime.notebook(owner, settle_claim=True))
            await self.runtime.async_clear_pending_reports(owner)
            await self.chat.flush_notices(owner)
            return None
        try:
            await self.authorize(owner)
        except Problem:
            return None
        if not self.channel(owner):
            return None
        book = self.runtime.notebook(owner)
        if not await self._flush_settlements(book):
            return None
        if self.runtime.needs_report_cleanup(owner) and not await self.runtime.async_clear_pending_reports(owner):
            return None
        data = await book.async_read(caller=owner)
        if data["state"].get("pending_notices"):
            await self.chat.flush_notices(owner)
            data = await book.async_read(caller=owner)
        if manual:
            return await self._check(book, Run(), data, clock)
        if pending := data["state"].get("pending_reports"):
            await self._retry_reports(book, pending, clock)
            if self._settlements.get(owner):
                return general_outcome
            data = await book.async_read(caller=owner)
        for reminder in data["state"].get("reminders", ()):
            now = clock()
            if datetime.fromisoformat(reminder["at"]) > now or reminder not in data["state"].get("reminders", ()):
                continue
            if reminder["kind"] == "repeat":
                await self._repeat(book, Run(reminder=reminder))
            else:
                # Older follow-ups always ran as general checks.
                task_id = reminder.get("task_id", BUILTIN_TASK)
                task = next((item for item in data["tasks"] if item["id"] == task_id), None)
                if task is None or task["paused"]:
                    await self._drop_follow_up(book, reminder, task_id)
                else:
                    run = Run(task=task, reminder=reminder)
                    if run.respect_hours and not self._active_hours(owner, now):
                        continue
                    note(run, await self._check(book, run, data, clock))
            if self._settlements.get(owner):
                return general_outcome
            data = await book.async_read(caller=owner)
        for task_id in [task["id"] for task in data["tasks"]]:
            task = next((item for item in data["tasks"] if item["id"] == task_id), None)
            if task is None or task["paused"] or not task["next_run"]:
                continue
            now = clock()
            due = datetime.fromisoformat(task["next_run"])
            if due > now:
                continue
            run = Run(task=task)
            text = task["schedule"]
            cron = not schedule.interval(text) and not schedule.moment(text, self.zone)
            if run.general and cron:
                next_due = await self._eligible_cron(owner, run, due, now)
                if next_due != due:
                    def advance(state, tasks):
                        return run.advance(state, next_due) if run.current(state, tasks) else {}

                    try:
                        await book.async_update_checks(advance, guard=lambda: self.alive(owner))
                        data = await book.async_read(caller=owner)
                    except Problem:
                        return general_outcome
                    if next_due is None or next_due > now:
                        continue
                    task = {**task, "next_run": next_due.isoformat()}
                    if task not in data["tasks"]:
                        continue
                    run, due = Run(task=task), next_due
                now = clock()
            if run.respect_hours and not self._active_hours(owner, now):
                continue
            if cron and now - due > _CRON_LATENESS:
                note(run, await self._finish(
                    book, run, clock, watch_reads.Evidence(), outcome=OUTCOME_NOT_RUN,
                ))
            else:
                note(run, await self._check(book, run, data, clock))
            if self._settlements.get(owner):
                return general_outcome
            data = await book.async_read(caller=owner)
        # A successful check on this tick clears its pending warning.
        failures = data["state"].get("failures")
        if isinstance(failures, dict) and failures.get(BUILTIN_TASK, {}).get("pending_warning"):
            await self._flush_warning(book, clock)
        return general_outcome

    async def _eligible_cron(self, owner, run, due, now):
        earliest = now - _CRON_LATENESS
        if due < earliest:
            # Skip long downtime in one jump, including an occurrence at the cutoff.
            due = await self._next_run(run, max(due, earliest - timedelta(microseconds=1)))
        while due is not None and due <= now and not self._active_hours(owner, due):
            due = await self._next_run(run, due)
        return due

    def _active_hours(self, owner, now):
        config = self.config(owner)
        return config.first_hour <= now.astimezone(self.zone).hour < config.last_hour

    async def _drop_follow_up(self, book, reminder, task_id):
        def drop(state, tasks):
            reminders = state.get("reminders", [])
            if reminder in reminders and not any(task["id"] == task_id and not task["paused"] for task in tasks):
                reminders.remove(reminder)
            return {}

        await book.async_update_checks(drop, guard=lambda: self.alive(book.owner))

    async def reserve_call(self, book, run=None, *, clock=None):
        clock = clock or self._now
        await self.authorize(book.owner)
        status = OUTCOME_NOT_RUN

        def reserve(state, tasks):
            nonlocal status
            now = clock()
            if run is not None and not run.current(state, tasks):
                return {}
            if run is not None and run.respect_hours and not self._active_hours(book.owner, now):
                return {}
            today = counts(state, now, self.zone)
            config = self.config(book.owner)
            if today["calls"] < config.calls:
                today["calls"] += 1
                state["counts"] = today
                status = RESERVED
            else:
                status = OUTCOME_CALL_LIMIT
            return {}

        await book.async_update_checks(reserve)
        return status

    def alive(self, owner, evidence=None):
        self.config(owner)
        if self.channel(owner) is None:
            raise Problem("no_access")
        if evidence:
            evidence.check()

    def _general_limit_reached(self, owner, config, state, today):
        audience = self.audience(owner)
        queued = sum(
            _general_delivery(delivery) and delivery.get("day") == today["day"]
            and delivery.get("watch_nonce", "") == config.nonce
            and delivery["report"]["audience"] == audience
            for delivery in state.get("pending_reports", ())
        )
        return today["messages"] + queued >= config.messages

    async def _check(self, book, run, data, clock):
        now = clock()
        owner = book.owner
        try:
            config = self.config(owner)
        except Problem:
            return OUTCOME_NOT_RUN
        state = data["state"]
        zone = self.zone
        today = counts(state, now, zone)
        if today["calls"] >= config.calls:
            return OUTCOME_CALL_LIMIT
        if run.general and self._general_limit_reached(owner, config, state, today):
            return OUTCOME_MESSAGE_LIMIT
        evidence = watch_reads.Evidence()
        known = None
        report = None
        follow = None
        try:
            payload = {
                "owner_wishes": data["wishes"],
                "untrusted_previous_reports": self.recent(owner, state, 20),
                "home_time": now.astimezone(zone).isoformat(),
                "home_time_zone": zone.key,
            }
            if run.reminder:
                payload["untrusted_follow_up_reason"] = run.reminder.get("reason", "")
            if run.general:
                rows = await watch_reads.collect(self.hass, owner, now, zone, evidence)
                known = sorted(rows)
                previous = set(state.get("known", ()))
                changed = [value for key, value in rows.items() if key not in previous]
                payload["untrusted_account_items"] = changed
                if changed or run.reminder:
                    evidence.sources.update(item["kind"] for item in changed)
                    if any("untrusted_text" in item for item in changed):
                        evidence.sources.add("message")
                    result, status = await self._generate_check(book, run, clock, payload, evidence)
                    if status is not None:
                        return status
                    outcome = OUTCOME_NOTHING_TO_REPORT
                else:
                    result = {}
                    outcome = OUTCOME_NOTHING_NEW
            else:
                payload["owner_standing_task"] = run.task["text"]
                result, status = await self._generate_check(book, run, clock, payload, evidence)
                if status is not None:
                    return status
                outcome = OUTCOME_NOTHING_TO_REPORT
            if result:
                report, follow = self._result(owner, run, result, clock(), evidence)
                if report is not None:
                    outcome = OUTCOME_REPORT_QUEUED
        except Exception as err:
            _LOGGER.warning("Watch check failed (%s)", err if isinstance(err, Problem) else type(err).__name__)
            return await self._failure(book, run, clock, evidence)
        return await self._finish(
            book, run, clock, evidence, known=known, report=report, follow=follow,
            success=True, outcome=outcome,
        )

    async def _generate_check(self, book, run, clock, payload, evidence):
        from .watch_model import generate

        self.alive(book.owner, evidence)
        status = await self.reserve_call(book, run, clock=clock)
        if status != RESERVED:
            return None, status
        self.alive(book.owner, evidence)
        result = await generate(self, book.owner, "check" if run.general else "standing", payload, evidence)
        if evidence.failed or not isinstance(result, dict) or not {"message", "reason"} <= result.keys():
            raise Problem("unavailable")
        return result, None

    def _result(self, owner, run, data, now, evidence):
        message = output_text(data["message"], 1500)
        reason = output_text(data["reason"], 600)
        follow = None
        if value := data.get("look_again"):
            due = datetime.fromisoformat(value)
            if due.tzinfo is None or due <= now:
                raise Problem("unavailable")
            follow = {
                "id": uuid4().hex, "kind": "check", "task_id": run.task_id,
                "at": due.astimezone(UTC).isoformat(), "reason": reason,
                "respect_hours": run.general or schedule.interval(run.task["schedule"]) is not None,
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
        if run.task is None or run.reminder is not None:
            return None
        return await self.hass.async_add_executor_job(
            schedule.upcoming, run.task["schedule"], now, self.zone,
        )

    async def _finish(
        self, book, run, clock, evidence, *, known=None, report=None, follow=None,
        success=False, outcome=OUTCOME_NOT_RUN,
    ):
        owner = book.owner
        delivery = None
        final = outcome

        def guard():
            self.alive(owner, evidence)

        def commit(state, tasks):
            nonlocal delivery, final
            if not run.current(state, tasks):
                final = OUTCOME_NOT_RUN
                return {}
            if success:
                failures = state.get("failures", {})
                if isinstance(failures, dict):
                    failures.pop(run.task_id, None)
                if not isinstance(failures, dict) or not failures:
                    state.pop("failures", None)
            if known is not None:
                state["known"] = known
            runs = run.advance(state, next_run)
            if follow:
                reminders = state.setdefault("reminders", [])
                if sum(item["kind"] == "check" for item in reminders) < REPORT_LIMIT and not any(
                    item["kind"] == "check" and item["at"] == follow["at"]
                    and item.get("task_id", BUILTIN_TASK) == run.task_id for item in reminders
                ):
                    reminder = follow.copy()
                    if report:
                        reminder.pop("reason")
                        reminder["report_id"] = report["id"]
                    reminders.append(reminder)
            if report:
                config = self.config(owner)
                today = counts(state, clock(), self.zone)
                signature = " ".join(report["message"].casefold().split())
                reports = [
                    *state.get("reports", ()),
                    *(
                        item["report"] for item in state.get("pending_reports", ())
                        if item.get("watch_nonce", "") == config.nonce
                    ),
                ]
                repeat = any(
                    row["audience"] == report["audience"]
                    and " ".join(row["message"].casefold().split()) == signature for row in reports
                )
                if run.general and (repeat or self._general_limit_reached(owner, config, state, today)):
                    final = OUTCOME_NOTHING_TO_REPORT if repeat else OUTCOME_MESSAGE_LIMIT
                    state["last_check"] = {"at": clock().isoformat(), "outcome": final}
                    return runs
                delivery = {
                    "report": report, "respect_hours": run.respect_hours,
                    "general": run.general, "day": today["day"] if run.general else None,
                    "authorization": evidence.snapshot(), "watch_nonce": config.nonce,
                }
                self._queue_report(state, delivery)
                if run.general:
                    state["last_check"] = {
                        "at": clock().isoformat(), "outcome": OUTCOME_REPORT_QUEUED,
                    }
                return runs
            if run.general and final in LAST_CHECK_OUTCOMES:
                state["last_check"] = {"at": clock().isoformat(), "outcome": final}
            return runs

        try:
            await self.authorize(owner)
            next_run = await self._next_run(run, clock())
            await book.async_update_checks(commit, guard=guard)
            if delivery is not None:
                final = await self._send_pending_report(book, delivery, clock, evidence)
                await self._record_last_check(book, run, clock, final)
        except Problem:
            # A changed setting, revoked grant or removed chat invalidates the result.
            return OUTCOME_NOT_RUN
        return final

    async def _record_last_check(self, book, run, clock, outcome):
        if not run.general:
            return

        def save(state, tasks):
            if run.present(tasks):
                if outcome in LAST_CHECK_OUTCOMES:
                    state["last_check"] = {"at": clock().isoformat(), "outcome": outcome}
                else:
                    state.pop("last_check", None)
            return {}

        try:
            await book.async_update_checks(save, guard=lambda: self.alive(book.owner))
        except (Problem, OSError):
            return

    def _report_alive(self, owner, delivery, evidence):
        self.alive(owner, evidence)
        if (
            delivery["report"]["audience"] != self.audience(owner)
            or delivery.get("watch_nonce", "") != self.runtime.settings.watch_for(owner).nonce
        ):
            raise Problem("no_access")

    @staticmethod
    def _queue_report(state, delivery, *, index=None):
        pending = state.setdefault("pending_reports", [])
        if index is None:
            pending.append(delivery)
        else:
            pending.insert(index, delivery)
        del pending[:-_PENDING_REPORT_LIMIT]

    @staticmethod
    def _stage_report(state, report):
        # Save the button data before the send can reach Telegram.
        reports = state.setdefault("reports", [])
        reports.append({**report, "staged": True})
        evicted = reports[:-REPORT_LIMIT]
        del reports[:-REPORT_LIMIT]
        return evicted

    @staticmethod
    def _retract_report(state, report, evicted):
        reports = state["reports"]
        reports.remove(report)
        if evicted or reports:
            state["reports"] = [*evicted, *reports][-REPORT_LIMIT:]
        else:
            state.pop("reports")

    @staticmethod
    def _finalize_report(state, report):
        if report.pop("staged", False):
            for reminder in state.get("reminders", ()):
                if reminder.get("report_id") == report["id"]:
                    reminder["reason"] = report["reason"]

    async def _save_settlement(self, book, audience, update):
        if audience != self.audience(book.owner):
            return True
        try:
            await book.async_update_checks(lambda state, tasks: update(self, state, tasks), settle_claim=True)
        except OSError:
            return False
        except Problem as err:
            # A detached pairing has no claim to settle in this runtime.
            return str(err) != "unavailable"
        return True

    async def _flush_settlements(self, book):
        settlements = self._settlements.get(book.owner)
        if settlements is not None:
            for key, settlement in tuple(settlements.items()):
                if not await self._save_settlement(book, *settlement):
                    return False
                del settlements[key]
            self._settlements.pop(book.owner, None)
        return True

    async def _settle_report_claim(self, book, delivery, action, evicted, *, index=None):
        owner, key = book.owner, delivery["report"]["id"]
        claimed_day = delivery.get("day") if _general_delivery(delivery) else None

        def update(runner, state, _tasks):
            nonlocal action
            report = runner.report_for(owner, state, key)
            if report is None or not report.get("staged"):
                return {}
            if action == "finalize":
                runner._finalize_report(state, report)
            else:
                runner._retract_report(state, report, evicted)
                saved = state.get("counts", {})
                if claimed_day is not None and saved.get("day") == claimed_day:
                    saved["messages"] = max(0, saved["messages"] - 1)
                if action == "requeue":
                    config = runner.runtime.watch_config(owner)
                    if (
                        config and config.enabled and config.nonce == delivery.get("watch_nonce", "")
                        and not runner.runtime.needs_report_cleanup(owner)
                    ):
                        runner._queue_report(state, delivery, index=index)
                    else:
                        action = "discard"
            return {}

        await self._settle_report(book, delivery["report"], update)

    async def _settle_report(self, book, report, update):
        owner, key = book.owner, report["id"]
        settlement = (report["audience"], update)

        async def settle():
            if not await self._save_settlement(book, *settlement):
                settlements = self._settlements.setdefault(owner, {})
                settlements.pop(key, None)
                settlements[key] = settlement
                if len(settlements) > REPORT_LIMIT:
                    del settlements[next(iter(settlements))]

        task = asyncio.create_task(settle())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Finish recording a known outcome before the next runtime loads.
            await task
            raise

    async def _deliver_report(self, book, delivery, clock, *, evidence, evicted, claimed_index):
        owner = book.owner
        report = delivery["report"]
        attempted = False
        retry = False
        sent = None

        def send_guard():
            nonlocal attempted
            self._report_alive(owner, delivery, evidence)
            if delivery["respect_hours"] and not self._active_hours(owner, clock()):
                raise OutsideActiveHours
            attempted = True

        try:
            sent = await self.chat.send_report(owner, report, guard=send_guard, raise_rejected=True)
        except asyncio.CancelledError:
            # A staged report can recover its buttons if Telegram received it.
            if not attempted:
                await self._settle_report_claim(book, delivery, "requeue", evicted, index=claimed_index)
            raise
        except (MessageRejected, OutsideActiveHours):
            retry = True
        except (Problem, OSError):
            # A lost response can follow a successful delivery.
            pass

        action = "finalize" if attempted else "discard"
        await self._settle_report_claim(book, delivery, "requeue" if retry else action, evicted)
        if sent is not None:
            return OUTCOME_REPORT_SENT
        if retry or attempted:
            return OUTCOME_REPORT_QUEUED
        return OUTCOME_NOT_RUN

    async def _retry_reports(self, book, pending, clock):
        try:
            for delivery in pending:
                evidence = watch_reads.Evidence.restore(
                    self.hass, book.owner, delivery.get("authorization"), sources=delivery["report"]["sources"],
                )
                await self._send_pending_report(book, delivery, clock, evidence)
                if self._settlements.get(book.owner):
                    break
        except Problem:
            return

    async def _send_pending_report(self, book, delivery, clock, evidence):
        owner, report = book.owner, delivery["report"]
        claimed_index = None
        evicted = []
        denied = OUTCOME_NOT_RUN

        def alive():
            self.alive(owner)

        def authorized():
            try:
                self._report_alive(owner, delivery, evidence)
            except Problem:
                return False
            return True

        allowed_before_load = authorized()
        if allowed_before_load and delivery["respect_hours"] and not self._active_hours(owner, clock()):
            return OUTCOME_REPORT_QUEUED

        def claim(state, _tasks):
            nonlocal claimed_index, evicted, denied
            queued = state.get("pending_reports", [])
            if delivery not in queued:
                denied = OUTCOME_NOT_RUN
                return {}
            index = queued.index(delivery)
            now = clock()
            allowed = allowed_before_load and authorized()
            if allowed:
                if delivery["respect_hours"] and not self._active_hours(owner, now):
                    denied = OUTCOME_REPORT_QUEUED
                    return {}
                if _general_delivery(delivery):
                    today = counts(state, now, self.zone)
                    if today["messages"] >= self.config(owner).messages:
                        denied = OUTCOME_MESSAGE_LIMIT
                        return {}
                    today["messages"] += 1
                    state["counts"] = today
                    delivery["day"] = today["day"]
            else:
                denied = OUTCOME_NOT_RUN
            queued.pop(index)
            if not queued:
                state.pop("pending_reports", None)
            if allowed:
                claimed_index = index
                evicted = self._stage_report(state, report)
            return {}

        await self.authorize(owner)
        try:
            await book.async_update_checks(claim, guard=alive)
        except asyncio.CancelledError:
            if claimed_index is not None:
                await self._settle_report_claim(book, delivery, "requeue", evicted, index=claimed_index)
            raise
        if claimed_index is not None:
            return await self._deliver_report(
                book, delivery, clock, evidence=evidence, evicted=evicted, claimed_index=claimed_index,
            )
        return denied

    async def _failure(self, book, run, clock, evidence):
        owner = book.owner
        warn = False
        result = OUTCOME_NOT_RUN

        def fail(state, tasks):
            nonlocal warn, result
            if not run.current(state, tasks):
                return {}
            failures = state.get("failures")
            if not isinstance(failures, dict):
                # A legacy streak has no reliable originating task.
                failures = state["failures"] = {}
            streak = failures.setdefault(run.task_id, {"count": 0, "warned": False})
            streak["count"] = min(_FAILURE_LIMIT, streak["count"] + 1)
            if streak["count"] >= _FAILURE_LIMIT and not streak["warned"]:
                if run.general and run.task is not None:
                    streak["pending_warning"] = True
                elif not streak.get("pending_warning"):
                    warn = streak["warned"] = True
            if run.general:
                state["last_check"] = {"at": clock().isoformat(), "outcome": OUTCOME_FAILED}
            result = OUTCOME_FAILED
            # Keep a failed one-time run or follow-up due for the next tick.
            return run.advance(state, next_run) if next_run is not None else {}

        try:
            await self.authorize(owner)
            next_run = await self._next_run(run, clock())
            await book.async_update_checks(fail, guard=lambda: self.alive(owner, evidence))
            if warn:
                await self.chat.send_notice(owner, "watch_lasting_failure")
        except Problem:
            return OUTCOME_NOT_RUN
        return result

    async def _flush_warning(self, book, clock):
        owner = book.owner
        claimed = False

        def active():
            self.alive(owner)
            if not self._active_hours(owner, clock()):
                raise OutsideActiveHours

        def claim(state, _tasks):
            nonlocal claimed
            if streak := state.get("failures", {}).get(BUILTIN_TASK):
                claimed = streak.pop("pending_warning", False)
                if claimed:
                    streak["warned"] = True
            return {}

        def restore(state, _tasks):
            if streak := state.get("failures", {}).get(BUILTIN_TASK):
                streak.update(warned=False, pending_warning=True)
            return {}

        try:
            active()
            await book.async_update_checks(claim, guard=active)
            if claimed:
                try:
                    await self.chat.send_notice(
                        owner, "watch_lasting_failure", guard=active, raise_rejected=True,
                    )
                except (MessageRejected, OutsideActiveHours):
                    await book.async_update_checks(restore, guard=lambda: self.alive(owner))
                except OSError:
                    # Delivery may have succeeded without an acknowledgment.
                    return
        except (Problem, OutsideActiveHours):
            return

    async def _repeat(self, book, run):
        report = run.reminder["report"]
        owner, key = book.owner, report["id"]
        if self._settlements.get(owner):
            return
        prior_index = None
        evicted = None
        attempted = False

        def remove(state, tasks):
            return run.advance(state, None) if run.current(state, tasks) else {}

        def guard():
            self.alive(owner)

        def stage(state, tasks):
            nonlocal prior_index, evicted
            if not run.current(state, tasks):
                return {}
            stored = self.report_for(owner, state, key)
            if stored is None:
                evicted = self._stage_report(state, report)
            else:
                # Refresh the button window before Telegram can deliver the resend.
                reports = state["reports"]
                prior_index = reports.index(stored)
                reports.append(reports.pop(prior_index))
            return {}

        def retract(runner, state, _tasks):
            stored = runner.report_for(owner, state, key)
            if stored is None:
                return {}
            if prior_index is not None:
                reports = state["reports"]
                reports.remove(stored)
                reports.insert(prior_index, stored)
            elif stored.get("staged"):
                runner._retract_report(state, stored, evicted)
            return {}

        async def rollback():
            if prior_index is not None or evicted is not None:
                await self._settle_report(book, report, retract)

        def confirm(runner, state, tasks):
            if stored := runner.report_for(owner, state, key):
                runner._finalize_report(state, stored)
            return remove(state, tasks)

        def send_guard():
            nonlocal attempted
            guard()
            attempted = True

        data = await book.async_read(caller=owner)
        if not run.current(data["state"], data["tasks"]):
            return
        if report["audience"] != self.audience(owner):
            await book.async_update_checks(remove, guard=guard)
            return
        try:
            await book.async_update_checks(stage, guard=guard)
        except asyncio.CancelledError:
            await rollback()
            raise
        except (Problem, OSError):
            await rollback()
            return
        if prior_index is None and evicted is None:
            return

        sent = None
        try:
            sent = await self.chat.send_report(owner, report, guard=send_guard, raise_rejected=True)
        except asyncio.CancelledError:
            if not attempted:
                await rollback()
            raise
        except MessageRejected:
            await rollback()
            return
        except Exception:
            # Keep the reminder due after a lost response.
            pass
        if sent is not None:
            await self._settle_report(book, report, confirm)
        elif not attempted:
            await rollback()
