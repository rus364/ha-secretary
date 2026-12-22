"""Telegram Bot API transport and ephemeral, bot-scoped owner pairing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
import re
import secrets
from time import monotonic

from .bounded import read_json
from .planner import DOMAIN, Problem
from .settings import TelegramBotConfig, _positive

_LOGGER = logging.getLogger(__name__)
_PAIRING = f"{DOMAIN}.pairing"
_UPDATE_LIMIT = 100  # Telegram's default and maximum getUpdates page size.
_PROBE_PAGES = 10
_MAX_BUFFERED = _UPDATE_LIMIT * _PROBE_PAGES
_USERNAME = re.compile(r"[a-zA-Z0-9_]+")


def _session(hass):
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    return async_get_clientsession(hass)


def _timeout(wait):
    from aiohttp import ClientTimeout

    return ClientTimeout(total=wait + 10, connect=5, sock_read=wait + 5)


async def _post(hass, token, method, payload, *, wait=0):
    """Keep response descriptions, request URLs and chained errors private."""
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_:-]+", token):
        raise Problem("invalid_token")
    error = "unavailable"
    try:
        async with _session(hass).post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload, timeout=_timeout(wait), allow_redirects=False,
        ) as response:
            if response.status == 409:
                error = "conflict"
            elif response.status in (401, 404):
                error = "invalid_token"
            elif response.status == 200:
                body = await read_json(response)
                if isinstance(body, dict) and body.get("ok") is True and "result" in body:
                    return body["result"]
    except Exception:
        # Raise outside the exception handler. Even __context__ can contain the URL.
        pass
    raise Problem(error)


async def async_get_me(hass, token: str) -> tuple[int, str]:
    result = await _post(hass, token, "getMe", {})
    if isinstance(result, dict) and _positive(result.get("id")):
        username = result.get("username")
        if isinstance(username, str) and _USERNAME.fullmatch(username) and username != token:
            return result["id"], username
    raise Problem("invalid_token")


async def async_set_my_commands(hass, token: str, commands: list[dict]) -> bool:
    return await _post(hass, token, "setMyCommands", {"commands": commands}) is True


async def _message(hass, token, chat_id, text, rows, message_id=None):
    if not _positive(chat_id) or (message_id is not None and not _positive(message_id)):
        return None
    keyboard = []
    for row in rows:
        label, data = row.rsplit(":", 1)
        keyboard.append([{"text": label, "callback_data": data}])
    payload = {
        "chat_id": chat_id, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": keyboard},
    }
    method = "sendMessage"
    if message_id is not None:
        method = "editMessageText"
        payload["message_id"] = message_id
    try:
        result = await _post(hass, token, method, payload)
    except Problem:
        return None
    if not isinstance(result, dict):
        return None
    chat, mid = result.get("chat"), result.get("message_id")
    if (
        isinstance(chat, dict) and _positive(chat.get("id")) and chat["id"] == chat_id
        and _positive(mid) and (message_id is None or mid == message_id)
    ):
        return mid
    return None


async def async_send_message(hass, token, chat_id, text, rows) -> int | None:
    return await _message(hass, token, chat_id, text, rows)


async def async_edit_message_text(hass, token, chat_id, message_id, text, rows) -> int | None:
    if message_id is None:
        return None
    return await _message(hass, token, chat_id, text, rows, message_id)


async def async_answer_callback_query(
    hass, token, callback_query_id, text, *, show_alert=False,
) -> bool:
    try:
        return await _post(hass, token, "answerCallbackQuery", {
            "callback_query_id": callback_query_id, "text": text, "show_alert": show_alert,
        }) is True
    except Problem:
        return False


async def async_get_updates(hass, token, *, offset=None, timeout=25) -> list[dict]:
    payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
    if offset is not None:
        payload["offset"] = offset
    result = await _post(hass, token, "getUpdates", payload, wait=timeout)
    if (
        not isinstance(result, list) or len(result) > _UPDATE_LIMIT
        or not all(
            isinstance(row, dict) and type(row.get("update_id")) is int and row["update_id"] >= 0
            for row in result
        )
    ):
        raise Problem("unavailable")
    return result


def private_chat(message, sender) -> int | None:
    """For callbacks the sender is the person tapping, not the message author."""
    if not isinstance(message, dict) or not isinstance(sender, dict):
        return None
    chat = message.get("chat")
    if (
        isinstance(chat, dict) and chat.get("type") == "private"
        and _positive(chat.get("id")) and _positive(sender.get("id"))
        and chat["id"] == sender["id"]
    ):
        return chat["id"]
    return None


def _label(sender: dict) -> str:
    username = sender.get("username")
    if isinstance(username, str) and _USERNAME.fullmatch(username):
        return "@" + username[:127]
    parts = (sender.get("first_name"), sender.get("last_name"))
    name = " ".join(part for part in parts if isinstance(part, str))
    return "".join(c for c in name if c.isprintable()).strip()[:128].rstrip()


@dataclass(repr=False)
class _Pairing:
    bot_id: int
    code: str | None
    expires: float
    match: tuple[int, str] | None = None


class PairingManager:
    """Keep pending deep links and unconfirmed recipients out of persistent storage."""

    def __init__(self) -> None:
        self.pending: dict[str, _Pairing] = {}
        self.running: set[int] = set()
        self.probe = asyncio.Lock()
        self.probe_offset: dict[int, int] = {}
        self.buffered: dict[int, list[dict]] = {}

    def current(self, owner: str, bot_id: int) -> _Pairing | None:
        pairing = self.pending.get(owner)
        if pairing and pairing.expires <= monotonic():
            del self.pending[owner]
        elif pairing and _positive(bot_id) and pairing.bot_id == bot_id:
            return pairing
        return None

    def receive(self, bot_id: int, update: dict) -> bool:
        """Return whether this update consumed a pairing code."""
        message = update.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("text"), str):
            return False
        sender = message.get("from")
        chat_id = private_chat(message, sender)
        if chat_id is None:
            return False
        text = message["text"].strip()
        for owner in tuple(self.pending):
            pairing = self.current(owner, bot_id)
            if pairing and pairing.code and text == "/start " + pairing.code:
                pairing.code = None
                pairing.match = chat_id, _label(sender)
                return True
        return False


def _manager(hass) -> PairingManager:
    if _PAIRING not in hass.data:
        hass.data[_PAIRING] = PairingManager()
    return hass.data[_PAIRING]


def start_pairing(hass, owner_id: str, bot_id: int, ttl_seconds: int = 600) -> str:
    if not isinstance(owner_id, str) or not owner_id.strip() or not _positive(bot_id):
        raise Problem("invalid_arguments")
    code = secrets.token_urlsafe(12)
    _manager(hass).pending[owner_id] = _Pairing(bot_id, code, monotonic() + ttl_seconds)
    return code


def check_pairing(hass, owner_id: str, bot_id: int) -> tuple[int, str] | None:
    pairing = _manager(hass).current(owner_id, bot_id)
    return pairing.match if pairing else None


def clear_pairing(hass, owner_id: str) -> None:
    _manager(hass).pending.pop(owner_id, None)


async def poll_pairing(hass, token: str, bot_id: int, owner_id: str) -> tuple[int, str] | None:
    """Page through a stopped bot's backlog, retaining updates for the poller."""
    manager = _manager(hass)
    async with manager.probe:
        for _ in range(_PROBE_PAGES):
            pairing = manager.current(owner_id, bot_id)
            if not pairing or pairing.match or bot_id in manager.running:
                break
            updates = await async_get_updates(
                hass, token, offset=manager.probe_offset.get(bot_id), timeout=0
            )
            unhandled = [row for row in updates if not manager.receive(bot_id, row)]
            full = len(updates) == _UPDATE_LIMIT
            if not full and len(unhandled) == len(updates):
                # Leave a short unmatched page on Telegram for the next probe.
                break
            # The next request confirms this page. Never evict work to advance.
            buffered = manager.buffered.setdefault(bot_id, [])
            if len(buffered) + len(unhandled) > _MAX_BUFFERED:
                break
            buffered.extend(unhandled)
            manager.probe_offset[bot_id] = max(row["update_id"] for row in updates) + 1
            if not full:
                break
        return check_pairing(hass, owner_id, bot_id)


