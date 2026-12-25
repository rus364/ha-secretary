"""Telegram HTML and inline keyboards. Provider text never supplies a button."""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from html import escape
import json
import re
import secrets
from unicodedata import normalize

from .approvals import BUILTIN_ACTIONS, Decision, Proposal, Request
from .contact_fields import MULTIPLE
from .emoji import SELECTABLE
from .mail_model import Recipients
from .planner import MINUTE, Problem
from .settings import Settings

COMMAND = "/secretary"
PREFIX = COMMAND + "_"
CALLBACK = "sec:"
WATCH_CALLBACK = CALLBACK + "w:"
MESSAGE_LIMIT = 4096
NAV = CALLBACK + "n"
VIEW = PREFIX + "view_"
DECIDE = CALLBACK + "d"
PAGE = CALLBACK + "p"
_BOT_COMMAND = re.compile(r"/[A-Za-z0-9_]{1,32}(?:@[A-Za-z0-9_]+)?(?=\s|$)")


def callback_token(prefix: str, hint: str = "", *, size: int = 12) -> str:
    """Prefix a random callback token with a non-secret routing hint."""
    return f"{prefix}{hint}.{secrets.token_urlsafe(size)}"


def parse_callback_token(value: str) -> tuple[str, str | None] | None:
    """Return the prefix and hint of a callback token.

    Legacy tokens without a dot remain valid input with an unknown hint.
    """
    for prefix in (DECIDE, NAV):
        if value.startswith(prefix):
            rest = value[len(prefix):]
            hint, dot, random = rest.partition(".")
            if dot and hint and random and "." not in random:
                return prefix, hint
            return prefix, None
    return None


ICONS = {
    "secretary": "🗓", "pending": "📥", "recent": "🕘",
    "agenda": "📅", "invitations": "🤝", "drafts": "📝", "mail": "✉️", "tasks": "☑️", "watch_title": "🔔",
    "contacts": "📇",
    "approve": "✅", "reject": "❌", "edit": "✏️", "edit_fields": "✏️", "defer": "⏳", "check": "🔎",
}


def is_bot_command(value: str) -> bool:
    return _BOT_COMMAND.match(value.lstrip()) is not None


# Python counts these as printable, but nothing is drawn for them.
_BLANK = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\u3164\uffa0\ufe00-\ufe0d"
    "\U000e0100-\U000e01ef]"
)


def _marked(text: str) -> list[tuple[str, bool]]:
    """Pair every character with whether the reader can see it."""
    result = []
    for index, char in enumerate(text):
        shown = char.isprintable() and not _BLANK.match(char)
        if char in "\ufe0e\ufe0f":
            # The selectors only change the look of an emoji or a keycap before them.
            base = text[index - 1] if index else " "
            shown = SELECTABLE.match(base) or (
                base in "0123456789#*" and text[index + 1:index + 2] == "\u20e3"
            )
        result.append((char, shown))
    return result


def _visible(text: str) -> bool:
    return all(shown for _, shown in _marked(text))


def _revealed(text: str) -> str:
    """Write every invisible character as its code."""
    return "".join(
        char if shown else json.dumps(char, ensure_ascii=True)[1:-1]
        for char, shown in _marked(text)
    )


def quoted(value: object) -> str:
    """Keep boundaries, whitespace and invisible formatting controls explicit."""
    text = _revealed(json.dumps(value, ensure_ascii=False))
    return f"<code>{escape(text, quote=False)}</code>"


def plain(value: str, limit: int = 0) -> str:
    """Show provider text in a list. It cannot format, link or address anything."""
    text = " ".join("".join(char if shown else " " for char, shown in _marked(value)).split())
    if limit and len(text) > limit:
        text = text[:limit - 1] + "…"
    # A word joiner keeps Telegram from turning addresses, links and commands into buttons.
    return escape(re.sub(r"[/@#.:](?=\S)", "\\g<0>\u2060", text), quote=False)


def exact(value: str) -> str:
    """Show a value under review literally. Quote it if anything in it is invisible."""
    if (
        value and _visible(value) and value == " ".join(value.split())
        # Only a quoted value starts with a quote.
        and not value.startswith('"')
    ):
        return f"<code>{escape(value, quote=False)}</code>"
    return quoted(value)


