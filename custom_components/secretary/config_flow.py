"""Set up and configure the Secretary service through Home Assistant."""

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .accounts import bound, service_entry
from .approvals import BUILTIN_ACTIONS
from .assist_args import account_alias, valid_account
from .calendars import _discover
from .forms import choices, translated
from .messages import LANGUAGES
from .planner import DOMAIN, Problem
from .settings import FEATURES, PROVIDERS, Settings, account_options
from .sign_in import AccountStatusFlow, SignIn

_GRANT_FIELDS = {
    f"{action}_{feature}": (action, feature)
    for feature in FEATURES
    for action in ("read", "propose")
    if action == "read" or feature in BUILTIN_ACTIONS
}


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
    """Save one section at a time. The service listens for options changes."""

    _initial_options: Mapping[str, Any]
    _account: str
    _provider: str

    def _abort_if_changed(self) -> ConfigFlowResult | None:
        """Check after any user lookup and before using the dialog's selections."""
        if self.config_entry.options is not self._initial_options:
            return self.async_abort(reason="options_changed")
        return None

    @property
    def _settings(self) -> Settings:
        return Settings.from_options(self.config_entry.options)

    def _save(self, **changes: Any) -> ConfigFlowResult:
        return self.async_create_entry(
            title="", data={**self.config_entry.options, **changes}
        )

    async def _users(self) -> dict[str, str]:
        return {
            user.id: user.name or user.id
            for user in await self.hass.auth.async_get_users()
            if user.is_active and not user.system_generated
        }

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        # Core replaces the options mapping on change, including grant revocation.
        self._initial_options = self.config_entry.options
        items = ["language", "add_account"]
        if self._settings.accounts:
            items.extend(["edit_account", "discover", "publish", "remove_account"])
        if self._settings.telegram_channels:
            items.append("clear_telegram")
        return self.async_show_menu(step_id="init", menu_options=items)

    async def async_step_language(self, user_input=None) -> ConfigFlowResult:
        if abort := self._abort_if_changed():
            return abort
        if user_input is not None:
            return self._save(language=user_input["language"])
        settings = self._settings
        return self.async_show_form(
            step_id="language",
            data_schema=_language_schema(settings.language),
            description_placeholders={
                "preview": settings.message("welcome", self.hass.config.language)
            },
        )

    async def async_step_add_account(self, user_input=None) -> ConfigFlowResult:
        if abort := self._abort_if_changed():
            return abort
        errors = {}
        if user_input is not None:
            name = user_input["account"].strip(" ")
            if not valid_account(name):
                errors["account"] = "invalid_name"
            elif any(
                account_alias(existing) == name
                for existing in self.config_entry.options.get("accounts", {})
                if isinstance(existing, str)
            ):
                errors["account"] = "duplicate_account"
            else:
                self._account = name
                self._provider = user_input["provider"]
                return await self.async_step_account()
        return self.async_show_form(
            step_id="add_account",
            data_schema=vol.Schema(
                {
                    vol.Required("account"): selector.TextSelector(),
                    vol.Required("provider"): translated("provider", PROVIDERS),
                }
            ),
            errors=errors,
        )

    def _pick_account(self, step_id: str) -> ConfigFlowResult:
        labels = {name: name for name in self._settings.accounts}
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required("account"): choices(labels)}),
        )

    async def async_step_edit_account(self, user_input=None) -> ConfigFlowResult:
        if abort := self._abort_if_changed():
            return abort
        if user_input is None:
            return self._pick_account("edit_account")
        self._account = user_input["account"]
        self._provider = self._settings.accounts[self._account].provider
        return await self.async_step_account()

    async def async_step_discover(self, user_input=None) -> ConfigFlowResult:
        if abort := self._abort_if_changed():
            return abort
        if user_input is None:
            return self._pick_account("discover")
        self._account = user_input["account"]
        try:
            found = await _discover(self.hass, self._account)
        except Problem as err:
            reason = "rate_limited" if str(err) == "rate_limited" else "cannot_discover"
            return self.async_abort(reason=reason)
        if abort := self._abort_if_changed():
            return abort
        self._labels = {
            info.id: f"{info.name} ({info.relation}, {info.id})" for info in found
        }
        # Retain manual IDs and missing subscriptions unless explicitly cleared.
        for cid in self._settings.accounts[self._account].calendars:
            self._labels.setdefault(cid, cid)
        if not self._labels:
            return self.async_abort(reason="cannot_discover")
        return await self.async_step_select_calendars()

    async def async_step_publish(self, user_input=None) -> ConfigFlowResult:
        if abort := self._abort_if_changed():
            return abort
        if user_input is None:
            return self._pick_account("publish")
        self._account = user_input["account"]
        profile = self._settings.accounts[self._account]
        if (
            profile.connection is None
            or "calendars" not in profile.features
            or not profile.calendars
        ):
            return self.async_abort(reason="no_selection")
        self._labels = {cid: cid for cid in profile.calendars}
        return await self.async_step_publish_calendars()

    async def async_step_publish_calendars(self, user_input=None) -> ConfigFlowResult:
        return self._calendar_choices("publish_calendars", "published", user_input)

    async def async_step_select_calendars(self, user_input=None) -> ConfigFlowResult:
        return self._calendar_choices("select_calendars", "calendars", user_input)

    def _calendar_choices(self, step, field, user_input):
        if abort := self._abort_if_changed():
            return abort
        profile = self._settings.accounts[self._account]
        if user_input is not None:
            ids = list(dict.fromkeys(user_input.get(field, [])))
            if any(cid not in self._labels for cid in ids):
                return self.async_abort(reason="options_changed")
            accounts = dict(self.config_entry.options["accounts"])
            updated = {**accounts[self._account], field: ids}
            if field == "calendars":
                updated["published"] = [cid for cid in profile.published if cid in ids]
                if profile.default_calendar not in ids:
                    updated["default_calendar"] = None
            accounts[self._account] = updated
            return self._save(accounts=accounts)
        schema = vol.Schema({vol.Optional(field): choices(self._labels, multiple=True)})
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                schema, {field: list(getattr(profile, field))}
            ),
            description_placeholders={"account": self._account},
        )

    async def async_step_remove_account(self, user_input=None) -> ConfigFlowResult:
        if abort := self._abort_if_changed():
            return abort
        if user_input is None:
            return self._pick_account("remove_account")
        accounts = dict(self.config_entry.options["accounts"])
        name = user_input["account"]
        if accounts[name].get("binding") and any(
            entry.data.get("profile") == name and bound(self.config_entry, entry)
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        ):
            return self.async_abort(reason="still_connected")
        del accounts[name]
        return self._save(accounts=accounts)

    async def async_step_account(self, user_input=None) -> ConfigFlowResult:
        users = await self._users()
        if abort := self._abort_if_changed():
            return abort
        accounts = dict(self.config_entry.options.get("accounts", {}))
        previous = accounts.get(self._account, {"provider": self._provider})
        errors = {}
        if user_input is not None:
            form = {**user_input, "feature_read": {}, "feature_propose": {}}
            for field, (action, feature) in _GRANT_FIELDS.items():
                if field in user_input:
                    form[f"feature_{action}"][feature] = user_input[field]
            try:
                accounts[self._account] = account_options(previous, form, users)
            except Problem as err:
                errors["base"] = str(err)
            else:
                return self._save(accounts=accounts)

        account = self._settings.accounts.get(self._account)
        schema = vol.Schema(
            {
                vol.Optional("features"): translated("feature", FEATURES, multiple=True),
                vol.Optional("calendars"): selector.TextSelector(
                    selector.TextSelectorConfig(multiline=True)
                ),
                vol.Optional("default_calendar"): selector.TextSelector(),
                vol.Optional("default_task_list"): selector.TextSelector(),
                vol.Optional("local_tasks"): selector.BooleanSelector(),
                vol.Optional("task_reader"): choices(users),
                vol.Optional("owner_id"): choices(users),
                vol.Optional("hint"): selector.TextSelector(),
                **{vol.Optional(field): choices(users, multiple=True) for field in _GRANT_FIELDS},
            }
        )
        values = {}
        if account:
            values = {
                "features": list(account.features),
                "local_tasks": account.local_tasks,
                "task_reader": account.task_reader if account.task_reader in users else None,
                "calendars": "\n".join(account.calendars),
                "default_calendar": account.default_calendar or "",
                "default_task_list": account.default_task_list or "",
                "owner_id": account.owner_id if account.owner_id in users else None,
                "hint": account.hint,
            }
            for field, (action, feature) in _GRANT_FIELDS.items():
                group = account.readers if action == "read" else account.proposers
                values[field] = [uid for uid in group(feature) if uid in users]
        # Suggested values let the user clear a field without restoring a default.
        return self.async_show_form(
            step_id="account",
            data_schema=self.add_suggested_values_to_schema(
                schema, values if user_input is None else user_input
            ),
            description_placeholders={"account": self._account},
            errors=errors,
        )

    async def async_step_clear_telegram(self, user_input=None) -> ConfigFlowResult:
        users = await self._users()
        if abort := self._abort_if_changed():
            return abort
        channels = self._settings.telegram_channels
        if user_input is not None:
            owner = user_input["owner_id"]
            if owner not in channels:
                return self.async_abort(reason="options_changed")
            remaining = dict(self.config_entry.options["telegram_channels"])
            del remaining[owner]
            return self._save(telegram_channels=remaining)
        labels = {
            owner: users.get(owner, binding.label or owner)
            for owner, binding in channels.items()
        }
        return self.async_show_form(
            step_id="clear_telegram",
            data_schema=vol.Schema({vol.Required("owner_id"): choices(labels)}),
        )
