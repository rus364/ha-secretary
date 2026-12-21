"""Guided account setup, reconfiguration and reauthentication."""

from __future__ import annotations

import re
import time
from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import OptionsFlow
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .accounts import Connection, bound, service_entry, set_binding
from .application_credentials import applications, resolve
from .forms import choices, translated
from .planner import DOMAIN, Problem
from .providers import (
    EMAIL,
    GOOGLE,
    OPERATIONS,
    available,
    callback_code,
    digest,
    permissions,
    scopes,
    validate_session,
)
from .settings import Settings
from .yandex import verify_contacts

APIS = {
    "calendars": ("Calendar", "calendar-json.googleapis.com"),
    "contacts": ("People", "people.googleapis.com"),
    "mail": ("Gmail", "gmail.googleapis.com"),
    "tasks": ("Tasks", "tasks.googleapis.com"),
}


def _labels(provider, operations):
    """Only show known public protocol identifiers in scope summaries."""
    return ", ".join(
        getattr(op, provider).removeprefix(GOOGLE)
        for key, op in OPERATIONS.items()
        if key in operations and getattr(op, provider)
    ) or "—"


def _result(data, granted):
    provider, requested = data["provider"], data["operations"]
    report = {
        "granted": _labels(provider, granted),
        "missing": _labels(provider, set(requested) - set(granted)),
    }
    if provider == "yandex" and "calendar_write" in requested:
        # Existing events can still be managed without the creation scope.
        key = "granted" if EMAIL in data["token"]["scope"].split() else "missing"
        report[key] = EMAIL if report[key] == "—" else f"{report[key]}, {EMAIL}"
    return report


