"""Home Assistant transport for Secretary's configured bot and private channels."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import timedelta
import logging
from typing import TYPE_CHECKING

from . import accounts, task_data
from .approvals import BUILTIN_ACTIONS, SECTIONS, Book, Handler, Proposal, Registration
from .planner import DOMAIN
from .review import Reviews
from .settings import Account, Settings, _positive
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


def _allowed(bot: ConfigEntry, chat_id: int) -> bool:
    """Only an exact private destination in this bot's allowlist counts."""
    return isinstance(bot.subentries, Mapping) and any(
        subentry.subentry_type == "allowed_chat_ids"
        and isinstance(subentry.data, Mapping)
        and _positive(value := subentry.data.get("chat_id"))
        and value == chat_id
        for subentry in bot.subentries.values()
    )


class Telegram:
    """Route each authenticated owner through their own private binding."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry[Settings]) -> None:
        self.hass = hass
        self.entry = entry
        self.options = entry.options
        self.settings = entry.runtime_data
        bot = self.settings.telegram_bot
        assert bot is not None
        self.closed = False
        transport = self._matching_bot()
        self._transport_id = transport.entry_id if transport else None
        self.owners = {
            binding.chat_id: owner for owner, binding in self.settings.telegram_channels.items()
        }
        # Only routing identity belongs in the review store, never the bot credential.
        self.identity = {
            account: {
                "bot_id": bot.bot_id, "owner_id": binding.owner_id,
                "owner_nonce": profile.owner_nonce,
                "chat_id": binding.chat_id, "nonce": binding.nonce,
            }
            for account, profile in self.settings.accounts.items()
            if (binding := self.settings.telegram_for(profile.owner_id)) is not None
        }

    def _matching_bot(self) -> ConfigEntry | None:
        matches = [
            entry for entry in self.hass.config_entries.async_entries(BOT)
            if entry.domain == BOT and entry.unique_id == str(self.settings.telegram_bot.bot_id)
        ]
        return matches[0] if len(matches) == 1 else None

    def bot_entry(self, *, loaded: bool = False) -> ConfigEntry | None:
        """Only the pinned entry can deliver or revoke, even if the bot is recreated."""
        entries = self.hass.config_entries
        if (
            self.closed or self._transport_id is None or self.entry.options is not self.options
            or entries.async_get_entry(self.entry.entry_id) is not self.entry
        ):
            return None
        bot = self._matching_bot()
        if (
            bot is None or bot.entry_id != self._transport_id
            or (loaded and bot.state.value != "loaded")
        ):
            return None
        return bot

    def selected(self, owner: str | None, *, loaded: bool = False) -> str | None:
        """Return the interim transport ID only for the owner's allowed private chat."""
        binding = self.settings.telegram_for(owner)
        bot = self.bot_entry(loaded=loaded)
        if binding is None or bot is None:
            return None
        if not _allowed(bot, binding.chat_id):
            # An event can race the bot update listener. Invalidate the selection
            # as soon as we observe removal, even if the chat is later re-added.
            self.revoke_disallowed(bot)
            return None
        return bot.entry_id

    def revoke_disallowed(self, bot: ConfigEntry) -> None:
        """Replace only revoked channels and let service reload drain the queue."""
        revoked = {
            owner for chat, owner in self.owners.items() if not _allowed(bot, chat)
        }
        if not revoked:
            return
        channels = dict(self.options["telegram_channels"])
        for owner in revoked:
            del channels[owner]
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.options, "telegram_channels": channels}
        )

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

    async def users(self, owner: str) -> set[str]:
        users = {
            u.id for u in await self.hass.auth.async_get_users()
            if u.is_active and not u.system_generated
        }
        return users if owner in users and self.selected(owner, loaded=True) else set()

    async def send(self, owner: str, screen: Screen) -> int | None:
        """Bind buttons only to a single positively acknowledged delivery."""
        binding = self.settings.telegram_for(owner)
        transport = self.selected(owner, loaded=True)
        if binding is None or not screen.fits() or transport is None:
            return None
        try:
            response = await self.hass.services.async_call(
                BOT,
                "send_message",
                {
                    "config_entry_id": transport,
                    "chat_id": binding.chat_id,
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
        if (
            isinstance(chats, list) and len(chats) == 1
            and transport == self.selected(owner, loaded=True)
        ):
            sent = chats[0]
            if (
                isinstance(sent, Mapping)
                and _positive(sent.get("chat_id"))
                and sent["chat_id"] == binding.chat_id
                and _positive(sent.get("message_id"))
            ):
                return sent["message_id"]
        _LOGGER.warning("Secretary could not verify Telegram delivery")
        return None

    def incoming(self, event: Event) -> tuple[str, str, int | None] | None:
        """Only direct local bot events can reach navigation or decisions."""
        data = event.data
        bot = data.get("bot")
        if (
            event.origin.value != "LOCAL"
            or event.context.user_id is not None
            or event.context.parent_id is not None
            or not isinstance(bot, Mapping)
            or not _positive(data.get("chat_id"))
            or not _positive(data.get("user_id"))
            or data["chat_id"] not in self.owners
            or data["user_id"] != data["chat_id"]
        ):
            return None
        owner = self.owners[data["chat_id"]]
        transport = self.selected(owner, loaded=True)
        if transport is None or bot.get("config_entry_id") != transport:
            return None
        if event.event_type == "telegram_command":
            return (owner, COMMAND, None) if data.get("command") == COMMAND else None
        if event.event_type == "telegram_text":
            value = data.get("text")
            if isinstance(value, str) and value.startswith("sec-"):
                return owner, value, None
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
            or chat["id"] != data["chat_id"]
        ):
            return None
        return owner, value, message["message_id"]

    async def answer(self, owner: str, callback_id: str) -> None:
        """Dismiss the client's progress indicator without sending chat content."""
        transport = self.selected(owner, loaded=True)
        if transport is None:
            return
        try:
            await self.hass.services.async_call(
                BOT,
                "answer_callback_query",
                {
                    "config_entry_id": transport,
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


async def async_start(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> None:
    """Revoke only changed channels, keeping unresolved attempts for reconciliation."""
    options = entry.options
    data = await _store(hass, entry.entry_id).async_load()
    if options is not entry.options:
        return
    settings = entry.runtime_data
    channel = None
    if settings.telegram_bot and settings.telegram_channels:
        channel = Telegram(hass, entry)
        # Prune offline revocations before expiry can add them to shared history.
        if bot := channel.bot_entry():
            channel.revoke_disallowed(bot)
            if entry.options is not options:
                return
    book = Book.load(data) if data else Book()
    if data:
        previous = data.get("binding")
        identity = channel.identity if channel else None
        retained = {
            account for account, target in (identity or {}).items()
            if isinstance(previous, Mapping) and previous.get(account) == target
        }
        if book.prune(settings, retained) or previous != identity:
            if not await _persist(hass, entry.entry_id, identity, book):
                _LOGGER.warning("Secretary could not verify approval store cleanup")
                return
    if channel is None or entry.options is not options:
        return
    reviews = Reviews(channel, book)
    await reviews.expire()
    if entry.options is not options:
        return
    if bot := channel.bot_entry():
        # The allowlist may have changed during Store writes.
        channel.revoke_disallowed(bot)
        if entry.options is not options:
            return

        async def bot_updated(hass: HomeAssistant, updated: ConfigEntry) -> None:
            if channel.bot_entry() is updated:
                channel.revoke_disallowed(updated)

        entry.async_on_unload(bot.add_update_listener(bot_updated))
    else:
        # Keep expiry running, but never use an entry we could not watch at startup.
        channel._transport_id = None
    hass.data[_SERVICE] = reviews
    entry.async_on_unload(_schedule_expiry(hass, reviews))
    for name in ("telegram_command", "telegram_callback", "telegram_text"):
        entry.async_on_unload(hass.bus.async_listen(name, reviews.receive))


async def async_stop(hass: HomeAssistant) -> None:
    if reviews := hass.data.pop(_SERVICE, None):
        await reviews.close()


async def async_remove(hass: HomeAssistant, entry_id: str) -> None:
    await _store(hass, entry_id).async_remove()
