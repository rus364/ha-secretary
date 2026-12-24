"""Account setup and options transformations independent of Home Assistant."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import uuid4

from .approvals import BUILTIN_ACTIONS
from .assist_args import account_alias, valid_account
from .planner import Problem
from .providers import OPERATIONS, permissions
from .settings import (
    FEATURES,
    PROVIDERS,
    Settings,
    TelegramBotConfig,
    WatchConfig,
    _identifiers,
    account_options,
    telegram_channel_options,
)


def provider_operations(provider: str) -> tuple[str, ...]:
    if provider not in PROVIDERS:
        raise Problem("unsupported")
    return tuple(key for key, op in OPERATIONS.items() if getattr(op, provider))


def granted_operations(entry_data: Mapping[str, Any] | None) -> set[str]:
    """Return operations backed by the entry's stored OAuth scopes."""
    if (
        isinstance(entry_data, Mapping)
        and entry_data.get("provider") in PROVIDERS
        and isinstance(entry_data.get("operations"), list)
        and isinstance(entry_data.get("token"), Mapping)
        and isinstance(entry_data["token"].get("scope"), str)
    ):
        return set(permissions(entry_data, None))
    return set()


def validate_new_publications(
    initial: Mapping[str, Any],
    draft: Mapping[str, Any],
    connected_data: Mapping[str, Mapping[str, Any]],
) -> None:
    """Require current calendar_read consent for newly added dashboard publications."""
    before = Settings.from_options(initial).accounts
    after = Settings.from_options(draft).accounts
    for name, profile in after.items():
        previous = set(before[name].published) if name in before else set()
        if not (set(profile.published) - previous):
            continue
        if "calendar_read" not in granted_operations(connected_data.get(name)):
            raise Problem("options_changed")


def _supported_operations(provider: str, operations: Iterable[str]) -> set[str]:
    selected = set(operations)
    if not selected.issubset(provider_operations(provider)):
        raise Problem("unsupported")
    return selected


def validate_operations(
    provider: str, operations: Iterable[str], *, local_tasks: bool = False
) -> None:
    """Check prerequisites without expanding the user's requested permissions."""
    selected = _supported_operations(provider, operations)
    if not selected and not local_tasks:
        raise Problem("select_operations")
    if "mail_send" in selected and "mail_read" not in selected:
        raise Problem("mail_requires_read")
    if "tasks_write" in selected and "tasks_read" not in selected:
        raise Problem("tasks_requires_read")
    if "contacts_write" in selected and "contacts_read" not in selected:
        raise Problem("contacts_requires_read")
    if "calendar_write" in selected and not {"calendar_read", "calendar_list"}.issubset(selected):
        raise Problem("calendar_requires_read")


def parse_manual_calendars(raw: object) -> list[str]:
    """Keep the first occurrence of each nonempty calendar ID in input order."""
    if not isinstance(raw, str):
        return []
    lines = (line.strip() for line in raw.splitlines())
    return list(dict.fromkeys(line for line in lines if line))


def derive_features(
    provider: str, operations: Iterable[str], *, local_tasks: bool = False
) -> list[str]:
    selected = _supported_operations(provider, operations)
    enabled = {OPERATIONS[key].feature for key in selected}
    if local_tasks:
        enabled.add("tasks")
    return [key for key in FEATURES if key in enabled]