class AccountStatusFlow(OptionsFlow):
    """Configure on a connected entry performs a live, account-local check."""

    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        runtime = getattr(entry, "runtime_data", None)
        if not isinstance(runtime, Connection):
            return self.async_abort(reason="detached")
        try:
            granted, _ = await runtime.check(self.hass, entry)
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
    """Shared steps for Add entry, Reconfigure and HA's reauth repair."""

    _target = None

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

    async def async_step_connect(self, user_input=None):
        if user_input is None:
            if not self._snapshot():
                return self.async_abort(reason="options_changed")
            profiles = {
                name: f"{name} ({profile.provider})"
                for name, profile in self._profiles.items()
                if not self._options["accounts"][name].get("binding")
                and (available(profile) or profile.local_tasks)
            }
            if not profiles:
                return self.async_abort(reason="no_profile")
            return self.async_show_form(
                step_id="connect",
                data_schema=vol.Schema({vol.Required("account"): choices(profiles)}),
            )
        if not self._current():
            return self.async_abort(reason="options_changed")
        self._name = user_input["account"]
        if (
            self._name not in self._profiles
            or self._options["accounts"][self._name].get("binding")
        ):
            return self.async_abort(reason="options_changed")
        return await self.async_step_permissions()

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
        profile = self._profiles[self._name]
        self._provider = profile.provider
        options = available(profile)
        if not options and not profile.local_tasks:
            return self.async_abort(reason="no_profile")
        if user_input is not None and (profile.local_tasks or user_input.get("operations")):
            self._selected = list(dict.fromkeys(user_input.get("operations", [])))
            if not set(self._selected).issubset(options):
                return self.async_abort(reason="unsupported")
            self._scopes = scopes(self._provider, self._selected)
            return await self._application()
        field = vol.Optional if profile.local_tasks else vol.Required
        schema = vol.Schema(
            {field("operations"): translated("operation", options, multiple=True)}
            if options else {}
        )
        if self._target and options:
            previous = self._previous.get("operations", [])
            schema = self.add_suggested_values_to_schema(
                schema, {"operations": [op for op in options if op in previous]}
            )
        return self.async_show_form(
            step_id="permissions",
            data_schema=schema,
            description_placeholders={"account": self._name},
            errors={"base": "select_operations"} if user_input is not None else {},
        )

    async def async_step_google(self, user_input=None):
        return await self._application(user_input)

    async def async_step_yandex(self, user_input=None):
        return await self._application(user_input)

    async def _application(self, user_input=None):
        try:
            apps = await applications(self.hass, self._provider)
        except Problem as err:
            return self.async_abort(reason=str(err))
        if not self._current():
            return self.async_abort(reason="options_changed")
        if not user_input or "application" not in user_input:
            fields = {}
            if apps:
                self._apps = {key: app.application_id for key, app in apps.items()}
                fields[vol.Required("application")] = choices(
                    {key: app.name for key, app in apps.items()}
                )
            info = {"scopes": " ".join(self._scopes)}
            if self._provider == "google":
                features = {OPERATIONS[key].feature for key in self._selected}
                info["apis"] = ", ".join(
                    f"[{label}](https://console.cloud.google.com/apis/library/{api})"
                    for key, (label, api) in APIS.items()
                    if key in features
                ) or "—"
            return self.async_show_form(
                step_id=self._provider,
                data_schema=vol.Schema(fields),
                description_placeholders=info,
                errors={} if apps else {"base": "add_credential"},
            )
        key = user_input["application"]
        app = apps.get(key)
        if not app or self._apps.get(key) != app.application_id:
            return self.async_abort(reason="app_missing")
        self._data = {
            "profile": self._name,
            "provider": self._provider,
            "service_id": self._service.entry_id,
            "auth_implementation": key,
            "application_id": app.application_id,
            "operations": self._selected,
        }
        try:
            if self._provider == "google":
                url, self._redirect = await app.google_url(self.flow_id, self._scopes)
                self._deadline = time.monotonic() + 600
                return self.async_external_step(step_id="auth", url=url)
            self._challenge = await app.start_device(self._scopes)
        except Problem as err:
            return self.async_abort(reason=str(err))
        except Exception:
            return self.async_abort(reason="unavailable")
        return await self.async_step_device()

    async def async_step_auth(self, user_input=None):
        """The signed HA callback resumes this flow. Exchange only on the next step."""
        self._callback = user_input or {}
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
        if (
            self._provider == "yandex"
            and self._email
            and "contacts_read" in self._selected
        ):
            return await self.async_step_contacts()
        return await self.async_step_confirm()

    async def async_step_contacts(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        errors = {}
        if user_input is not None:
            password = user_input.get("app_password", "").replace(" ", "")
            if not password:
                return await self.async_step_confirm()
            if not user_input.get("generated") or not re.fullmatch("[a-z]{16}", password):
                errors["base"] = "invalid_app_password"
            else:
                try:
                    await verify_contacts(
                        async_get_clientsession(self.hass), self._email, password
                    )
                except Problem as err:
                    errors["base"] = (
                        "invalid_app_password" if str(err) == "invalid_app_password"
                        else "contact_server"
                    )
                else:
                    self._data["contacts_password"] = password
                    self._data["contacts_user"] = digest(self._email)
                    return await self.async_step_confirm()
        return self.async_show_form(
            step_id="contacts",
            data_schema=vol.Schema(
                {
                    vol.Optional("app_password"): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                    vol.Optional("generated"): selector.BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_confirm(self, user_input=None):
        if not self._current():
            return self.async_abort(reason="options_changed")
        if user_input is None:
            token = self._data["token"]
            granted = permissions(self._data, self._email)
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=_result(self._data, granted),
                errors={} if token.get("refresh_token") else {"base": "temporary"},
            )
        try:
            await resolve(self.hass, self._data)
            validate_session(self._data["token"])
        except Problem as err:
            return self.async_abort(reason=str(err))
        if self._target:
            runtime = getattr(self._target, "runtime_data", None)
            if isinstance(runtime, Connection):
                async with runtime.task_lock, runtime.meeting_lock, runtime.lock:
                    if getattr(self._target, "runtime_data", None) is not runtime:
                        return self.async_abort(reason="options_changed")
                    return self._replace()
            return self._replace()
        if not self._current():
            return self.async_abort(reason="options_changed")
        self._abort_if_unique_id_configured()
        self._data["binding"] = uuid4().hex
        set_binding(
            self.hass, self._service, self._name,
            identity=self._uid, binding=self._data["binding"],
        )
        return self.async_create_entry(
            title=f"{self._name} ({self._provider})", data=self._data
        )

    def _replace(self):
        if not self._current():
            return self.async_abort(reason="options_changed")
        runtime = getattr(self._target, "runtime_data", None)
        if isinstance(runtime, Connection):
            runtime.detach_adapters()
            runtime.reset_calendars()
        self._data["binding"] = self._previous["binding"]
        return self.async_update_reload_and_abort(
            self._target, data=self._data, reason="reauth_successful"
        )
