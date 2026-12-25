"""Telegram Bot API transport and ephemeral, bot-scoped owner pairing."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import re
import secrets
from time import monotonic

from .bounded import read_bytes, read_json
from .documents import file_kind
from .planner import DOMAIN, Problem
from .settings import TelegramBotConfig, _positive
from .telegram_ui import CALLBACK, COMMAND, PREFIX, is_bot_command, split_button

_LOGGER = logging.getLogger(__name__)
_PAIRING = f"{DOMAIN}.pairing"
_UPDATE_LIMIT = 100  # Telegram's default and maximum getUpdates page size.
_PROBE_PAGES = 10
# Telegram retains updates for a day but may reset IDs after a week of silence.
_OFFSET_TTL = 5 * 24 * 60 * 60
_MAX_BUFFERED = _UPDATE_LIMIT * _PROBE_PAGES
_USERNAME = re.compile(r"[a-zA-Z0-9_]+")
_FILE_PATH = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*)*")
_MENU_COMMAND = re.compile(r"/(?:start|help)(?:@[A-Za-z0-9_]+)?")
_SERVICE_MESSAGES = frozenset((
    "pinned_message", "new_chat_members", "left_chat_member", "new_chat_title",
    "new_chat_photo", "delete_chat_photo", "group_chat_created",
    "supergroup_chat_created", "channel_chat_created", "migrate_to_chat_id",
    "migrate_from_chat_id", "message_auto_delete_timer_changed",
    "video_chat_scheduled", "video_chat_started", "video_chat_ended",
    "video_chat_participants_invited", "forum_topic_created", "forum_topic_edited",
    "forum_topic_closed", "forum_topic_reopened", "general_forum_topic_hidden",
    "general_forum_topic_unhidden", "proximity_alert_triggered", "boost_added",
    "chat_background_set", "giveaway_created", "giveaway_completed",
))
_MEDIA_MESSAGES = frozenset((
    "photo", "document", "sticker", "video", "video_note", "animation", "audio",
    "location", "venue", "contact", "poll", "dice", "game", "invoice",
    "successful_payment", "refunded_payment", "story", "passport_data", "web_app_data",
    "paid_media", "giveaway", "giveaway_winners", "users_shared", "chat_shared",
    "connected_website", "write_access_allowed",
))
FILE_BYTE_LIMIT = 20 * 1024 * 1024  # Bots cannot download more.
_DOWNLOAD_TIMEOUT = 60


class MessageRejected(Problem):
    """Telegram explicitly declined a sendMessage request."""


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
    rejected = False
    try:
        async with _session(hass).post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload, timeout=_timeout(wait), allow_redirects=False,
        ) as response:
            if response.status == 409:
                error = "conflict"
            elif response.status in (401, 404):
                error = "invalid_token"
            if method == "sendMessage" and response.status == 429:
                rejected = True
            elif method == "getFile" and response.status == 400:
                body = await read_json(response)
                if isinstance(body, dict) and "file is too big" in str(body.get("description")).lower():
                    error = "too_large"
            elif response.status == 200 or method == "sendMessage" and 400 <= response.status < 600:
                body = await read_json(response)
                if isinstance(body, dict):
                    if response.status == 200 and body.get("ok") is True and "result" in body:
                        return body["result"]
                    rejected = method == "sendMessage" and body.get("ok") is False
    except Problem as err:
        if str(err) == "partial":
            error = "too_large"
    except Exception:
        pass
    # Raise outside the exception handler. Even __context__ can contain the URL.
    raise (MessageRejected if rejected else Problem)(error)


async def async_get_me(hass, token: str) -> tuple[int, str]:
    result = await _post(hass, token, "getMe", {})
    if isinstance(result, dict) and _positive(result.get("id")):
        username = result.get("username")
        if isinstance(username, str) and _USERNAME.fullmatch(username) and username != token:
            return result["id"], username
    raise Problem("invalid_token")


async def async_set_my_commands(hass, token: str, commands: list[dict]) -> bool:
    return await _post(hass, token, "setMyCommands", {"commands": commands}) is True


async def _message(
    hass, token, chat_id, text, rows, message_id=None, *, force_reply=False, raise_rejected=False, reply_to=None,
):
    if (
        not _positive(chat_id) or (message_id is not None and not _positive(message_id))
        or (reply_to is not None and not _positive(reply_to))
    ):
        return None
    keyboard = []
    for row in rows:
        buttons = []
        for button in (row,) if isinstance(row, str) else row:
            label, data = split_button(button)
            if not 1 <= len(data.encode("utf-8")) <= 64:
                return None
            buttons.append({"text": label, "callback_data": data})
        keyboard.append(buttons)
    payload = {
        "chat_id": chat_id, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {"force_reply": True} if force_reply else {"inline_keyboard": keyboard},
    }
    method = "sendMessage"
    if message_id is not None:
        method = "editMessageText"
        payload["message_id"] = message_id
    elif reply_to is not None:
        payload["reply_parameters"] = {"message_id": reply_to}
    try:
        result = await _post(hass, token, method, payload)
    except Problem as err:
        if raise_rejected and isinstance(err, MessageRejected):
            raise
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


async def async_send_message(
    hass, token, chat_id, text, rows, *, force_reply=False, raise_rejected=False, reply_to=None,
) -> int | None:
    """Return the confirmed message ID, optionally surfacing a definite rejection."""
    return await _message(
        hass, token, chat_id, text, rows,
        force_reply=force_reply, raise_rejected=raise_rejected, reply_to=reply_to,
    )


async def async_send_chat_action(hass, token, chat_id, action="typing") -> bool:
    """Send a best-effort chat indicator to a private destination."""
    if not _positive(chat_id):
        return False
    try:
        async with asyncio.timeout(4):
            return await _post(hass, token, "sendChatAction", {
                "chat_id": chat_id, "action": action,
            }) is True
    except (Problem, TimeoutError):
        return False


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


async def async_get_updates(
    hass, token, *, offset=None, timeout=25, limit=None,
) -> list[dict]:
    payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
    if offset is not None:
        payload["offset"] = offset
    if limit is not None:
        payload["limit"] = limit
    result = await _post(hass, token, "getUpdates", payload, wait=timeout)
    maximum = _UPDATE_LIMIT if limit is None else min(limit, _UPDATE_LIMIT)
    if (
        not isinstance(result, list) or len(result) > maximum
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


def update_chat(update: dict) -> int | None:
    """Use the same private sender identity for scheduling and routing."""
    if "callback_query" in update:
        query = update["callback_query"]
        if isinstance(query, dict):
            return private_chat(query.get("message"), query.get("from"))
    elif isinstance(message := update.get("message"), dict):
        return private_chat(message, message.get("from"))
    return None


@dataclass(frozen=True)
class Incoming:
    chat_id: int
    value: str
    message_id: int | None = None
    callback_id: str | None = None
    reply_to: int | None = None
    reply_text: str | None = None
    forwarded: bool = False
    reply_from_bot: bool = False
    voice: Voice | None = None
    date: int | None = None
    unsupported: bool = False
    media_group_id: str | None = None
    files: tuple[File, ...] = ()
    reply_files: tuple[File, ...] = ()


@dataclass(frozen=True, repr=False)
class Voice:
    file_id: str
    duration: int
    file_size: int | None

    @classmethod
    def parse(cls, data: object) -> Voice | None:
        if not isinstance(data, dict):
            return None
        file_id, duration, size = data.get("file_id"), data.get("duration"), data.get("file_size")
        if (
            isinstance(file_id, str) and file_id.strip()
            and type(duration) is int and duration >= 0
            and ("file_size" not in data or type(size) is int and size >= 0)
        ):
            return cls(file_id, duration, size)
        return None


@dataclass(frozen=True, repr=False)
class File:
    """A photo or a document that Secretary or the model can read."""

    file_id: str
    kind: str
    name: str = ""
    file_size: int | None = None

    @classmethod
    def parse(cls, message: dict) -> tuple[File, ...]:
        """Return the largest photo size or a supported document."""
        kind, name = "image/jpeg", ""
        if "photo" in message:
            sizes = message["photo"]
            rows = [
                row for row in (sizes if isinstance(sizes, list) else ())
                if isinstance(row, dict) and _positive(row.get("width")) and _positive(row.get("height"))
            ]
            data = max(rows, key=lambda row: row["width"] * row["height"], default=None)
        else:
            data = message.get("document")
            if isinstance(data, dict):
                kind, name = file_kind(data.get("mime_type"), data.get("file_name")), data.get("file_name")
        if not isinstance(data, dict) or kind is None:
            return ()
        file_id, size = data.get("file_id"), data.get("file_size")
        if not isinstance(file_id, str) or not file_id.strip():
            return ()
        return cls(
            file_id, kind, name if isinstance(name, str) else "", size if type(size) is int and size >= 0 else None,
        ),


async def async_download_file(hass, token, file_id: str, *, limit: int = FILE_BYTE_LIMIT) -> bytes:
    """Download an in-memory file without exposing the token or the path in errors."""
    error = "unavailable"
    try:
        async with asyncio.timeout(_DOWNLOAD_TIMEOUT):
            result = await _post(hass, token, "getFile", {"file_id": file_id})
            path = result.get("file_path") if isinstance(result, dict) else None
            if not isinstance(path, str) or len(path) > 1024 or ".." in path or not _FILE_PATH.fullmatch(path):
                raise Problem("unavailable")
            size = result.get("file_size")
            if type(size) is int and size > limit:
                raise Problem("too_large")
            async with _session(hass).get(
                f"https://api.telegram.org/file/bot{token}/{path}",
                timeout=_timeout(_DOWNLOAD_TIMEOUT), allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise Problem("unavailable")
                if response.content_length is not None and response.content_length > limit:
                    raise Problem("too_large")
                return await read_bytes(response, limit)
    except Problem as err:
        if str(err) in ("partial", "too_large"):
            error = "too_large"
    except Exception:
        pass
    # The request URL and response may appear in the original exception.
    raise Problem(error)


def _forwarded(message: dict) -> bool:
    return message.get("is_automatic_forward") is True or any(
        field in message for field in (
            "forward_origin", "forward_from", "forward_from_chat", "forward_sender_name", "forward_date",
        )
    )


def _reply_fields(message: dict, bot_id: int | None, *, files: bool) -> dict:
    """Describe the quoted message of a reply."""
    reply = message.get("reply_to_message")
    if not isinstance(reply, dict) or not _positive(reply.get("message_id")):
        return {}
    quoted, author = reply.get("text", reply.get("caption")), reply.get("from")
    return {
        "reply_to": reply["message_id"],
        "reply_text": quoted if isinstance(quoted, str) else None,
        "reply_from_bot": (
            isinstance(author, dict) and author.get("is_bot") is True
            and _positive(author.get("id")) and author["id"] == bot_id
        ),
        "reply_files": File.parse(reply) if files else (),
    }


def parse_update(update: dict, *, allow_text: bool = False, bot_id: int | None = None) -> Incoming | None:
    """Recognize the same private commands, edits and callbacks for replay and delivery."""
    chat = update_chat(update)
    if chat is None:
        return None
    if "callback_query" in update:
        query = update["callback_query"]
        message, value, callback = query["message"], query.get("data"), query.get("id")
        if (
            _positive(message.get("message_id"))
            and isinstance(callback, str) and callback
            and isinstance(value, str) and (value == COMMAND or value.startswith((CALLBACK, PREFIX)))
        ):
            return Incoming(chat, value, message["message_id"], callback)
    else:
        message = update["message"]
        value = message.get("text")
        voice, files = None, ()
        group = message.get("media_group_id")
        group = group if isinstance(group, str) and 0 < len(group) <= 128 else None
        if "voice" in message:
            if not allow_text or not _positive(message.get("message_id")):
                return None
            voice = Voice.parse(message["voice"])
            if voice is not None:
                value = ""
        elif allow_text and _positive(message.get("message_id")) and (files := File.parse(message)):
            caption = message.get("caption")
            value = caption if isinstance(caption, str) else ""
        if isinstance(value, str):
            stamp = message.get("date")
            date = stamp if _positive(stamp) else None
            forwarded = _forwarded(message)
            if not forwarded and not files and (
                value.strip() == COMMAND or _MENU_COMMAND.fullmatch(value.strip())
            ):
                return Incoming(chat, COMMAND, date=date)
            if reply := _reply_fields(message, bot_id, files=allow_text):
                return Incoming(
                    chat, value, message_id=message["message_id"] if voice or files else None,
                    forwarded=forwarded, voice=voice, date=date,
                    media_group_id=group if files else None, files=files, **reply,
                )
            if voice or files:
                return Incoming(
                    chat, value, message_id=message["message_id"], forwarded=forwarded, voice=voice, date=date,
                    media_group_id=group if files else None, files=files,
                )
            if allow_text and value.strip() and (
                forwarded or (not is_bot_command(value) and not value.lstrip().startswith("sec-code "))
            ):
                return Incoming(chat, value, forwarded=forwarded, date=date)
            return None
        if not allow_text or not _positive(message.get("message_id")):
            return None
        if any(field in message for field in _SERVICE_MESSAGES):
            return None
        if not (
            "voice" in message or any(field in message for field in _MEDIA_MESSAGES)
            or "caption" in message or "media_group_id" in message
        ):
            return None
        stamp = message.get("date")
        caption = message.get("caption")
        return Incoming(
            # The caption of an album can belong to a part that Secretary cannot read.
            chat, caption if group and isinstance(caption, str) else "",
            message_id=message["message_id"] if group else None, unsupported=True, media_group_id=group,
            forwarded=bool(group) and _forwarded(message),
            **(_reply_fields(message, bot_id, files=True) if group else {}),
            date=stamp if _positive(stamp) else None,
        )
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
    code: str
    expires: float
    match: tuple[int, str] | None = None


def _offset_expired(seen_at: float | None) -> bool:
    return seen_at is None or monotonic() - seen_at >= _OFFSET_TTL


def _next_offset(current: int | None, updates: list[dict]) -> tuple[int, float]:
    return max(current or 0, max(row["update_id"] for row in updates) + 1), monotonic()


class PairingManager:
    """Keep pending deep links and unconfirmed recipients out of persistent storage."""

    def __init__(self) -> None:
        self.pending: dict[str, _Pairing] = {}
        self.running: set[int] = set()
        self.probe = asyncio.Lock()
        self.probe_offset: dict[int, tuple[int, float]] = {}
        self.buffered: dict[int, list[dict]] = {}
        self._next_size_warning = 0.0

    def get_offset(self, bot_id: int, *, pop: bool = False) -> tuple[int, float] | None:
        saved = self.probe_offset.get(bot_id)
        if saved is None:
            return None
        expired = _offset_expired(saved[1])
        if expired or pop:
            del self.probe_offset[bot_id]
        return None if expired else saved

    def smaller_page(self, limit: int) -> int | None:
        """Reduce the batch without skipping an update that cannot fit on its own."""
        if limit > 1:
            return max(1, limit // 2)
        now = monotonic()
        if now >= self._next_size_warning:
            _LOGGER.warning("A single Secretary Telegram update exceeds the response size limit")
            self._next_size_warning = now + 300
        return None

    def current(self, owner: str, bot_id: int, code: str | None = None) -> _Pairing | None:
        pairing = self.pending.get(owner)
        if pairing and pairing.expires <= monotonic():
            del self.pending[owner]
        elif (
            pairing and _positive(bot_id) and pairing.bot_id == bot_id
            and (code is None or pairing.code == code)
        ):
            return pairing
        return None

    def receive(self, bot_id: int, update: dict) -> bool:
        """Return whether this update consumed a pairing code."""
        message = update.get("message")
        if (
            not isinstance(message, dict) or "voice" in message
            or not isinstance(message.get("text"), str) or _forwarded(message)
        ):
            return False
        sender = message.get("from")
        chat_id = private_chat(message, sender)
        if chat_id is None:
            return False
        text = message["text"].strip()
        for owner in tuple(self.pending):
            pairing = self.current(owner, bot_id)
            if pairing and pairing.match is None and text == "/start " + pairing.code:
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


def has_pairing(hass, owner_id: str, bot_id: int, code: str) -> bool:
    return _manager(hass).current(owner_id, bot_id, code) is not None


def check_pairing(
    hass, owner_id: str, bot_id: int, code: str | None = None,
) -> tuple[int, str] | None:
    pairing = _manager(hass).current(owner_id, bot_id, code)
    return pairing.match if pairing else None


def clear_pairing(hass, owner_id: str, code: str | None = None) -> None:
    pending = _manager(hass).pending
    pairing = pending.get(owner_id)
    if pairing is not None and (code is None or pairing.code == code):
        del pending[owner_id]


async def poll_pairing(
    hass, token: str, bot_id: int, owner_id: str, code: str | None = None,
) -> tuple[int, str] | None:
    """Page through a stopped bot's backlog, retaining updates for the poller."""
    manager = _manager(hass)
    async with manager.probe:
        pages = 0
        limit = _UPDATE_LIMIT
        while pages < _PROBE_PAGES:
            pairing = manager.current(owner_id, bot_id, code)
            if not pairing or pairing.match or bot_id in manager.running:
                break
            saved = manager.get_offset(bot_id)
            offset = saved[0] if saved else None
            try:
                updates = await async_get_updates(
                    hass, token, offset=offset, timeout=0,
                    limit=limit if limit < _UPDATE_LIMIT else None,
                )
            except Problem as err:
                if str(err) != "too_large":
                    raise
                smaller = manager.smaller_page(limit)
                if smaller is None:
                    await asyncio.sleep(1)
                    break
                limit = smaller
                continue
            # Leave this page for the newer dialog if the challenge changed during the request.
            if manager.current(owner_id, bot_id, code) is not pairing:
                break
            pages += 1
            full = len(updates) == limit
            limit = _UPDATE_LIMIT
            matched = False
            replay = []
            for row in updates:
                if manager.receive(bot_id, row):
                    matched = True
                elif parse_update(row) is not None:
                    replay.append(row)
            if not full and not matched:
                # Leave a short unmatched page on Telegram for the next probe.
                break
            # The next request confirms this page. Never evict work to advance.
            buffered = manager.buffered.setdefault(bot_id, [])
            if len(buffered) + len(replay) > _MAX_BUFFERED:
                break
            buffered.extend(replay)
            manager.probe_offset[bot_id] = _next_offset(offset, updates)
            if not full:
                break
        return check_pairing(hass, owner_id, bot_id, code)


