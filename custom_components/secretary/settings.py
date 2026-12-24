"""Entry options shared by account adapters and approval channels."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import re
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from .messages import LANGUAGES, message
from .planner import Problem

PROVIDERS = ("google", "yandex")
FEATURES = ("calendars", "contacts", "mail", "tasks")
WATCH_MAX_MESSAGES = 100
WATCH_MAX_CALLS = 1440


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _identifiers(value: object) -> tuple[str, ...]:
    """Reject the entire list on malformed items, especially for grants."""
    if not isinstance(value, list) or not all(_identifier(item) for item in value):
        return ()
    return tuple(dict.fromkeys(value))


def _features(value: object) -> tuple[str, ...]:
    return tuple(feature for feature in _identifiers(value) if feature in FEATURES)


def _grants(value: object, features: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, Mapping):
        return {}
    return {key: _identifiers(value[key]) for key in features if key in value}


def _text_readers(value, readers) -> tuple[str, ...]:
    return tuple(uid for uid in _identifiers(value) if uid in readers.get("mail", ()))


def _users(grants: Mapping[str, tuple[str, ...]], feature: str | None) -> tuple[str, ...]:
    if feature is not None:
        return grants.get(feature, ())
    return tuple(dict.fromkeys(uid for group in grants.values() for uid in group))


def _short_text(value: object) -> bool:
    return (
        isinstance(value, str) and len(value) <= 128
        and value.isprintable() and value == value.strip()
    )


@dataclass(frozen=True)
class Account:
    """A local profile. No credentials or provider authorization live here."""

    provider: str
    features: tuple[str, ...]
    calendars: tuple[str, ...]
    default_calendar: str | None
    default_task_list: str | None
    feature_read: Mapping[str, tuple[str, ...]] = field(hash=False)
    feature_propose: Mapping[str, tuple[str, ...]] = field(hash=False)
    owner_id: str | None = None
    owner_nonce: str = ""
    hint: str = ""
    binding: str = ""
    identity: str = ""
    published: tuple[str, ...] = ()
    local_tasks: bool = False
    task_reader: str | None = None
    mail_text: tuple[str, ...] = ()

    def readers(self, feature: str | None = None) -> tuple[str, ...]:
        return _users(self.feature_read, feature)

    def proposers(self, feature: str | None = None) -> tuple[str, ...]:
        if (
            feature in (None, "contacts") and "contacts" not in self.feature_propose
            and self.owner_id in self.readers("contacts")
        ):
            return tuple(dict.fromkeys((*_users(self.feature_propose, feature), self.owner_id)))
        return _users(self.feature_propose, feature)

    @property
    def connection(self) -> tuple[str, str, str] | None:
        """Only a connected profile can own a handler or a review."""
        if (
            self.provider in PROVIDERS
            and _identifier(self.binding)
            and _identifier(self.identity)
        ):
            return self.provider, self.binding, self.identity
        return None

    @classmethod
    def from_options(cls, data: Mapping[str, Any]) -> Account:
        calendars = _identifiers(data.get("calendars"))
        calendar = data.get("default_calendar")
        tasks = data.get("default_task_list")
        binding = data.get("binding")
        identity = data.get("identity")
        if not _identifier(binding):
            binding = ""
        if not _identifier(identity):
            identity = ""
        reader = data.get("task_reader")
        owner = data.get("owner_id")
        if not _identifier(owner):
            owner = None
        owner_nonce = data.get("owner_nonce")
        hint = data.get("hint", "")
        features = _features(data.get("features"))
        readers = _grants(data.get("feature_read"), features)
        published = ()
        if binding and identity and "calendars" in features:
            published = tuple(
                cid for cid in _identifiers(data.get("published")) if cid in calendars
            )
        return cls(
            provider=data["provider"],
            binding=binding,
            identity=identity,
            features=features,
            calendars=calendars,
            default_calendar=calendar if calendar in calendars else None,
            default_task_list=tasks if _identifier(tasks) else None,
            owner_id=owner,
            owner_nonce=owner_nonce if owner is not None and _identifier(owner_nonce) else "",
            hint=hint if _short_text(hint) else "",
            feature_read=MappingProxyType(readers),
            feature_propose=MappingProxyType(_grants(data.get("feature_propose"), features)),
            local_tasks="tasks" in features and data.get("local_tasks") is True,
            task_reader=reader if reader in readers.get("tasks", ()) else None,
            mail_text=_text_readers(data.get("mail_text"), readers),
            published=published,
        )

    def includes(self, feature: str, calendar: str | None) -> bool:
        """A missing calendar never implies access to all calendars."""
        if feature not in self.features:
            return False
        if feature == "calendars":
            return calendar in self.calendars
        return calendar is None


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


@dataclass(frozen=True)
class TelegramBotConfig:
    """Secretary's bot credential and verified public identity."""

    token: str = field(repr=False)
    bot_id: int
    username: str

    @classmethod
    def from_options(cls, data: object) -> TelegramBotConfig | None:
        if not isinstance(data, Mapping):
            return None
        token = data.get("token")
        username = data.get("username")
        if (
            not _identifier(token) or not token.isprintable()
            or any(char.isspace() for char in token)
            or not _positive(data.get("bot_id"))
            or not _identifier(username) or not username.isascii()
            or not all(char.isalnum() or char == "_" for char in username)
        ):
            return None
        return cls(token, data["bot_id"], username)


