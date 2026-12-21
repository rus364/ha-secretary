"""Home Assistant boundary for the selected Telegram bot and private chat."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import timedelta
import logging
from typing import TYPE_CHECKING

from . import accounts, task_data
from .approvals import BUILTIN_ACTIONS, SECTIONS, Book, Handler, Proposal, Registration
from .planner import DOMAIN
from .review import Reviews
from .settings import Account, Settings, private_chat_id
from .telegram_ui import COMMAND, PREFIX, Menu, Screen

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Event, HomeAssistant

_LOGGER = logging.getLogger(__name__)
_SERVICE = f"{DOMAIN}.reviews"
_HANDLERS = f"{DOMAIN}.handlers"
BOT = "telegram_bot"


def register_handler(
    hass: HomeAssistant,
    account: str,
    feature: str,
    handler: Handler,
    *,
    profile: Account,
) -> Callable[[], None]:
    """Register against the adapter's connection, even before service setup."""
    return _register(hass, account, feature, profile, Registration(handler))


def register_builtin(
    hass: HomeAssistant, account: str, feature: str, handler: Handler, *, profile: Account,
) -> Callable[[], None]:
    """Claim only the eligible built-in's exact slot. Never restore a displaced handler."""
    if feature not in BUILTIN_ACTIONS:
        raise ValueError("Unsupported built-in approval handler")
    return _register(hass, account, feature, profile, Registration(handler, builtin=True))


def _register(hass, account, feature, profile, registration):
    if profile.connection is None:
        raise ValueError("A connected account profile is required")
    handlers = hass.data.setdefault(_HANDLERS, {})
    key = (account, feature, profile.connection)
    prior = handlers.get(key)
    handler = registration.handler
    if (
        (prior is not None and (prior.builtin or not registration.builtin))
        or feature not in SECTIONS.values()
        or not all(
            callable(f) for f in (handler.refresh, handler.execute, handler.reconcile)
        )
    ):
        raise ValueError("Duplicate or incomplete approval handler")
    handlers[key] = registration

    def unregister() -> None:
        if handlers.get(key) is registration:
            del handlers[key]

    return unregister


def get_reviews(hass: HomeAssistant) -> Reviews | None:
    """Look up at proposal time. An unbound service has no approval channel."""
    return hass.data.get(_SERVICE)


def _store(hass: HomeAssistant, entry_id: str):
    from homeassistant.helpers.storage import Store

    return Store(
        hass, 1, f"{DOMAIN}.approvals.{entry_id}", private=True, atomic_writes=True
    )


async def _persist(
    hass: HomeAssistant, entry_id: str, binding: dict | None, book: Book
) -> bool:
    """Check a fresh Store, including when invalidating a previous selection."""
    store = _store(hass, entry_id)
    if binding is None and not book.unresolved:
        await store.async_remove()
        return await _store(hass, entry_id).async_load() is None
    await store.async_save({"binding": binding, **book.dump()})
    saved = await _store(hass, entry_id).async_load()
    return (
        saved is not None
        and saved.get("binding") == binding
        and Book.load(saved) == book
    )


def _schedule_expiry(hass: HomeAssistant, reviews: Reviews) -> Callable[[], None]:
    from homeassistant.helpers.event import async_track_time_interval

    async def tick(_now) -> None:
        await reviews.expire()

    return async_track_time_interval(hass, tick, timedelta(minutes=1))


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