def _watch_stop(hass, callback):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    return hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, callback)


_Dispatch = Callable[[dict], Awaitable[bool | None]]
_FastStale = Callable[[dict], Awaitable[bool | None] | None]


class BotPoller:
    """One update consumer per bot, including while waiting out a Telegram conflict."""

    def __init__(
        self, hass, bot: TelegramBotConfig, dispatch: _Dispatch,
        *, fast_stale: _FastStale | None = None,
    ) -> None:
        self.hass = hass
        self.bot = bot
        self.dispatch = dispatch
        self.fast_stale = fast_stale
        self.offset: int | None = None
        self._offset_at: float | None = None
        self._stop_future: asyncio.Future[None] | None = None
        self._draining = False
        self._restart_required = False
        self._generation = 0
        self._poll_task: asyncio.Task | None = None
        self._queues: dict[int | None, deque[dict]] = {}
        self._workers: dict[asyncio.Task, bool] = {}  # True for a lock-free stale check.
        self._pending = 0  # Includes the update being handled by each worker.
        self._space = asyncio.Event()
        self._ready = asyncio.Event()
        self._ready.set()
        self._unsubscribe = None

    def start(self, description: str) -> None:
        if self._poll_task is not None:
            return
        manager = _manager(self.hass)
        if self.bot.bot_id in manager.running:
            raise Problem("conflict")
        self._unsubscribe = _watch_stop(self.hass, self._stopping)
        self._restart_required = False
        manager.running.add(self.bot.bot_id)
        try:
            self._poll_task = self.hass.async_create_background_task(
                self._run(description), "Secretary Telegram polling"
            )
        except BaseException:
            manager.running.discard(self.bot.bot_id)
            self._unsubscribe()
            self._unsubscribe = None
            raise

    def pause(self) -> bool:
        """Hold deliveries and report whether all work can resume in place."""
        if self.stopping:
            return False
        self._ready.clear()
        return not self._restart_required

    async def async_finish_stale_checks(self) -> None:
        """Let fast callbacks return refused updates before the old channels close."""
        checks = [worker for worker, stale in self._workers.items() if stale]
        if checks:
            await asyncio.gather(*checks, return_exceptions=True)

    def resume(
        self, dispatch: _Dispatch, *, fast_stale: _FastStale | None = None,
    ) -> None:
        self.dispatch = dispatch
        self.fast_stale = fast_stale
        self._generation += 1
        self._ready.set()

    async def _stopping(self, _event) -> None:
        self._unsubscribe = None
        await self.async_stop(drain=True)

    @property
    def stopping(self) -> bool:
        return self._stop_future is not None

    async def async_stop(self, *, drain: bool = False) -> None:
        if self._stop_future is not None:
            await asyncio.shield(self._stop_future)
            return
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        poll = self._poll_task
        if poll is None:
            return
        manager = _manager(self.hass)
        bot_id = self.bot.bot_id
        self._stop_future = asyncio.get_running_loop().create_future()
        self._draining = drain
        try:
            poll.cancel()
            if drain:
                # A probe started before this poller may still be filling the buffer.
                async with manager.probe:
                    self._enqueue(manager.buffered.pop(bot_id, []))
            else:
                # Take unstarted work before yielding to the active workers.
                waiting = []
                for queue in self._queues.values():
                    waiting.extend(queue)
                    queue.clear()
                if waiting:
                    self._pending -= len(waiting)
                    self._buffer(waiting)
            self._expire_offset()
            if self.offset is not None and self._offset_at is not None:
                manager.probe_offset[bot_id] = self.offset, self._offset_at
                self.offset = self._offset_at = None
            self._ready.set()

            # Cancelling this gather also cancels the workers. Cancelling just
            # the long poll lets active approvals finish their Store transitions.
            await asyncio.gather(poll, *self._workers, return_exceptions=True)
            if not poll.cancelled():
                poll.result()
        finally:
            self._draining = False
            self._poll_task = None
            manager.running.discard(bot_id)
            self._stop_future.set_result(None)
            self._stop_future = None

    def _buffer(self, updates: list[dict]) -> None:
        """Merge queued work and late refusals in Telegram update order."""
        buffered = _manager(self.hass).buffered.setdefault(self.bot.bot_id, [])
        buffered.extend(updates)
        buffered.sort(key=lambda row: row["update_id"])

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
        if saved := manager.get_offset(bot_id, pop=True):
            self.offset, self._offset_at = saved
        buffered = manager.buffered.get(bot_id, [])
        while buffered:
            limit = await self._capacity()
            if self._restart_required:
                # A refusal was merged back into this same backlog while we waited.
                return
            self._enqueue(buffered[:limit])
            del buffered[:limit]
        manager.buffered.pop(bot_id, None)
        await self._poll(manager)

    async def _capacity(self) -> int:
        """A refused update can reclaim its slot before the fetch loop wakes."""
        while self._pending >= _UPDATE_LIMIT:
            self._space.clear()
            await self._space.wait()
        return _UPDATE_LIMIT - self._pending

    def _enqueue(self, updates: list[dict]) -> None:
        for update in updates:
            stale = None
            if self._ready.is_set() and self.fast_stale is not None:
                try:
                    stale = self.fast_stale(update)
                except Exception:
                    _LOGGER.warning("Secretary could not check a Telegram callback. Queuing it")
            self._pending += 1
            if stale is not None:
                worker = asyncio.create_task(
                    self._stale_worker(update, stale, self._generation),
                    name="Secretary Telegram stale callback",
                )
            else:
                chat = update_chat(update)
                if chat in self._queues:
                    self._queues[chat].append(update)
                    continue
                self._queues[chat] = deque([update])
                worker = asyncio.create_task(self._worker(chat), name="Secretary Telegram chat")
            self._workers[worker] = stale is not None
            worker.add_done_callback(self._workers.pop)

    async def _worker(self, chat: int | None) -> None:
        queue = self._queues[chat]
        try:
            while queue:
                if not self._ready.is_set():
                    await self._ready.wait()
                    continue
                update = queue.popleft()
                generation = self._generation
                if not await self._handle(update):
                    self._retry(update, generation, queue)
        finally:
            del self._queues[chat]

    async def _stale_worker(
        self, update: dict, stale: Awaitable[bool | None], generation: int,
    ) -> None:
        if not await self._handle(update, stale):
            self._retry(update, generation)

    def _retry(
        self, update: dict, generation: int, queue: deque[dict] | None = None,
    ) -> None:
        """Replay only during registry replacement, never spin on a closed owner."""
        if self.stopping:
            if not self._draining:
                self._buffer([update])
        elif not self._ready.is_set() or self._generation != generation:
            if queue is None:
                # Fast stale checks have no chat worker of their own.
                self._enqueue([update])
            else:
                queue.appendleft(update)
                self._pending += 1
        else:
            # Core replaced the options before the reload listener could pause us.
            # Only startup replays the shared buffer, even for channel-only changes.
            self._restart_required = True
            self._buffer([update])

    async def _handle(self, update: dict, stale: Awaitable[bool | None] | None = None) -> bool:
        try:
            result = await (stale if stale is not None else self.dispatch(update))
            return result is not False
        except asyncio.CancelledError:
            # A cancelled provider operation need not cancel its chat worker.
            if asyncio.current_task().cancelling():
                raise
            _LOGGER.warning("Secretary Telegram update was interrupted")
        except Exception:
            _LOGGER.warning("Secretary could not handle a Telegram update")
        finally:
            self._pending -= 1
            self._space.set()
        return True

    def _expire_offset(self) -> None:
        if self.offset is not None and _offset_expired(self._offset_at):
            self.offset = self._offset_at = None

    async def _poll(self, manager: PairingManager) -> None:
        delay = 1
        next_warning = 0.0
        limit = _UPDATE_LIMIT
        while True:
            limit = min(limit, await self._capacity())
            self._expire_offset()
            try:
                updates = await async_get_updates(
                    self.hass, self.bot.token, offset=self.offset,
                    limit=limit if limit < _UPDATE_LIMIT else None,
                )
            except Problem as err:
                if str(err) == "too_large":
                    smaller = manager.smaller_page(limit)
                    if smaller is not None:
                        limit = smaller
                        continue
                elif str(err) == "conflict":
                    if monotonic() >= next_warning:
                        _LOGGER.warning("Another consumer is polling the Secretary Telegram bot")
                        next_warning = monotonic() + 300
                    delay = max(30, delay)
                await asyncio.sleep(delay)
                delay = min(120, delay * 2)
                continue
            delay = 1
            limit = _UPDATE_LIMIT
            if not updates:
                continue
            # The next poll acknowledges this batch. Queue it without yielding.
            self.offset, self._offset_at = _next_offset(self.offset, updates)
            for update in updates:
                manager.receive(self.bot.bot_id, update)
            self._enqueue(updates)
