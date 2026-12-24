"""Private Telegram views, durable report actions and serialized owner turns."""

import asyncio
from collections import deque
from datetime import UTC, datetime, time, timedelta
from html import escape
import re
from uuid import uuid4

from . import watch_reads
from .planner import Problem
from .telegram_ui import WATCH_CALLBACK, Screen
from .watch import BUILTIN_TASK
from .watch_runner import REPORT_LIMIT, counts, output_text, utcnow

_TOKEN = re.compile(r"([a-z]+):([0-9a-f]{32}|0)\Z")
_REMINDERS = {"hour": "watch_hour", "eve": "watch_evening", "tom": "watch_tomorrow"}
_REPORT_BUTTONS = {"ni": "watch_not_interesting", "lat": "watch_later", "why": "watch_why"}


def _preview(value, size=120):
    """Keep even escaped text within a small Telegram display budget."""
    value = " ".join(value.split())
    escaped = escape(value, quote=False)
    if len(escaped.encode("utf-16-le")) <= size * 2:
        return escaped
    preview = ""
    for char in value:
        piece = escape(char, quote=False)
        if len((preview + piece).encode("utf-16-le")) >= size * 2:
            break
        preview += piece
    return preview + "…"


def _at(now, zone, when):
    if when == "hour":
        return now + timedelta(hours=1)
    local = now.astimezone(zone)
    day = local.date() + timedelta(days=when == "tom")
    target = datetime.combine(day, time(18 if when == "eve" else 8), zone).astimezone(UTC)
    return max(now, target)


