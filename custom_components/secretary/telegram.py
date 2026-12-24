"""Private Telegram channels, registration and durable per-owner approval books."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, timedelta
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from . import accounts, task_data, telegram_bot_api as api
from .approvals import BUILTIN_ACTIONS, FEATURES, Book, Handler, Proposal, Registration
from .planner import DOMAIN, Problem
from .providers import digest
from .review import Reviews
from .settings import Account, Settings, TelegramBinding
from .telegram_ui import WATCH_CALLBACK, Menu, Screen

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_SERVICE = f"{DOMAIN}.reviews"
_HANDLERS = f"{DOMAIN}.handlers"
_RELOADING = f"{DOMAIN}.reloading_poller"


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
        or feature not in FEATURES or feature == "contacts" and not registration.builtin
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


def get_reviews(
    hass: HomeAssistant, account: str | None = None, *, owner_id: str | None = None,
) -> Reviews | None:
    """Require an explicit selection. Never fall through to a different owner."""
    runtime = hass.data.get(_SERVICE)
    if runtime is None:
        return None
    if account is not None:
        assigned = runtime.settings.owner_for(account)
        if owner_id is not None and assigned != owner_id:
            return None
        owner_id = assigned
    return runtime.reviews.get(owner_id)


def all_reviews(hass: HomeAssistant) -> tuple[Reviews, ...]:
    runtime = hass.data.get(_SERVICE)
    return tuple(runtime.reviews.values()) if runtime else ()


def watch_channel(hass, owner):
    """Use the paired destination independently of approval Store health."""
    runtime = hass.data.get(_SERVICE)
    if runtime:
        if reviews := runtime.reviews.get(owner):
            return reviews._channel
        return runtime.unavailable_channels.get(owner)
    return None


def _store_prefix(entry_id: str) -> str:
    return f"{DOMAIN}.approvals.{entry_id}."


def _store(hass: HomeAssistant, entry_id: str, suffix: str = "owners"):
    from homeassistant.helpers.storage import Store

    return Store(
        hass, 1, _store_prefix(entry_id) + suffix, private=True, atomic_writes=True
    )


def _owner_key(key: object) -> bool:
    return isinstance(key, str) and re.fullmatch("[0-9a-f]{64}", key) is not None


def _owner_index(data: object) -> set[str]:
    if data is None:
        return set()
    if (
        not isinstance(data, dict) or not isinstance(data.get("owners"), list)
        or not all(_owner_key(key) for key in data["owners"])
    ):
        raise RuntimeError("Invalid approval store index")
    return set(data["owners"])


async def _persist(
    hass: HomeAssistant, entry_id: str, key: str, binding: dict | None, book: Book,
    *, resolved: str | None = None, block: bool = False,
) -> bool:
    """Check a fresh Store before exposing a resolved attempt to other queues."""
    snapshot = book
    if resolved is not None:
        snapshot = replace(
            book, unresolved=book.unresolved.copy(), meeting_callers=book.meeting_callers.copy()
        )
        prior = snapshot.unresolved.pop(resolved)
        snapshot.meeting_callers.pop(resolved, None)
        if block:
            digests = tuple(sorted(prior.confirmed_digests()))
            if not digests:
                return False
            snapshot.blocked = book.blocked.copy()
            snapshot.blocked[resolved] = digests
    store = _store(hass, entry_id, key)
    if binding is None and not snapshot.unresolved and not snapshot.blocked:
        await store.async_remove()
        verified = await _store(hass, entry_id, key).async_load() is None
    else:
        await store.async_save({"binding": binding, **snapshot.dump()})
        saved = await _store(hass, entry_id, key).async_load()
        verified = (
            saved is not None
            and saved.get("binding") == binding
            and Book.load(saved) == snapshot
        )
    if verified and resolved is not None:
        book.unresolved = snapshot.unresolved
        book.meeting_callers = snapshot.meeting_callers
        if block:
            book.blocked = snapshot.blocked
    return verified


def _schedule_expiry(hass: HomeAssistant, reviews: Reviews) -> Callable[[], None]:
    from homeassistant.helpers.event import async_track_time_interval

    async def tick(_now) -> None:
        await reviews.expire()

    return async_track_time_interval(hass, tick, timedelta(minutes=1))


@dataclass
class _OwnerBook:
    """Serialize Store changes even when the former owner has no active chat."""

    book: Book
    channel: Telegram | None
    lock: asyncio.Lock | None = None  # Unverified books can only block retries.


class _Runtime:
    def __init__(self, settings: Settings, poller: api.BotPoller | None) -> None:
        self.settings = settings
        self.reviews: dict[str, Reviews] = {}
        self.unavailable_channels: dict[str, Telegram] = {}
        self.books: dict[str, _OwnerBook] = {}
        self.unreadable_books: set[str] = set()
        self.owners = {b.chat_id: owner for owner, b in settings.telegram_channels.items()}
        self.poller = poller

    def _route(self, update: dict) -> tuple[Reviews, api.Incoming] | None:
        bot = self.settings.telegram_bot
        if incoming := api.parse_update(
            update, allow_text=self.settings.watch_enabled(), bot_id=bot.bot_id if bot else None,
        ):
            reviews = self.reviews.get(self.owners.get(incoming.chat_id))
            if reviews:
                return reviews, incoming
        return None

    def _unavailable(self, update: dict) -> tuple[Telegram, api.Incoming] | None:
        if incoming := api.parse_update(update):
            if incoming.callback_id is not None:
                channel = self.unavailable_channels.get(self.owners.get(incoming.chat_id))
                if channel is not None:
                    return channel, incoming
        return None

    async def _answer_unavailable(self, channel: Telegram, incoming: api.Incoming) -> bool:
        if not channel.selected(channel.owner):
            return channel.closed
        if incoming.callback_id is None or incoming.chat_id != channel.chat_id:
            return True
        users = await channel.users(channel.owner)
        if not users:
            return channel.closed or channel.selected(channel.owner)
        if incoming.value.startswith(WATCH_CALLBACK):
            from .watch import get_runtime

            runtime = get_runtime(channel.hass)
            if runtime and runtime.entry is channel.entry:
                runtime.runner.launch(runtime.runner.chat.callback, channel.owner, incoming)
                return True
        await channel.answer(incoming.callback_id, stale=True)
        return True

    def fast_stale(self, update: dict) -> Awaitable[bool] | None:
        if routed := self._route(update):
            reviews, incoming = routed
            if reviews.is_known_stale(incoming):
                return reviews.answer_stale(incoming)
        elif unavailable := self._unavailable(update):
            channel, incoming = unavailable
            if channel.selected(channel.owner):
                return self._answer_unavailable(channel, incoming)
        return None

    async def receive(self, update: dict) -> bool:
        if routed := self._route(update):
            reviews, incoming = routed
            return await reviews.receive(incoming)
        if unavailable := self._unavailable(update):
            channel, incoming = unavailable
            return await self._answer_unavailable(channel, incoming)
        return True


class Telegram:
    """One immutable owner and private destination for this settings snapshot."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry[Settings], binding: TelegramBinding,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.options = entry.options
        self.settings = entry.runtime_data
        self.bot = self.settings.telegram_bot
        self.owner = binding.owner_id
        self.key = digest(self.owner)
        self.chat_id = binding.chat_id
        self.closed = False
        self.identity = {
            account: {
                "bot_id": self.bot.bot_id, "owner_id": self.owner,
                "owner_nonce": profile.owner_nonce,
                "chat_id": self.chat_id, "nonce": binding.nonce,
            }
            for account, profile in self.settings.accounts.items()
            if profile.owner_id == self.owner
        }

    def active_snapshot(self, owner: str) -> bool:
        """A Store failure closes the queue without replacing the owner binding."""
        return (
            owner == self.owner and _SERVICE in self.hass.data
            and self.entry.options is self.options and self.entry.runtime_data is self.settings
            and self.hass.config_entries.async_get_entry(self.entry.entry_id) is self.entry
        )

    def selected(self, owner: str) -> bool:
        return not self.closed and self.active_snapshot(owner)

    def other_attempts(self, proposal: Proposal) -> list[tuple[str, str, Proposal]] | None:
        """Return detached matches, or None if the submission must stay blocked."""
        runtime = self.hass.data.get(_SERVICE)
        if runtime is None or runtime.unreadable_books:
            return None
        matches = []
        for owner_key, stored in runtime.books.items():
            if owner_key == self.key:
                continue
            book = stored.book
            if book.is_blocked(proposal):
                return None
            if any(
                r.uncertain and r.proposal.blocks_retry(proposal) for r in book.pending.values()
            ):
                return None
            for key, prior in book.unresolved.items():
                if not prior.blocks_retry(proposal):
                    continue
                if stored.lock is None or (stored.channel and stored.channel.closed):
                    return None
                matches.append((owner_key, key, prior))
        return matches

    def blocked_elsewhere(self, proposal: Proposal) -> bool:
        """Only a fresh submission may reconcile a former owner's attempt."""
        matches = self.other_attempts(proposal)
        return matches is None or bool(matches)

    async def clear_elsewhere(
        self, owner_key: str, key: str, prior: Proposal, *, block: bool = False,
    ) -> None:
        """Keep the attempt unresolved until its own Store confirms the transition."""
        if not self.selected(self.owner):
            raise Problem("unavailable")
        stored = self.hass.data[_SERVICE].books[owner_key]
        # The submitting queue is already locked. Never wait on a busy peer.
        if stored.lock is None or stored.lock.locked():
            raise Problem("unavailable")
        async with stored.lock:
            book, channel = stored.book, stored.channel
            if (
                book.unresolved.get(key) is not prior
                or (channel and channel.closed) or not self.selected(self.owner)
            ):
                raise Problem("unavailable")
            binding = channel.identity if channel else None
            try:
                verified = await _persist(
                    self.hass, self.entry.entry_id, owner_key, binding, book,
                    resolved=key, block=block,
                )
            except Exception:
                raise Problem("unavailable") from None
            if not verified:
                raise Problem("unavailable")

    @property
    def menu(self) -> Menu:
        zone = getattr(self.hass.config, "time_zone", None)
        return Menu(self.settings, self.hass.config.language, ZoneInfo(zone) if zone else UTC)

    def registration(self, account: str, feature: str) -> Registration | None:
        profile = self.settings.accounts.get(account)
        if profile is None or profile.owner_id != self.owner or profile.connection is None:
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

    async def users(self, owner: str, *, allow_closed: bool = False) -> set[str]:
        users = {
            u.id for u in await self.hass.auth.async_get_users()
            if u.is_active and not u.system_generated
        }
        active = self.active_snapshot(owner) if allow_closed else self.selected(owner)
        return users if owner in users and active else set()

    async def typing(self) -> None:
        if self.selected(self.owner):
            await api.async_send_chat_action(self.hass, self.bot.token, self.chat_id, "typing")

    async def send(
        self, screen: Screen, message_id: int | None = None, *, raise_rejected=False, reply_to=None,
    ) -> int | None:
        """Only arm buttons on an acknowledged message in this private chat."""
        if not screen.fits() or not self.selected(self.owner):
            return None
        if screen.force_reply:
            sent = await api.async_send_message(
                self.hass, self.bot.token, self.chat_id, screen.text, [], force_reply=True,
            )
            return sent if self.selected(self.owner) else None
        sent = None
        if message_id is not None:
            sent = await api.async_edit_message_text(
                self.hass, self.bot.token, self.chat_id, message_id, screen.text, screen.rows
            )
        if sent is None and self.selected(self.owner) and (
            message_id is None or await self.users(self.owner)
        ):
            options = {"raise_rejected": True} if raise_rejected else {}
            if reply_to is not None:
                options["reply_to"] = reply_to
            sent = await api.async_send_message(
                self.hass, self.bot.token, self.chat_id, screen.text, screen.rows, **options,
            )
        return sent if self.selected(self.owner) else None

    async def answer(
        self, callback_id: str, *, stale: bool = False, allow_closed: bool = False, label=None,
    ) -> None:
        active = (
            self.active_snapshot(self.owner) if stale and allow_closed else self.selected(self.owner)
        )
        if active:
            await api.async_answer_callback_query(
                self.hass, self.bot.token, callback_id,
                self.menu.label(label or ("telegram_stale" if stale else "secretary")), show_alert=stale,
            )

    async def save(
        self, book: Book, *, resolved: str | None = None, block: bool = False,
    ) -> None:
        """Read back each transition before offering buttons or executing."""
        try:
            if not await _persist(
                self.hass, self.entry.entry_id, self.key, self.identity, book,
                resolved=resolved, block=block,
            ):
                raise RuntimeError("Approval state was not persisted")
        except BaseException:
            self.closed = True
            raise