@dataclass(frozen=True)
class TelegramBinding:
    """One owner's private destination and fresh pairing nonce."""

    owner_id: str
    chat_id: int
    nonce: str
    label: str = ""

    @classmethod
    def from_options(cls, data: object) -> TelegramBinding | None:
        if (
            not isinstance(data, Mapping)
            or not _identifier(data.get("owner_id"))
            or not _positive(data.get("chat_id"))
            or not _identifier(data.get("nonce"))
        ):
            return None
        raw_label = data.get("label")
        label = raw_label.strip() if isinstance(raw_label, str) else ""
        return cls(
            data["owner_id"], data["chat_id"], data["nonce"],
            label if _short_text(label) else "",
        )


def _channels(value: object) -> dict[str, TelegramBinding]:
    if not isinstance(value, Mapping):
        return {}
    # Never choose a winner for a disputed destination, even if one row is invalid.
    counts = Counter(
        row["chat_id"] for row in value.values()
        if isinstance(row, Mapping) and _positive(row.get("chat_id"))
    )
    return {
        owner: binding for owner, row in value.items()
        if (binding := TelegramBinding.from_options(row)) is not None
        and owner == binding.owner_id and counts[binding.chat_id] == 1
    }


@dataclass(frozen=True)
class WatchConfig:
    """One paired owner's settings for checks and Telegram chat."""

    enabled: bool = False
    entity_id: str = ""
    first_hour: int = 8
    last_hour: int = 22
    messages: int = 4
    calls: int = 60
    managers: tuple[str, ...] = ()
    nonce: str = ""
    voice: str = "automatic"

    @classmethod
    def from_options(cls, data: object) -> WatchConfig | None:
        if not isinstance(data, Mapping):
            return None
        defaults = cls()
        enabled = data.get("enabled", defaults.enabled)
        entity = data.get("entity_id", defaults.entity_id)
        first = data.get("first_hour", defaults.first_hour)
        last = data.get("last_hour", defaults.last_hour)
        messages = data.get("messages", defaults.messages)
        calls = data.get("calls", defaults.calls)
        managers = data.get("managers", [])
        nonce = data.get("nonce", defaults.nonce)
        voice = data.get("voice", defaults.voice)
        if (
            type(enabled) is not bool or not isinstance(entity, str)
            or entity and not re.fullmatch(r"ai_task\.[a-z0-9_]+", entity)
            or type(first) is not int or type(last) is not int or not 0 <= first < last <= 24
            or not _positive(messages) or messages > WATCH_MAX_MESSAGES
            or not _positive(calls) or calls > WATCH_MAX_CALLS
            or not isinstance(managers, list) or not all(_identifier(uid) for uid in managers)
            or not isinstance(nonce, str)
            or not isinstance(voice, str)
            or voice not in ("automatic", "off") and not re.fullmatch(r"stt\.[a-z0-9_]+", voice)
        ):
            return None
        return cls(enabled, entity, first, last, messages, calls, _identifiers(managers), nonce, voice)


def _watch_configs(value: object, channels: Mapping[str, TelegramBinding]) -> dict[str, WatchConfig]:
    if not isinstance(value, Mapping):
        return {}
    counts = Counter(
        uid for owner, row in value.items() if owner in channels and isinstance(row, Mapping)
        for uid in _identifiers(row.get("managers")) if uid != owner
    )
    return {
        owner: replace(config, managers=tuple(uid for uid in config.managers if counts[uid] == 1))
        for owner, row in value.items()
        if owner in channels and (config := WatchConfig.from_options(row)) is not None
    }


