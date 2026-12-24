"""Telegram HTML and inline keyboards. Provider text never supplies a button."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from html import escape
import json
import re

from .approvals import BUILTIN_ACTIONS, Decision, Proposal, Request
from .mail_model import Recipients
from .planner import MINUTE, Problem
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


def plain(value: str, limit: int = 0) -> str:
    """Show provider text in a list. It cannot format, link or address anything."""
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    if limit and len(text) > limit:
        text = text[:limit - 1] + "…"
    # A word joiner keeps Telegram from turning addresses, links and commands into buttons.
    return escape(re.sub(r"[/@#.:](?=\S)", "\\g<0>\u2060", text), quote=False)


def exact(value: str) -> str:
    """Show a value under review literally. Quote it if anything in it is invisible."""
    if value.isprintable() and value == " ".join(value.split()) and value:
        return f"<code>{escape(value, quote=False)}</code>"
    return quoted(value)


def block(value: str) -> str:
    """Keep the line breaks of a text under review."""
    text = value.replace("\r\n", "\n")
    if all(line.isprintable() for line in text.split("\n")) and text == text.strip():
        return f"<pre>{escape(text, quote=False)}</pre>"
    return quoted(value)


@dataclass(frozen=True)
class Row:
    """One entry of a list. Rows with the same day or group share a heading."""

    title: str
    start: date | datetime | None = None
    end: date | datetime | None = None
    sender: str = ""
    group: str = ""
    marked: bool = False
    deadline: bool = False


@dataclass(frozen=True)
class Listing:
    """A readable section. The place is a calendar name."""

    rows: tuple[Row, ...] = ()
    place: str = ""
    notes: tuple[str, ...] = ()


@dataclass
class Screen:
    text: str
    rows: list[str] = field(default_factory=list)

    def fits(self) -> bool:
        # Leave room for the bot's formatting. Never let a split detach approval.
        return len(self.text.encode("utf-16-le")) <= 4096 * 2


class Menu:
    def __init__(self, settings: Settings, language: str, tz: tzinfo = UTC) -> None:
        self.settings = settings
        self.language = language
        self.tz = tz

    def day(self, value: date, *, weekday: bool = False, relative: bool = True) -> str:
        """Name a day relative to today, or in full."""
        today = datetime.now(self.tz).date()
        months = self.label("months").split()
        text = f"{value.day} {months[value.month - 1]}"
        if value.year != today.year or not relative:
            text += f" {value.year}"
        near = {-1: "yesterday", 0: "today", 1: "tomorrow"}.get((value - today).days)
        if near and relative:
            return f"{self.label(near)}, {text}"
        if weekday:
            return f"{self.label('weekdays').split()[value.weekday()]}, {text}"
        return text

    def moment(self, value: str, zone: str = "") -> str:
        """Format a reviewed time in its own zone. Name a zone other than the home one.

        The card stays in the chat, so it never says "today" or "tomorrow".
        """
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return exact(value)
        text = f"{self.day(stamp.date(), weekday=True, relative=False)}, {self.clock(stamp)}"
        if stamp.utcoffset() is None:
            return text
        home = stamp.astimezone(self.tz)
        if home.replace(tzinfo=None) != stamp.replace(tzinfo=None) or (
            # The same wall time comes twice when clocks go back.
            home.replace(fold=0).utcoffset() != home.replace(fold=1).utcoffset()
        ):
            text += f" ({f'{escape(zone)}, ' if zone else ''}UTC{stamp:%:z})"
        return text

    @staticmethod
    def clock(stamp: datetime) -> str:
        text = f"{stamp:%H:%M}"
        if stamp.second or stamp.microsecond:
            text += f":{stamp.second:02d}"
        if stamp.microsecond:
            text += f".{stamp.microsecond:06d}"
        return text

    def timestamp(self, when: int, *, relative: bool = True) -> str:
        stamp = datetime.fromtimestamp(when, self.tz)
        return f"{self.day(stamp.date(), relative=relative)}, {stamp:%H:%M}"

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
        result: str | Listing | None,
        index: int,
        total: int,
    ) -> Screen:
        """Keep navigation available even for a single oversized target."""
        heading = f"<b>{self.titled(section)}</b>"
        if total > 1:
            heading += f" · {index + 1}/{total}"
        if isinstance(result, Listing):
            return self.back(self.listing(f"{heading}\n{plain(account, 128)}", section, result))
        lines = [heading, plain(account)]
        if calendar:
            lines.append(plain(calendar))
        if isinstance(result, str):
            text = "\n".join(map(plain, result.splitlines()))
            lines.append(text or self.label("empty"))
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

    def listing(self, heading: str, section: str, listing: Listing) -> str:
        """Group the rows by day or list. Cut only between entries."""
        text = heading + (f" · {plain(listing.place, 128)}" if listing.place else "")
        notes = "".join(f"\n\n{plain(note)}" for note in listing.notes)
        if section == "mail" and any(row.marked for row in listing.rows):
            notes += f"\n\n🔵 {self.label('mail_unread')}"
        if not listing.rows and not notes:
            return f"{text}\n\n{self.label('empty')}"
        previous = None
        for index, row in enumerate(listing.rows):
            group, entry = self.entry(section, row)
            if group != previous:
                entry = (f"<b>{group}</b>\n" if group else "") + entry
                previous, space = group, "\n\n"
            else:
                space = "\n\n" if row.sender else "\n"
            left = len(listing.rows) - index
            note = f"\n\n{self.label('more_rows')} · {left}"
            if not Screen(text + space + entry + notes + note).fits():
                return text + note + notes
            text += space + entry
        return text + notes

    def entry(self, section: str, row: Row) -> tuple[str, str]:
        title = plain(row.title, 160) or self.label(
            "no_subject" if section in ("mail", "drafts") else "untitled"
        )
        day = row.start.date() if isinstance(row.start, datetime) else row.start
        if section == "tasks":
            text = f"{'✅' if row.marked else '▫️'} {title}"
            if day:
                due = self.day(day)
                if row.deadline:
                    due = f"{self.label('due_by')} {due}"
                if day < datetime.now(self.tz).date() and not row.marked:
                    due = f"⚠️ {self.label('overdue')}, {self.day(day)}"
                text += f" — {due}"
            return plain(row.group, 80), text
        if day and section in ("agenda", "invitations"):
            # An event that began earlier is still part of today.
            day = max(day, datetime.now(self.tz).date())
        group = self.day(day, weekday=True) if day else ""
        group = group[:1].upper() + group[1:]
        if section in ("mail", "drafts"):
            if not row.sender:
                return group, f"• {title}"
            return group, f"{'🔵 ' if row.marked else ''}<b>{plain(row.sender, 80)}</b>\n{title}"
        if not isinstance(row.start, datetime):
            when = self.label("all_day")
            if isinstance(row.end, date) and (last := row.end - timedelta(days=1)) > day:
                when += f" {self.label('until')} {self.day(last)}"
        else:
            when = f"{row.start:%H:%M}"
            if isinstance(row.end, datetime):
                until = f"{row.end:%H:%M}"
                if row.end.date() != day:
                    until = f"{self.day(row.end.date())}, {until}"
                if row.start.date() < day:
                    when = f"{self.label('until')} {until}"
                else:
                    when += ("–" if row.end.date() == day else " – ") + until
        return group, f"• {when} — {title}"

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
        lines.append(f"<b>{self.titled('pending')}</b>")
        if not requests:
            lines.append(self.label("empty"))
        rows = []
        for i, request in enumerate(requests, 1):
            p = request.proposal
            name = self.label(p.feature)
            if request.uncertain:
                name = self.label("check")
            line = f"{i}. {name}"
            action = self.action(p)
            if p.meeting:
                # Details wait for a fresh check of the event and the owner's access.
                line = f"{i}. {name if request.uncertain else action}"
            elif action != p.action:
                line = f"{i}. {name if request.uncertain else action}"
                line += f" · {plain(p.account, 24)}\n{plain(p.title, 80)}"
            else:
                line += f" · {quoted(p.account[:24])} · {quoted(action[:32])}"
            lines.append(line)
            rows.append(f"{i}. {name}:{VIEW}{request.id}")
        rows.append(self.button("secretary"))
        screen = Screen("\n".join(lines), rows)
        if not screen.fits():
            screen.text = f"<b>{self.titled('pending')}</b>"
        return screen

    def recent(self, decisions: list[Decision]) -> Screen:
        lines = [f"<b>{self.titled('recent')}</b>"]
        if not decisions:
            lines.append(self.label("empty"))
        for d in decisions:
            action, when = self.action(d), self.timestamp(d.when)
            if action != d.action:
                lines.append(
                    f"\n{action} — {self.label(d.status)}\n{when} · {plain(d.account, 24)}"
                )
            else:
                lines.append(
                    f"\n{when} · {self.label(d.status)} · "
                    f"{quoted(d.account[:24])} · {quoted(action[:32])}"
                )
            if not Screen("\n".join(lines)).fits():
                lines.pop()
                break
        return self.back("\n".join(lines))

    def can_display(self, request: Request) -> bool:
        """Keep both review and recovery usable across language changes."""
        for language in ("en", "ru"):
            menu = Menu(replace(self.settings, language=language), language, self.tz)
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
        if p.builtin and not (request.uncertain and p.meeting):
            return self.back("\n".join(self.card(request, lines)))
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
            elif p.feature == "tasks" and p.source in ("google", "local"):
                if key == "source":
                    key, value = "task_source", self.label("task_" + p.source)
                elif key in ("scheduled", "deadline") and not value:
                    value = self.label("task_no_date")
            if value or key in ("content", "conflicts"):
                lines.append(f"{self.label(key)} · {quoted(value)}")
        expires = datetime.fromtimestamp(request.expires, UTC)
        lines.append(f"{self.label('expires')} · {expires:%Y-%m-%d %H:%M} UTC")
        return self.back("\n".join(lines))

    def card(self, request: Request, lines: list[str]) -> list[str]:
        """Lead with the change itself. Leave out identifiers and revisions."""
        p = request.proposal
        icon = ICONS["agenda" if p.feature == "calendars" else p.feature]
        lines = [f"{icon} <b>{self.action(p)}</b>", *lines, ""]

        def add(key: str, value: str) -> None:
            lines.append(f"{self.label(key)}: {value}")

        if p.feature == "mail":
            try:
                groups = list(Recipients.parse(p.destination).fields())
            except Problem:
                groups = [("destination", p.destination)]
            for label, group in groups:
                if group != "-":
                    add(label, exact(group))
        add("subject" if p.feature == "mail" else "name",
            exact(p.title) if p.title
            else self.label("no_subject" if p.feature == "mail" else "untitled"))
        if p.meeting:
            self.meeting(p, lines, add)
        elif p.feature == "tasks":
            store = self.label("task_" + p.source) if p.source in ("google", "local") else ""
            add("list_title", " · ".join(filter(None, (exact(p.list_title), store))))
            for key in ("scheduled", "deadline"):
                if value := getattr(p, key):
                    add(key, self.day(date.fromisoformat(value), weekday=True, relative=False))
                elif p.action == "edit":
                    add(key, self.label("task_no_date"))
            if p.content or p.action == "edit":
                lines.append(f"{self.label('content')}: {'' if p.content else '—'}".rstrip())
                if p.content:
                    lines.append(block(p.content))
        else:
            lines.append(block(p.content))
            add("source", exact(p.source))
        for conflict in p.conflicts:
            lines.append(f"⚠️ {self.label('conflicts')}: {exact(conflict)}")
        lines.append("")
        add("account", exact(p.account))
        if p.meeting:
            add("meeting_calendar", exact(p.destination))
        add("expires", self.timestamp(request.expires, relative=False))
        return lines

    def meeting(self, p: Proposal, lines: list[str], add: Callable[[str, str], None]) -> None:
        m = p.meeting
        zones = m.previous_zones if p.action != "reschedule" else ()
        add("start", self.moment(p.start, zones[0] if zones else p.time_zone))
        add("end", self.moment(p.end, zones[1] if zones else p.time_zone))
        elapsed = datetime.fromisoformat(p.end) - datetime.fromisoformat(p.start)
        minutes, remainder = divmod(elapsed, MINUTE)
        if remainder:
            seconds = f"{minutes * 60 + remainder.seconds}.{remainder.microseconds:06d}"
            add("meeting_duration_seconds", seconds.rstrip("0").rstrip("."))
        else:
            add("meeting_duration", str(minutes))
        if m.previous_start and p.action == "reschedule":
            old = m.previous_zones or ("", "")
            add("meeting_previous", (
                f"{self.moment(m.previous_start, old[0])} → {self.moment(m.previous_end, old[1])}"
            ))
        if p.content:
            add("meeting_location", exact(p.content))
        if p.attendees:
            add("attendees", ", ".join(map(exact, p.attendees)))
        for email, source, query, _ in m.proofs:
            text = exact(email) if source == "email" else f"{exact(query)} → {exact(email)}"
            add("meeting_" + source, text)
        if m.unchecked:
            lines.append(
                f"⚠️ {self.label('meeting_unchecked')}: {', '.join(map(exact, m.unchecked))}"
            )
        if not p.conflicts:
            lines.append(self.label(
                "meeting_release" if p.action in ("cancel", "decline")
                else "meeting_clear_known" if m.unchecked else "meeting_clear"
            ))
        if p.action != "create":
            add("meeting_scope", self.label("meeting_" + m.scope))
            if m.original:
                add("meeting_original", self.moment(m.original, p.time_zone))
        if m.responding_as:
            add("meeting_as", exact(m.responding_as))
        if p.action != "create" or p.attendees:
            add("meeting_notification", self.label("meeting_" + m.notification))
            add("meeting_source", exact(p.source))
