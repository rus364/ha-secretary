"""Home Assistant boundary for the selected Telegram bot and private chat."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import timedelta
import logging
from typing import TYPE_CHECKING

from .approvals import SECTIONS, Book, Handler
from .planner import DOMAIN
from .review import Reviews
from .settings import Settings, private_chat_id
from .telegram_ui import COMMAND, PREFIX, Menu, Screen

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Event, HomeAssistant

_LOGGER = logging.getLogger(__name__)
_SERVICE = f"{DOMAIN}.reviews"
_HANDLERS = f"{DOMAIN}.handlers"
BOT = "telegram_bot"


def register_handler(
    hass: HomeAssistant, account: str, feature: str, handler: Handler
) -> Callable[[], None]:
    """Register on provider setup, independently of Secretary service reloads."""
    handlers = hass.data.setdefault(_HANDLERS, {})
    key = (account, feature)
    if (
        key in handlers
        or feature not in SECTIONS.values()
        or not all(
            callable(f) for f in (handler.refresh, handler.execute, handler.reconcile)
        )
    ):
        raise ValueError("Duplicate or incomplete approval handler")
    handlers[key] = handler

    def unregister() -> None:
        if handlers.get(key) is handler:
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


def _schedule_expiry(hass: HomeAssistant, reviews: Reviews) -> Callable[[], None]:
    from homeassistant.helpers.event import async_track_time_interval

    async def tick(_now) -> None:
        await reviews.expire()

    return async_track_time_interval(hass, tick, timedelta(minutes=1))


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


class Telegram:
    """Pin the actual chat behind the configured HA references at load time."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry[Settings]) -> None:
        self.hass = hass
        self.entry = entry
        self.options = entry.options
        self.settings = entry.runtime_data
        self.binding = self.settings.telegram
        assert self.binding is not None
        self.chat_id = self._destination()
        self.identity = {**asdict(self.binding), "chat_id": self.chat_id}
        self.closed = False

    def _destination(self, *, loaded: bool = False) -> int | None:
        bot = self.hass.config_entries.async_get_entry(self.binding.bot_entry_id)
        if (
            bot is None
            or bot.domain != BOT
            or (loaded and bot.state.value != "loaded")
        ):
            return None
        chat = bot.subentries.get(self.binding.chat_subentry_id)
        return private_chat_id(chat) if chat else None

    def live(self) -> bool:
        current = self.hass.config_entries.async_get_entry(self.entry.entry_id)
        return (
            not self.closed
            and self.chat_id is not None
            and self.entry.options is self.options
            and current is self.entry
            and self._destination(loaded=True) == self.chat_id
        )

    @property
    def menu(self) -> Menu:
        return Menu(self.settings, self.hass.config.language)

    def handler(self, account: str, feature: str) -> Handler | None:
        return self.hass.data.get(_HANDLERS, {}).get((account, feature))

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
        data = {"binding": self.identity, **book.dump()}
        try:
            await _store(self.hass, self.entry.entry_id).async_save(data)
            saved = await _store(self.hass, self.entry.entry_id).async_load()
            if (
                not saved
                or saved.get("binding") != self.identity
                or Book.load(saved) != book
            ):
                raise RuntimeError("Approval state was not persisted")
        except BaseException:
            self.closed = True
            raise


async def async_start(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> None:
    """Invalidate previous decisions before accepting events for a new binding."""
    store = _store(hass, entry.entry_id)
    channel = Telegram(hass, entry) if entry.runtime_data.telegram else None
    data = await store.async_load()
    book = Book.load(data) if data else Book()
    if data and (channel is None or data.get("binding") != channel.identity):
        book.disconnect()
        if book.unresolved:
            await store.async_save({"binding": None, **book.dump()})
        else:
            await store.async_remove()
    if channel is None:
        return
    reviews = Reviews(channel, book)
    await reviews.expire()
    hass.data[_SERVICE] = reviews

    async def bot_updated(_hass: HomeAssistant, _bot: ConfigEntry) -> None:
        if channel._destination() != channel.chat_id:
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