@dataclass(frozen=True)
class Settings:
    """A snapshot rebuilt from the single service entry on each load."""

    language: str
    accounts: dict[str, Account]
    telegram_bot: TelegramBotConfig | None
    telegram_channels: dict[str, TelegramBinding]
    watch: dict[str, WatchConfig] = field(default_factory=dict)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> Settings:
        language = options.get("language", "follow")
        accounts = options.get("accounts")
        if not isinstance(accounts, Mapping):
            accounts = {}
        bot = TelegramBotConfig.from_options(options.get("telegram_bot"))
        channels = _channels(options.get("telegram_channels"))
        return cls(
            language=language if language in LANGUAGES else "en",
            accounts={
                name: Account.from_options(data)
                for name, data in accounts.items()
                if _identifier(name)
                and isinstance(data, Mapping)
                and data.get("provider") in PROVIDERS
            },
            telegram_bot=bot,
            telegram_channels=channels,
            watch=_watch_configs(options.get("watch"), channels) if bot else {},
        )

    def telegram_for(self, owner_id: str | None) -> TelegramBinding | None:
        if self.telegram_bot is None or owner_id is None:
            return None
        return self.telegram_channels.get(owner_id)

    def watch_for(self, owner_id: str) -> WatchConfig | None:
        return self.watch.get(owner_id)

    def watch_owner_for(self, user_id: str | None, *, enabled_only: bool = True) -> str | None:
        if not isinstance(user_id, str):
            return None
        if user_id in self.watch:
            owner = user_id
        else:
            owner = next((owner for owner, config in self.watch.items() if user_id in config.managers), None)
        if owner is not None and (not enabled_only or self.watch[owner].enabled):
            return owner
        return None

    def watch_enabled(self) -> bool:
        return any(config.enabled for config in self.watch.values())

    def owner_for(self, account: str) -> str | None:
        profile = self.accounts.get(account)
        return profile.owner_id if profile else None

    def message(self, key: str, ha_language: str) -> str:
        """Render a Secretary response using the current HA language as context."""
        return message(key, self.language, ha_language)

    def can_read(
        self, account: str, user_id: str, feature: str, *, calendar: str | None = None
    ) -> bool:
        profile = self.accounts.get(account)
        return (
            profile is not None
            and profile.includes(feature, calendar)
            and user_id in profile.readers(feature)
        )

    def can_propose(
        self, account: str, user_id: str, feature: str, *, calendar: str | None = None
    ) -> bool:
        """A proposal still requires separate approval before a write."""
        profile = self.accounts.get(account)
        return (
            profile is not None
            and profile.includes(feature, calendar)
            and user_id in profile.proposers(feature)
        )

    def can_read_text(self, account: str, user_id: str) -> bool:
        return self.can_read(account, user_id, "mail") and user_id in self.accounts[account].mail_text


def telegram_channel_options(
    settings: Settings, owner_id: str, bot_id: int, chat_id: int, label: str = "",
) -> dict[str, Any]:
    """Build one confirmed channel row. A renamed recipient keeps the same queue."""
    if not _identifier(owner_id) or not _positive(bot_id) or not _positive(chat_id):
        raise Problem("invalid_arguments")
    if any(
        binding.chat_id == chat_id and owner != owner_id
        for owner, binding in settings.telegram_channels.items()
    ):
        raise Problem("duplicate_chat")
    current = settings.telegram_for(owner_id)
    unchanged = (
        current and current.chat_id == chat_id and settings.telegram_bot.bot_id == bot_id
    )
    return {
        "owner_id": owner_id, "chat_id": chat_id, "label": label if _short_text(label) else "",
        "nonce": current.nonce if unchanged else uuid4().hex,
    }


def account_options(
    previous: Mapping[str, Any], form: Mapping[str, Any], users: Mapping[str, str]
) -> dict[str, Any]:
    """Replace editable fields, clearing omitted selections and keeping adapter data."""
    lines = (line.strip() for line in form.get("calendars", "").splitlines())
    calendars = list(dict.fromkeys(line for line in lines if line))
    default = form.get("default_calendar", "").strip()
    if default and default not in calendars:
        raise Problem("invalid_calendar")

    owner = form.get("owner_id")
    if owner is not None and (not _identifier(owner) or owner not in users):
        raise Problem("unknown_user")
    # Returning to an earlier owner must not restore reviews after failed cleanup.
    owner_nonce = previous.get("owner_nonce")
    if owner is None:
        owner_nonce = ""
    elif owner != previous.get("owner_id") or not _identifier(owner_nonce):
        owner_nonce = uuid4().hex

    hint = form.get("hint", "")
    if isinstance(hint, str):
        hint = hint.strip()
    if not _short_text(hint):
        raise Problem("invalid_hint")

    features = _features(form.get("features"))
    updated = {
        **previous,
        "owner_id": owner,
        "owner_nonce": owner_nonce,
        "hint": hint,
        "features": list(features),
        "calendars": calendars,
        "default_calendar": default or None,
        "default_task_list": form.get("default_task_list", "").strip() or None,
    }
    if "published" in previous:
        updated["published"] = [
            cid for cid in _identifiers(previous["published"])
            if cid in calendars and "calendars" in updated["features"]
        ]
    for grant in ("feature_read", "feature_propose"):
        selected = _grants(form.get(grant), features)
        if any(user_id not in users for user_id in _users(selected, None)):
            raise Problem("unknown_user")
        updated[grant] = {key: list(group) for key, group in selected.items()}
    updated["mail_text"] = list(_text_readers(form.get("mail_text"), updated["feature_read"]))
    tasks = "tasks" in updated["features"]
    updated["local_tasks"] = tasks and form.get("local_tasks") is True
    reader = form.get("task_reader")
    updated["task_reader"] = (
        reader if reader in updated["feature_read"].get("tasks", ()) else None
    )
    return updated