async def async_reload(hass: HomeAssistant, entry: ConfigEntry[Settings], previous: Mapping) -> None:
    """Pause delivery before Core unloads platforms. Reuse a poll only for channel changes."""
    old_runtime = hass.data.get(_SERVICE)
    poller = old_runtime.poller if old_runtime is not None else None
    if poller is None:
        await hass.config_entries.async_reload(entry.entry_id)
        return

    reuse = poller.pause() and all(
        previous.get(key) == entry.options.get(key)
        for key in previous.keys() | entry.options.keys() if key != "telegram_channels"
    )
    if reuse:
        hass.data[_RELOADING] = poller
    try:
        await hass.config_entries.async_reload(entry.entry_id)
    finally:
        if reuse:
            hass.data.pop(_RELOADING, None)
        current = hass.data.get(_SERVICE)
        if current is old_runtime:
            # A failed platform unload leaves the options listener active.
            # Its next reload must start a new poller to replay queued updates.
            old_runtime.poller = None
            await poller.async_stop()
        elif reuse:
            if current is not None and current.poller is poller:
                poller.resume(current.receive, fast_stale=current.fast_stale)
            else:
                await poller.async_stop()


async def async_start(hass: HomeAssistant, entry: ConfigEntry[Settings]) -> None:
    """Reconcile removed owners too, without rewriting unaffected books."""
    options, settings = entry.options, entry.runtime_data
    if _can_scan_storage(hass):
        await _cleanup_orphaned(hass, entry.entry_id)
    poller = hass.data.get(_RELOADING)
    if poller and poller.bot != settings.telegram_bot:
        # The bot itself may have changed while Core was unloading the old entry.
        await poller.async_stop()
        poller = None
    runtime = _Runtime(settings, poller)
    bindings = {
        digest(owner): binding for owner, binding in settings.telegram_channels.items()
        if settings.telegram_bot
    }
    try:
        disk_keys = await _disk_owners(hass, entry.entry_id)
    except OSError:
        _LOGGER.warning("Secretary could not scan for private approval stores. Writes are blocked")
        runtime.unreadable_books.add("storage_scan")
        keys = set()
    else:
        try:
            index = _store(hass, entry.entry_id)
            known = _owner_index(await index.async_load())
            keys = known | disk_keys | bindings.keys()
            if entry.options is not options:
                return
            # Record new and recovered keys before writing any private stores.
            if keys != known:
                await index.async_save({"owners": sorted(keys)})
                if _owner_index(await _store(hass, entry.entry_id).async_load()) != keys:
                    raise RuntimeError("Approval store index did not persist")
        except Exception as err:
            # The offline service lifecycle can run without Core or Telegram.
            if (
                not settings.telegram_bot and not settings.telegram_channels
                and isinstance(err, ModuleNotFoundError)
                and err.name in (
                    "homeassistant", "homeassistant.helpers", "homeassistant.helpers.storage",
                )
            ):
                return
            _LOGGER.warning("Secretary could not access the approval store index. Writes are blocked")
            runtime.unreadable_books.add("storage_index")
            keys = set()

    for key in sorted(keys):
        try:
            data = await _store(hass, entry.entry_id, key).async_load()
            book = Book.load(data) if data is not None else Book()
        except Exception:
            # Missing evidence of unresolved writes must block retries across owners.
            runtime.unreadable_books.add(key)
            _LOGGER.warning("Secretary could not load one approval book. Writes are blocked")
            continue
        if entry.options is not options:
            return
        channel = Telegram(hass, entry, bindings[key]) if key in bindings else None
        stored = runtime.books[key] = _OwnerBook(book, channel)
        if data is not None:
            previous = data.get("binding")
            identity = channel.identity if channel else None
            retained = {
                account for account, target in (identity or {}).items()
                if isinstance(previous, Mapping) and previous.get(account) == target
            }
            if book.prune(settings, retained) or previous != identity:
                try:
                    verified = await _persist(hass, entry.entry_id, key, identity, book)
                except Exception:
                    # Cleanup also loads a fresh copy to verify the saved book.
                    runtime.unreadable_books.add(key)
                    verified = False
                if not verified:
                    _LOGGER.warning("Secretary could not verify approval store cleanup")
                    continue
        stored.lock = asyncio.Lock()
        if channel:
            reviews = Reviews(channel, book, stored.lock)
            try:
                await reviews.expire()
            except Exception:
                _LOGGER.warning("Secretary could not expire requests for one approval channel")
                await reviews.close()
                continue
            runtime.reviews[channel.owner] = reviews

    if entry.options is not options or not settings.telegram_bot:
        return
    # Without a verified book, a paired channel can only answer stale buttons.
    for owner_id, binding in settings.telegram_channels.items():
        if owner_id not in runtime.reviews:
            runtime.unavailable_channels[owner_id] = Telegram(hass, entry, binding)
    if poller is None:
        runtime.poller = api.BotPoller(
            hass, settings.telegram_bot, runtime.receive, fast_stale=runtime.fast_stale,
        )
    hass.data[_SERVICE] = runtime
    for reviews in runtime.reviews.values():
        entry.async_on_unload(_schedule_expiry(hass, reviews))
    if poller is None:
        runtime.poller.start(settings.message("secretary", hass.config.language))