def block(value: str) -> str:
    """Keep the line breaks of a text under review."""
    text = value
    if not text.strip():
        return quoted(value)
    hidden = any(not shown for char, shown in _marked(text) if char != "\n")
    if hidden or re.search(r"\\[bfrtu]", text):
        # A code in the text itself must not look like a hidden character.
        text = "\n".join(_revealed(line.replace("\\", "\\\\")) for line in text.split("\n"))
    return f"<pre>{escape(text, quote=False)}</pre>"


@dataclass(frozen=True)
class MenuAction:
    label: str
    submit: Callable[[str], Awaitable[None]] = field(repr=False)
    prompt: str = ""


@dataclass(frozen=True)
class Row:
    """One entry of a list. Rows with the same day or group share a heading.

    A task can have a planned day, its start, and a deadline.
    """

    title: str
    start: date | datetime | None = None
    end: date | datetime | None = None
    sender: str = ""
    group: str = ""
    marked: bool = False
    deadline: date | None = None
    item: Callable[[], Awaitable[tuple[MenuAction, ...]]] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Listing:
    """A readable section. The place is a calendar name."""

    rows: tuple[Row, ...] = ()
    place: str = ""
    notes: tuple[str, ...] = ()
    add: tuple[tuple[str, MenuAction], ...] = ()


@dataclass
class Screen:
    text: str
    rows: list[str | tuple[str, ...]] = field(default_factory=list)
    force_reply: bool = False

    def fits(self) -> bool:
        # Leave room for the bot's formatting. Never let a split detach approval.
        return len(self.text.encode("utf-16-le")) <= MESSAGE_LIMIT * 2


def split_button(button: str) -> tuple[str, str]:
    """Split the callback suffix independently of punctuation in the label."""
    label, sep, token = button.rpartition(":" + CALLBACK)
    if sep and (":" not in token or token.startswith("w:")):
        return label, CALLBACK + token
    label, token = button.rsplit(":", 1)
    return label, token


def button_label(value: str) -> str:
    return " ".join("".join(char if shown else " " for char, shown in _marked(value)).split())