class Telegram:
    """Require the selected destination even when HA reuses a subentry ID."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry[Settings]) -> None:
        self.hass = hass
        self.entry = entry
        self.options = entry.options
        self.settings = entry.runtime_data
        self.binding = self.settings.telegram
        assert self.binding is not None
        self.chat_id = self.binding.chat_id
        self.identity = asdict(self.binding)
        self.closed = False
        self.revoked = False

    def selected(self, *, loaded: bool = False) -> bool:
        """Revoke a changed destination independently of approval Store cleanup."""
        entries = self.hass.config_entries
        if (
            self.revoked
            or self.entry.options is not self.options
            or entries.async_get_entry(self.entry.entry_id) is not self.entry
        ):
            return False
        bot = entries.async_get_entry(self.binding.bot_entry_id)
        if bot is not None and bot.domain == BOT:
            chat = bot.subentries.get(self.binding.chat_subentry_id)
            if chat and private_chat_id(chat) == self.chat_id:
                return not loaded or bot.state.value == "loaded"
        self.revoked = True
        entries.async_update_entry(
            self.entry, options={**self.options, "telegram": None}
        )
        return False

    def live(self) -> bool:
        return not self.closed and self.selected(loaded=True)

    @property
    def menu(self) -> Menu:
        return Menu(self.settings, self.hass.config.language)

    def registration(self, account: str, feature: str) -> Registration | None:
        profile = self.settings.accounts.get(account)
        if profile is None or profile.connection is None:
            return None
        key = (account, feature, profile.connection)
        return self.hass.data.get(_HANDLERS, {}).get(key)

    def handler(self, account: str, feature: str) -> Handler | None:
        registration = self.registration(account, feature)
        return registration.handler if registration else None

    async def has_task_receipt(self, key: str, p: Proposal) -> bool:
        """Check local ownership evidence before exposing an old task to a handler."""
        try:
            service, entry = accounts.connection(self.hass, p.account)
            if service is not self.entry or not p.matches(self.settings):
                return False
            async with asyncio.timeout(20), entry.runtime_data.task_lock:
                data = await task_data.load(self.hass, entry)
            return task_data.has_receipt(data, key, p)
        except Exception:
            return False

    async def users(self) -> set[str]:
        users = {
            u.id for u in await self.hass.auth.async_get_users()
            if u.is_active and not u.system_generated
        }
        return users if self.binding.owner_id in users and self.live() else set()

    async def send(self, screen: Screen) -> int | None:
        """Bind buttons only to a single positively acknowledged delivery."""
        if not screen.fits() or not self.live():
            return None
        try:
            response = await self.hass.services.async_call(
                BOT,
                "send_message",
                {
                    "config_entry_id": self.binding.bot_entry_id,
                    "chat_id": self.chat_id,
                    "message": screen.text,
                    "parse_mode": "html",
                    "disable_web_page_preview": True,
                    "inline_keyboard": screen.rows,
                },
                blocking=True,
                return_response=True,
            )
        except Exception:
            _LOGGER.warning("Secretary Telegram delivery failed")
            return None
        chats = response.get("chats") if isinstance(response, Mapping) else None
        if isinstance(chats, list) and len(chats) == 1 and self.live():
            sent = chats[0]
            if (
                isinstance(sent, Mapping)
                and _positive(sent.get("chat_id"))
                and sent["chat_id"] == self.chat_id
                and _positive(sent.get("message_id"))
            ):
                return sent["message_id"]
        _LOGGER.warning("Secretary could not verify Telegram delivery")
        return None

    def incoming(self, event: Event) -> tuple[str, int | None] | None:
        """Only direct local bot events can reach navigation or decisions."""
        data = event.data
        bot = data.get("bot")
        if (
            event.origin.value != "LOCAL"
            or event.context.user_id is not None
            or event.context.parent_id is not None
            or not isinstance(bot, Mapping)
            or bot.get("config_entry_id") != self.binding.bot_entry_id
            or not _positive(data.get("chat_id"))
            or not _positive(data.get("user_id"))
            or data["chat_id"] != self.chat_id
            or data["user_id"] != self.chat_id
            or not self.live()
        ):
            return None
        if event.event_type == "telegram_command":
            return (COMMAND, None) if data.get("command") == COMMAND else None
        if event.event_type == "telegram_text":
            value = data.get("text")
            if isinstance(value, str) and value.startswith("sec-"):
                return value, None
            return None
        if event.event_type != "telegram_callback":
            return None
        value = data.get("data")
        message = data.get("message")
        if (
            not isinstance(value, str)
            or (value != COMMAND and not value.startswith(PREFIX))
            or not isinstance(data.get("id"), str)
            or not data["id"]
            or not isinstance(message, Mapping)
            or not _positive(message.get("message_id"))
        ):
            return None
        chat = message.get("chat")
        if (
            not isinstance(chat, Mapping)
            or chat.get("type") != "private"
            or not _positive(chat.get("id"))
            or chat["id"] != self.chat_id
        ):
            return None
        return value, message["message_id"]

    async def answer(self, callback_id: str) -> None:
        """Dismiss the client's progress indicator without sending chat content."""
        try:
            await self.hass.services.async_call(
                BOT,
                "answer_callback_query",
                {
                    "config_entry_id": self.binding.bot_entry_id,
                    "callback_query_id": callback_id,
                    "message": self.menu.label("secretary"),
                },
                blocking=True,
            )
        except Exception:
            _LOGGER.warning("Secretary could not acknowledge a Telegram callback")

    async def save(self, book: Book) -> None:
        """Read back each transition before offering buttons or executing."""
        try:
            if not await _persist(self.hass, self.entry.entry_id, self.identity, book):
                raise RuntimeError("Approval state was not persisted")
        except BaseException:
            self.closed = True
            raise

    async def discard(self, book: Book) -> None:
        book.prune(None)
        if not await _persist(self.hass, self.entry.entry_id, None, book):
            _LOGGER.warning("Secretary could not clear the revoked approval store")


async def async_start(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> None:
    """Invalidate previous decisions before accepting events for a new binding."""
    options = entry.options
    data = await _store(hass, entry.entry_id).async_load()
    if options is not entry.options:
        return
    channel = Telegram(hass, entry) if entry.runtime_data.telegram else None
    if channel and not channel.selected():
        channel = None
    book = Book.load(data) if data else Book()
    if data:
        same = channel is not None and data.get("binding") == channel.identity
        changed = book.prune(entry.runtime_data if same else None)
        if changed or (not same and data.get("binding") is not None):
            binding = data["binding"] if same else None
            if not await _persist(hass, entry.entry_id, binding, book):
                _LOGGER.warning("Secretary could not verify approval store cleanup")
                return
    if channel is None:
        return
    reviews = Reviews(channel, book)
    await reviews.expire()
    if not channel.selected():
        if channel.revoked:
            await reviews.invalidate()
        return
    hass.data[_SERVICE] = reviews

    async def bot_updated(_hass: HomeAssistant, _bot: ConfigEntry) -> None:
        if not channel.selected() and channel.revoked:
            await reviews.invalidate()

    bot = hass.config_entries.async_get_entry(channel.binding.bot_entry_id)
    if bot is not None:
        entry.async_on_unload(bot.add_update_listener(bot_updated))
    entry.async_on_unload(_schedule_expiry(hass, reviews))
    for name in ("telegram_command", "telegram_callback", "telegram_text"):
        entry.async_on_unload(hass.bus.async_listen(name, reviews.receive))


async def async_stop(hass: HomeAssistant) -> None:
    if reviews := hass.data.pop(_SERVICE, None):
        await reviews.close()


async def async_remove(hass: HomeAssistant, entry_id: str) -> None:
    await _store(hass, entry_id).async_remove()