async def async_stop(hass: HomeAssistant) -> None:
    runtime = hass.data.get(_SERVICE)
    if runtime is None:
        return
    poller = runtime.poller
    if poller is not None and poller.stopping:
        # Keep the current registry available to an HA shutdown already draining it.
        await poller.async_stop()
        if hass.data.get(_SERVICE) is not runtime:
            return
        poller = None
    if poller is not None:
        poller.pause()
    hass.data.pop(_SERVICE)
    if poller is not None:
        if poller is hass.data.get(_RELOADING):
            # Chat workers drain through the review lock. Fast callbacks bypass it.
            await poller.async_finish_stale_checks()
        else:
            await poller.async_stop()
    for channel in runtime.unavailable_channels.values():
        channel.closed = True
    for reviews in runtime.reviews.values():
        await reviews.close()


def _can_scan_storage(hass: HomeAssistant) -> bool:
    return (
        hasattr(getattr(hass, "config", None), "path")
        and hasattr(hass, "async_add_executor_job")
    )


def _orphaned_entries(directory: str, active: set[str]) -> list[str]:
    root = Path(directory)
    if not root.exists():
        return []
    pattern = re.compile(
        rf"{re.escape(DOMAIN)}\.approvals\.([a-zA-Z0-9_-]+)\.(?:owners|[0-9a-f]{{64}})"
    )
    return sorted({
        match[1] for path in root.iterdir()
        if (match := pattern.fullmatch(path.name)) and match[1] not in active and path.is_file()
    })


