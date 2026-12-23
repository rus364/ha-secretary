"""Telegram HTML and inline keyboards. Provider text never supplies a button."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from html import escape
import json

from .approvals import BUILTIN_ACTIONS, Decision, Proposal, Request
from .mail_model import Recipients
from .planner import MINUTE
from .settings import Settings

COMMAND = "/secretary"
PREFIX = COMMAND + "_"
NAV = PREFIX + "nav_"
VIEW = PREFIX + "view_"
DECIDE = PREFIX + "do_"
PAGE = PREFIX + "page_"
ICONS = {
    "secretary": "🗓", "pending": "📥", "recent": "🕘",
    "agenda": "📅", "invitations": "🤝", "drafts": "📝", "mail": "✉️", "tasks": "☑️",
    "approve": "✅", "reject": "❌", "edit": "✏️", "defer": "⏳", "check": "🔎",
}


def quoted(value: object) -> str:
    """Keep boundaries, whitespace and invisible formatting controls explicit."""
    text = json.dumps(value, ensure_ascii=False)
    visible = "".join(
        c if c.isprintable() else json.dumps(c, ensure_ascii=True)[1:-1]
        for c in text
    )
    return f"<code>{escape(visible, quote=False)}</code>"


def timestamp(when: int) -> str:
    return datetime.fromtimestamp(when, UTC).strftime("%Y-%m-%d %H:%M UTC")


@dataclass
class Screen:
    text: str
    rows: list[str] = field(default_factory=list)

    def fits(self) -> bool:
        # Leave room for the bot's formatting. Never let a split detach approval.
        return len(self.text.encode("utf-16-le")) <= 4096 * 2


class Menu:
    def __init__(self, settings: Settings, language: str) -> None:
        self.settings = settings
        self.language = language

    def label(self, key: str) -> str:
        if key in ("agenda", "pending", "unavailable", "expired"):
            key = f"telegram_{key}"
        return self.settings.message(key, self.language)

    def titled(self, key: str) -> str:
        """Icons help to find a section or a decision at a glance."""
        return f"{ICONS[key]} {self.label(key)}"

    def button(self, key: str) -> str:
        data = COMMAND if key == "secretary" else PREFIX + key
        return f"{self.titled(key)}:{data}"

    def home(self, sections: Iterable[str]) -> Screen:
        return Screen(
            f"<b>{self.titled('secretary')}</b>\n{self.label('home')}",
            [self.button(key) for key in ("pending", *sections, "recent")],
        )

    def back(self, text: str) -> Screen:
        return Screen(text, [self.button("pending"), self.button("secretary")])

    def target(
        self,
        section: str,
        account: str,
        calendar: str | None,
        result: str | None,
        index: int,
        total: int,
    ) -> Screen:
        """Keep navigation available even for a single oversized target."""
        heading = self.titled(section)
        if total > 1:
            heading += f" · {index + 1}/{total}"
        lines = [heading, quoted(account)]
        if calendar:
            lines.append(quoted(calendar))
        if isinstance(result, str):
            lines.append(quoted(result) if result else self.label("empty"))
        elif section == "tasks" and self.settings.accounts[account].provider == "yandex":
            lines.append(self.label("task_yandex"))
            lines.append(self.label("unavailable"))
        else:
            lines.append(self.label("unavailable"))
        screen = self.back("\n".join(lines))
        if not screen.fits():
            lines[-1] = self.label("summary_too_long")
            screen.text = "\n".join(lines)
            if not screen.fits():
                screen.text = f"{heading}\n{lines[-1]}"
        return screen

    def action(self, item: Proposal | Decision) -> str:
        if (
            item.feature == "mail" and item.action in BUILTIN_ACTIONS["mail"]
            and (isinstance(item, Decision) or item.builtin)
        ):
            return self.label(item.action)
        if (
            item.feature == "calendars" and item.action in BUILTIN_ACTIONS["calendars"]
            and (item.meeting_key if isinstance(item, Decision) else item.meeting)
        ):
            if item.action == "create" and (
                item.calendar_solo if isinstance(item, Decision) else not item.attendees
            ):
                return self.label("meeting_create_solo")
            return self.label("meeting_" + item.action)
        if item.feature == "tasks" and item.action in BUILTIN_ACTIONS["tasks"]:
            return self.label("task_" + item.action)
        return item.action

    def pending(self, requests: list[Request], notice: str = "") -> Screen:
        lines = [self.label(notice)] if notice else []
        lines.append(self.titled("pending"))
        if not requests:
            lines.append(self.label("empty"))
        rows = []
        for i, request in enumerate(requests, 1):
            p = request.proposal
            name = self.label(p.feature)
            if request.uncertain:
                name = self.label("check")
            line = f"{i}. {name}"
            if not p.meeting:
                line += f" · {quoted(p.account[:24])} · {quoted(self.action(p)[:32])}"
            lines.append(line)
            rows.append(f"{i}. {name}:{VIEW}{request.id}")
        rows.append(self.button("secretary"))
        screen = Screen("\n".join(lines), rows)
        if not screen.fits():
            screen.text = self.titled("pending")
        return screen

    def recent(self, decisions: list[Decision]) -> Screen:
        lines = [self.titled("recent")]
        if not decisions:
            lines.append(self.label("empty"))
        for d in decisions:
            lines.append(
                f"{timestamp(d.when)} · {self.label(d.status)} · "
                f"{quoted(d.account[:24])} · {quoted(self.action(d)[:32])}"
            )
            if not Screen("\n".join(lines)).fits():
                lines.pop()
                break
        return self.back("\n".join(lines))

    def can_display(self, request: Request) -> bool:
        """Keep both review and recovery usable across language changes."""
        for language in ("en", "ru"):
            menu = Menu(replace(self.settings, language=language), language)
            if not menu.detail(request, "changed").fits():
                return False
            if not menu.detail(replace(request, uncertain=True)).fits():
                return False
        return True

    def detail(self, request: Request, notice: str = "") -> Screen:
        p = request.proposal
        if p.builtin is None:
            label = "task_legacy_check" if request.uncertain else "task_legacy"
            return self.back(
                f"{self.label(label)}\n{quoted(p.account[:24])} · {quoted(self.action(p))}"
            )
        lines = [self.label(notice)] if notice else []
        lines.append(self.label("uncertain" if request.uncertain else "review"))
        if request.uncertain and p.meeting:
            # Even the subject or location can repeat a contact's address.
            lines.append(self.label("meeting_check"))
            return self.back("\n".join(lines))
        for key in (
            "action",
            "account",
            "provider",
            "feature",
            "source",
            "destination",
            "list_title",
            "resource",
            "title",
            "attendees",
            "start",
            "end",
            "time_zone",
            "scheduled",
            "deadline",
            "content",
            "conflicts",
            "revision",
        ):
            value = getattr(p, key)
            if key == "feature":
                value = self.label(p.feature)
            elif key == "action":
                value = self.action(p)
            elif key == "destination" and p.feature == "mail" and p.builtin:
                # Custom destinations are opaque, even when they look like our envelope.
                lines.extend(
                    quoted(f"{self.label(label)}: {group}")
                    for label, group in Recipients.parse(value).fields()
                )
                continue
            elif p.feature == "tasks" and p.source in ("google", "local"):
                if key == "source":
                    key, value = "task_source", self.label("task_" + p.source)
                elif key in ("scheduled", "deadline") and not value:
                    value = self.label("task_no_date")
            if p.meeting:
                if p.meeting.previous_zones and p.action != "reschedule":
                    if key == "time_zone":
                        continue
                    if key in ("start", "end"):
                        zone = p.meeting.previous_zones[0 if key == "start" else 1]
                        value = f"{value} [{zone}]"
                if key == "revision" and p.action == "create":
                    value = "new"  # The organizer proof stays private.
                elif key == "source":
                    key = "meeting_source"
                elif key == "destination":
                    key = "meeting_calendar"
                elif key == "title" and not value:
                    value = self.label("untitled")
                elif key == "content":
                    key = "meeting_location"
                elif key == "conflicts" and not value:
                    if p.meeting.unchecked:
                        guests = quoted(", ".join(p.meeting.unchecked))
                        lines.append(f"⚠️ {self.label('meeting_unchecked')} · {guests}")
                    value = self.label(
                        "meeting_release" if p.action in ("cancel", "decline")
                        else "meeting_clear_known" if p.meeting.unchecked else "meeting_clear"
                    )
            if value or key in ("content", "meeting_location", "conflicts"):
                lines.append(f"{self.label(key)} · {quoted(value)}")
        if m := p.meeting:
            elapsed = datetime.fromisoformat(p.end) - datetime.fromisoformat(p.start)
            minutes, remainder = divmod(elapsed, MINUTE)
            duration = ("meeting_duration", minutes)
            if remainder:
                seconds = f"{minutes * 60 + remainder.seconds}.{remainder.microseconds:06d}"
                duration = ("meeting_duration_seconds", seconds.rstrip("0").rstrip("."))
            for key, value in (
                duration,
                ("meeting_scope", self.label("meeting_" + m.scope)),
                ("meeting_original", m.original),
                ("meeting_as", m.responding_as),
            ):
                if value:
                    lines.append(f"{self.label(key)} · {quoted(value)}")
            if p.action != "create" or p.attendees:
                notification = self.label("meeting_" + m.notification)
                lines.append(f"{self.label('meeting_notification')} · {quoted(notification)}")
            if m.previous_start and p.action == "reschedule":
                start, end = m.previous_start, m.previous_end
                if m.previous_zones:
                    start = f"{start} [{m.previous_zones[0]}]"
                    end = f"{end} [{m.previous_zones[1]}]"
                lines.append(
                    f"{self.label('meeting_previous')} · {quoted(start)} → {quoted(end)}"
                )
            for email, source, query, _ in m.proofs:
                label = self.label("meeting_" + source)
                text = quoted(email) if source == "email" else f"{quoted(query)} → {quoted(email)}"
                lines.append(f"{label} · {text}")
        lines.append(f"{self.label('expires')} · {timestamp(request.expires)}")
        return self.back("\n".join(lines))
