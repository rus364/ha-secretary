"""Set up and configure the Secretary service through Home Assistant."""

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

import probatio
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.components.http import KEY_HASS_USER, current_request
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from . import telegram_bot_api, watch
from .accounts import bound, service_entry
from .calendars import _discover
from .flow_helpers import (
    apply_telegram_bot,
    apply_telegram_owner,
    apply_watch_settings,
    display_text,
    format_status_summary,
    format_telegram_summary,
    granted_operations,
    parse_chat_id,
    remove_telegram_owner,
    telegram_token_pending_save,
    validate_new_publications,
)
from .forms import (
    active_users,
    calendar_labels,
    choices,
    grant_fields,
    grant_values,
    selected_grants,
    translated,
)
from .messages import LANGUAGES
from .planner import DOMAIN, Problem
from .settings import (
    FEATURES, WATCH_MAX_CALLS, WATCH_MAX_MESSAGES, Settings, TelegramBotConfig, WatchConfig,
    _short_text, account_options,
)
from .sign_in import AccountStatusFlow, SignIn


def _back_field(optional=vol.Optional):
    return {optional("back"): selector.BooleanSelector()}


def _language_schema(current: str) -> vol.Schema:
    return vol.Schema(
        {vol.Required("language", default=current): translated("language", LANGUAGES)}
    )