async def _cleanup_orphaned(hass: HomeAssistant, entry_id: str) -> None:
    """Retry incomplete removals while keeping the active service available on errors."""
    try:
        active = {entry_id} | {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}
        orphaned = await hass.async_add_executor_job(
            _orphaned_entries, hass.config.path(".storage"), active,
        )
    except Exception:
        _LOGGER.warning("Secretary could not scan for orphaned approval stores")
        return
    for orphan_id in orphaned:
        try:
            await async_remove(hass, orphan_id)
        except Exception:
            _LOGGER.warning("Secretary could not finish removing orphaned approval stores")


def _stored_owners(directory: str, entry_id: str) -> set[str]:
    root = Path(directory)
    if not root.exists():
        return set()
    prefix = _store_prefix(entry_id)
    return {
        key for path in root.iterdir()
        if path.name.startswith(prefix) and _owner_key(key := path.name[len(prefix):])
        and path.is_file()
    }


async def _disk_owners(hass: HomeAssistant, entry_id: str) -> set[str]:
    """An absent or valid index can still omit a former owner's book."""
    if not _can_scan_storage(hass):
        return set()
    return await hass.async_add_executor_job(
        _stored_owners, hass.config.path(".storage"), entry_id,
    )


def _recover_owners(
    hass: HomeAssistant, entry: ConfigEntry | None, data: object,
) -> set[str]:
    """Recover deletion targets only. Never use a partial index to authorize reviews."""
    keys = set()
    if isinstance(data, dict) and isinstance(data.get("owners"), list):
        keys.update(key for key in data["owners"] if _owner_key(key))

    def add_owner(owner: object) -> None:
        if isinstance(owner, str) and owner:
            try:
                keys.add(digest(owner))
            except UnicodeEncodeError:
                _LOGGER.warning("Secretary could not identify one approval owner")

    options = getattr(entry, "options", None)
    if isinstance(options, Mapping):
        for field in ("telegram_channels", "accounts"):
            rows = options.get(field)
            if not isinstance(rows, Mapping):
                continue
            for name, row in rows.items():
                if field == "telegram_channels":
                    add_owner(name)
                if isinstance(row, Mapping):
                    add_owner(row.get("owner_id"))

    if runtime := hass.data.get(_SERVICE):
        keys.update(runtime.books)
        keys.update(key for key in runtime.unreadable_books if _owner_key(key))
    return keys


