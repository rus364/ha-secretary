"""Message-scoped navigation and item selections for the private bot menu."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
import secrets

from .approvals import SECTIONS, Registration
from .telegram_ui import PAGE, Listing, choice_labels

Submission = Callable[[], Awaitable[None]]
_PAGE_SIZE = 20
_NAME_REFRESH_SECONDS = 5


@dataclass(frozen=True)
class PageButton:
    account: str
    registration: Registration | None
    open: Callable[[], Awaitable[Submission | None]]


@dataclass(frozen=True)
class Page:
    """Only the latest delivered browse screen can advance to a new target."""

    message_id: int
    section: str
    account: str
    registration: Registration | None
    buttons: dict[str, PageButton]


class Pages:
    def __init__(self, channel, send, retire_buttons, begin_action):
        self.current: Page | None = None
        self._channel = channel
        self._settings = channel.settings
        self._owner = channel.owner
        self._send = send
        self._retire_buttons = retire_buttons
        self._begin_action = begin_action
        self._refreshes: dict[Registration, asyncio.Task[None]] = {}

    def _finish_refresh(self, registration: Registration, task: asyncio.Task[None]) -> None:
        if self._refreshes.get(registration) is task:
            self._refreshes.pop(registration, None)
        if not task.cancelled():
            task.exception()

    def retire(self) -> None:
        if self.current is not None:
            self._retire_buttons(self.current)
            self.current = None

    async def open(self, message_id, value) -> Submission | None:
        if self.stale(message_id, value):
            return None
        button = self.current.buttons[value]
        self.retire()
        return await button.open()

    def targets(self, feature: str):
        for account, profile in self._settings.accounts.items():
            if profile.owner_id != self._owner:
                continue
            calendars = profile.calendars if feature == "calendars" else (None,)
            for calendar in calendars:
                if self._settings.can_read(
                    account, self._owner, feature, calendar=calendar
                ):
                    yield account, calendar

    async def browse(self, section: str, index: int = 0, *, picker: int | None = None) -> None:
        feature = SECTIONS[section]
        targets = list(self.targets(feature))
        if not 0 <= index < len(targets):
            return
        account, calendar = targets[index]
        registration = self._channel.registration(account, feature)
        if (
            not await self._channel.users(self._owner)
            or self._channel.registration(account, feature) is not registration
        ):
            return
        result = None
        if picker is None and registration and registration.handler.browse:
            try:
                result = await registration.handler.browse(section, calendar)
            except Exception:
                result = None
        if (
            not await self._channel.users(self._owner)
            or self._channel.registration(account, feature) is not registration
        ):
            return
        menu = self._channel.menu
        page = index // _PAGE_SIZE if picker is None else picker
        visible_accounts = dict.fromkeys(
            name for name, cid in targets[page * _PAGE_SIZE:(page + 1) * _PAGE_SIZE]
            if cid is not None
        )
        tasks = []
        for name in visible_accounts:
            other = self._channel.registration(name, feature)
            refresh = other.handler.refresh_calendar_names if other else None
            if other is None or refresh is None:
                continue
            task = self._refreshes.get(other)
            if task is None or task.done():
                task = asyncio.create_task(refresh())
                self._refreshes[other] = task
                task.add_done_callback(
                    lambda done, reg=other: self._finish_refresh(reg, done)
                )
            tasks.append(task)
        if tasks:
            await asyncio.wait(tasks, timeout=_NAME_REFRESH_SECONDS)
            if (
                not await self._channel.users(self._owner)
                or self._channel.registration(account, feature) is not registration
            ):
                return
        names = {}
        labels = []
        for name, cid in targets:
            if cid is None:
                labels.append(name)
            else:
                if name not in names:
                    other = self._channel.registration(name, feature)
                    known = other.handler.calendar_names if other else None
                    names[name] = known() if known else {}
                labels.append(names[name].get(cid) or menu.calendar_label(name, cid))
        buttons = {}
        numbered = []
        interactive = registration is not None and registration.builtin
        screen = (
            menu.target(
                section, account, calendar, result, index, len(targets),
                numbered if interactive else None, calendar_label=labels[index],
            )
            if picker is None else menu.back(menu.label("choose_calendar" if calendar else "choose_account"))
        )
        choices = []
        reserved = self._control_labels() | {str(i) for i in range(1, len(numbered) + 1)}
        visible_labels = choice_labels(labels, selected=index, reserved=reserved)
        for position, (label, (name, _)) in enumerate(zip(visible_labels, targets, strict=True)):
            choices.append((label, PageButton(
                name, self._channel.registration(name, feature), partial(self.browse, section, position),
            )))
        navigation = self._choice_buttons(
            buttons, choices, index // _PAGE_SIZE if picker is None else picker, account, registration,
            lambda page: self.browse(section, index, picker=page),
        )
        item_buttons = [
            self._page_button(buttons, str(i), PageButton(
                account, registration,
                partial(self._item, section, index, account, registration, row, result.place),
            ))
            for i, row in enumerate(numbered, 1)
        ]
        rows = [tuple(item_buttons[i:i + 5]) for i in range(0, len(item_buttons), 5)]
        if interactive and isinstance(result, Listing) and result.add:
            rows.append(self._page_button(buttons, menu.label("menu_add"), PageButton(
                account, registration, partial(self._add, section, index, account, registration, result.add),
            )))
        screen.rows[:0] = rows + navigation
        await self._show_page(screen, section, account, registration, buttons)

    @staticmethod
    def _page_button(buttons, label, button):
        token = PAGE + secrets.token_urlsafe(18)
        buttons[token] = button
        return f"{label}:{token}"

    def _control_labels(self):
        menu = self._channel.menu
        return {menu.label(key) for key in ("previous", "next", "menu_back", "menu_add", "home")} | {
            menu.titled(key) for key in ("pending", "secretary")
        }

    def _choice_buttons(self, buttons, choices, page, account, registration, navigate):
        start, end = page * _PAGE_SIZE, (page + 1) * _PAGE_SIZE
        rows = [
            self._page_button(buttons, label, button) for label, button in choices[start:end]
        ]
        menu = self._channel.menu
        controls = [
            self._page_button(buttons, menu.label(label), PageButton(
                account, registration, partial(navigate, target),
            ))
            for label, target in (("previous", page - 1), ("next", page + 1))
            if 0 <= target * _PAGE_SIZE < len(choices)
        ]
        return rows + ([tuple(controls)] if controls else [])

    async def _show_page(self, screen, section, account, registration, buttons):
        self.retire()
        if (
            not await self._channel.users(self._owner)
            or self._channel.registration(account, SECTIONS[section]) is not registration
        ):
            return
        if message_id := await self._send(screen):
            self.current = Page(message_id, section, account, registration, buttons)

    async def _item(self, section, index, account, registration, row, place):
        menu = self._channel.menu
        screen = menu.item(row, row.group or place or account)
        actions = ()
        if screen.fits():
            actions = await row.item()
        else:
            screen = menu.back(menu.label("too_long"))
        buttons = {}
        for action in actions:
            screen.rows.insert(len(buttons), self._page_button(
                buttons, menu.label(action.label), PageButton(
                    account, registration,
                    partial(self._begin_action, section, account, registration, action),
                ),
            ))
        screen.rows.insert(len(buttons), self._page_button(buttons, menu.label("menu_back"), PageButton(
            account, registration, partial(self.browse, section, index),
        )))
        await self._show_page(screen, section, account, registration, buttons)

    async def _add(self, section, index, account, registration, choices, page=0):
        if len(choices) == 1:
            await self._begin_action(section, account, registration, choices[0][1])
            return
        menu = self._channel.menu
        screen = menu.back(menu.label("choose_list"))
        buttons = {}
        labels = choice_labels((label for label, _ in choices), reserved=self._control_labels())
        options = [
            (label, PageButton(
                account, registration, partial(self._begin_action, section, account, registration, action),
            ))
            for label, (_, action) in zip(labels, choices, strict=True)
        ]
        screen.rows[:0] = self._choice_buttons(
            buttons, options, page, account, registration,
            partial(self._add, section, index, account, registration, choices),
        ) + [self._page_button(buttons, menu.label("menu_back"), PageButton(
            account, registration, partial(self.browse, section, index),
        ))]
        await self._show_page(screen, section, account, registration, buttons)

    def stale(self, message_id: int | None, value: str) -> bool:
        page = self.current
        if not page or page.message_id != message_id or value not in page.buttons:
            return True
        button = page.buttons[value]
        feature = SECTIONS[page.section]
        return (
            self._channel.registration(button.account, feature) is not button.registration
            or self._channel.registration(page.account, feature) is not page.registration
        )