def choice_labels(
    names: Iterable[str], *, selected: int | None = None, reserved: Iterable[str] = (),
) -> list[str]:
    """Fit button labels while distinguishing matching names and controls."""
    mark = "✓ "
    labels = [button_label(name)[:60] or "…" for name in names]
    keys = [normalize("NFKC", label).casefold() for label in labels]
    counts = Counter(keys)
    used = {normalize("NFKC", button_label(label)).casefold() for label in reserved}
    numbers = {}
    result = []
    for index, (label, key) in enumerate(zip(labels, keys, strict=True)):
        number = numbers.get(key, 1)
        candidate = label
        # A name with a literal check mark needs a number to distinguish it from the selection.
        if (
            counts[key] > 1 or key in used
            or (selected is not None and index != selected and key.startswith(mark))
        ):
            while True:
                candidate = f"{number}. {label}"
                candidate_key = f"{number}. {key}"
                number += 1
                if candidate_key not in counts and candidate_key not in used:
                    break
            numbers[key] = number
            used.add(candidate_key)
        result.append(mark + candidate if index == selected else candidate)
    return result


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
        if home.replace(tzinfo=None) != stamp.replace(tzinfo=None) or self.repeated(home):
            text += f" ({f'{escape(zone)}, ' if zone else ''}UTC{stamp:%:z})"
        elif zone and zone != str(self.tz):
            # Another zone with the same offset today is still another booking.
            text += f" ({escape(zone)})"
        return text

    @staticmethod
    def repeated(stamp: datetime) -> bool:
        """The same wall time comes twice when clocks go back."""
        return stamp.replace(fold=0).utcoffset() != stamp.replace(fold=1).utcoffset()

    def hour(self, stamp: datetime) -> str:
        return f"{stamp:%H:%M}" + (f" (UTC{stamp:%:z})" if self.repeated(stamp) else "")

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
        return f"{self.day(stamp.date(), relative=relative)}, {self.hour(stamp)}"

    def label(self, key: str) -> str:
        if key in ("agenda", "pending", "unavailable", "expired"):
            key = f"telegram_{key}"
        return self.settings.message(key, self.language)

    def titled(self, key: str) -> str:
        """Icons help to find a section or a decision at a glance."""
        return f"{ICONS[key]} {self.label(key)}"

    def card_button(self, key: str, callback: str) -> str:
        label = self.titled(key) if key in ICONS else self.label(key)
        return f"{label}:{callback}"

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
        numbered: list[Row] | None = None,
        *,
        calendar_label: str | None = None,
    ) -> Screen:
        """Keep navigation available even for a single oversized target."""
        heading = f"<b>{self.titled(section)}</b>"
        if total > 1:
            heading += f" · {index + 1}/{total}"
        if isinstance(result, Listing):
            return self.back(self.listing(
                f"{heading}\n{plain(account, 128)}", section, result, numbered
            ))
        lines = [heading, plain(account)]
        if calendar:
            lines.append(plain(calendar_label or self.calendar_label(account, calendar)))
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

    def calendar_label(self, account: str, calendar: str) -> str:
        number = self.settings.accounts[account].calendars.index(calendar) + 1
        return f"{account} · {self.label('calendar_place')} {number}"

    def listing(
        self, heading: str, section: str, listing: Listing, numbered: list[Row] | None = None,
    ) -> str:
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
            is_numbered = numbered is not None and row.item is not None
            if is_numbered:
                entry = f"{len(numbered) + 1}. {entry.removeprefix('• ')}"
            # Names of different lists can look the same without invisible characters.
            if (group, row.group) != previous:
                entry = (f"<b>{group}</b>\n" if group else "") + entry
                previous, space = (group, row.group), "\n\n"
            else:
                space = "\n\n" if row.sender else "\n"
            left = len(listing.rows) - index
            note = f"\n\n{self.label('more_rows')} · {left}"
            if not Screen(text + space + entry + notes + note).fits():
                return text + note + notes
            if is_numbered and len(numbered) >= 40:
                return text + note + notes
            text += space + entry
            if is_numbered:
                numbered.append(row)
        return text + notes

    def item(self, row: Row, place: str) -> Screen:
        fallback = "task_untitled" if row.group else "untitled"
        lines = [exact(row.title) if row.title else self.label(fallback), exact(place)]
        for key, value in (("scheduled" if row.group else "start", row.start),
                           ("end", row.end), ("deadline", row.deadline)):
            if isinstance(value, datetime):
                shown = self.moment(value.isoformat())
            elif isinstance(value, date):
                shown = self.day(value, relative=False)
            else:
                continue
            lines.append(f"{self.label(key)}: {shown}")
        return self.back("\n".join(lines))

    def entry(self, section: str, row: Row) -> tuple[str, str]:
        fallback = {"mail": "no_subject", "drafts": "no_subject", "tasks": "task_untitled"}
        title = plain(row.title, 160) or self.label(fallback.get(section, "untitled"))
        start = row.start
        day = start.astimezone(self.tz).date() if isinstance(start, datetime) else start
        if section == "tasks":
            text = f"{'✅' if row.marked else '▫️'} {title}"
            dates = [self.day(day)] if day else []
            if row.deadline:
                dates.append(f"{self.label('due_by')} {self.day(row.deadline)}")
            due = row.deadline or day
            if due and due < datetime.now(self.tz).date() and not row.marked:
                dates.insert(0, f"⚠️ {self.label('overdue')}")
            if dates:
                text += f" — {' · '.join(dates)}"
            # A shortened name could look like the one of another list.
            return plain(row.group), text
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
            when = self.hour(row.start)
            if isinstance(row.end, datetime):
                until = self.hour(row.end)
                if row.end.date() != day:
                    until = f"{self.day(row.end.date())}, {until}"
                if row.start.date() < day:
                    when = f"{self.label('until')} {until}"
                else:
                    when += ("–" if row.end.date() == day else " – ") + until
        return group, f"• {when} — {title}"

    def action(self, item: Proposal | Decision) -> str:
        return self.known(item) or item.action

    def known(self, item: Proposal | Decision) -> str:
        """Describe an action of the built-in adapters. Others only have their own text."""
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
            if item.action == "delete" and not (
                item.caller_key if isinstance(item, Decision) else item.builtin
            ):
                return ""
            return self.label("task_" + item.action)
        if item.feature == "contacts" and item.action in BUILTIN_ACTIONS["contacts"]:
            return self.label("contact_" + item.action)
        return ""

    def request_summary(self, request: Request, *, uncertain: bool | None = None) -> str:
        """Name a request with its action, title and account when details are safe."""
        p = request.proposal
        known = self.known(p) if p.builtin else ""
        hidden = request.uncertain if uncertain is None else uncertain
        if hidden:
            return f"{known or self.label(p.feature)} · {self.label('check')}"
        if p.builtin is None:
            return f"{self.label(p.feature)} · {quoted(p.account[:24])} · {quoted(p.action[:32])}"
        title = p.contact.name if p.contact is not None else p.title
        if not title:
            title = self.label(
                "no_subject" if p.feature == "mail"
                else "task_untitled" if p.feature == "tasks"
                else "untitled"
            )
        parts = [known or quoted(p.action[:32]), plain(title, 80), plain(p.account, 24)]
        if p.meeting is not None:
            parts.append(self.moment(p.start, p.time_zone))
        return " · ".join(parts)

    def pending(self, requests: list[Request], notice: str = "", summary: str = "") -> Screen:
        lines = [self.label(notice)] if notice else []
        if summary:
            lines.append(summary)
        lines.append(f"<b>{self.titled('pending')}</b>")
        if not requests:
            lines.append(self.label("empty"))
        rows, left = [], 0
        for i, request in enumerate(requests, 1):
            p = request.proposal
            line = f"{i}. {self.request_summary(request)}"
            line += f"\n{self.label('expires')}: {self.timestamp(request.expires)}"
            # The buttons stay complete even if some descriptions don't fit.
            note = f"{self.label('more_rows')} · {len(requests) - i + 1}"
            if not left and Screen("\n".join((*lines, line, note))).fits():
                lines.append(line)
            else:
                left += 1
            if request.uncertain:
                label = self.label("check")
            elif p.builtin is None:
                label = self.label(p.feature)
            else:
                label = p.builtin and self.known(p) or p.action
            rows.append(f"{i}. {button_label(label)[:60] or '…'}:{VIEW}{request.id}")
        if left:
            lines.append(f"{self.label('more_rows')} · {left}")
        rows.append(self.button("secretary"))
        return Screen("\n".join(lines), rows)

    def recent(self, decisions: list[Decision]) -> Screen:
        lines = [f"<b>{self.titled('recent')}</b>"]
        if not decisions:
            lines.append(self.label("empty"))
        for i, d in enumerate(decisions):
            action, when = self.action(d), self.timestamp(d.when)
            if self.known(d):
                lines.append(
                    f"\n{action} — {self.label(d.status)}\n{when} · {plain(d.account, 24)}"
                )
            else:
                lines.append(
                    f"\n{when} · {self.label(d.status)} · "
                    f"{quoted(d.account[:24])} · {quoted(action[:32])}"
                )
            note = f"\n{self.label('more_rows')} · {len(decisions) - i}"
            if not Screen("\n".join((*lines, note))).fits():
                lines[-1] = note
                break
        return self.back("\n".join(lines))

    def can_display(self, request: Request) -> bool:
        """Keep both review and recovery usable across language changes."""
        for language in ("en", "ru"):
            menu = Menu(replace(self.settings, language=language), language, self.tz)
            if not menu.detail(request, "changed").fits():
                return False
            if request.proposal.contact and request.proposal.action != "delete":
                screen = menu.detail(request, "changed")
                if not replace(screen, text=f"{screen.text}\n\n{menu.label('review_reply_hint')}").fits():
                    return False
            if not menu.detail(replace(request, uncertain=True)).fits():
                return False
        return True

    def detail(self, request: Request, notice: str = "", *, conflict: bool = False) -> Screen:
        p = request.proposal
        if p.builtin is None:
            label = "task_legacy_check" if request.uncertain else "task_legacy"
            lines = [self.label(notice)] if notice else []
            lines.append(
                f"{self.label(label)}\n{quoted(p.account[:24])} · {quoted(self.action(p))}"
            )
            return self.back("\n".join(lines))
        lines = [self.label(notice)] if notice else []
        if p.contact:
            return self.back("\n".join(self.contact_card(request, lines)))
        if p.builtin and not (request.uncertain and p.meeting):
            if conflict and notice != "meeting_conflict":
                lines.insert(0, self.label("meeting_conflict"))
            screen = self.back("\n".join((*lines, *self.card(request, conflict=conflict))))
            if p.previous_content and not screen.fits():
                screen = self.back("\n".join((*lines, *self.card(request, shorten=True, conflict=conflict))))
            if conflict and not screen.fits():
                if notice == "telegram_outdated":
                    # The meeting matters more than this notice.
                    return self.detail(request, conflict=True)
                return self.back("\n".join(lines))
            return screen
        lines.append(self.label("uncertain" if request.uncertain else "review"))
        if request.uncertain and p.meeting:
            # Even the subject or location can repeat a contact's address.
            lines += [self.action(p), self.label("meeting_check")]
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

    def contact_value(self, key, value):
        if not value:
            return self.label("contact_empty")
        if key in MULTIPLE:
            return "\n".join(
                " · ".join(map(exact, filter(None, (entry.value, entry.label, *entry.types))))
                for entry in value
            )
        return block(value) if key in ("note", "other") or "\n" in value else exact(value)

    def contact_card(self, request, lines):
        p, review = request.proposal, request.proposal.contact
        lines.append(f"{ICONS['contacts']} <b>{self.action(p)}</b>")
        if request.uncertain:
            return [*lines, self.label("contact_uncertain")]
        lines.append(self.label("contact_already" if review.unchanged else "review"))
        lines.append(f"{self.label('account')}: {exact(p.account)}")
        # A Google account has one book without a name of its own.
        book = review.book or p.destination
        book_index = None
        if review.book or p.provider != "google":
            book_index = len(lines)
            lines.append(f"{self.label('contact_book')}: {exact(book)}")
        name_index = len(lines)
        name = exact(review.name) if review.name else self.label("untitled")
        lines.append(f"{self.label('name')}: {name}")
        expires = f"\n{self.label('expires')}: {self.timestamp(request.expires, relative=False)}"
        if p.action == "delete" and not review.incomplete:
            footer = self.label("contact_omitted").format(count=review.deletion_omitted + len(review.deletion))
            if not Screen("\n".join((*lines, footer, expires))).fits() and book_index is not None:
                lines[book_index] = f"{self.label('contact_book')}: {plain(book, 128)}"
            if not Screen("\n".join((*lines, footer, expires))).fits():
                shortened = exact(review.name[:128] + "…") if review.name else self.label("untitled")
                lines[name_index] = f"{self.label('name')}: {shortened}"
            return self._deletion_card(lines, review, expires)
        if review.incomplete:
            lines.append(self.label("contact_incomplete"))
        old, new = dict(review.before), dict(review.after)
        for key in dict.fromkeys((*old, *new)):
            lines.append(f"\n<b>{self.label('contact_field_' + key)}</b>")
            if p.action == "edit":
                lines.append(self.label("contact_before"))
            if key in old:
                lines.append(self.contact_value(key, old[key]))
            if p.action == "edit":
                lines.append(self.label("contact_after"))
            if key in new:
                lines.append(self.contact_value(key, new[key]))
        lines.append(expires)
        return lines

    def _deletion_card(self, lines, review, expires):
        def row(kind, label, value):
            title = exact(label) if label else self.label("contact_field_" + kind)
            if value == "":
                return title
            if value is None:
                return f"{title}: {self.label('contact_unreadable')}"
            return f"{title}: {exact(value)}" if "\n" not in value else f"{title}:\n{block(value)}"

        details = [row(*detail) for detail in review.deletion]
        if not review.deletion_omitted and Screen("\n".join((*lines, *details, expires))).fits():
            return [*lines, *details, expires]
        omitted = len(details) + review.deletion_omitted
        for detail in details:
            footer = self.label("contact_omitted").format(count=omitted - 1)
            if Screen("\n".join((*lines, detail, footer, expires))).fits():
                lines.append(detail)
                omitted -= 1
        if omitted:
            lines.append(self.label("contact_omitted").format(count=omitted))
        return [*lines, expires]

    def contact_result(self, request, result):
        header = [self.label("applied"), self.request_summary(request, uncertain=False),
                  self.label("contact_adjusted")]
        lines = list(header)
        stored = dict(result.stored)
        for key in result.adjusted:
            label = self.label("contact_field_" + key)
            value = self.contact_value(key, stored[key]) if key in stored else self.label("unavailable")
            lines.extend((f"<b>{label}</b>", value))
        screen = self.back("\n".join(lines))
        if screen.fits():
            yield screen
            return
        for key in result.adjusted:
            title = f"<b>{self.label('contact_field_' + key)}</b>"
            value = stored.get(key)
            if isinstance(value, tuple) and value:
                parts = (
                    exact(part) for entry in value
                    for part in (entry.value, entry.label, *entry.types) if part
                )
            elif isinstance(value, str) and value:
                # Split the source before escaping HTML so each message stays valid.
                parts = (block(value[i:i + 256]) for i in range(0, len(value), 256))
            else:
                parts = (self.label("unavailable" if value is None else "contact_empty"),)
            lines = [*header, title]
            for part in parts:
                if not Screen("\n".join((*lines, part))).fits():
                    yield self.back("\n".join(lines))
                    lines = [*header, title]
                lines.append(part)
            yield self.back("\n".join(lines))

    def task_day(self, value: str) -> str:
        if not value:
            return self.label("task_no_date")
        return self.day(date.fromisoformat(value), weekday=True, relative=False)

    def card(self, request: Request, *, shorten: bool = False, conflict: bool = False) -> list[str]:
        """Lead with the change itself. Leave out identifiers and revisions."""
        p = request.proposal
        icon = ICONS["agenda" if p.feature == "calendars" else p.feature]
        lines = [
            f"{icon} <b>{self.action(p)}</b>",
            self.label("uncertain" if request.uncertain else "review"),
            "",
        ]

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
        fallback = {"mail": "no_subject", "tasks": "task_untitled"}
        add("subject" if p.feature == "mail" else "name",
            exact(p.title) if p.title else self.label(fallback.get(p.feature, "untitled")))
        if p.previous_title is not None:
            add("previous_title", exact(p.previous_title) if p.previous_title else "—")
        if p.meeting:
            self.meeting(p, lines, add, conflict=conflict)
        elif p.feature == "tasks":
            store = self.label("task_" + p.source) if p.source in ("google", "local") else ""
            add("list_title", " · ".join(filter(None, (exact(p.list_title), store))))
            for key in ("scheduled", "deadline"):
                value, previous = getattr(p, key), getattr(p, "previous_" + key)
                if value or p.action in ("edit", "delete"):
                    now = "" if previous is None else (
                        f" · {self.label('previous_day')}: {self.task_day(previous)}"
                    )
                    add(key, self.task_day(value) + now)
            if p.content or p.action in ("edit", "delete"):
                lines.append(f"{self.label('content')}: {'' if p.content else '—'}".rstrip())
                if p.content:
                    lines.append(block(p.content))
            if p.previous_content is not None:
                old = p.previous_content
                if shorten:
                    # The old text must not crowd out the new one.
                    add("previous_content", quoted(old[:300]) + "…")
                else:
                    add("previous_content", f"\n{block(old)}" if old else "—")
        else:
            lines.append(block(p.content))
            add("source", exact(p.source))
        for conflict in p.conflicts:
            lines.append(f"⚠️ {self.label('conflicts')}: {exact(conflict)}")
        lines.append("")
        add("account", exact(p.account))
        if p.feature == "mail" and p.resource:
            add("reply_parent", exact(p.resource))
        if p.meeting:
            if p.meeting.calendar_name:
                add("calendar_place", exact(p.meeting.calendar_name))
            add("meeting_calendar", exact(p.destination))
        add("expires", self.timestamp(request.expires, relative=False))
        return lines

    def original(self, value: str) -> str:
        """The provider's key of an occurrence is in UTC. Show it in home time."""
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return exact(value)
        if stamp.utcoffset() is None:
            return self.moment(value)
        return self.moment(stamp.astimezone(self.tz).isoformat())

    def meeting(
        self, p: Proposal, lines: list[str], add: Callable[[str, str], None], *, conflict: bool = False,
    ) -> None:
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
        for proof in m.proofs:
            email, source, query = proof[:3]
            if source != "email":
                add("meeting_" + source, f"{exact(query)} → {exact(email)}")
        if m.unchecked:
            lines.append(
                f"⚠️ {self.label('meeting_unchecked')}: {', '.join(map(exact, m.unchecked))}"
            )
        if not conflict and not p.conflicts:
            lines.append(self.label(
                "meeting_release" if p.action in ("cancel", "decline")
                else "meeting_clear_known" if m.unchecked else "meeting_clear"
            ))
        if p.action != "create":
            add("meeting_scope", self.label("meeting_" + m.scope))
            if m.original:
                add("meeting_original", self.original(m.original))
        if m.responding_as:
            add("meeting_as", exact(m.responding_as))
        if p.action != "create" or p.attendees:
            add("meeting_notification", self.label("meeting_" + m.notification))
        if p.action != "create" or (p.attendees and p.source != p.destination):
            add("meeting_source", exact(p.source))