class SecretaryConfigFlow(SignIn, ConfigFlow, domain=DOMAIN):
    """One service entry, including installations with no accounts."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if service_entry(self.hass) is not None:
            if user_input is not None:
                return self.async_abort(reason="single_instance_allowed")
            return await self.async_step_connect()
        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title="Secretary", data={}, options={"language": user_input["language"]}
            )
        return self.async_show_form(
            step_id="user", data_schema=_language_schema("follow")
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if getattr(config_entry, "unique_id", DOMAIN) != DOMAIN:
            return AccountStatusFlow()
        return SecretaryOptionsFlow()


class SecretaryOptionsFlow(OptionsFlow):
    """Edit a private draft until the user explicitly saves it."""

    _initial_options: Mapping[str, Any] | None = None
    _account: str
    _watch_undo_id: str | None = None

    def _abort_if_changed(self) -> ConfigFlowResult | None:
        # Core replaces the options mapping on change, including grant revocation.
        if self.config_entry.options is not self._initial_options:
            return self.async_abort(reason="options_changed")
        return None

    @property
    def _draft_settings(self) -> Settings:
        return Settings.from_options(self._draft)

    @property
    def _dirty(self) -> bool:
        return self._draft != self._initial_options

    def _connected(self) -> dict[str, ConfigEntry]:
        return {
            entry.data["profile"]: entry
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if bound(self.config_entry, entry)
        }

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        if self._initial_options is None:
            self._initial_options = self.config_entry.options
            self._draft = deepcopy(dict(self._initial_options))
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        settings = self._draft_settings
        connected = self._connected()
        summary = format_status_summary(
            settings, users, self.hass.config.language, dirty=self._dirty,
            connected={name: name in connected for name in settings.accounts},
        )
        items = ["manage_account"] if settings.accounts else []
        items.extend(["telegram_menu", "watch_menu", "language", "guides_menu"])
        items.append("save_and_close" if self._dirty else "close")
        return self.async_show_menu(
            step_id="init", menu_options=items, description_placeholders={"summary": summary}
        )

    async def async_step_back(self, user_input=None):
        return await self.async_step_init()

    async def async_step_save_and_close(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        if not self._dirty:
            return self.async_abort(reason="closed")
        try:
            validate_new_publications(
                self._initial_options,
                self._draft,
                {name: entry.data for name, entry in self._connected().items()},
            )
        except Problem as err:
            return self.async_abort(reason=str(err))
        return self.async_create_entry(title="", data=self._draft)

    async def async_step_close(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        if self._dirty:
            return await self.async_step_init()
        return self.async_abort(reason="closed")

    async def async_step_language(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        if user_input is not None:
            if user_input.get("back"):
                return await self.async_step_init()
            self._draft["language"] = user_input["language"]
            return await self.async_step_init()
        settings = self._draft_settings
        return self.async_show_form(
            step_id="language",
            data_schema=_language_schema(settings.language).extend(_back_field()),
            description_placeholders={
                "preview": settings.message("welcome", self.hass.config.language)
            },
        )

    async def async_step_manage_account(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        accounts = self._draft_settings.accounts
        if user_input is not None:
            if user_input.get("back") or not user_input.get("account"):
                return await self.async_step_init()
            self._account = user_input["account"]
        elif len(accounts) == 1:
            self._account = next(iter(accounts))
        else:
            labels = {name: name for name in accounts}
            return self.async_show_form(
                step_id="manage_account",
                data_schema=vol.Schema({
                    vol.Optional("account"): choices(labels),
                    **_back_field(),
                }),
            )
        return await self.async_step_account_menu()

    async def async_step_account_menu(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        settings = self._draft_settings
        account = settings.accounts[self._account]
        items = ["account"]
        note = ""
        entry = self._connected().get(self._account)
        if "calendars" in account.features and entry is not None:
            saved = Settings.from_options(self._initial_options).accounts.get(self._account)
            granted = granted_operations(entry.data)
            if "calendar_list" not in granted:
                note = settings.message("setup_reconfigure_calendars", self.hass.config.language)
            elif saved is not None and "calendars" in saved.features:
                items.append("discover")
            else:
                note = settings.message("setup_save_calendars", self.hass.config.language)
            if account.calendars and ("calendar_read" in granted or account.published):
                items.append("publish")
        items.extend(["remove_account", "back"])
        return self.async_show_menu(
            step_id="account_menu", menu_options=items,
            description_placeholders={"account": display_text(self._account), "note": note},
        )

    async def async_step_account(self, user_input=None):
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        account = self._draft_settings.accounts[self._account]
        advanced = {
            "calendars": "\n".join(account.calendars),
            "default_calendar": account.default_calendar or "",
            "default_task_list": account.default_task_list or "",
            "local_tasks": account.local_tasks,
            "task_reader": account.task_reader if account.task_reader in users else None,
        }
        contact_proposers = [
            uid for uid in account.proposers("contacts") if uid in users
        ]
        errors = {}
        if user_input is not None:
            if user_input.get("back"):
                return await self.async_step_account_menu()
            # A collapsed, omitted section must not reset targets or dashboard sharing.
            advanced = user_input.get("advanced", advanced)
            form = {**user_input, **advanced, **selected_grants(user_input, FEATURES)}
            propose = form["feature_propose"]
            if "contacts" in account.feature_propose:
                propose.setdefault("contacts", contact_proposers)
            elif contact_proposers and propose.get("contacts") == contact_proposers:
                # Submitting the suggested owner leaves the default in effect.
                propose.pop("contacts")
            accounts = self._draft["accounts"]
            try:
                updated = account_options(accounts[self._account], form, users)
            except Problem as err:
                errors["base"] = str(err)
            else:
                accounts[self._account] = updated
                return await self.async_step_account_menu()

        extras = vol.Schema({
            vol.Optional("calendars"): selector.TextSelector(
                selector.TextSelectorConfig(multiline=True)
            ),
            vol.Optional("default_calendar"): selector.TextSelector(),
            vol.Optional("default_task_list"): selector.TextSelector(),
            vol.Optional("local_tasks"): selector.BooleanSelector(),
            vol.Optional("task_reader"): choices(users),
        })
        grants = grant_values(users, account.feature_read, account.feature_propose, account.mail_text)
        if contact_proposers:
            grants["propose_contacts"] = contact_proposers
        groups = {}
        for feature in FEATURES:
            key = f"access_{feature}"
            suggested = grants if user_input is None else user_input.get(key, {})
            fields = vol.Schema(grant_fields(users, (feature,)))
            groups[vol.Optional(key)] = section(
                self.add_suggested_values_to_schema(fields, suggested), {"collapsed": False}
            )
        schema = vol.Schema({
            vol.Optional("owner_id"): choices(users),
            vol.Optional("hint"): selector.TextSelector(),
            vol.Optional("features"): translated("feature", FEATURES, multiple=True),
            **groups,
            vol.Optional("advanced"): section(
                self.add_suggested_values_to_schema(extras, advanced), {"collapsed": True}
            ),
            **_back_field(),
        })
        values = {
            "owner_id": account.owner_id if account.owner_id in users else None,
            "hint": account.hint,
            "features": list(account.features),
        }
        return self.async_show_form(
            step_id="account",
            data_schema=self.add_suggested_values_to_schema(
                schema, values if user_input is None else user_input
            ),
            description_placeholders={"account": display_text(self._account)},
            errors=errors,
        )

    async def async_step_discover(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        if user_input is not None:
            return await self.async_step_account_menu()
        reason = "cannot_discover"
        try:
            found = await _discover(self.hass, self._account)
        except Exception as err:
            if isinstance(err, Problem) and str(err) in ("rate_limited", "calendar_plan"):
                reason = str(err)
            found = []
        if abort := self._abort_if_changed():
            return abort
        self._labels = calendar_labels(found)
        if not self._labels:
            return self.async_show_form(
                step_id="discover", data_schema=vol.Schema({}), errors={"base": reason}
            )
        # Keep manual IDs and missing subscriptions unless explicitly cleared.
        for cid in self._draft_settings.accounts[self._account].calendars:
            self._labels.setdefault(cid, cid)
        return await self.async_step_select_calendars()

    async def async_step_publish(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        entry = self._connected().get(self._account)
        profile = self._draft_settings.accounts[self._account]
        granted = granted_operations(entry.data if entry is not None else None)
        can_publish = "calendar_read" in granted
        if (
            entry is None
            or "calendars" not in profile.features
            or not profile.calendars
            or (not can_publish and not profile.published)
        ):
            return await self.async_step_account_menu()
        allowed = profile.calendars if can_publish else profile.published
        self._labels = {cid: cid for cid in allowed}
        return await self.async_step_publish_calendars()

    async def async_step_publish_calendars(self, user_input=None):
        return await self._calendar_choices("publish_calendars", "published", user_input)

    async def async_step_select_calendars(self, user_input=None):
        return await self._calendar_choices("select_calendars", "calendars", user_input)

    async def _calendar_choices(self, step, field, user_input):
        if abort := self._abort_if_changed():
            return abort
        profile = self._draft_settings.accounts[self._account]
        if user_input is not None:
            if user_input.get("back"):
                return await self.async_step_account_menu()
            ids = list(dict.fromkeys(user_input.get(field, [])))
            if any(cid not in self._labels for cid in ids):
                return self.async_abort(reason="options_changed")
            if field == "published" and set(ids) - set(profile.published):
                entry = self._connected().get(self._account)
                granted = granted_operations(entry.data if entry is not None else None)
                if "calendar_read" not in granted:
                    return self.async_abort(reason="options_changed")
            updated = self._draft["accounts"][self._account]
            updated[field] = ids
            if field == "calendars":
                updated["published"] = [cid for cid in profile.published if cid in ids]
                if profile.default_calendar not in ids:
                    updated["default_calendar"] = None
            return await self.async_step_account_menu()
        schema = vol.Schema({
            vol.Optional(field): choices(self._labels, multiple=True),
            **_back_field(),
        })
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                schema, {field: list(getattr(profile, field))}
            ),
            description_placeholders={"account": display_text(self._account)},
        )

    async def async_step_remove_account(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        connected = self._account in self._connected()
        if user_input and user_input.get("back"):
            return await self.async_step_account_menu()
        if user_input is not None and not connected:
            del self._draft["accounts"][self._account]
            return await self.async_step_init()
        return self.async_show_form(
            step_id="remove_account",
            data_schema=vol.Schema(_back_field()),
            description_placeholders={"account": display_text(self._account)},
            errors={"base": "still_connected"} if connected else {},
        )

    async def async_step_telegram_menu(self, user_input=None):
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        settings = self._draft_settings
        items = ["telegram_bot"]
        if settings.telegram_bot:
            items.append("telegram_add_owner")
            if settings.telegram_channels:
                items.append("telegram_remove_owner")
            items.append("telegram_remove_bot")
        items.append("back")
        return self.async_show_menu(
            step_id="telegram_menu", menu_options=items,
            description_placeholders={
                "summary": format_telegram_summary(
                    settings, users, self.hass.config.language,
                    token_pending_save=telegram_token_pending_save(
                        self._initial_options, self._draft
                    ),
                )
            },
        )

    async def async_step_telegram_bot(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        errors = {}
        if user_input is not None:
            if user_input.get("back"):
                return await self.async_step_telegram_menu()
            token = user_input.get("token", "").strip()
            try:
                bot_id, username = await telegram_bot_api.async_get_me(self.hass, token)
            except Problem as err:
                errors["base"] = (
                    str(err) if str(err) in ("invalid_token", "conflict") else "unavailable"
                )
            if abort := self._abort_if_changed():
                return abort
            if not errors:
                bot = TelegramBotConfig(token, bot_id, username)
                self._draft = apply_telegram_bot(self._draft, bot)
                return await self.async_step_telegram_menu()
        return self.async_show_form(
            step_id="telegram_bot",
            data_schema=vol.Schema({
                vol.Optional("token"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                **_back_field(),
            }),
            errors=errors,
        )

    async def async_step_telegram_add_owner(self, user_input=None):
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        errors = {}
        if user_input is not None:
            if not user_input.get("owner_id"):
                return await self.async_step_telegram_menu()
            if user_input["owner_id"] not in users:
                errors["owner_id"] = "unknown_user"
            else:
                self._owner_id = user_input["owner_id"]
                self._pair_code = None
                if user_input["method"] == "pair":
                    if telegram_token_pending_save(self._initial_options, self._draft):
                        return self._owner_picker(users, {"base": "save_bot_first"})
                    return await self.async_step_telegram_pair()
                return await self.async_step_telegram_manual()
        return self._owner_picker(users, errors)

    def _owner_picker(self, users, errors):
        return self.async_show_form(
            step_id="telegram_add_owner",
            data_schema=vol.Schema({
                vol.Optional("owner_id"): choices(users),
                vol.Required("method", default="pair"): translated(
                    "pairing_method", ("pair", "manual")
                ),
            }),
            errors=errors,
        )

    def _duplicate_chat(self):
        return any(
            owner != self._owner_id and chat.chat_id == self._chat_id
            for owner, chat in self._draft_settings.telegram_channels.items()
        )

    def _clear_pairing(self):
        if self._pair_code is not None:
            telegram_bot_api.clear_pairing(self.hass, self._owner_id, self._pair_code)
            self._pair_code = None

    async def async_step_telegram_pair(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        bot = self._draft_settings.telegram_bot
        errors = {}
        if user_input is not None and user_input.get("back"):
            self._clear_pairing()
            return await self.async_step_telegram_menu()
        if user_input is not None and self._pair_code is not None:
            matched = None
            try:
                matched = await telegram_bot_api.poll_pairing(
                    self.hass, bot.token, bot.bot_id, self._owner_id, code=self._pair_code
                )
            except Problem as err:
                errors["base"] = "bot_conflict" if str(err) == "conflict" else "unavailable"
            if abort := self._abort_if_changed():
                return abort
            if matched is not None:
                self._chat_id, self._label = matched
                if self._duplicate_chat():
                    self._clear_pairing()
                    users = await active_users(self.hass)
                    if abort := self._abort_if_changed():
                        return abort
                    return self._owner_picker(users, {"base": "duplicate_chat"})
                return await self.async_step_telegram_confirm_owner()
            if not telegram_bot_api.has_pairing(
                self.hass, self._owner_id, bot.bot_id, self._pair_code
            ):
                self._pair_code = None
            errors.setdefault("base", "pairing_pending")
        if self._pair_code is None:
            self._pair_code = telegram_bot_api.start_pairing(
                self.hass, self._owner_id, bot.bot_id
            )
        return self.async_show_form(
            step_id="telegram_pair", data_schema=vol.Schema(_back_field()),
            description_placeholders={
                "link": f"https://t.me/{bot.username}?start={self._pair_code}",
                "code": self._pair_code,
            },
            errors=errors,
        )

    async def async_step_telegram_manual(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        errors = {}
        if user_input is not None:
            if user_input.get("back"):
                return await self.async_step_telegram_menu()
            try:
                self._chat_id = parse_chat_id(user_input.get("chat_id"))
            except Problem as err:
                errors["chat_id"] = str(err)
            else:
                self._label = user_input.get("label", "").strip()
                if not _short_text(self._label):
                    errors["label"] = "invalid_label"
                elif self._duplicate_chat():
                    errors["base"] = "duplicate_chat"
                else:
                    return await self.async_step_telegram_confirm_owner()
        return self.async_show_form(
            step_id="telegram_manual",
            data_schema=vol.Schema({
                vol.Optional("chat_id"): selector.TextSelector(),
                vol.Optional("label"): selector.TextSelector(),
                **_back_field(),
            }),
            errors=errors,
        )

    async def async_step_telegram_confirm_owner(self, user_input=None):
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        if self._owner_id not in users:
            self._clear_pairing()
            return self._owner_picker(users, {"owner_id": "unknown_user"})
        if user_input is not None:
            if not user_input.get("back"):
                self._draft = apply_telegram_owner(
                    self._draft, self._owner_id, self._chat_id, self._label
                )
            self._clear_pairing()
            return await self.async_step_telegram_menu()
        return self.async_show_form(
            step_id="telegram_confirm_owner", data_schema=vol.Schema(_back_field()),
            description_placeholders={
                "owner": display_text(users[self._owner_id]),
                "label": display_text(self._label) if self._label else "—",
                "chat_id": str(self._chat_id),
            },
        )

    async def async_step_telegram_remove_owner(self, user_input=None):
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        if user_input is not None:
            if not user_input.get("owner_id"):
                return await self.async_step_telegram_menu()
            try:
                self._draft = remove_telegram_owner(self._draft, user_input["owner_id"])
            except Problem as err:
                return self.async_abort(reason=str(err))
            return await self.async_step_telegram_menu()
        labels = {
            uid: (
                f"{users.get(uid, uid)} — {chat.label} ({chat.chat_id})"
                if chat.label else f"{users.get(uid, uid)} ({chat.chat_id})"
            )
            for uid, chat in self._draft_settings.telegram_channels.items()
        }
        return self.async_show_form(
            step_id="telegram_remove_owner",
            data_schema=vol.Schema({vol.Optional("owner_id"): choices(labels)}),
        )

    async def async_step_telegram_remove_bot(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        if user_input is not None:
            if not user_input.get("back"):
                self._draft = apply_telegram_bot(self._draft, None)
            return await self.async_step_telegram_menu()
        return self.async_show_form(
            step_id="telegram_remove_bot", data_schema=vol.Schema(_back_field())
        )

    def _watch_label(self, key):
        return self._draft_settings.message(key, self.hass.config.language)

    async def _watch_caller(self):
        request = current_request.get()
        user = request.get(KEY_HASS_USER) if request is not None else None
        runtime = watch.get_runtime(self.hass)
        if not user or not runtime or runtime.entry is not self.config_entry:
            return None, None
        try:
            return await runtime.async_notebook_for(user.id, enabled_only=False), user.id
        except Problem:
            return None, None

    async def async_step_watch_menu(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        items = ["watch_settings"]
        self._watch_undo_id = None
        book, caller = await self._watch_caller()
        if book:
            try:
                self._watch_undo_id = await book.async_latest_change_id(caller=caller, enabled_only=False)
            except Problem as err:
                if str(err) != "no_access":
                    return self.async_abort(reason="watch_unavailable")
            else:
                items.extend(["watch_wishes", "watch_tasks"])
                if self._watch_undo_id is not None:
                    items.append("watch_undo")
        if abort := self._abort_if_changed():
            return abort
        return self.async_show_menu(step_id="watch_menu", menu_options=[*items, "back"])

    async def async_step_watch_undo(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        change_id = self._watch_undo_id
        book, caller = await self._watch_caller()
        if book and change_id is not None:
            try:
                await book.async_edit(
                    "undo", caller=caller, enabled_only=False, change_id=change_id, notify=caller != book.owner,
                )
            except Problem as err:
                if str(err) not in ("no_access", "watch_no_undo"):
                    return self.async_abort(reason="watch_unavailable")
        return await self.async_step_watch_menu()

    async def async_step_watch_settings(self, user_input=None):
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        settings = self._draft_settings
        owners = {uid: label for uid, label in users.items() if settings.telegram_for(uid)}
        if user_input and user_input.get("back"):
            return await self.async_step_watch_menu()
        if len(owners) == 1 or user_input and user_input.get("owner_id") in owners:
            self._watch_owner = next(iter(owners)) if len(owners) == 1 else user_input["owner_id"]
            return await self.async_step_watch_settings_edit()
        fields = _back_field(probatio.Optional)
        if owners:
            fields[probatio.Optional("owner_id")] = choices(owners)
        return self.async_show_form(
            step_id="watch_settings", data_schema=probatio.Schema(fields),
            description_placeholders={"notice": self._watch_label(
                "watch_select_owner" if owners else "watch_no_chat"
            )},
        )

    async def async_step_watch_settings_edit(self, user_input=None):
        users = await active_users(self.hass)
        if abort := self._abort_if_changed():
            return abort
        owner = getattr(self, "_watch_owner", None)
        settings = self._draft_settings
        if owner not in users or settings.telegram_for(owner) is None:
            return await self.async_step_watch_settings()
        current = settings.watch_for(owner) or WatchConfig()
        entities = self.hass.states.async_entity_ids("ai_task")
        if user_input and user_input.get("back"):
            return await self.async_step_watch_menu()
        errors = {}
        if user_input is not None:
            try:
                saved = Settings.from_options(self._initial_options).watch_for(owner)
                self._draft = apply_watch_settings(self._draft, owner, user_input, users, entities, saved=saved)
            except Problem as err:
                errors["base"] = str(err)
            else:
                return await self.async_step_watch_menu()
        ai_choices = {"preferred": self._watch_label("watch_preferred"), **{eid: eid for eid in entities}}
        entity = current.entity_id if current.entity_id in entities else "preferred"
        voice_choices = {
            "automatic": self._watch_label("watch_voice_automatic"),
            "off": self._watch_label("watch_voice_disabled"),
            **{eid: eid for eid in self.hass.states.async_entity_ids("stt")},
        }
        voice_choices.setdefault(current.voice, current.voice)
        bounds = {
            "first_hour": (0, 23), "last_hour": (1, 24),
            "messages": (1, WATCH_MAX_MESSAGES), "calls": (1, WATCH_MAX_CALLS),
        }
        fields = probatio.Schema({
            probatio.Required("enabled", default=current.enabled): selector.BooleanSelector(),
            probatio.Required("entity_id", default=entity): choices(ai_choices),
            probatio.Required("voice", default=current.voice): choices(voice_choices),
            **{
                probatio.Required(key, default=getattr(current, key)):
                    probatio.All(int, probatio.Range(min=low, max=high))
                for key, (low, high) in bounds.items()
            },
            probatio.Optional("managers", default=[uid for uid in current.managers if uid in users]):
                choices({uid: name for uid, name in users.items() if uid != owner}, multiple=True, compact=True),
            **_back_field(probatio.Optional),
        })
        return self.async_show_form(
            step_id="watch_settings_edit", data_schema=fields, errors=errors,
            description_placeholders={
                "owner": display_text(users[owner]),
                "notice": self._watch_label("watch_ai_ready" if entities else "watch_no_ai"),
            },
        )

    async def async_step_watch_wishes(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        book, caller = await self._watch_caller()
        if not book or user_input and user_input.get("back"):
            return await self.async_step_watch_menu()
        errors = {}
        try:
            if user_input is not None:
                await book.async_edit(
                    "set_wishes", wishes=user_input.get("wishes", ""), caller=caller, enabled_only=False,
                    notify=caller != book.owner,
                )
                return await self.async_step_watch_menu()
            wishes = (await book.async_read(caller=caller, enabled_only=False))["wishes"]
        except Problem as err:
            if str(err) == "no_access":
                return await self.async_step_watch_menu()
            errors["base"] = "watch_unavailable" if str(err) == "unavailable" else str(err)
            wishes = (user_input or {}).get("wishes", "")
        fields = probatio.Schema({
            probatio.Optional("wishes"): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
            **_back_field(probatio.Optional),
        })
        return self.async_show_form(
            step_id="watch_wishes", errors=errors,
            data_schema=self.add_suggested_values_to_schema(fields, {"wishes": wishes}),
        )

    async def async_step_watch_tasks(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        book, caller = await self._watch_caller()
        if not book or user_input and user_input.get("back"):
            return await self.async_step_watch_menu()
        try:
            tasks = (await book.async_read(caller=caller, enabled_only=False))["tasks"]
        except Problem as err:
            if str(err) == "no_access":
                return await self.async_step_watch_menu()
            return self.async_abort(reason="watch_unavailable")
        if user_input is not None:
            self._watch_task = next((task for task in tasks if task["id"] == user_input.get("task")), None)
            if self._watch_task is not None or user_input.get("task") == "new":
                self._watch_book = book
                return await self.async_step_watch_task()
        labels = {"new": self._watch_label("watch_add_task")}
        for task in tasks:
            title = self._watch_label("watch_general_check") if task["builtin"] else task["text"]
            title = " ".join(title.splitlines())[:100]
            label = f"{title} · {task['schedule']}"
            if task["paused"]:
                label = f"{label} · {self._watch_label('watch_paused')}"
            labels[task["id"]] = label
        return self.async_show_form(
            step_id="watch_tasks",
            data_schema=probatio.Schema({
                probatio.Required("task", default="new"): choices(labels),
                **_back_field(probatio.Optional),
            }),
        )

    async def async_step_watch_task(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        book, caller = await self._watch_caller()
        if not book or book is not getattr(self, "_watch_book", None) or (user_input and user_input.get("back")):
            return await self.async_step_watch_tasks()
        task = self._watch_task
        errors = {}
        if user_input is not None:
            fields = {
                key: user_input[key] for key in ("text", "schedule", "paused")
                if key in user_input and (task is None or user_input[key] != task[key])
            }
            try:
                if task is None:
                    await book.async_edit(
                        "add", caller=caller, enabled_only=False, notify=caller != book.owner, **fields,
                    )
                elif user_input.get("remove") or fields:
                    operation = "remove" if user_input.get("remove") else "change"
                    await book.async_edit(
                        operation, task=task["id"], caller=caller, enabled_only=False,
                        notify=caller != book.owner, **fields,
                    )
            except Problem as err:
                if str(err) == "no_access":
                    return await self.async_step_watch_tasks()
                errors["base"] = "watch_unavailable" if str(err) == "unavailable" else str(err)
            else:
                return await self.async_step_watch_tasks()
        fields = {
            probatio.Optional("schedule"): selector.TextSelector(),
            probatio.Optional("paused", default=task["paused"] if task else False): selector.BooleanSelector(),
            **_back_field(probatio.Optional),
        }
        if task is None or not task["builtin"]:
            fields = {probatio.Optional("text"): selector.TextSelector(
                selector.TextSelectorConfig(multiline=True)
            ), **fields}
            if task:
                fields[probatio.Optional("remove")] = selector.BooleanSelector()
        suggested = {key: value for key, value in (user_input or task or {}).items() if key in fields}
        return self.async_show_form(
            step_id="watch_task", errors=errors,
            data_schema=self.add_suggested_values_to_schema(probatio.Schema(fields), suggested),
        )

    async def async_step_guides_menu(self, user_input=None):
        if abort := self._abort_if_changed():
            return abort
        return self.async_show_menu(
            step_id="guides_menu",
            menu_options=["guide_google", "guide_yandex", "guide_telegram", "guide_assist", "back"],
        )

    async def _guide(self, step, user_input):
        if abort := self._abort_if_changed():
            return abort
        if user_input is not None:
            return await self.async_step_guides_menu()
        return self.async_show_form(step_id=step, data_schema=vol.Schema({}))

    async def async_step_guide_google(self, user_input=None):
        return await self._guide("guide_google", user_input)

    async def async_step_guide_yandex(self, user_input=None):
        return await self._guide("guide_yandex", user_input)

    async def async_step_guide_telegram(self, user_input=None):
        return await self._guide("guide_telegram", user_input)

    async def async_step_guide_assist(self, user_input=None):
        return await self._guide("guide_assist", user_input)