async def _remove_verified(
    hass: HomeAssistant, entry_id: str, suffix: str | None = None,
) -> None:
    """Verify deletion with a fresh Store before forgetting its key."""

    def make_store():
        if suffix is None:
            return _store(hass, entry_id)
        return _store(hass, entry_id, suffix)

    for attempt in range(2):
        try:
            await make_store().async_remove()
            if await make_store().async_load() is None:
                return
        except Exception:
            if attempt == 1:
                raise
        if attempt == 0:
            await asyncio.sleep(0)
    raise RuntimeError("Approval store removal could not be verified")


async def async_remove(
    hass: HomeAssistant, entry_id: str, entry: ConfigEntry | None = None,
) -> None:
    index = _store(hass, entry_id)
    data = None
    incomplete = False
    try:
        data = await index.async_load()
        keys = _owner_index(data)
    except Exception:
        _LOGGER.warning("Secretary could not read the approval index. Recovering store keys")
        keys = _recover_owners(hass, entry, data)

    try:
        keys.update(await _disk_owners(hass, entry_id))
    except OSError:
        incomplete = True
        _LOGGER.warning("Secretary could not scan for private approval stores")

    failed: list[str] = []
    for key in sorted(keys):
        try:
            await _remove_verified(hass, entry_id, key)
        except Exception:
            failed.append(key)
            _LOGGER.warning("Secretary could not remove an approval store")

    if incomplete:
        # Preserve all indexed keys until discovery succeeds.
        raise RuntimeError("Secretary could not discover all private approval stores")
    if failed:
        try:
            await index.async_save({"owners": failed})
        except Exception:
            _LOGGER.warning("Secretary could not update the approval index")
        raise RuntimeError("Secretary could not remove all private approval stores")
    try:
        await _remove_verified(hass, entry_id)
    except Exception:
        _LOGGER.warning("Secretary could not remove the approval index")
        raise RuntimeError("Secretary could not remove the approval store index") from None
