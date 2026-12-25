"""Private Telegram views, durable report actions and serialized owner turns."""

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from html import escape
import re
from uuid import uuid4

from . import accounts, files, schedule, voice, watch_reads
from .planner import Problem
from .telegram_bot_api import MessageRejected
from .telegram_ui import (
    MESSAGE_LIMIT, NAV, WATCH_CALLBACK, Menu, Screen, block, callback_token, exact, is_bot_command,
)
from .watch import (
    BUILTIN_TASK, LAST_CHECK_OUTCOMES, OUTCOME_CALL_LIMIT,
    OUTCOME_MESSAGE_LIMIT, OUTCOME_NOTHING_NEW, OUTCOME_NOTHING_TO_REPORT, OUTCOME_REPORT_QUEUED,
    OUTCOME_REPORT_WAITING, REPORT_LIMIT, append_wish,
)
from .watch_runner import RESERVED, counts, output_text, utcnow

_TOKEN = re.compile(r"([a-z]+):([0-9a-f]{32}|0)\Z")
_REMINDERS = {"hour": "watch_hour", "eve": "watch_evening", "tom": "watch_tomorrow"}
_REPORT_BUTTONS = {"ni": "watch_not_interesting", "lat": "watch_later", "why": "watch_why"}
_FEEDBACK_LIMIT = 20
_TYPING_INTERVAL = 4
_ALBUM_SECONDS = 1.5
_FILE_MEMORY = timedelta(hours=1)
_FEEDBACK_ERRORS = ("watch_wishes_same", "watch_wishes_limit")
_EDIT_ERRORS = ("watch_edit_changed", "watch_task_missing", "watch_task_limit", "watch_no_undo")


def _preview(value, size=120, *, collapse=True):
    """Keep even escaped text within a small Telegram display budget."""
    if collapse:
        value = " ".join(value.split())
    escaped = escape(value, quote=False)
    budget = size * 2
    if len(escaped.encode("utf-16-le")) <= budget:
        return escaped
    preview = []
    for char in value:
        piece = escape(char, quote=False)
        budget -= len(piece.encode("utf-16-le"))
        if budget <= 0:
            break
        preview.append(piece)
    return "".join(preview) + "…"


def _at(now, zone, when):
    if when == "hour":
        return now + timedelta(hours=1)
    local = now.astimezone(zone)
    day = local.date() + timedelta(days=when == "tom")
    target = datetime.combine(day, time(18 if when == "eve" else 8), zone).astimezone(UTC)
    return max(now, target)


def _changed_text(before, after):
    start = next((index for index, pair in enumerate(zip(before, after)) if pair[0] != pair[1]),
                 min(len(before), len(after)))
    suffix = next((
        index for index, pair in enumerate(zip(reversed(before[start:]), reversed(after[start:])))
        if pair[0] != pair[1]
    ), min(len(before), len(after)) - start)
    left = max(0, start - 16)

    def excerpt(value):
        if not value:
            return "∅"
        end = min(len(value), len(value) - suffix + 16)
        text = _preview(value[left:end].replace("\n", "⏎"), 180, collapse=False)
        return ("…" if left else "") + text + ("…" if end < len(value) and not text.endswith("…") else "")

    return f"{excerpt(before)} → {excerpt(after)}"


