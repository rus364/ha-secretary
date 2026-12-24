"""Guided account setup, reconfiguration and reauthentication."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

import voluptuous as vol
from homeassistant.components.http import KEY_HASS_USER, current_request
from homeassistant.config_entries import SOURCE_RECONFIGURE, OptionsFlow
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .accounts import Connection, bound, service_entry
from .application_credentials import applications, redirect_uri, register, resolve
from .calendars import _discover_token
from .flow_helpers import (
    apply_wizard_account,
    default_owner_grants,
    derive_features,
    display_text,
    parse_manual_calendars,
    provider_operations,
    validate_nickname,
    validate_operations,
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
from .mail_yandex import verify_mail
from .planner import DOMAIN, Problem
from .providers import (
    EMAIL,
    GOOGLE,
    OPERATIONS,
    available,
    callback_code,
    digest,
    password_session,
    permissions,
    scopes,
    uses_caldav,
    uses_passwords,
    validate_session,
)
from .settings import FEATURES, PROVIDERS, Settings, _short_text
from .yandex import verify_contacts
from .yandex_calendar import verify_calendar

# Saved applications have an auth domain or a credential ID as their key. Both name the integration.
OTHER_APP = "other"
GUIDE = "https://github.com/rus364/ha-secretary/blob/main/docs/setup.md"
APIS = {
    "calendars": ("Calendar", "calendar-json.googleapis.com"),
    "contacts": ("People", "people.googleapis.com"),
    "mail": ("Gmail", "gmail.googleapis.com"),
    "tasks": ("Tasks", "tasks.googleapis.com"),
}


def _labels(provider, operations, *, caldav=False, passwords=False):
    """Only show known public protocol identifiers in scope summaries."""
    return ", ".join(dict.fromkeys(
        "CalDAV" if caldav and op.feature == "calendars"
        else ("SMTP" if op.write else "IMAP") if passwords and op.feature == "mail"
        else getattr(op, provider).removeprefix(GOOGLE)
        for key, op in OPERATIONS.items()
        if key in operations and getattr(op, provider)
    )) or "—"


def _result(data, granted):
    provider, requested = data["provider"], data["operations"]
    routes = {"caldav": uses_caldav(data), "passwords": uses_passwords(data)}
    report = {
        "granted": _labels(provider, granted, **routes),
        "missing": _labels(provider, set(requested) - set(granted), **routes),
    }
    if provider == "yandex" and not uses_passwords(data) and {"calendar_write", "free_busy"}.issubset(requested):
        # Report the additional identity scope for invitations.
        key = "granted" if EMAIL in data["token"]["scope"].split() else "missing"
        report[key] = EMAIL if report[key] == "—" else f"{report[key]}, {EMAIL}"
    return report


def _validate_kept_token(token):
    validate_session(token)
    # Keeping the saved token cannot refresh its access token.
    if token["expires_at"] <= time.time():
        raise Problem("expired")


class AccountStatusFlow(OptionsFlow):
    """Configure on a connected entry performs a live, account-local check."""

    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        runtime = getattr(entry, "runtime_data", None)
        if not isinstance(runtime, Connection):
            return self.async_abort(reason="detached")
        try:
            granted, _ = await runtime.check(self.hass, entry, check_passwords=True)
        except Problem as err:
            return self.async_abort(reason=str(err))
        self._report = _result(entry.data, granted)
        return await self.async_step_status()

    async def async_step_status(self, user_input=None):
        if user_input is not None:
            return self.async_abort(reason="checked")
        return self.async_show_form(
            step_id="status",
            data_schema=vol.Schema({}),
            description_placeholders=self._report,
        )


class SignIn:
    """Shared steps for Add service, Reconfigure and HA's reauth repair."""

    _target = None
    _creating = False
    _caldav = False
    _blocked = False
    _keeping_sign_in = False

    def _snapshot(self):
        self._service = service_entry(self.hass)
        if not self._service:
            return False
        self._options = self._service.options
        self._profiles = Settings.from_options(self._options).accounts
        return True

    def _current(self):
        if (
            service_entry(self.hass) is not self._service
            or self._service.options is not self._options
        ):
            return False
        if self._target is not None:
            return (
                self.hass.config_entries.async_get_entry(self._target.entry_id)
                is self._target
                and self._target.data is self._previous
                and bound(self._service, self._target)
            )
        return True

    def _message(self, key):
        return Settings.from_options(self._options).message(key, self.hass.config.language)

    async def async_step_connect(self, user_input=None):
        if user_input is None:
            if not self._snapshot():
                return self.async_abort(reason="options_changed")
            profiles = {
                name: f"{name} ({profile.provider})"
                for name, profile in self._profiles.items()
                if not self._options["accounts"][name].get("binding")
            }
            if not profiles:
                return await self.async_step_profile()
            # Even a profile named "__new__" must remain selectable.
            self._new_key = "__new__"
            while self._new_key in profiles:
                self._new_key += "_"
            labels = {self._new_key: self._message("new_account"), **profiles}
            return self.async_show_form(
                step_id="connect",
                data_schema=vol.Schema({vol.Required("account"): choices(labels)}),
            )
        if not self._current():
            return self.async_abort(reason="options_changed")
        self._name = user_input["account"]
        if self._name == self._new_key:
            return await self.async_step_profile()
        if (
            self._name not in self._profiles
            or self._options["accounts"][self._name].get("binding")
        ):
            return self.async_abort(reason="options_changed")
        profile = self._profiles[self._name]
        self._owner_id = profile.owner_id
        self._hint = profile.hint
        self._calendars = list(profile.calendars)
        return await self.async_step_permissions()

    async def async_step_profile(self, user_input=None):
        users = await active_users(self.hass)
        if not self._current():
            return self.async_abort(reason="options_changed")
        errors = {}
        if user_input is not None:
            name = user_input["account"].strip(" ")
            try:
                validate_nickname(self._options, name)
            except Problem as err:
                errors["account"] = str(err)
            hint = user_input.get("hint", "").strip()
            if not _short_text(hint):
                errors["hint"] = "invalid_hint"
            owner = user_input.get("owner_id")
            if owner is not None and owner not in users:
                errors["owner_id"] = "unknown_user"
            if not errors:
                self._creating = True
                self._name = name
                self._provider = user_input["provider"]
                self._owner_id = owner
                self._hint = hint
                self._calendars = []
                return await self.async_step_permissions()
        schema = vol.Schema({
            vol.Required("account"): selector.TextSelector(),
            vol.Required("provider"): translated("provider", PROVIDERS),
            vol.Optional("hint"): selector.TextSelector(),
            vol.Optional("owner_id"): choices(users),
        })
        # Core does not record who started a config flow, but the request is theirs.
        request = current_request.get()
        user = request.get(KEY_HASS_USER) if request is not None else None
        owner = user.id if user is not None else None
        if owner not in users and len(users) == 1:
            owner = next(iter(users))
        suggested = {"owner_id": owner} if owner in users else {}
        return self.async_show_form(
            step_id="profile",
            data_schema=self.add_suggested_values_to_schema(
                schema, suggested if user_input is None else user_input
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data):
        return await self._renew(self._get_reauth_entry())

    async def async_step_reconfigure(self, user_input=None):
        return await self._renew(self._get_reconfigure_entry())

    async def _renew(self, entry):
        if entry.unique_id == DOMAIN:
            return self.async_abort(reason="single_instance_allowed")
        if not self._snapshot() or not bound(self._service, entry):
            return self.async_abort(reason="detached")
        self._target = entry
        self._previous = entry.data
        self._name = entry.data["profile"]
        return await self.async_step_permissions()

    async def async_step_permissions(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        if self._creating:
            options = provider_operations(self._provider)
            self._local_tasks = bool(user_input and user_input.get("local_tasks"))
        else:
            profile = self._profiles[self._name]
            self._provider = profile.provider
            self._features = list(profile.features)
            self._local_tasks = profile.local_tasks
            options = available(profile)
            if not options and not self._local_tasks:
                return self.async_abort(reason="no_profile")
        errors = {}
        if user_input is not None:
            selected = list(dict.fromkeys(user_input.get("operations", [])))
            if user_input.get("all_operations"):
                selected = list(options)
            if not self._creating and not set(selected).issubset(options):
                return self.async_abort(reason="unsupported")
            try:
                validate_operations(self._provider, selected, local_tasks=self._local_tasks)
                if self._creating:
                    self._features = derive_features(
                        self._provider, selected, local_tasks=self._local_tasks
                    )
                self._caldav = self._provider == "yandex" and not user_input.get("calendar_api")
                self._scopes = scopes(self._provider, selected, caldav=self._caldav)
            except Problem as err:
                if str(err) not in (
                    "select_operations", "mail_requires_read", "tasks_requires_read",
                    "calendar_requires_read", "contacts_requires_read",
                ):
                    return self.async_abort(reason=str(err))
                errors["base"] = str(err)
            else:
                self._selected = selected
                if self._target and uses_passwords(self._previous):
                    return await self._start_passwords(self._previous["login"])
                if self.source == SOURCE_RECONFIGURE and self._target and self._provider == "yandex":
                    token = self._previous.get("token")
                    scope = token.get("scope") if isinstance(token, Mapping) else None
                    if isinstance(scope, str) and set(self._scopes).issubset(scope.split()):
                        return await self.async_step_yandex_renewal()
                if selected and self._caldav and not self._target:
                    return await self.async_step_method()
                return await self._application()
        fields = {}
        if options:
            fields[vol.Optional("all_operations")] = selector.BooleanSelector()
            fields[vol.Optional("operations")] = translated("operation", options, multiple=True)
        passwords = bool(self._target) and uses_passwords(self._previous)
        if self._provider == "yandex" and "calendar_list" in options and not passwords:
            fields[vol.Optional("calendar_api")] = selector.BooleanSelector()
        if self._creating:
            fields[vol.Optional("local_tasks")] = selector.BooleanSelector()
        schema = vol.Schema(fields)
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        elif self._target and options:
            previous = self._previous.get("operations", [])
            schema = self.add_suggested_values_to_schema(schema, {
                "operations": [op for op in options if op in previous],
                # An account set up for the paid API keeps it until the owner switches.
                "calendar_api": self._previous.get("calendar_route") != "caldav"
                and any(OPERATIONS[op].feature == "calendars" for op in previous),
            })
        return self.async_show_form(
            step_id="permissions",
            data_schema=schema,
            description_placeholders={"account": display_text(self._name)},
            errors=errors,
        )

    async def async_step_google(self, user_input=None):
        return await self._application(user_input)

    async def async_step_yandex(self, user_input=None):
        return await self._application(user_input)

    async def async_step_google_app(self, user_input=None):
        return await self._register(user_input)

    async def async_step_yandex_app(self, user_input=None):
        return await self._register(user_input)

    async def async_step_method(self, user_input=None):
        return self.async_show_menu(step_id="method", menu_options=["yandex_passwords", "yandex"])

    async def async_step_yandex_renewal(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        return self.async_show_menu(
            step_id="yandex_renewal", menu_options=["keep_yandex_sign_in", "yandex"],
        )

    async def async_step_keep_yandex_sign_in(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        token = self._previous["token"]
        try:
            _validate_kept_token(token)
            app = await resolve(self.hass, self._previous)
            if not self._current():
                return self.async_abort(reason="options_changed")
            self._data = self._application_data(
                self._previous["auth_implementation"], app.application_id
            )
            self._keeping_sign_in = True
            return await self._identify(app, token)
        except Problem as err:
            if not self._current():
                return self.async_abort(reason="options_changed")
            if str(err) in ("expired", "reauth_required", "app_blocked"):
                return await self._application(error="saved_sign_in_rejected")
            return self.async_abort(reason=str(err))

    async def async_step_yandex_passwords(self, user_input=None):
        """Sign in without an app. Organizations often forbid external apps."""
        if not self._current():
            return self.async_abort(reason="options_changed")
        errors = {"base": "app_blocked"} if self._blocked else {}
        if user_input is not None:
            errors = {}
            try:
                uid, _ = password_session(user_input["login"].strip())
            except Problem:
                errors["login"] = "invalid_login"
            else:
                await self.async_set_unique_id(uid)
                self._abort_if_unique_id_configured()
                return await self._start_passwords(user_input["login"].strip())
        return self.async_show_form(
            step_id="yandex_passwords",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required("login"): selector.TextSelector()}), user_input or {}
            ),
            description_placeholders={"guide": f"{GUIDE}#work-accounts"},
            errors=errors,
        )

    async def _start_passwords(self, login):
        self._uid, saved = password_session(login)
        self._email = saved["login"]
        self._data = {
            "profile": self._name,
            "provider": self._provider,
            "service_id": self._service.entry_id,
            "operations": self._selected,
            **saved,
        }
        return await self._ask_passwords()

    def _app_info(self):
        """What the provider's app needs for the selected operations."""
        info = {"guide": f"{GUIDE}#{self._provider}"}
        if self._provider == "google":
            features = {OPERATIONS[key].feature for key in self._selected}
            info["apis"] = ", ".join(
                f"[{label}](https://console.cloud.google.com/apis/library/{api})"
                for key, (label, api) in APIS.items()
                if key in features
            ) or "—"
            info["redirect"] = redirect_uri(self.hass)
        else:
            info["scopes"] = "\n".join(self._scopes)
        return info

    async def _application(self, user_input=None, *, error=None):
        """Pick a saved app. Without one, ask for its ID and secret instead."""
        try:
            apps = await applications(self.hass, self._provider)
        except Problem as err:
            return self.async_abort(reason=str(err) if self._current() else "options_changed")
        if not self._current():
            return self.async_abort(reason="options_changed")
        if not apps:
            return await self._register(error=error)
        if not user_input or "application" not in user_input:
            try:
                info = self._app_info()
            except Problem as err:
                return self.async_abort(reason=str(err))
            self._apps = {key: app.application_id for key, app in apps.items()}
            labels = {key: app.name for key, app in apps.items()}
            labels[OTHER_APP] = OTHER_APP
            schema = vol.Schema({vol.Required("application"): choices(labels, key="application")})
            if len(apps) == 1:
                schema = self.add_suggested_values_to_schema(
                    schema, {"application": next(iter(apps))}
                )
            return self.async_show_form(
                step_id=self._provider, data_schema=schema, description_placeholders=info,
                errors={"base": error} if error else None,
            )
        key = user_input["application"]
        if key == OTHER_APP:
            return await self._register()
        app = apps.get(key)
        if not app or self._apps.get(key) != app.application_id:
            return self.async_abort(reason="app_missing")
        return await self._authorize(key, app)

    async def _register(self, user_input=None, *, error=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        errors = {"base": error} if error else {}
        client_id = ""
        if user_input is not None:
            client_id = user_input["client_id"].strip()
            secret = user_input["client_secret"].strip()
            if not client_id or any(c.isspace() for c in client_id) or (
                self._provider == "google"
                and not client_id.endswith(".apps.googleusercontent.com")
            ):
                errors["client_id"] = f"invalid_client_id_{self._provider}"
            if not secret or any(c.isspace() for c in secret):
                errors["client_secret"] = "invalid_client_secret"
            if not errors:
                try:
                    key, app = await register(
                        self.hass, self._provider, client_id, secret
                    )
                except Problem as err:
                    errors["base"] = str(err)
                else:
                    if not self._current():
                        return self.async_abort(reason="options_changed")
                    return await self._authorize(key, app)
        try:
            info = self._app_info()
        except Problem as err:
            return self.async_abort(reason=str(err))
        if "scopes" in info:
            # The registration text nests this block in a numbered list.
            info["scopes"] = info["scopes"].replace("\n", "\n   ")
        schema = vol.Schema({
            vol.Required("client_id"): selector.TextSelector(),
            vol.Required("client_secret"): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        })
        # Only a Google ID can be told from a secret pasted into the wrong field.
        # Nothing else goes back to the browser.
        if self._provider != "google" or "client_id" in errors:
            client_id = ""
        return self.async_show_form(
            step_id=f"{self._provider}_app",
            data_schema=self.add_suggested_values_to_schema(schema, {"client_id": client_id}),
            description_placeholders=info,
            errors=errors,
        )

    def _application_data(self, key, application_id):
        data = {
            "profile": self._name,
            "provider": self._provider,
            "service_id": self._service.entry_id,
            "auth_implementation": key,
            "application_id": application_id,
            "operations": self._selected,
        }
        if self._caldav:
            data["calendar_route"] = "caldav"
        return data

    async def _authorize(self, key, app):
        self._keeping_sign_in = False
        self._data = self._application_data(key, app.application_id)
        try:
            if self._provider == "google":
                self._url, self._redirect = await app.google_url(self.flow_id, self._scopes)
                self._deadline = time.monotonic() + 600
                return await self.async_step_auth()
            self._challenge = await app.start_device(self._scopes)
        except Problem as err:
            return self.async_abort(reason=str(err))
        except Exception:
            return self.async_abort(reason="unavailable")
        return await self.async_step_device()

    async def async_step_auth(self, user_input=None):
        """The signed HA callback resumes this flow. Exchange only on the next step."""
        if user_input is None:
            # The frontend also reads the current step when the dialog is reopened.
            return self.async_external_step(step_id="auth", url=self._url)
        self._callback = user_input
        return self.async_external_step_done(next_step_id="exchange")

    async def async_step_exchange(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        try:
            if self._provider != "google":
                raise Problem("mismatch")
            code = callback_code(
                self._callback, self.flow_id, self._redirect, self._deadline
            )
            self._callback = {}
            app = await resolve(self.hass, self._data)
            token = await app.async_resolve_external_data(
                {"code": code, "redirect_uri": self._redirect}
            )
            return await self._identify(app, token)
        except Problem as err:
            return self.async_abort(reason=str(err))

    async def async_step_device(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        errors = {}
        if user_input is not None:
            try:
                app = await resolve(self.hass, self._data)
                token = await app.poll_device(self._challenge)
                return await self._identify(app, token)
            except Problem as err:
                # Without a selected operation there is no password to prove the address.
                if str(err) == "app_blocked" and not self._target and self._selected:
                    self._blocked = self._caldav = True
                    return await self.async_step_yandex_passwords()
                if str(err) != "pending":
                    return self.async_abort(reason=str(err))
                errors["base"] = "pending"
        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema({}),
            description_placeholders={
                "code": self._challenge.user_code,
                "interval": str(self._challenge.interval),
            },
            errors=errors,
        )

    async def _identify(self, app, token):
        uid, self._email = await app.verify(token)
        if not self._current():
            return self.async_abort(reason="options_changed")
        if self._target:
            if self._target.unique_id != uid:
                return self.async_abort(reason="mismatch")
        else:
            await self.async_set_unique_id(uid)
            self._abort_if_unique_id_configured()
        self._uid = uid
        self._data["token"] = token
        return await self._ask_passwords()

    async def _ask_passwords(self):
        """Ask for one app password per selected feature that needs it."""
        self._passwords = []
        if self._target:
            # Keep saved passwords until the owner replaces or removes them. Each stays
            # bound to its address, and every use compares that with the verified one.
            self._data.update({
                name: self._previous[name]
                for name in (
                    "contacts_password", "contacts_user", "calendar_password", "calendar_user",
                    "mail_password", "mail_user",
                )
                if name in self._previous
            })
        if self._provider == "yandex" and self._email:
            features = {OPERATIONS[key].feature for key in self._selected}
            if "contacts" in features:
                self._passwords.append("contacts")
            if self._caldav and "calendars" in features:
                self._passwords.append("calendar_password")
            if uses_passwords(self._data) and "mail" in features:
                self._passwords.append("mail_password")
        return await self._next_password()

    async def _next_password(self):
        if not self._passwords:
            return await self.async_step_confirm()
        return await getattr(self, f"async_step_{self._passwords[0]}")()

    async def async_step_contacts(self, user_input=None):
        return await self._app_password(user_input, "contacts", "contacts", verify_contacts)

    async def async_step_calendar_password(self, user_input=None):
        async def verify(session, user, password):
            await verify_calendar(session, user, password, ZoneInfo(self.hass.config.time_zone))

        return await self._app_password(user_input, "calendar_password", "calendar", verify)

    async def async_step_mail_password(self, user_input=None):
        async def verify(session, user, password):
            await verify_mail(self.hass, user, password)

        return await self._app_password(user_input, "mail_password", "mail", verify)

    async def _app_password(self, user_input, step, key, verify):
        """Ask for one Yandex app password, or keep the one saved for this address."""
        if not self._current():
            return self.async_abort(reason="options_changed")
        secret, owner = f"{key}_password", f"{key}_user"
        saved = bool(self._target and self._previous.get(secret))
        errors = {}
        if user_input is not None:
            password = "".join(user_input.get("app_password", "").split())
            if password:
                if not re.fullmatch("[a-z]{16}", password):
                    errors["app_password"] = "app_password_format"
                else:
                    try:
                        await verify(async_get_clientsession(self.hass), self._email, password)
                    except Problem as err:
                        errors["base"] = str(err)
                    else:
                        if not self._current():
                            return self.async_abort(reason="options_changed")
                        self._data.update({secret: password, owner: digest(self._email)})
            remove = not password and user_input.get("remove")
            if (
                not errors and uses_passwords(self._data) and self._passwords == [step]
                and not any(
                    self._data.get(f"{kind}_password")
                    for kind in ("contacts", "calendar", "mail") if kind != key or not remove
                )
            ):
                # Nothing else proves that the address belongs to the owner.
                errors["app_password"] = "app_password_required"
            elif remove:
                self._data.pop(secret, None)
                self._data.pop(owner, None)
            if not errors:
                self._passwords.remove(step)
                return await self._next_password()
        fields = {
            vol.Optional("app_password"): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
        }
        if saved:
            fields[vol.Optional("remove")] = selector.BooleanSelector()
        return self.async_show_form(
            step_id=step,
            data_schema=vol.Schema(fields),
            description_placeholders={"guide": f"{GUIDE}#yandex-app-passwords"},
            errors=errors,
        )

    async def _check_session(self):
        if not uses_passwords(self._data):
            await resolve(self.hass, self._data)
            validate_session(self._data["token"])

    async def async_step_confirm(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        if user_input is None:
            token = self._data["token"]
            granted = permissions(self._data, self._email or "")
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=_result(self._data, granted),
                errors=(
                    {} if uses_passwords(self._data) or token.get("refresh_token")
                    else {"base": "temporary"}
                ),
            )
        try:
            await self._check_session()
            if not self._current():
                return self.async_abort(reason="options_changed")
            if self._target:
                runtime = getattr(self._target, "runtime_data", None)
                if isinstance(runtime, Connection):
                    async with runtime.task_lock, runtime.meeting_lock, runtime.contact_lock, runtime.lock:
                        if getattr(self._target, "runtime_data", None) is not runtime:
                            return self.async_abort(reason="options_changed")
                        return self._replace()
                return self._replace()
        except Problem as err:
            if not self._current():
                return self.async_abort(reason="options_changed")
            if self._keeping_sign_in and str(err) == "expired":
                return await self._application(error="saved_sign_in_rejected")
            return self.async_abort(reason=str(err))
        self._abort_if_unique_id_configured()
        self._grant_features = list(self._features)
        self._calendar_note = ""
        self._calendar_labels = {}
        if "calendars" not in self._features:
            if "contacts" not in self._features:
                return await self.async_step_wizard_access()
            self._calendar_note = self._message("setup_contacts_calendar")
        elif "calendar_list" in permissions(self._data, self._email or ""):
            note = "setup_calendars"
            options = {}
            if uses_caldav(self._data):
                options["caldav"] = (self._email, self._data["calendar_password"])
            try:
                found = await _discover_token(
                    self.hass, self._provider, self._data["token"].get("access_token", ""), **options
                )
            except Exception as err:
                # Discovery is optional. Never surface raw provider errors or tokens.
                found = []
                if isinstance(err, Problem) and str(err) == "calendar_plan":
                    note = "calendar_plan"
            if not self._current():
                return self.async_abort(reason="options_changed")
            self._calendar_labels = calendar_labels(found)
            if not self._calendar_labels:
                self._calendar_note = self._message(note)
        elif not self._calendars:
            self._calendar_note = self._message("setup_allow")
        return await self.async_step_wizard_calendars()

    async def async_step_wizard_calendars(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        errors = {}
        if user_input is not None:
            if self._calendar_labels:
                selected = user_input.get("calendars", [])
                if any(cid not in self._calendar_labels for cid in selected):
                    errors["calendars"] = "invalid_calendar"
                else:
                    self._calendars = list(dict.fromkeys(selected))
            else:
                self._calendars = parse_manual_calendars(user_input.get("calendars", ""))
                if self._calendars and "calendars" not in self._features:
                    # Assist uses a local calendar ID for contact lookup without calendar grants.
                    self._features = [
                        key for key in FEATURES if key == "calendars" or key in self._features
                    ]
            if not errors:
                if self._calendars:
                    self._calendar_note = ""
                elif not self._calendar_note:
                    self._calendar_note = self._message("setup_allow")
                return await self.async_step_wizard_access()

        if self._calendar_labels:
            field = choices(self._calendar_labels, multiple=True)
            suggested = [cid for cid in self._calendars if cid in self._calendar_labels]
        else:
            field = selector.TextSelector(selector.TextSelectorConfig(multiline=True))
            suggested = "\n".join(self._calendars)
        return self.async_show_form(
            step_id="wizard_calendars",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Optional("calendars"): field}), {"calendars": suggested}
            ),
            description_placeholders={
                "account": display_text(self._name), "note": self._calendar_note,
            },
            errors=errors,
        )

    async def async_step_wizard_access(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        if user_input is not None:
            # The picker and access forms may have stayed open past token expiry.
            try:
                await self._check_session()
            except Problem as err:
                return self.async_abort(reason=str(err))
        users = await active_users(self.hass)
        if not self._current():
            return self.async_abort(reason="options_changed")
        if self._owner_id is not None and self._owner_id not in users:
            return self.async_abort(reason="unknown_user")
        errors = {}
        if user_input is not None:
            self._abort_if_unique_id_configured()
            self._data["binding"] = uuid4().hex
            try:
                updated = apply_wizard_account(
                    self._options, self._name, self._provider,
                    identity=self._uid, binding=self._data["binding"],
                    features=self._features, local_tasks=self._local_tasks,
                    calendars=self._calendars, owner_id=self._owner_id, hint=self._hint,
                    users=users, **selected_grants(user_input, self._grant_features),
                    existing_profile=(
                        None if self._creating else self._options["accounts"][self._name]
                    ),
                )
            except Problem as err:
                errors["base"] = str(err)
            else:
                previous = getattr(self._service, "runtime_data", None)
                self.hass.config_entries.async_update_entry(self._service, options=updated)
                if previous is not None and getattr(self._service, "runtime_data", None) is previous:
                    self._service.runtime_data = Settings.from_options(self._service.options)
                return self.async_create_entry(
                    title=f"{self._name} ({self._provider})", data=self._data
                )

        read, propose = default_owner_grants(self._grant_features, self._owner_id)
        return self.async_show_form(
            step_id="wizard_access",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(grant_fields(users, self._grant_features)),
                grant_values(users, read, propose) if user_input is None else user_input,
            ),
            description_placeholders={
                "account": display_text(self._name), "note": self._calendar_note,
            },
            errors=errors,
        )

    def _replace(self):
        if not self._current():
            return self.async_abort(reason="options_changed")
        if self._keeping_sign_in:
            _validate_kept_token(self._data["token"])
        runtime = getattr(self._target, "runtime_data", None)
        if isinstance(runtime, Connection):
            runtime.detach_adapters()
            runtime.reset_calendars()
        self._data["binding"] = self._previous["binding"]
        return self.async_update_reload_and_abort(
            self._target, data=self._data, reason="reauth_successful"
        )