def _watch_stop(hass, callback):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    return hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, callback)


class BotPoller:
    """One update consumer per bot, including while waiting out a Telegram conflict."""

    def __init__(
        self, hass, bot: TelegramBotConfig, dispatch: Callable[[dict], Awaitable[None]],
    ) -> None:
        self.hass = hass
        self.bot = bot
        self.dispatch = dispatch
        self.offset: int | None = None
        self._task: asyncio.Task | None = None
        self._unsubscribe = None

    def start(self, description: str) -> None:
        if self._task is not None:
            return
        manager = _manager(self.hass)
        if self.bot.bot_id in manager.running:
            raise Problem("conflict")
        self._unsubscribe = _watch_stop(self.hass, self._stopping)
        manager.running.add(self.bot.bot_id)
        try:
            self._task = self.hass.async_create_background_task(
                self._run(description), "Secretary Telegram polling"
            )
        except BaseException:
            manager.running.discard(self.bot.bot_id)
            self._unsubscribe()
            self._unsubscribe = None
            raise

    async def _stopping(self, _event) -> None:
        self._unsubscribe = None
        await self.async_stop()

    async def async_stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self._task is not None:
            task = self._task
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            if task is self._task:
                self._task = None
                _manager(self.hass).running.discard(self.bot.bot_id)

    async def _run(self, description: str) -> None:
        manager = _manager(self.hass)
        # Finish any probe already in flight. New probes now see this poller.
        async with manager.probe:
            pass
        try:
            await async_set_my_commands(self.hass, self.bot.token, [
                {"command": "secretary", "description": description},
            ])
        except Problem:
            _LOGGER.warning("Could not register the Secretary Telegram command")

        bot_id = self.bot.bot_id
        buffered = manager.buffered.get(bot_id, [])
        while buffered:
            # Keep the current page available if shutdown interrupts replay.
            await self._dispatch_batch(buffered[:_UPDATE_LIMIT])
            del buffered[:_UPDATE_LIMIT]
        manager.buffered.pop(bot_id, None)
        self.offset = manager.probe_offset.pop(bot_id, self.offset)
        await self._poll(manager)

    async def _dispatch(self, update: dict) -> None:
        try:
            await self.dispatch(update)
        except Exception:
            _LOGGER.warning("Secretary could not handle a Telegram update")

    async def _dispatch_batch(self, updates: list[dict]) -> None:
        """Run different chats concurrently and drain this page on cancellation."""
        async with asyncio.TaskGroup() as handlers:
            for update in updates:
                handlers.create_task(self._dispatch(update))

    async def _poll(self, manager: PairingManager) -> None:
        delay = 1
        next_warning = 0.0
        while True:
            try:
                updates = await async_get_updates(self.hass, self.bot.token, offset=self.offset)
            except Problem as err:
                if str(err) == "conflict":
                    if monotonic() >= next_warning:
                        _LOGGER.warning("Another consumer is polling the Secretary Telegram bot")
                        next_warning = monotonic() + 300
                    delay = max(30, delay)
                await asyncio.sleep(delay)
                delay = min(120, delay * 2)
                continue
            delay = 1
            if not updates:
                continue
            for update in updates:
                manager.receive(self.bot.bot_id, update)
            await self._dispatch_batch(updates)
            # Fetching with this offset acknowledges every update in the batch.
            self.offset = max(self.offset or 0, max(row["update_id"] for row in updates) + 1)