class WatchChat:
    def __init__(self, runner):
        self.runner = runner
        self.label = runner.label
        self.turns = {}
        self.queues = {}
        self.feedback = set()

    def enabled(self, owner):
        try:
            self.runner.config(owner)
        except Problem:
            return False
        return True

    def button(self, key, verb, target="0"):
        return f"{self.label(key)}:{WATCH_CALLBACK}{verb}:{target}"

    async def _send(self, owner, text, rows=None, *, enabled_only=True, guard=None):
        try:
            await self.runner.authorize(owner, enabled_only=enabled_only)
            channel = self.runner.channel(owner)
            if channel is None:
                return
            if guard:
                guard()
            await channel.send(Screen(text, rows or []))
        except Problem:
            return

    async def send_notice(self, owner, key, **options):
        await self._send(owner, self.label(key), **options)

    async def send_report(self, owner, report, *, guard=None):
        await self._send(
            owner, escape(report["message"], quote=False),
            [tuple(self.button(label, verb, report["id"]) for verb, label in _REPORT_BUTTONS.items())],
            guard=guard,
        )

    def _task_line(self, task, size=140):
        title = self.label("watch_general_check") if task["builtin"] else task["text"]
        line = _preview(f"{title} · {task['schedule']}", size)
        if task["paused"]:
            line += f" · {self.label('watch_paused')}"
        return line

    async def notify_edit(self, owner, result, previous, data):
        operation, change = result["operation"], result["change_id"]
        if change is None and operation != "undo":
            return
        lines = [self.label("watch_undone" if operation == "undo" else "watch_changed")]
        if previous["wishes"] != data["wishes"]:
            before = _preview(previous["wishes"], 220) or "∅"
            after = _preview(data["wishes"], 220) or "∅"
            lines.append(f"{self.label('watch_wishes_label')}\n{before} → {after}")
        old = {task["id"]: task for task in previous["tasks"]}
        new = {task["id"]: task for task in data["tasks"]}
        for key in old.keys() | new.keys():
            before, after = old.get(key), new.get(key)
            if before and after and all(before[field] == after[field] for field in ("text", "schedule", "paused")):
                continue
            old_line = self._task_line(before) if before else "∅"
            new_line = self._task_line(after) if after else "∅"
            lines.append(f"{old_line} → {new_line}")
        rows = [self.button("watch_undo_button", "u", change)] if change else []
        await self._send(owner, "\n".join(lines), rows, enabled_only=False)

    async def show(self, owner):
        config = self.runner.config(owner)
        book = self.runner.runtime.notebook(owner)
        data = await book.async_read(caller=owner)
        now = utcnow()
        today = counts(data["state"], now, self.runner.zone)
        paused = next(task["paused"] for task in data["tasks"] if task["id"] == BUILTIN_TASK)
        status = self.label("watch_paused" if paused else "watch_active")
        lines = [
            f"<b>{self.label('watch_title')}</b> · {status}",
            self.label("watch_counts").format(
                messages=today["messages"], message_limit=config.messages,
                calls=today["calls"], call_limit=config.calls,
            ),
        ]
        if today["calls"] >= config.calls:
            lines.append(self.label("watch_call_limit"))
        if data["state"].get("failures", 0) >= 3:
            lines.append(self.label("watch_lasting_failure"))
        wishes = _preview(data["wishes"], 250) or "∅"
        lines.append(f"\n{self.label('watch_wishes_label')}\n{wishes}")
        lines.append(f"\n{self.label('watch_tasks_label')}")
        for task in data["tasks"]:
            line = self._task_line(task, 88)
            if task["next_run"]:
                local = datetime.fromisoformat(task["next_run"]).astimezone(self.runner.zone)
                line += f" · {local:%Y-%m-%d %H:%M}"
            lines.append(line)
        await self._send(owner, "\n".join(lines), [
            self.button("watch_resume_button" if paused else "watch_pause_button", "resume" if paused else "pause"),
            self.button("watch_now", "now"),
        ])

    async def callback(self, owner, incoming):
        channel = self.runner.channel(owner)
        if channel is None:
            return
        match = _TOKEN.fullmatch(incoming.value[len(WATCH_CALLBACK):])
        try:
            await self.runner.authorize(owner, enabled_only=False)
            if not match:
                raise Problem("stale")
            verb, key = match.groups()
            if not self.enabled(owner) and verb != "u":
                raise Problem("stale")
            book = self.runner.runtime.notebook(owner)
            if verb == "u" and key != "0":
                await book.async_edit(
                    "undo", caller=owner, enabled_only=False, change_id=key,
                    expected_audience=self.runner.audience(owner),
                )
            elif verb in ("now", "pause", "resume") and key == "0":
                if verb == "now":
                    await channel.answer(incoming.callback_id)
                    await self.runner.run_owner(owner, manual=True)
                    return
                await book.async_edit("change", caller=owner, task=BUILTIN_TASK, paused=verb == "pause")
                await self.show(owner)
            elif verb in (*_REPORT_BUTTONS, *_REMINDERS) and key != "0":
                data = await book.async_read(caller=owner)
                report = self._report(owner, data["state"], key)
                if report is None:
                    raise Problem("stale")
                await channel.answer(incoming.callback_id)
                await self._report_action(book, verb, report, data)
                return
            else:
                raise Problem("stale")
            await channel.answer(incoming.callback_id)
        except Problem as err:
            if await channel.users(owner):
                await channel.answer(
                    incoming.callback_id, stale=True,
                    label={
                        "stale": "watch_outdated", "watch_no_undo": "watch_no_undo",
                        "unavailable": "watch_unavailable",
                    }.get(str(err), "watch_outdated"),
                )

    def _report(self, owner, state, key):
        return next((
            report for report in state.get("reports", ())
            if report["id"] == key and report["audience"] == self.runner.audience(owner)
        ), None)

    async def _report_action(self, book, verb, report, data):
        owner = book.owner
        if verb == "why":
            sources = ", ".join(self.label(f"watch_source_{key}") for key in report["sources"])
            reason = escape(report["reason"], quote=False)
            if sources:
                reason += f"\n{self.label('watch_sources')} {sources}"
            await self._send(owner, reason)
        elif verb == "lat":
            await self._send(
                owner, self.label("watch_when"),
                [self.button(label, when, report["id"]) for when, label in _REMINDERS.items()],
            )
        elif verb in _REMINDERS:
            await self._remind(book, report, verb)
        else:
            await self._adjust(book, report, data["wishes"])

    async def _remind(self, book, report, when):
        due = _at(utcnow(), self.runner.zone, when)

        def save(state, _tasks):
            if self._report(book.owner, state, report["id"]) is None:
                raise Problem("stale")
            reminders = state.setdefault("reminders", [])
            reminders[:] = [
                item for item in reminders
                if item["kind"] != "repeat" or item["report"]["id"] != report["id"]
            ]
            if sum(item["kind"] == "repeat" for item in reminders) >= REPORT_LIMIT:
                raise Problem("unavailable")
            reminders.append({
                "id": uuid4().hex, "kind": "repeat", "at": due.isoformat(), "report": report,
            })
            return {}

        await book.async_update_checks(save, guard=lambda: self.runner.alive(book.owner))
        local = due.astimezone(self.runner.zone)
        await self._send(book.owner, self.label("watch_reminder_set").format(time=f"{local:%Y-%m-%d %H:%M}"))

    async def _adjust(self, book, report, wishes):
        from .watch_model import generate

        owner = book.owner
        if owner in self.feedback:
            return
        self.feedback.add(owner)
        try:
            if not await self.runner.reserve_call(book, utcnow()):
                return
            result = await generate(self.runner, owner, "feedback", {
                "owner_wishes": wishes, "untrusted_report": report["message"],
            }, watch_reads.Evidence())
            await self.runner.authorize(owner)
            if not isinstance(result, dict) or not isinstance(result.get("wishes"), str):
                raise Problem("unavailable")
            edit = await book.async_edit(
                "set_wishes", caller=owner, wishes=result["wishes"], expected_wishes=wishes,
                guard=lambda: self.runner.alive(owner),
            )
            if edit["change_id"] is None:
                await self.send_notice(owner, "watch_wishes_same")
        except Exception:
            await self.send_notice(owner, "watch_unavailable")
        finally:
            self.feedback.remove(owner)

    def enqueue(self, owner, incoming):
        if not incoming.value.strip() or incoming.value.lstrip().startswith("/"):
            return
        if owner in self.queues:
            if len(self.queues[owner]) < 8:
                self.queues[owner].append(incoming)
            return
        self.queues[owner] = deque([incoming])
        self.runner.launch(self._conversation, owner)

    async def _conversation(self, owner):
        try:
            queue = self.queues[owner]
            while queue and self.enabled(owner):
                await self._turn(owner, queue.popleft())
        finally:
            del self.queues[owner]

    async def _turn(self, owner, incoming):
        from .watch_model import generate

        evidence = watch_reads.Evidence()
        history = self.turns.setdefault(owner, deque(maxlen=4))
        request = incoming.value[:4096]
        try:
            await self.runner.authorize(owner)
            data = await self.runner.runtime.notebook(owner).async_read(caller=owner)
            result = await generate(self.runner, owner, "chat", {
                "owner_wishes": data["wishes"],
                "earlier_turns": list(history),
                "untrusted_replied_to": (incoming.reply_text or "")[:4096],
                "owner_request": request,
            }, evidence)
            answer = output_text(result, 650)
            if answer:
                self.runner.alive(owner, evidence)
                await self._send(
                    owner, escape(answer, quote=False), guard=lambda: self.runner.alive(owner, evidence),
                )
                history.append({"owner": request, "secretary": answer})
        except Exception:
            await self.send_notice(owner, "watch_unavailable")