class WatchChat:
    def __init__(self, runner):
        self.runner = runner
        self.label = runner.label
        self.turns = {}
        self.queues = {}
        self.current = {}
        self.feedback = set()
        self.delivering = set()

    def enabled(self, owner):
        try:
            self.runner.config(owner)
        except Problem:
            return False
        return True

    def button(self, key, verb, target="0"):
        return f"{self.label(key)}:{WATCH_CALLBACK}{verb}:{target}"

    async def _send(
        self, owner, text, rows=None, *, enabled_only=True, guard=None, raise_rejected=False,
        reply_to=None, message_id=None,
    ):
        try:
            await self.runner.authorize(owner, enabled_only=enabled_only)
            channel = self.runner.channel(owner)
            if channel is None:
                return
            if guard:
                guard()
            options = {"reply_to": reply_to} if reply_to is not None else {}
            return await channel.send(
                Screen(text, rows or []), message_id, raise_rejected=raise_rejected, **options,
            )
        except MessageRejected:
            raise
        except Problem:
            return

    def _menu(self):
        return Menu(
            self.runner.runtime.settings, self.runner.hass.config.language, self.runner.zone,
        )

    def _schedule_text(self, spec):
        settings = self.runner.runtime.settings
        return schedule.describe(spec, settings.language, self.runner.hass.config.language)

    def _when(self, value):
        if value.tzinfo is None:
            value = value.replace(tzinfo=self.runner.zone)
        local = value.astimezone(self.runner.zone).replace(second=0, microsecond=0)
        return self._menu().timestamp(int(local.timestamp()))

    async def send_check_outcome(self, owner, outcome, *, next_run=None):
        try:
            config = self.runner.config(owner)
        except Problem:
            return
        if outcome == OUTCOME_CALL_LIMIT:
            text = self.label("watch_check_call_limit").format(limit=config.calls)
        elif outcome == OUTCOME_MESSAGE_LIMIT:
            text = self.label("watch_check_message_limit").format(limit=config.messages)
        elif outcome == OUTCOME_NOTHING_NEW:
            text = self.label("watch_check_nothing_new")
        elif outcome == OUTCOME_NOTHING_TO_REPORT:
            text = self.label("watch_check_nothing_to_report")
        elif outcome == OUTCOME_REPORT_QUEUED:
            text = self.label("watch_check_report_queued")
        elif outcome == OUTCOME_REPORT_WAITING:
            text = self.label("watch_report_waiting")
        elif next_run is not None:
            text = self.label("watch_check_failed_next").format(time=self._when(next_run))
        else:
            # An interrupted check also needs an answer.
            text = self.label("watch_check_failed")
        await self._send(owner, text)

    async def send_notice(self, owner, key, **options):
        await self._send(owner, self.label(key), **options)

    async def handoff(self, owner, text, *, caller):
        """Deliver an Assist draft and retain it as untrusted conversation context."""
        from .telegram import get_reviews

        at = utcnow().astimezone(self.runner.zone).isoformat()
        await self.runner.authorize(owner)
        if caller != owner:
            if caller not in self.runner.config(owner).managers:
                raise Problem("no_access")
            await accounts.active_user(self.runner.hass, caller)
        try:
            await self.runner.runtime.notebook(owner).async_read(caller=owner)
        except OSError:
            raise Problem("unavailable") from None

        seed = {"untrusted_handoff": text, "secretary": "", "tainted": True, "at": at}
        evicted = None

        def guard():
            nonlocal evicted
            if caller != owner and caller not in self.runner.config(owner).managers:
                raise Problem("no_access")
            # The selected channel can route text replies only with an active review queue.
            if get_reviews(self.runner.hass, owner_id=owner) is None:
                raise Problem("unavailable")
            history = self.turns.setdefault(owner, deque(maxlen=4))
            evicted = history[0] if len(history) == history.maxlen else None
            history.append(seed)

        preview = _preview(text, MESSAGE_LIMIT - 128, collapse=False)
        message = f"{self.label('watch_handoff_header')}\n{preview}"
        try:
            sent = await self._send(owner, message, guard=guard, raise_rejected=True)
        except MessageRejected:
            history = self.turns.get(owner)
            if history is not None:
                for index, item in enumerate(history):
                    if item is seed:
                        del history[index]
                        if evicted is not None and len(history) < history.maxlen:
                            history.appendleft(evicted)
                        # Keep an emptied deque. A concurrent turn may already hold it.
                        break
            raise Problem("unavailable") from None
        if sent is None:
            raise Problem("unavailable")

    async def send_report(self, owner, report, *, guard=None, raise_rejected=False):
        return await self._send(
            owner, _preview(report["message"], MESSAGE_LIMIT, collapse=False),
            [tuple(self.button(label, verb, report["id"]) for verb, label in _REPORT_BUTTONS.items())],
            guard=guard, raise_rejected=raise_rejected,
        )

    def _task_line(self, task, title_size=0, cron_size=schedule.MAX_LENGTH):
        title = self.label("watch_general_check") if task["builtin"] else task["text"]
        text = self._schedule_text(task["schedule"])
        # Words end with the time. Shorten the title to keep them whole.
        when = _preview(text, cron_size if text == task["schedule"] else schedule.MAX_LENGTH)
        line = f"{_preview(title, title_size or max(24, 98 - len(when)))} · {when}"
        if task["paused"]:
            line += f" · {self.label('watch_paused')}"
        elif task["next_run"]:
            line += f" · {self._when(datetime.fromisoformat(task['next_run']))}"
        return line

    def _task_detail(self, task, field):
        if task is None:
            return "∅"
        if field == "paused":
            return self.label("watch_paused" if task[field] else "watch_active")
        value = self._schedule_text(task[field]) if field == "schedule" else task[field]
        return _preview(value, schedule.MAX_LENGTH)

    def edit_preview(self, operation, before, after, task=None):
        """Render complete values for the Save and Cancel card."""
        lines = [self.label(f"watch_edit_{operation}")]
        if operation == "set_wishes" or before["wishes"] != after["wishes"]:
            lines.extend((self.label("watch_wishes_label"), block(after["wishes"])))

        def show_task(item):
            if item is None:
                return ["∅"]
            title = self.label("watch_general_check") if item["builtin"] else item["text"]
            state = self.label("watch_paused" if item["paused"] else "watch_active")
            return [
                block(title),
                f"{self.label('watch_task_schedule')} · {exact(self._schedule_text(item['schedule']))}",
                f"{self.label('watch_task_state')} · {state}",
            ]

        old = {item["id"]: item for item in before["tasks"]}
        new = {item["id"]: item for item in after["tasks"]}
        for key in old.keys() | new.keys():
            prior, proposed = old.get(key), new.get(key)
            if task is not None and task["id"] != key:
                continue
            if task is None and prior and proposed and all(
                prior[field] == proposed[field] for field in ("text", "schedule", "paused")
            ):
                continue
            if prior:
                lines.extend((self.label("watch_edit_before"), exact(key), *show_task(prior)))
            if proposed:
                if prior or operation == "undo":
                    lines.append(self.label("watch_edit_after"))
                lines.extend(show_task(proposed))
            elif operation == "undo":
                lines.extend((self.label("watch_edit_after"), "∅"))
        text = "\n".join(lines)
        if not Screen(text).fits():
            raise Problem("too_long")
        return text

    async def send_edit_draft(self, owner, key, preview, *, guard):
        rows = [(
            self.button("watch_feedback_save", "ea", key),
            self.button("watch_feedback_cancel", "ec", key),
        )]
        if await self._send(owner, preview, rows, guard=guard) is None:
            raise Problem("unavailable")

    def edit_notice(self, owner, result, previous, data):
        operation, change = result["operation"], result["change_id"]
        lines = [self.label("watch_undone" if operation == "undo" else "watch_changed")]
        if previous["wishes"] != data["wishes"]:
            lines.extend((
                self.label("watch_wishes_label"),
                _changed_text(previous["wishes"], data["wishes"]),
            ))
        old = {task["id"]: task for task in previous["tasks"]}
        new = {task["id"]: task for task in data["tasks"]}
        for key in old.keys() | new.keys():
            before, after = old.get(key), new.get(key)
            if before and after and all(before[field] == after[field] for field in ("text", "schedule", "paused")):
                continue
            task = after or before
            title = self.label("watch_general_check") if task["builtin"] else task["text"]
            if before and after and before["text"] != after["text"]:
                title = _changed_text(before["text"], after["text"])
            else:
                title = _preview(title)
                if not before or not after:
                    title = f"∅ → {title}" if after else f"{title} → ∅"
            lines.append(title)
            for field, label in (("schedule", "watch_task_schedule"), ("paused", "watch_task_state")):
                old_value = self._task_detail(before, field)
                new_value = self._task_detail(after, field)
                value = new_value if old_value == new_value else f"{old_value} → {new_value}"
                lines.append(f"{self.label(label)} · {value}")
        return {
            "id": change or uuid4().hex, "change_id": change, "audience": self.runner.audience(owner),
            "at": utcnow().isoformat(), "text": "\n".join(lines),
        }

    async def flush_notices(self, owner):
        if owner in self.delivering or self.runner.channel(owner) is None:
            return
        self.delivering.add(owner)
        try:
            await self.runner.authorize(owner, enabled_only=False)
            book = self.runner.runtime.notebook(owner)
            data = await book.async_read(caller=owner, enabled_only=False, create=False)
            if data is None:
                return
            audience = self.runner.audience(owner)
            for notice in data["state"].get("pending_notices", ()):
                if notice["audience"] == audience:
                    change = notice["change_id"]
                    latest = await book.async_latest_change_id(caller=owner, enabled_only=False)
                    rows = [self.button("watch_undo_button", "u", change)] if change and change == latest else []
                    try:
                        sent = await self._send(owner, notice["text"], rows, enabled_only=False)
                    except Exception:
                        return
                    if sent is None:
                        return

                def clear(state, _tasks):
                    pending = [item for item in state.get("pending_notices", ()) if item["id"] != notice["id"]]
                    if pending:
                        state["pending_notices"] = pending
                    else:
                        state.pop("pending_notices", None)
                    return {}

                await book.async_update_checks(clear, enabled_only=False)
        except (OSError, Problem):
            return
        finally:
            self.delivering.remove(owner)

    async def show(self, owner, message_id=None):
        config = self.runner.config(owner)
        book = self.runner.runtime.notebook(owner)
        await self.flush_notices(owner)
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
        if today["messages"] >= config.messages:
            lines.append(self.label("watch_message_limit"))
        elif self.runner._general_limit_reached(owner, config, data["state"], today):
            lines.append(self.label("watch_report_waiting"))
        last = data["state"].get("last_check")
        if isinstance(last, dict) and last.get("outcome") in LAST_CHECK_OUTCOMES:
            try:
                checked = datetime.fromisoformat(last.get("at", ""))
            except (TypeError, ValueError):
                checked = None
            if checked is not None and checked.tzinfo is not None:
                lines.append(self.label("watch_last_check").format(
                    time=self._when(checked),
                    outcome=self.label(f"watch_outcome_{last['outcome']}"),
                ))
        failures = data["state"].get("failures", {})
        if isinstance(failures, dict) and any(streak["warned"] for streak in failures.values()):
            lines.append(self.label("watch_lasting_failure"))
        wishes = _preview(data["wishes"], 250) or self.label("watch_no_wishes")
        lines.append(f"\n{self.label('watch_wishes_label')}\n{wishes}")
        lines.append(f"\n{self.label('watch_tasks_label')}")
        rows = [
            self.button("watch_resume_button" if paused else "watch_pause_button", "resume" if paused else "pause"),
            self.button("watch_now", "now"),
        ]
        tail = []
        for notice in data["state"].get("pending_notices", ()):
            change = notice["change_id"]
            if change is not None and change == data["change_id"] and notice["audience"] == self.runner.audience(owner):
                tail = ["", self.label("watch_pending_change"), notice["text"]]
                rows.append(self.button("watch_undo_button", "u", change))
                break
        rows.append(f"{self._menu().titled('secretary')}:{callback_token(NAV, 'shome')}")
        # Shorten titles first, then long cron expressions. Words always keep their time.
        for sizes in ((), (24,), (24, 40)):
            text = "\n".join((*lines, *(self._task_line(task, *sizes) for task in data["tasks"]), *tail))
            if Screen(text).fits():
                break
        await self._send(owner, text, rows, message_id=message_id)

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
            elif verb in ("ea", "ec") and key != "0":
                def guard():
                    self.runner.alive(owner)

                if verb == "ea":
                    await book.async_edit(caller=owner, edit_id=key, guard=guard)
                    await channel.answer(incoming.callback_id)
                    await self._finish_card(owner, incoming.message_id, "watch_saved")
                    return
                await book.async_cancel_edit(key, guard=guard)
                await channel.answer(incoming.callback_id, label="watch_edit_cancelled")
                await self._finish_card(owner, incoming.message_id, "watch_not_saved")
                return
            elif verb in ("fa", "fc") and key != "0":
                def guard():
                    self.runner.alive(owner)

                if verb == "fa":
                    await book.async_edit("set_wishes", caller=owner, feedback_id=key, guard=guard)
                    await channel.answer(incoming.callback_id)
                    await self._finish_card(owner, incoming.message_id, "watch_saved")
                    return
                await book.async_cancel_feedback(key, guard=guard)
                await channel.answer(incoming.callback_id, label="watch_feedback_cancelled")
                await self._finish_card(owner, incoming.message_id, "watch_not_saved")
                return
            elif verb == "now" and key == "0":
                # A check can end while Telegram confirms the toast. Count the press first.
                if owner in self.runner.running:
                    await self.runner.run_owner(owner, manual=True)
                    await channel.answer(incoming.callback_id, label="watch_check_running")
                    return
                async with asyncio.TaskGroup() as group:
                    group.create_task(self._requested_check(owner))
                    with suppress(Problem, TimeoutError):
                        await channel.answer(incoming.callback_id, label="watch_checking")
                return
            elif verb in ("pause", "resume") and key == "0":
                await book.async_edit("change", caller=owner, task=BUILTIN_TASK, paused=verb == "pause")
                await self.show(owner, message_id=incoming.message_id)
            elif verb in (*_REPORT_BUTTONS, *_REMINDERS) and key != "0":
                data = await book.async_read(caller=owner)
                report = self.runner.report_for(owner, data["state"], key)
                if report is None:
                    raise Problem("stale")
                if verb == "ni":
                    if owner in self.feedback:
                        await channel.answer(incoming.callback_id, label="watch_feedback_busy")
                        return
                    self.feedback.add(owner)
                try:
                    await channel.answer(incoming.callback_id)
                    if data["state"].get("pending_notices"):
                        await self.flush_notices(owner)
                    await self._report_action(book, verb, report, data, message_id=incoming.message_id)
                finally:
                    if verb == "ni":
                        self.feedback.discard(owner)
                return
            else:
                raise Problem("stale")
            await channel.answer(incoming.callback_id)
        except Problem as err:
            if await channel.users(owner):
                key = str(err)
                refused = key in (*_FEEDBACK_ERRORS, *_EDIT_ERRORS)
                await channel.answer(
                    incoming.callback_id, stale=True,
                    label=(
                        key if refused
                        else {"unavailable": "watch_unavailable"}.get(key, "watch_outdated")
                    ),
                )
                if refused and match and match[1] in ("ea", "fa"):
                    # The stored decision is gone, so its buttons can no longer work.
                    await self._finish_card(owner, incoming.message_id, key)

    async def _requested_check(self, owner):
        action = asyncio.create_task(self._typing(owner), name="Secretary Watch typing")
        try:
            await self.runner.run_owner(owner, manual=True)
        finally:
            action.cancel()
            await asyncio.gather(action, return_exceptions=True)

    async def _finish_card(self, owner, message_id, label):
        await self._send(owner, escape(self.label(label), quote=False), message_id=message_id)

    async def _report_action(self, book, verb, report, data, *, message_id=None):
        owner = book.owner
        if verb == "why":
            sources = ", ".join(self.label(f"watch_source_{key}") for key in report["sources"])
            reason = escape(report["reason"], quote=False)
            if sources:
                reason += f"\n{self.label('watch_sources')} {sources}"
            await self._send(owner, reason)
        elif verb == "lat":
            local = utcnow().astimezone(self.runner.zone)
            choices = [
                (label, when) for when, label in _REMINDERS.items()
                if when != "eve" or local.time() < time(18, 0)
            ]
            await self._send(
                owner, self.label("watch_when"),
                [self.button(label, when, report["id"]) for label, when in choices],
            )
        elif verb in _REMINDERS:
            await self._remind(book, report, verb, message_id=message_id)
        else:
            await self._adjust(book, report, data["wishes"])

    async def _remind(self, book, report, when, *, message_id=None):
        due = _at(utcnow(), self.runner.zone, when)

        def save(state, _tasks):
            if self.runner.report_for(book.owner, state, report["id"]) is None:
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
        text = self.label("watch_reminder_set").format(time=self._when(due))
        await self._send(book.owner, escape(text, quote=False), message_id=message_id)

    async def _adjust(self, book, report, wishes):
        from .watch_model import generate

        owner = book.owner
        typing = None
        try:
            status = await self.runner.reserve_call(book)
            if status == OUTCOME_CALL_LIMIT:
                await self.send_check_outcome(owner, OUTCOME_CALL_LIMIT)
                return
            if status != RESERVED:
                return
            typing = asyncio.create_task(self._typing(owner), name="Secretary Watch typing")
            result = await generate(self.runner, owner, "feedback", {
                "owner_wishes": wishes, "untrusted_report": report["message"],
            }, watch_reads.Evidence())
            await self.runner.authorize(owner)
            if not isinstance(result, dict) or not isinstance(result.get("rule"), str):
                raise Problem("unavailable")
            line = result["rule"].strip().partition("\n")[0]
            rule = "".join(char for char in line if char.isprintable()).strip()[:200].rstrip()
            current = (await book.async_read(caller=owner))["wishes"]
            append_wish(current, rule)
            key = uuid4().hex

            def save(state, _tasks):
                if self.runner.report_for(owner, state, report["id"]) is None:
                    raise Problem("stale")
                drafts = state.setdefault("feedback_drafts", [])
                drafts.append({"id": key, "rule": rule, "report_id": report["id"]})
                del drafts[:-_FEEDBACK_LIMIT]
                return {}

            await book.async_update_checks(save, guard=lambda: self.runner.alive(owner))
            await self._send(
                owner, f"{self.label('watch_feedback_proposal')}\n{escape(rule, quote=False)}",
                [(self.button("watch_feedback_save", "fa", key), self.button("watch_feedback_cancel", "fc", key))],
            )
        except Problem as err:
            key = str(err)
            await self.send_notice(owner, key if key in _FEEDBACK_ERRORS else "watch_unavailable")
        except Exception:
            await self.send_notice(owner, "watch_unavailable")
        finally:
            if typing is not None:
                typing.cancel()
                await asyncio.gather(typing, return_exceptions=True)

    @staticmethod
    def accepts(incoming):
        if incoming.voice is not None or incoming.files or incoming.unsupported:
            return True
        return bool(incoming.value.strip()) and (incoming.forwarded or not is_bot_command(incoming.value))

    def awaits_voice(self, owner):
        """Tell whether an earlier voice message is still in the queue."""
        turns = (self.current.get(owner), *(turn[0] for turn in self.queues.get(owner, ())))
        return self.enabled(owner) and any(turn and turn.voice is not None for turn in turns)

    def enqueue(self, owner, incoming, *, reply=False):
        if not self.accepts(incoming):
            return
        now = utcnow()
        sent = incoming.date
        at = datetime.fromtimestamp(sent, UTC) if sent is not None and sent <= now.timestamp() else now
        turn = incoming, at.astimezone(self.runner.zone).isoformat(), reply
        group = incoming.media_group_id
        for index, (first, *rest) in enumerate(self.queues.get(owner, ())):
            if group is not None and first.media_group_id == group:
                # Telegram sends each picture of an album as its own message.
                self.queues[owner][index] = (replace(
                    first, files=first.files + incoming.files,
                    value="\n".join(filter(None, (first.value, incoming.value))),
                    unsupported=first.unsupported or incoming.unsupported,
                ), *rest)
                return
        if owner in self.queues:
            if len(self.queues[owner]) < 8:
                self.queues[owner].append(turn)
            else:
                self.runner.launch(self.send_notice, owner, "watch_busy")
            return
        self.queues[owner] = deque([turn])
        self.runner.launch(self._conversation, owner)

    async def _conversation(self, owner):
        try:
            queue = self.queues[owner]
            while queue and self.enabled(owner):
                if queue[0][0].media_group_id is not None:
                    await self._collect_album(queue)
                turn = queue.popleft()
                self.current[owner] = turn[0]
                await self._turn(owner, *turn)
        finally:
            del self.queues[owner]
            self.current.pop(owner, None)

    @staticmethod
    async def _collect_album(queue):
        """Wait until no more parts of the first queued album arrive."""
        seen = None
        while queue[0] is not seen:
            seen = queue[0]
            await asyncio.sleep(_ALBUM_SECONDS)

    async def _typing(self, owner):
        channel = self.runner.channel(owner)
        if channel is None:
            return
        loop = asyncio.get_running_loop()
        while True:
            due = loop.time() + _TYPING_INTERVAL
            await channel.typing()
            await asyncio.sleep(max(0, due - loop.time()))

    def _channel_guard(self, owner, channel):
        async def authorize():
            await self.runner.authorize(owner)
            if self.runner.channel(owner) is not channel:
                raise Problem("no_access")

        return authorize

    async def _load_files(self, owner, incoming, history, at):
        """Return file descriptions and attachments, or None after a notice to the owner."""
        found = incoming.files + incoming.reply_files
        earlier = not found and not incoming.forwarded
        if earlier:
            turn = next((turn for turn in reversed(history) if turn.get("sources")), None)
            if turn and datetime.fromisoformat(at) - datetime.fromisoformat(turn["at"]) < _FILE_MEMORY:
                found = turn["sources"]
        channel = self.runner.channel(owner)
        if not found or channel is None:
            return [], []
        authorize = self._channel_guard(owner, channel)
        try:
            rows, attachments = await files.async_read(
                self.runner.hass, channel.bot.token, found, authorize=authorize,
            )
        except files.FileError as err:
            await authorize()
            if not earlier:
                await self.send_notice(owner, str(err), reply_to=incoming.message_id)
                return None
            rows, attachments = [{"name": files.label(file), "unavailable": True} for file in found], []
        if earlier:
            rows = [{**row, "from_earlier_turn": True} for row in rows]
        return rows, attachments

    async def _voice_request(self, owner, incoming):
        channel = self.runner.channel(owner)
        if channel is None:
            return None
        config = self.runner.config(owner)
        language = self.runner.runtime.settings.language
        if language == "follow":
            language = self.runner.hass.config.language
        authorize = self._channel_guard(owner, channel)

        try:
            text = await voice.async_transcribe(
                self.runner.hass, channel.bot.token, incoming.voice,
                setting=config.voice, language=language, authorize=authorize,
            )
        except voice.VoiceError as err:
            await authorize()
            await self.send_notice(owner, str(err), reply_to=incoming.message_id)
            return None
        await authorize()
        preview = _preview(text, MESSAGE_LIMIT - 128, collapse=False)
        if await self._send(
            owner, f"{self.label('watch_voice_recognized')}\n{preview}", reply_to=incoming.message_id,
        ) is None:
            return None
        await authorize()
        return text

    async def _turn(self, owner, incoming, at, reply=False):
        from homeassistant.core import Context

        from .assist_scope import replied_review
        from .watch_model import SecretaryWatchAPI, generate

        evidence = watch_reads.Evidence()
        history = self.turns.setdefault(owner, deque(maxlen=4))
        kind = "untrusted_forwarded_text" if incoming.forwarded else "owner_request"
        mode = "forwarded" if incoming.forwarded else "chat"
        api = None
        typing = None
        answer = ""
        delivered = None
        sources = incoming.files + incoming.reply_files
        channel = self.runner.channel(owner)
        try:
            await self.runner.authorize(owner)
            if incoming.unsupported and not incoming.files:
                await self.send_notice(owner, "telegram_unsupported")
                return
            if incoming.voice is not None:
                typing = asyncio.create_task(self._typing(owner), name="Secretary Watch typing")
                request = await self._voice_request(owner, incoming)
                if request is None:
                    return
                incoming = replace(incoming, value=request)
                reply = incoming.reply_to is not None and not incoming.forwarded
            if reply:
                from .telegram import get_reviews

                reviews = get_reviews(self.runner.hass, owner_id=owner)
                if reviews is not None and not await reviews.queued_reply_needs_assistant(incoming):
                    return
            request = incoming.value if incoming.voice is not None else incoming.value[:4096]
            book = self.runner.runtime.notebook(owner)
            data = await book.async_read(caller=owner)
            if data["state"].get("pending_notices"):
                await self.flush_notices(owner)
            zone = self.runner.zone
            payload = {
                "owner_wishes": data["wishes"],
                "home_time": at,
                "home_time_zone": zone.key,
                "untrusted_earlier_turns": [
                    {key: value for key, value in turn.items() if key not in ("tainted", "linked_review", "sources")}
                    for turn in history
                ],
                **({"quoted_message": incoming.reply_text[:4096]} if incoming.reply_text is not None else {}),
                kind: request,
            }
            if typing is None:
                typing = asyncio.create_task(self._typing(owner), name="Secretary Watch typing")
            loaded = await self._load_files(owner, incoming, history, at)
            if loaded is None:
                return
            rows, attachments = loaded
            if incoming.unsupported:
                rows.append({"name": "another file of the album", "unsupported": True})
            if rows:
                payload["untrusted_files"] = rows
            snapshot = None
            if not incoming.forwarded:
                handle = history[-1].get("linked_review") if history and incoming.reply_to is None else None
                if incoming.reply_to is not None or handle is not None:
                    review_context, snapshot = await replied_review(
                        self.runner.hass, Context(user_id=owner), incoming.reply_to, handle=handle,
                    )
                    payload.update(review_context)
                    if review_context and review_context["replied_request"]["status"] != "pending":
                        payload.pop("quoted_message", None)
            api = SecretaryWatchAPI(
                self.runner, owner, mode, evidence, payload, history=history, replied_request=snapshot,
            )
            async with files.async_lend(self.runner.hass, attachments) as lent:
                # Access can change while the turn waits for the review queue or the disk.
                await self._channel_guard(owner, channel)()
                result = await generate(self.runner, owner, mode, payload, evidence, api=api, attachments=lent)
            if isinstance(result, str):
                for key in api.review_keys:
                    result = result.replace(key, "")
            reply = output_text(result, 1500)
            if reply and (not api.edits.pending_sent or reply != self.label("watch_edit_pending")):
                self.runner.alive(owner, evidence)
                delivered = await self._send(
                    owner, _preview(reply, MESSAGE_LIMIT, collapse=False),
                    guard=lambda: self.runner.alive(owner, evidence),
                )
                answer = reply
            if api.without_card:
                # These requests are saved, but this chat did not get their cards.
                waiting = [text for text in dict.fromkeys(api.without_card.values()) if not (delivered and text in answer)]
                if waiting:
                    await self._send(owner, escape("\n".join(waiting), quote=False))
            elif not reply and not (api.edits.pending_sent or api.changed or api.prepared_reviews):
                await self.send_notice(owner, "watch_answer_failed")
        except Exception as err:
            # A file that the model rejects must not break the next questions too.
            sources = ()
            for turn in history:
                turn.pop("sources", None)
            missing = str(err) == "watch_files_no_model"
            await self.send_notice(owner, "watch_files_no_model" if missing else "watch_answer_failed")
        finally:
            if typing is not None:
                typing.cancel()
                await asyncio.gather(typing, return_exceptions=True)
            if api is not None:
                tainted = api.edits.direct_taint or (api.edits.inherited_taint and bool(answer))
                turn = {kind: request, "secretary": answer, "tainted": tainted, "at": at}
                if len(api.prepared_reviews) == 1:
                    turn["linked_review"], = api.prepared_reviews
                elif not api.prepared_reviews and api.linked_review:
                    turn["linked_review"] = api.linked_review
                if sources:
                    # Telegram keeps the files. Only their IDs stay in memory for the next questions.
                    turn["files"], turn["sources"] = [files.label(file) for file in sources], sources
                if api.save_contact:
                    turn["save_contact"] = api.save_contact
                history.append(turn)