def default_owner_grants(
    features: Iterable[str], owner_id: str | None
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    if not isinstance(owner_id, str) or not owner_id:
        return {}, {}
    read = {key: [owner_id] for key in features if key in FEATURES}
    return read, {key: [owner_id] for key in read if key in BUILTIN_ACTIONS}


def validate_nickname(options: Mapping[str, Any], name: str) -> None:
    if not valid_account(name):
        raise Problem("invalid_name")
    if any(
        account_alias(other) == name
        for other in options.get("accounts", {}) if isinstance(other, str)
    ):
        raise Problem("duplicate_account")


def apply_wizard_account(
    options: Mapping[str, Any], name: str, provider: str, *,
    identity: str, binding: str, features: list[str], local_tasks: bool,
    calendars: list[str], owner_id: str | None, hint: str,
    feature_read: Mapping[str, list[str]], feature_propose: Mapping[str, list[str]],
    users: Mapping[str, str], existing_profile: Mapping[str, Any] | None = None,
    mail_text: list[str] | None = None,
) -> dict[str, Any]:
    """Commit only newly confirmed grants, never a previous dashboard publication."""
    if provider not in PROVIDERS:
        raise Problem("unsupported")
    if existing_profile is None:
        validate_nickname(options, name)
    elif not valid_account(name):
        raise Problem("invalid_name")
    previous = dict(existing_profile or {})
    previous.pop("published", None)
    default = previous.get("default_calendar")
    form = {
        "features": features,
        "local_tasks": local_tasks,
        "calendars": "\n".join(calendars),
        "default_calendar": default if default in calendars else "",
        "default_task_list": previous.get("default_task_list") or "",
        "owner_id": owner_id,
        "hint": hint,
        "feature_read": feature_read,
        "mail_text": mail_text,
        "feature_propose": {
            key: group for key, group in feature_propose.items() if key in BUILTIN_ACTIONS
        },
    }
    profile = account_options(previous, form, users)
    if profile["calendars"] != list(dict.fromkeys(calendars)):
        raise Problem("invalid_calendar")
    profile.update(provider=provider, binding=binding, identity=identity)
    return {**options, "accounts": {**options.get("accounts", {}), name: profile}}


def apply_telegram_bot(
    draft: Mapping[str, Any], bot: TelegramBotConfig | None
) -> dict[str, Any]:
    updated = dict(draft)
    previous = TelegramBotConfig.from_options(draft.get("telegram_bot"))
    if bot is None or previous is None or previous.bot_id != bot.bot_id:
        updated.pop("telegram_channels", None)
        updated.pop("watch", None)
    if bot is None:
        updated.pop("telegram_bot", None)
    else:
        updated["telegram_bot"] = {
            "token": bot.token, "bot_id": bot.bot_id, "username": bot.username
        }
    return updated


def telegram_token_pending_save(initial: Mapping[str, Any], draft: Mapping[str, Any]) -> bool:
    saved = TelegramBotConfig.from_options(initial.get("telegram_bot"))
    current = TelegramBotConfig.from_options(draft.get("telegram_bot"))
    return (
        saved is not None and current is not None
        and saved.bot_id == current.bot_id and saved.token != current.token
    )


def apply_telegram_owner(
    draft: Mapping[str, Any], owner_id: str, chat_id: int, label: str = ""
) -> dict[str, Any]:
    settings = Settings.from_options(draft)
    bot = settings.telegram_bot
    if bot is None:
        raise Problem("no_bot")
    row = telegram_channel_options(settings, owner_id, bot.bot_id, chat_id, label)
    channels = {**draft.get("telegram_channels", {}), owner_id: row}
    return {**draft, "telegram_channels": channels}


def remove_telegram_owner(draft: Mapping[str, Any], owner_id: str) -> dict[str, Any]:
    channels = dict(draft.get("telegram_channels", {}))
    if owner_id not in channels:
        raise Problem("options_changed")
    del channels[owner_id]
    updated = {**draft, "telegram_channels": channels}
    if isinstance(watch := draft.get("watch"), Mapping) and owner_id in watch:
        updated["watch"] = {uid: row for uid, row in watch.items() if uid != owner_id}
    return updated


def apply_watch_settings(draft, owner, form, users, entities, *, saved):
    """Apply one settings draft while refusing grants into two notebooks."""
    settings = Settings.from_options(draft)
    if owner not in users or settings.telegram_for(owner) is None:
        raise Problem("watch_no_chat")
    row = {key: form[key] for key in vars(WatchConfig()) if key in form and key != "nonce"}
    row.setdefault("managers", [])
    if row.get("entity_id") == "preferred":
        row["entity_id"] = ""
    config = WatchConfig.from_options(row)
    if config is None:
        raise Problem("watch_invalid_settings")
    if (config.entity_id and config.entity_id not in entities) or (config.enabled and not entities):
        raise Problem("watch_no_ai")
    if any(uid not in users for uid in config.managers):
        raise Problem("unknown_user")
    rows = draft.get("watch")
    rows = dict(rows) if isinstance(rows, Mapping) else {}
    reserved = {owner, *settings.watch}
    for other, prior in rows.items():
        if other != owner and settings.telegram_for(other) is not None and isinstance(prior, Mapping):
            reserved.update(_identifiers(prior.get("managers")))
    if reserved.intersection(config.managers):
        raise Problem("watch_manager_conflict")
    if config.enabled:
        row["nonce"] = saved.nonce if saved and saved.enabled else uuid4().hex
    return {**draft, "watch": {**rows, owner: row}}


def parse_chat_id(raw: object) -> int:
    """Accept only a positive private chat ID, with no signs or whitespace."""
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        try:
            raw = int(raw)
        except ValueError:
            raise Problem("invalid_chat_id") from None
    if type(raw) is not int or raw <= 0:
        raise Problem("invalid_chat_id")
    return raw


def display_text(value: str) -> str:
    """Keep names and hints inert in Markdown, including Telegram display names."""
    return "`" + " ".join(value.replace("`", "’").splitlines()) + "`"


def format_telegram_summary(
    settings: Settings, users: Mapping[str, str], ha_language: str, *,
    token_pending_save: bool = False,
) -> str:
    def label(key):
        return settings.message(key, ha_language)

    bot = settings.telegram_bot
    if not bot:
        return f"**{label('setup_bot')}** — {label('setup_no_bot')}"
    lines = [f"**{label('setup_bot')}** — @{bot.username}"]
    channels = settings.telegram_channels
    if channels:
        lines.append(f"**{label('setup_owners')}**")
        for uid, chat in channels.items():
            recipient = f"{display_text(chat.label)} · " if chat.label else ""
            lines.append(f"- {display_text(users.get(uid, uid))} — {recipient}{chat.chat_id}")
    if token_pending_save:
        lines.append(label("setup_save_bot"))
    elif not channels or any(
        account.owner_id and account.owner_id not in channels
        for account in settings.accounts.values()
    ):
        lines.append(label("setup_pair"))
    return "\n\n".join(lines)


def format_status_summary(
    settings: Settings, users: Mapping[str, str], ha_language: str, *,
    dirty: bool = False, connected: Mapping[str, bool] | None = None,
) -> str:
    def label(key):
        return settings.message(key, ha_language)

    lines = [f"**{label('setup_unsaved')}**"] if dirty else []
    lines.append(f"**{label('setup_language')}** — {label('setup_' + settings.language)}")
    if settings.accounts:
        lines.append(f"**{label('accounts')}**")
    incomplete = not settings.accounts
    for name, profile in settings.accounts.items():
        parts = [display_text(name), profile.provider.capitalize()]
        active = connected.get(name) if connected is not None else bool(profile.connection)
        if active is not None:
            parts.append(label("setup_connected" if active else "setup_disconnected"))
            incomplete |= not active
        if owner := profile.owner_id:
            parts.append(f"{label('setup_owner')} — {display_text(users.get(owner, owner))}")
        if profile.hint:
            parts.append(display_text(profile.hint))
        parts.append(", ".join(label(feature) for feature in profile.features) or "—")
        lines.append("- " + " · ".join(parts))
    if incomplete:
        lines.append(label("setup_connect"))
    if any(not profile.owner_id for profile in settings.accounts.values()):
        lines.append(label("setup_assign"))
    if any(
        "calendars" in profile.features and not profile.calendars
        for profile in settings.accounts.values()
    ):
        lines.append(label("setup_allow"))
    lines.append(format_telegram_summary(settings, users, ha_language))
    return "\n\n".join(lines)
