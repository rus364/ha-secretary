"""Entry options shared by account adapters and approval channels."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .messages import LANGUAGES, message
from .planner import Problem

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigSubentry

PROVIDERS = ("google", "yandex")
FEATURES = ("calendars", "contacts", "mail", "tasks")


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _identifiers(value: object) -> tuple[str, ...]:
    """Reject the entire list on malformed items, especially for grants."""
    if not isinstance(value, list) or not all(_identifier(item) for item in value):
        return ()
    return tuple(dict.fromkeys(value))


@dataclass(frozen=True)
class Account:
    """A local profile. No credentials or provider authorization live here."""

    provider: str
    features: tuple[str, ...]
    calendars: tuple[str, ...]
    default_calendar: str | None
    default_task_list: str | None
    read_users: tuple[str, ...]
    propose_users: tuple[str, ...]
    binding: str = ""
    identity: str = ""
    published: tuple[str, ...] = ()
    local_tasks: bool = False
    task_reader: str | None = None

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
        readers = _identifiers(data.get("read_users"))
        features = tuple(
            feature for feature in _identifiers(data.get("features"))
            if feature in FEATURES
        )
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
            read_users=readers,
            local_tasks="tasks" in features and data.get("local_tasks") is True,
            task_reader=reader if "tasks" in features and reader in readers else None,
            propose_users=_identifiers(data.get("propose_users")),
            published=published,
        )

    def includes(self, feature: str, calendar: str | None) -> bool:
        """A missing calendar never implies access to all calendars."""
        if feature not in self.features:
            return False
        if feature == "calendars":
            return calendar in self.calendars
        return calendar is None


def private_chat_id(chat: ConfigSubentry) -> int | None:
    """Use the same allowlist check at selection and at delivery."""
    if getattr(chat, "subentry_type", None) == "allowed_chat_ids":
        value = chat.data.get("chat_id")
        if type(value) is int and value > 0:
            return value
    return None


def private_chats(subentries: Mapping[str, ConfigSubentry]) -> dict[str, str]:
    """Offer only private chats configured on this bot."""
    return {
        key: chat.title
        for key, chat in subentries.items()
        if private_chat_id(chat) is not None
    }


@dataclass(frozen=True)
class TelegramBinding:
    """The private destination explicitly selected in this options flow."""

    owner_id: str
    bot_entry_id: str
    chat_subentry_id: str
    nonce: str
    chat_id: int

    @classmethod
    def from_options(cls, data: object) -> TelegramBinding | None:
        keys = ("owner_id", "bot_entry_id", "chat_subentry_id", "nonce")
        if not isinstance(data, Mapping) or not all(
            _identifier(data.get(key)) for key in keys
        ):
            return None
        chat_id = data.get("chat_id")
        if type(chat_id) is not int or chat_id <= 0:
            return None
        return cls(*(data[key] for key in keys), chat_id=chat_id)


@dataclass(frozen=True)
class Settings:
    """A snapshot rebuilt from the single service entry on each load."""

    language: str
    accounts: dict[str, Account]
    telegram: TelegramBinding | None

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> Settings:
        language = options.get("language", "follow")
        accounts = options.get("accounts")
        if not isinstance(accounts, Mapping):
            accounts = {}
        return cls(
            language=language if language in LANGUAGES else "en",
            accounts={
                name: Account.from_options(data)
                for name, data in accounts.items()
                if _identifier(name)
                and isinstance(data, Mapping)
                and data.get("provider") in PROVIDERS
            },
            telegram=TelegramBinding.from_options(options.get("telegram")),
        )

    def message(self, key: str, ha_language: str) -> str:
        """Render a Secretary response using the current HA language as context."""
        return message(key, self.language, ha_language)

    def can_read(
        self, account: str, user_id: str, feature: str, *, calendar: str | None = None
    ) -> bool:
        profile = self.accounts.get(account)
        return (
            profile is not None
            and user_id in profile.read_users
            and profile.includes(feature, calendar)
        )

    def can_propose(
        self, account: str, user_id: str, feature: str, *, calendar: str | None = None
    ) -> bool:
        """A proposal still requires separate approval before a write."""
        profile = self.accounts.get(account)
        return (
            profile is not None
            and user_id in profile.propose_users
            and profile.includes(feature, calendar)
        )


def account_options(
    previous: Mapping[str, Any], form: Mapping[str, Any], users: Mapping[str, str]
) -> dict[str, Any]:
    """Replace editable fields, clearing omitted selections and keeping adapter data."""
    lines = (line.strip() for line in form.get("calendars", "").splitlines())
    calendars = list(dict.fromkeys(line for line in lines if line))
    default = form.get("default_calendar", "").strip()
    if default and default not in calendars:
        raise Problem("invalid_calendar")

    updated = {
        **previous,
        "features": list(_identifiers(form.get("features"))),
        "calendars": calendars,
        "default_calendar": default or None,
        "default_task_list": form.get("default_task_list", "").strip() or None,
    }
    if "published" in previous:
        updated["published"] = [
            cid for cid in _identifiers(previous["published"])
            if cid in calendars and "calendars" in updated["features"]
        ]
    for grant in ("read_users", "propose_users"):
        selected = _identifiers(form.get(grant))
        if any(user_id not in users for user_id in selected):
            raise Problem("unknown_user")
        updated[grant] = list(selected)
    tasks = "tasks" in updated["features"]
    updated["local_tasks"] = tasks and form.get("local_tasks") is True
    reader = form.get("task_reader")
    updated["task_reader"] = (
        reader if tasks and reader in updated["read_users"] else None
    )
    return updated
