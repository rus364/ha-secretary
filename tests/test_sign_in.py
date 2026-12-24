"""Synthetic HA flow and OAuth2Session checks. Never contact a provider."""

from copy import deepcopy
import json
import time
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

from custom_components.secretary.accounts import (
    Connection,
    async_check_proposal,
    async_read_access,
    operation_available,
    summary,
)
from custom_components.secretary.calendars import _discover_token
from custom_components.secretary.flow_helpers import provider_operations
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import (
    GOOGLE, VERIFY, DeviceChallenge, digest, token_data, uses_caldav,
)
from custom_components.secretary.settings import Settings

HAS_HA = find_spec("homeassistant") is not None
if HAS_HA:
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.data_entry_flow import AbortFlow, FlowResultType

    from custom_components.secretary import application_credentials as credentials
    from custom_components.secretary.config_flow import SecretaryConfigFlow


@unittest.skipUnless(HAS_HA, "Requires Home Assistant Core")
class SignInTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = SimpleNamespace(
            id=uuid4().hex, name="Owner", is_active=True, system_generated=False
        )
        self.service = SimpleNamespace(
            unique_id=DOMAIN, entry_id=uuid4().hex,
            state=ConfigEntryState.LOADED,
            options={"accounts": {"blue": {
                "provider": "google", "features": ["mail"], "feature_read": {"mail": [self.user.id]}
            }}},
            data={},
        )
        self.service.runtime_data = Settings.from_options(self.service.options)
        self.entries = {self.service.entry_id: self.service}
        self.hass = SimpleNamespace(
            config=SimpleNamespace(language="en"),
            auth=SimpleNamespace(
                async_get_user=AsyncMock(return_value=self.user),
                async_get_users=AsyncMock(return_value=[self.user]),
            ),
            config_entries=SimpleNamespace(
                async_entries=lambda *args, **kwargs: list(self.entries.values()),
                async_get_entry=self.entries.get,
                async_update_entry=lambda entry, **kwargs: vars(entry).update(kwargs),
            ),
        )
        self.discover = self.enterContext(patch(
            "custom_components.secretary.sign_in._discover_token",
            AsyncMock(return_value=[]),
        ))
        self.credential = SimpleNamespace(
            name="google:example", client_id=uuid4().hex, client_secret=uuid4().hex
        )
        self.app = credentials.Application(self.hass, "test", self.credential)
        self.apps = {"test": self.app}
        self.enterContext(patch.object(
            credentials, "async_get_redirect_uri",
            Mock(return_value="https://my.home-assistant.io/redirect/oauth"),
        ))
        self.enterContext(
            patch.object(
                credentials, "async_get_implementations", AsyncMock(return_value=self.apps)
            )
        )
        self.subject = uuid4().hex
        self.uid = "google:" + digest(self.subject)
        self.token = {
            "access_token": uuid4().hex, "refresh_token": uuid4().hex,
            "scope": GOOGLE + "gmail.readonly", "expires_in": 3600,
        }

    def flow(self):
        flow = SecretaryConfigFlow()
        flow.hass = self.hass
        flow.handler = DOMAIN
        flow.flow_id = uuid4().hex
        flow.context = {"source": "user"}
        return flow

    def account(self):
        binding = uuid4().hex
        self.service.options["accounts"]["blue"].update(
            binding=binding, identity=self.uid
        )
        entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id=self.uid,
            runtime_data=Connection(), state=ConfigEntryState.LOADED,
            async_start_reauth=Mock(),
            data={
                "profile": "blue", "provider": "google", "binding": binding,
                "service_id": self.service.entry_id, "operations": ["mail_read"],
                "auth_implementation": "test", "application_id": self.app.application_id,
                "token": token_data(self.token),
            },
        )
        self.entries[entry.entry_id] = entry
        return entry

    async def finish(self, flow, *, manual_ids=None):
        form = await flow.async_step_confirm({})
        if manual_ids is not None:
            self.assertEqual(form["step_id"], "wizard_calendars")
            self.assertEqual(self.suggested(form, "calendars"), manual_ids)
            form = await flow.async_step_wizard_calendars({"calendars": manual_ids})
        self.assertEqual(form["step_id"], "wizard_access")
        return await flow.async_step_wizard_access({})

    async def browser(self):
        flow = self.flow()
        start = await flow.async_step_user()
        self.assertEqual(start["step_id"], "connect")
        await flow.async_step_connect({"account": "blue"})
        form = await flow.async_step_permissions({"operations": ["mail_read"]})
        self.assertEqual(form["step_id"], "google")
        redirect = "https://my.home-assistant.io/redirect/oauth"
        self.app.google_url = AsyncMock(return_value=("https://example.invalid", redirect))
        result = await flow.async_step_google({"application": "test"})
        self.assertEqual(result["type"], FlowResultType.EXTERNAL_STEP)
        await flow.async_step_auth(
            {"state": {"flow_id": flow.flow_id, "redirect_uri": redirect}, "code": uuid4().hex}
        )
        self.app._request = AsyncMock(side_effect=[self.token, {"sub": self.subject}])
        return flow

    def suggested(self, result, key):
        field = next(k for k in result["data_schema"].schema if k == key)
        return field.description["suggested_value"]

    async def test_profile_validation_and_active_owner_suggestion(self):
        flow = self.flow()
        self.service.options["accounts"]["Home\u00a0Office"] = {"provider": "yandex"}
        picker = await flow.async_step_user()
        self.assertEqual(picker["step_id"], "connect")
        profile = await flow.async_step_connect({"account": "__new__"})
        self.assertEqual(self.suggested(profile, "owner_id"), self.user.id)
        valid = {"account": "Work", "provider": "google"}
        for name in ("   ", "a\nb", "home\u00a0office", "\u00a0home", "x" * 129):
            form = await flow.async_step_profile({**valid, "account": name})
            self.assertEqual(form["errors"]["account"], "invalid_name")
        invalid = await flow.async_step_profile({
            **valid, "account": "Home Office", "hint": "a\nb", "owner_id": uuid4().hex,
        })
        self.assertEqual(invalid["errors"], {
            "account": "duplicate_account", "hint": "invalid_hint", "owner_id": "unknown_user",
        })
        result = await flow.async_step_profile({**valid, "account": "я" * 128})
        self.assertEqual(result["step_id"], "permissions")
        empty = await flow.async_step_permissions({})
        self.assertEqual(empty["errors"]["base"], "select_operations")
        self.assertNotIn("Work", self.service.options["accounts"])

    async def test_permissions_keep_selections_until_prerequisite_is_added(self):
        self.service.options = {}
        for operations, error, prerequisite in (
            (["mail_send"], "mail_requires_read", "mail_read"),
            (["calendar_write", "calendar_read"], "calendar_requires_read", "calendar_list"),
            (["calendar_write", "calendar_list"], "calendar_requires_read", "calendar_read"),
            (["tasks_write"], "tasks_requires_read", "tasks_read"),
            (["contacts_write"], "contacts_requires_read", "contacts_read"),
        ):
            with self.subTest(operations=operations):
                flow = self.flow()
                await flow.async_step_user()
                await flow.async_step_profile({"account": "Work", "provider": "google"})
                values = {"operations": operations, "local_tasks": True}
                form = await flow.async_step_permissions(values)
                self.assertEqual(form["step_id"], "permissions")
                self.assertEqual(form["errors"], {"base": error})
                self.assertEqual(self.suggested(form, "operations"), operations)
                self.assertTrue(self.suggested(form, "local_tasks"))
                selected = [*operations, prerequisite]
                app = await flow.async_step_permissions({**values, "operations": selected})
                self.assertEqual(app["step_id"], "google")
                self.assertEqual(flow._selected, selected)
                self.assertEqual(self.service.options, {})

    async def test_contacts_only_renewal_does_not_require_calendar_access(self):
        profile = self.service.options["accounts"]["blue"]
        profile.update(features=["mail", "contacts"])
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        contacts = {"operations": ["contacts_read"]}
        self.assertEqual((await flow.async_step_permissions(contacts))["step_id"], "google")
        entry = self.account()
        for action in ("reauth", "reconfigure"):
            for enabled, allowed in ((True, True), (True, False), (False, True), (False, False)):
                with self.subTest(action=action, enabled=enabled, allowed=allowed):
                    profile["features"] = ["mail", "contacts"] + (["calendars"] if enabled else [])
                    profile["calendars"] = ["team"] if allowed else []
                    flow = self.flow()
                    with patch.object(flow, f"_get_{action}_entry", return_value=entry):
                        await getattr(flow, f"async_step_{action}")(entry.data)
                    result = await flow.async_step_permissions(contacts)
                    self.assertEqual(result["step_id"], "google")
                    self.assertEqual(flow._selected, ["contacts_read"])
                    self.assertEqual(flow._scopes, [GOOGLE + "contacts.readonly", "openid"])

    async def test_contact_write_is_opt_in_on_renewal(self):
        profile = self.service.options["accounts"]["blue"]
        profile["features"].append("contacts")
        entry = self.account()
        entry.data["operations"] = ["contacts_read"]
        flow = self.flow()
        with patch.object(flow, "_get_reconfigure_entry", return_value=entry):
            form = await flow.async_step_reconfigure(entry.data)
        self.assertEqual(self.suggested(form, "operations"), ["contacts_read"])
        edit = ["contacts_read", "contacts_write"]
        await flow.async_step_permissions({"operations": edit})
        self.assertEqual(flow._selected, edit)
        self.assertEqual(flow._scopes, [GOOGLE + "contacts", "openid"])

    async def test_unsupported_operations_still_abort(self):
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        result = await flow.async_step_permissions({"operations": ["calendar_read"]})
        self.assertEqual(result["reason"], "unsupported")
        self.service.options = {}
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_profile({"account": "Work", "provider": "yandex"})
        result = await flow.async_step_permissions({"operations": ["tasks_write"]})
        self.assertEqual(result["reason"], "unsupported")

    async def registration(self, provider="google", operations=("mail_read",)):
        """A new account with no saved app, ready for the client ID and secret."""
        self.service.options = {}
        self.apps.clear()
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_profile({"account": "Work", "provider": provider})
        form = await flow.async_step_permissions({"operations": list(operations)})
        return flow, form if provider == "google" else await flow.async_step_yandex()

    def store(self, *, keep=True):
        """Mimic Home Assistant's import, which ignores a client ID it already has."""
        async def save(hass, domain, credential, auth_domain):
            if keep:
                self.apps[auth_domain] = credentials.Application(hass, auth_domain, credential)
        return self.enterContext(patch.object(
            credentials, "async_import_client_credential", AsyncMock(side_effect=save)
        ))

    async def test_missing_app_is_registered_inside_the_wizard(self):
        for provider, client_id, next_step in (
            ("google", "1-a.apps.googleusercontent.com", "auth"),
            ("yandex", uuid4().hex, "device"),
        ):
            with self.subTest(provider=provider):
                flow, form = await self.registration(provider)
                self.assertEqual(form["step_id"], provider + "_app")
                self.assertFalse(form["errors"])
                info = form["description_placeholders"]
                if provider == "yandex":
                    self.assertEqual(info["scopes"].split(), flow._scopes)
                else:
                    self.assertIn("gmail.googleapis.com", info["apis"])
                self.assertTrue(info["guide"].endswith("docs/setup.md#" + provider))
                self.assertEqual(
                    info.get("redirect"),
                    "https://my.home-assistant.io/redirect/oauth" if provider == "google" else None,
                )
                save = self.store()
                secret = uuid4().hex
                with patch.object(
                    credentials.Application, "google_url",
                    AsyncMock(return_value=("https://example.invalid", info.get("redirect"))),
                ), patch.object(
                    credentials.Application, "start_device",
                    AsyncMock(return_value=SimpleNamespace(user_code="AB12", interval=5)),
                ):
                    result = await getattr(flow, f"async_step_{provider}_app")(
                        {"client_id": f" {client_id} ", "client_secret": f"{secret}\n"}
                    )
                self.assertEqual(result["step_id"], next_step)
                self.assertNotIn(secret, str(result))
                domain, credential, key = save.await_args.args[1:]
                self.assertEqual(domain, DOMAIN)
                self.assertEqual(
                    (credential.client_id, credential.client_secret, credential.name),
                    (client_id, secret, provider + ":home"),
                )
                self.assertEqual(flow._data["auth_implementation"], key)
                self.assertEqual(flow._data["application_id"], digest(client_id))
                self.assertNotIn(secret, str(vars(flow)))

    async def test_app_form_reports_bad_values_without_returning_the_secret(self):
        flow, _ = await self.registration()
        save = self.store(keep=False)
        secret = uuid4().hex
        valid = "1-a.apps.googleusercontent.com"
        for client_id, value, errors in (
            (secret, valid, {"client_id": "invalid_client_id_google"}),
            (valid, "a b", {"client_secret": "invalid_client_secret"}),
        ):
            form = await flow.async_step_google_app(
                {"client_id": client_id, "client_secret": value}
            )
            self.assertEqual(form["errors"], errors)
            # Someone can paste the secret into the ID field.
            self.assertNotIn(secret, str(form))
            self.assertEqual(self.suggested(form, "client_id"), "" if "client_id" in errors else valid)
            save.assert_not_awaited()
        # Yandex IDs and secrets look alike, so neither goes back.
        flow._provider = "yandex"
        form = await flow.async_step_yandex_app({"client_id": secret, "client_secret": "a b"})
        self.assertEqual(form["errors"], {"client_secret": "invalid_client_secret"})
        self.assertNotIn(secret, str(form))
        self.assertFalse(self.suggested(form, "client_id"))
        flow._provider = "google"
        # Home Assistant keeps a client ID it already has, here with another secret.
        self.credential.name = "google:home"
        self.credential.client_id = valid
        self.apps["saved"] = credentials.Application(self.hass, "saved", self.credential)
        form = await flow.async_step_google_app({"client_id": valid, "client_secret": secret})
        self.assertEqual(form["errors"], {"base": "credential_exists"})
        self.assertNotIn(self.credential.client_secret, str(form))
        # A client ID saved earlier under an unprefixed name is never relabelled.
        self.credential.name = "unlabelled"
        form = await flow.async_step_google_app({"client_id": valid, "client_secret": secret})
        self.assertEqual(form["errors"], {"base": "credential_exists"})
        self.assertEqual(self.suggested(form, "client_id"), valid)
        self.assertNotIn(secret, str(form) + str(form["data_schema"].schema))
        save.side_effect = ValueError(secret)
        form = await flow.async_step_google_app({"client_id": valid, "client_secret": secret})
        self.assertEqual(form["errors"], {"base": "credential_not_saved"})

    async def test_saved_apps_are_offered_by_provider_prefix(self):
        self.service.options = {}
        for name, step in (
            ("unlabelled", "google_app"), ("yandex:home", "google_app"), ("google:home", "google"),
        ):
            with self.subTest(name=name):
                flow, _ = await self.registration()
                self.credential.name = name
                self.apps["saved"] = credentials.Application(self.hass, "saved", self.credential)
                form = await flow.async_step_permissions({"operations": ["mail_read"]})
                self.assertEqual(form["step_id"], step)
                self.assertFalse(form["errors"])
                self.assertNotIn(self.credential.client_secret, str(form))
        self.assertEqual(self.suggested(form, "application"), "saved")
        self.assertIn("/redirect/oauth", form["description_placeholders"]["redirect"])

    async def test_another_app_can_be_registered_next_to_a_saved_one(self):
        flow, _ = await self.registration("yandex")
        self.credential.name = "yandex:home"
        self.apps["saved"] = credentials.Application(self.hass, "saved", self.credential)
        await flow.async_step_permissions({"operations": ["mail_read"]})
        form = await flow.async_step_yandex({"application": "other"})
        self.assertEqual(form["step_id"], "yandex_app")
        save = self.store()
        values = {"client_id": uuid4().hex, "client_secret": uuid4().hex}
        device = AsyncMock(return_value=SimpleNamespace(user_code="AB12", interval=5))
        with patch.object(credentials.Application, "start_device", device):
            await flow.async_step_yandex_app(values)
            self.assertEqual(save.await_args.args[2].name, "yandex:home 2")
            self.assertEqual(flow._data["application_id"], digest(values["client_id"]))
            # Entering the values of a saved app again reuses it.
            save.side_effect = None
            await flow.async_step_yandex_app({
                "client_id": self.credential.client_id,
                "client_secret": self.credential.client_secret,
            })
        self.assertEqual(flow._data["auth_implementation"], "saved")

    async def test_select_all_requests_every_supported_operation(self):
        for provider in ("google", "yandex"):
            flow, _ = await self.registration(provider)
            await flow.async_step_permissions({"all_operations": True, "operations": ["mail_send"]})
            self.assertEqual(flow._selected, list(provider_operations(provider)))
        # An existing profile is limited to its own enabled features.
        self.service.options = {"accounts": {"blue": {"provider": "google", "features": ["mail"]}}}
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        await flow.async_step_permissions({"all_operations": True})
        self.assertEqual(flow._selected, ["mail_read", "mail_send"])

    async def new_google(
        self, *, operations=("mail_read", "calendar_list", "contacts_read"), local_tasks=True
    ):
        self.service.options = {"language": "en"}
        self.kiosk = SimpleNamespace(
            id=uuid4().hex, name="Kiosk", is_active=True, system_generated=False
        )
        self.hass.auth.async_get_users.return_value = [self.user, self.kiosk]
        flow = self.flow()
        # Two users exist, so the suggestion has to come from the signed-in one.
        self.enterContext(patch(
            "custom_components.secretary.sign_in.current_request",
            Mock(get=Mock(return_value={"hass_user": self.user})),
        ))
        profile = await flow.async_step_user()
        self.assertEqual(profile["step_id"], "profile")
        self.assertEqual(self.suggested(profile, "owner_id"), self.user.id)
        form = await flow.async_step_profile({
            "account": "Work", "provider": "google",
            "hint": "Personal", "owner_id": self.user.id,
        })
        self.assertEqual(form["step_id"], "permissions")
        self.assertIn("local_tasks", form["data_schema"].schema)
        consent = await flow.async_step_permissions({
            "operations": list(operations), "local_tasks": local_tasks,
        })
        self.assertEqual(consent["step_id"], "google")
        self.assertIn("calendar-json.googleapis.com", consent["description_placeholders"]["apis"])
        redirect = "https://my.home-assistant.io/redirect/oauth"
        self.app.google_url = AsyncMock(return_value=("https://example.invalid", redirect))
        await flow.async_step_google({"application": "test"})
        await flow.async_step_auth({
            "state": {"flow_id": flow.flow_id, "redirect_uri": redirect}, "code": uuid4().hex,
        })
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        token = {**self.token, "scope": " ".join(flow._scopes)}
        self.app._request = AsyncMock(side_effect=[token, {"sub": self.subject}])
        review = await flow.async_step_exchange()
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(review["description_placeholders"]["missing"], "—")
        return flow

    async def test_single_wizard_saves_binding_features_calendars_and_grants(self):
        flow = await self.new_google()
        self.discover.return_value = [
            SimpleNamespace(id="team", name="Team", relation="reader"),
            SimpleNamespace(id="team\nother", name="Invalid", relation="reader"),
        ]
        calendars = await flow.async_step_confirm({})
        self.discover.assert_awaited_once_with(self.hass, "google", self.token["access_token"])
        self.assertEqual(calendars["step_id"], "wizard_calendars")
        self.assertEqual(calendars["description_placeholders"], {"account": "`Work`", "note": ""})
        self.assertEqual(flow._calendar_labels, {"team": "Team (reader)"})
        bad = await flow.async_step_wizard_calendars({"calendars": ["other"]})
        self.assertEqual(bad["errors"]["calendars"], "invalid_calendar")
        access = await flow.async_step_wizard_calendars({"calendars": ["team"]})
        self.assertEqual(access["step_id"], "wizard_access")
        fields = access["data_schema"].schema
        self.assertIn("propose_contacts", fields)
        self.assertEqual(len(fields), 9)
        self.assertIn("text_mail", fields)
        for key in fields:
            if key == "text_mail":
                self.assertIsNone(key.description)
            else:
                self.assertEqual(self.suggested(access, key), [self.user.id])
        self.assertNotIn("accounts", self.service.options)
        flow._abort_if_unique_id_configured.reset_mock()
        saved = await flow.async_step_wizard_access({
            "read_calendars": [self.user.id, self.kiosk.id], "read_mail": [self.user.id],
            "read_contacts": [self.user.id], "propose_contacts": [self.user.id],
            "text_mail": [self.user.id, self.kiosk.id],
            "read_tasks": [self.kiosk.id], "propose_tasks": [self.user.id],
        })
        flow._abort_if_unique_id_configured.assert_called_once()
        self.assertEqual(saved["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(saved["title"], "Work (google)")
        self.assertNotIn(self.token["access_token"], str(self.service.options))
        account = self.service.runtime_data.accounts["Work"]
        self.assertEqual(account.features, ("calendars", "contacts", "mail", "tasks"))
        self.assertTrue(account.local_tasks)
        self.assertEqual(account.binding, saved["data"]["binding"])
        self.assertEqual(account.identity, self.uid)
        self.assertEqual(account.owner_id, self.user.id)
        self.assertEqual(account.hint, "Personal")
        self.assertEqual(account.calendars, ("team",))
        self.assertIn(self.kiosk.id, account.readers("tasks"))
        self.assertNotIn(self.kiosk.id, account.readers("mail"))
        self.assertEqual(account.mail_text, (self.user.id,))
        self.assertEqual(account.proposers("contacts"), (self.user.id,))
        self.assertEqual(account.proposers("tasks"), (self.user.id,))

    async def test_free_busy_alone_accepts_manual_ids_without_event_read_access(self):
        flow = await self.new_google(operations=["free_busy"], local_tasks=False)
        self.assertCountEqual(flow._scopes, ["openid", GOOGLE + "calendar.events.freebusy"])
        form = await flow.async_step_confirm({})
        self.assertEqual(form["step_id"], "wizard_calendars")
        self.discover.assert_not_awaited()
        self.assertEqual(form["description_placeholders"], {
            "account": "`Work`", "note": self.service.runtime_data.message("setup_allow", "en"),
        })
        values = form["data_schema"]({"calendars": " team\n\nproject\nteam "})
        access = await flow.async_step_wizard_calendars(values)
        self.assertEqual(access["step_id"], "wizard_access")
        self.assertEqual(access["description_placeholders"]["note"], "")
        self.assertEqual(self.suggested(access, "read_calendars"), [self.user.id])
        saved = await flow.async_step_wizard_access({"read_calendars": [self.user.id]})
        self.assertEqual(saved["data"]["operations"], ["free_busy"])
        profile = self.service.runtime_data.accounts["Work"]
        self.assertEqual(profile.features, ("calendars",))
        self.assertEqual(profile.calendars, ("team", "project"))

    async def test_calendar_failures_are_nonblocking_and_stale_drafts_abort(self):
        for failure in (None, Problem("rate_limited"), RuntimeError(self.token["access_token"])):
            flow = await self.new_google()
            self.discover.side_effect = failure
            form = await flow.async_step_confirm({})
            self.assertEqual(form["step_id"], "wizard_calendars")
            note = self.service.runtime_data.message("setup_calendars", "en")
            self.assertEqual(form["description_placeholders"], {"account": "`Work`", "note": note})
            self.assertNotIn(self.token["access_token"], str(form))
            values = {} if failure is None else {"calendars": "team"}
            access = await flow.async_step_wizard_calendars(form["data_schema"](values))
            self.assertEqual(access["step_id"], "wizard_access")
            self.assertEqual(access["description_placeholders"]["note"], "" if values else note)
            saved = await flow.async_step_wizard_access({})
            self.assertEqual(saved["type"], FlowResultType.CREATE_ENTRY)
            profile = self.service.runtime_data.accounts["Work"]
            self.assertEqual(profile.calendars, ("team",) if values else ())

        flow = await self.new_google()

        def change(*args):
            self.service.options = {"language": "ru"}
            return []

        self.discover.side_effect = change
        self.assertEqual((await flow.async_step_confirm({}))["reason"], "options_changed")
        self.assertEqual(self.service.options, {"language": "ru"})

    async def test_final_access_rechecks_users_credentials_and_service_snapshot(self):
        flow = await self.new_google()
        await flow.async_step_confirm({})
        await flow.async_step_wizard_calendars({})
        self.apps.clear()
        self.assertEqual((await flow.async_step_wizard_access({}))["reason"], "app_missing")
        self.assertNotIn("accounts", self.service.options)
        self.apps["test"] = self.app

        flow = await self.new_google()
        await flow.async_step_confirm({})
        await flow.async_step_wizard_calendars({})
        self.hass.auth.async_get_users.return_value = [self.user]
        form = await flow.async_step_wizard_access({"read_tasks": [self.kiosk.id]})
        self.assertEqual(form["errors"]["base"], "unknown_user")
        self.assertNotIn("accounts", self.service.options)

        def replace_options():
            self.service.options = {"language": "ru"}
            return [self.user]

        self.hass.auth.async_get_users.side_effect = replace_options
        result = await flow.async_step_wizard_access({"read_tasks": [self.user.id]})
        self.assertEqual(result["reason"], "options_changed")
        self.assertEqual(self.service.options, {"language": "ru"})

    async def test_racing_wizards_cannot_overwrite_new_account(self):
        first = await self.new_google()
        second = self.flow()
        await second.async_step_user()
        await self.finish(first, manual_ids="")
        other = await second.async_step_profile({"account": "Work", "provider": "yandex"})
        self.assertEqual(other["reason"], "options_changed")
        self.assertEqual(self.service.options["accounts"]["Work"]["provider"], "google")

    async def test_wizard_discovery_uses_existing_transport(self):
        with patch("custom_components.secretary.calendars._transport", new_callable=AsyncMock) as send:
            send.return_value = {"items": [{"id": "team", "summary": "Team", "accessRole": "reader"}]}
            found = await _discover_token(self.hass, "google", self.token["access_token"])
        self.assertEqual([row.id for row in found], ["team"])
        self.assertEqual(send.await_args.args[:3], (self.hass, "google", self.token["access_token"]))

    async def test_browser_to_entry_and_grant_reset(self):
        flow = await self.browser()
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        review = await flow.async_step_exchange()
        flow.async_set_unique_id.assert_awaited_once_with(self.uid)
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(
            self.app._request.await_args_list[0].args,
            ("POST", "https://oauth2.googleapis.com/token"),
        )
        saved = await self.finish(flow)
        self.assertEqual(saved["type"], FlowResultType.CREATE_ENTRY)
        self.assertIn("token", saved["data"])
        self.assertNotIn("token", self.service.data)
        profile = self.service.options["accounts"]["blue"]
        self.assertEqual(profile["identity"], self.uid)
        self.assertEqual(profile["feature_read"], {})
        self.assertEqual(saved["data"]["binding"], profile["binding"])

    async def test_google_omitted_scope_grants_no_operations(self):
        del self.token["scope"]
        flow = await self.browser()
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        review = await flow.async_step_exchange()
        self.assertEqual(
            review["description_placeholders"],
            {"granted": "—", "missing": "gmail.readonly"},
        )
        saved = await self.finish(flow)
        self.assertEqual(saved["data"]["token"]["scope"], "")

    async def test_duplicate_and_stale_connection(self):
        flow = await self.browser()
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock(side_effect=AbortFlow("already_configured"))
        with self.assertRaises(AbortFlow):
            await flow.async_step_exchange()
        self.assertNotIn("binding", self.service.options["accounts"]["blue"])
        flow = await self.browser()
        self.service.options = {"accounts": {}}
        self.assertEqual((await flow.async_step_exchange())["reason"], "options_changed")
        self.app._request.assert_not_awaited()

    async def test_reauth_and_reconfigure_keep_same_identity_grants_and_binding(self):
        entry = self.account()
        self.service.options["accounts"]["blue"].update(
            owner_id=self.user.id, owner_nonce=uuid4().hex, hint="Work",
            feature_propose={"mail": [self.user.id]}, features=["mail", "calendars"],
            calendars=["team"], published=["team"],
        )
        previous = deepcopy(self.service.options)
        for action in ("reauth", "reconfigure"):
            flow = self.flow()
            with patch.object(flow, f"_get_{action}_entry", return_value=entry):
                form = await getattr(flow, f"async_step_{action}")(entry.data)
            self.assertEqual(self.suggested(form, "operations"), ["mail_read"])
            await flow.async_step_permissions({"operations": ["mail_read"]})
            self.app.google_url = AsyncMock(return_value=("https://example.invalid", "callback"))
            await flow.async_step_google({"application": "test"})
            await flow.async_step_auth({
                "state": {"flow_id": flow.flow_id, "redirect_uri": "callback"},
                "code": uuid4().hex,
            })
            self.app._request = AsyncMock(side_effect=[self.token, {"sub": self.subject}])
            self.assertEqual((await flow.async_step_exchange())["step_id"], "confirm")
            flow.async_update_reload_and_abort = Mock()
            await flow.async_step_confirm({})
            updated = flow.async_update_reload_and_abort.call_args.kwargs["data"]
            self.assertEqual(updated["binding"], entry.data["binding"])
            self.assertEqual(self.service.options, previous)
            self.discover.assert_not_awaited()

    async def test_renewal_cannot_replace_identity(self):
        entry = self.account()
        flow = self.flow()
        await flow._renew(entry)
        self.app.verify = AsyncMock(return_value=("google:" + uuid4().hex, None))
        result = await flow._identify(self.app, token_data(self.token))
        self.assertEqual(result["reason"], "mismatch")
        self.assertEqual(entry.unique_id, self.uid)

    async def test_renewal_waiting_for_old_locks_cannot_detach_new_adapters(self):
        entry = self.account()
        flow = self.flow()
        await flow._renew(entry)
        flow._data = dict(entry.data)
        flow.async_update_reload_and_abort = Mock()
        replacement = Connection()
        replacement.unregister_mail = release = Mock()
        lock = entry.runtime_data.task_lock = MagicMock()
        lock.__aenter__.side_effect = lambda: setattr(entry, "runtime_data", replacement)

        result = await flow.async_step_confirm({})
        self.assertEqual(result["reason"], "options_changed")
        release.assert_not_called()
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_session_refresh_and_local_revocation(self):
        entry = self.account()
        entry.data["token"]["expires_at"] = time.time() - 10
        fresh = uuid4().hex
        self.app._request = AsyncMock(
            side_effect=[{"access_token": fresh, "expires_in": 3600}, {"sub": self.subject}]
        )
        access = await async_read_access(self.hass, "blue", "mail_read", self.user.id)
        self.assertEqual(access.credential, fresh)
        self.assertEqual(entry.data["token"]["access_token"], fresh)
        self.assertEqual(entry.data["token"]["refresh_token"], self.token["refresh_token"])
        self.assertNotIn("token", self.service.data)
        self.service.options["accounts"]["blue"]["feature_read"] = {}
        for op in ("mail_read", "mail_send"):
            with self.assertRaisesRegex(Problem, "no_access"):
                await async_read_access(self.hass, "blue", op, self.user.id)
        self.assertEqual(self.app._request.await_count, 2)

    async def test_proposal_and_concurrent_revocation(self):
        entry = self.account()
        entry.data["operations"].append("mail_send")
        entry.data["token"]["scope"] += " " + GOOGLE + "gmail.send"
        self.app.verify = AsyncMock(return_value=(self.uid, None))
        with self.assertRaisesRegex(Problem, "no_access"):
            await async_check_proposal(self.hass, "blue", "mail_send", self.user.id)
        self.service.options["accounts"]["blue"]["feature_propose"] = {"mail": [self.user.id]}
        self.assertIsNone(
            await async_check_proposal(self.hass, "blue", "mail_send", self.user.id)
        )

        def revoke(token):
            self.service.options = {"accounts": {}}
            return self.uid, None

        self.app.verify.side_effect = revoke
        with self.assertRaisesRegex(Problem, "detached|no_access"):
            await async_read_access(self.hass, "blue", "mail_read", self.user.id)

    def yandex(self):
        self.service.options["accounts"]["blue"].update(provider="yandex")
        self.credential.name = "yandex:example"
        app = credentials.Application(self.hass, "test", self.credential)
        self.apps["test"] = app
        device = {
            "verification_url": VERIFY,
            "device_code": uuid4().hex,
            "user_code": uuid4().hex[:8],
            "expires_in": 600,
            "interval": 5,
        }
        info = {
            "client_id": self.credential.client_id,
            "id": uuid4().hex,
            "default_email": uuid4().hex + "@example.invalid",
        }
        return app, device, info

    def yandex_renewal_account(self):
        app, device, info = self.yandex()
        self.uid = "yandex:" + digest(info["id"])
        self.service.options["accounts"]["blue"].update(
            features=["contacts", "calendars", "mail"],
            calendars=["team"], owner_id=self.user.id,
            feature_read={feature: [self.user.id] for feature in ("contacts", "calendars", "mail")},
            feature_propose={"calendars": [self.user.id]},
        )
        entry = self.account()
        challenge = DeviceChallenge.start(device, requested_scope="login:email login:info")
        entry.data.update(
            provider="yandex", application_id=app.application_id, calendar_route="caldav",
            operations=["calendar_list", "calendar_read", "contacts_read"],
            token=challenge.token({key: value for key, value in self.token.items() if key != "scope"}),
            contacts_password="c" * 16, contacts_user=digest(info["default_email"]),
            calendar_password="k" * 16, calendar_user=digest(info["default_email"]),
        )
        app._request = AsyncMock(return_value=info)
        return entry, app, device, info

    async def yandex_renewal(self, entry, *, source="reconfigure", extra=()):
        flow = self.flow()
        flow.context["source"] = source
        with patch.object(flow, f"_get_{source}_entry", return_value=entry):
            await getattr(flow, f"async_step_{source}")(entry.data)
        operations = [*entry.data["operations"], "contacts_write", *extra]
        return flow, await flow.async_step_permissions({"operations": operations})

    async def test_yandex_reconfigure_keeps_sign_in_and_saved_account_settings(self):
        entry, app, _, _ = self.yandex_renewal_account()
        existing = deepcopy(entry.data)
        options = deepcopy(self.service.options)
        flow, menu = await self.yandex_renewal(entry)
        self.assertEqual(menu["type"], FlowResultType.MENU)
        self.assertEqual(menu["menu_options"], ["keep_yandex_sign_in", "yandex"])
        app._request.assert_not_awaited()
        self.assertEqual((await flow.async_step_keep_yandex_sign_in())["step_id"], "contacts")
        self.assertEqual((await flow.async_step_contacts({}))["step_id"], "calendar_password")
        review = await flow.async_step_calendar_password({})
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(review["description_placeholders"], {
            "granted": "CalDAV, CardDAV", "missing": "—",
        })
        flow.async_update_reload_and_abort = Mock()
        await flow.async_step_confirm({})
        updated = flow.async_update_reload_and_abort.call_args.kwargs["data"]
        self.assertEqual(updated, {
            **existing, "operations": [*existing["operations"], "contacts_write"],
        })
        self.assertEqual(updated["token"]["scope"], "login:email login:info")
        self.assertEqual(self.service.options, options)
        self.discover.assert_not_awaited()
        app._request.assert_awaited_once_with(
            "GET", credentials.IDENTITY["yandex"],
            headers={"Authorization": f"OAuth {existing['token']['access_token']}"},
        )

    async def test_yandex_reconfigure_can_sign_in_again_and_choose_the_application(self):
        entry, app, device, _ = self.yandex_renewal_account()
        flow, menu = await self.yandex_renewal(entry)
        self.assertIn("yandex", menu["menu_options"])
        chooser = await flow.async_step_yandex()
        self.assertEqual(chooser["step_id"], "yandex")
        options = chooser["data_schema"].schema["application"].config["options"]
        self.assertEqual([option["value"] for option in options], ["test", "other"])
        app._request.assert_not_awaited()
        app._request.return_value = device
        form = await flow.async_step_yandex({"application": "test"})
        self.assertEqual(form["step_id"], "device")
        self.assertEqual(form["description_placeholders"]["code"], device["user_code"])
        app._request.assert_awaited_once()

    async def test_yandex_renewal_requires_sign_in_for_missing_scope_or_reauth(self):
        entry, app, _, _ = self.yandex_renewal_account()
        for source, extra in (("reconfigure", ("mail_read",)), ("reauth", ())):
            with self.subTest(source=source):
                _, form = await self.yandex_renewal(entry, source=source, extra=extra)
                self.assertEqual(form["step_id"], "yandex")
                self.assertEqual(form["type"], FlowResultType.FORM)
        del entry.data["token"]["scope"]
        _, form = await self.yandex_renewal(entry)
        self.assertEqual(form["step_id"], "yandex")
        app._request.assert_not_awaited()

    async def test_yandex_reconfigure_signs_in_again_when_saved_token_is_rejected_or_expired(self):
        entry, app, _, _ = self.yandex_renewal_account()
        data = entry.data
        for problem in ("reauth_required", "app_blocked", "expired"):
            with self.subTest(problem=problem):
                app._request.reset_mock(side_effect=True)
                if problem == "expired":
                    data["token"]["expires_at"] = time.time() - 1
                else:
                    app._request.side_effect = Problem(problem)
                flow, _ = await self.yandex_renewal(entry)
                flow.async_update_reload_and_abort = Mock()
                form = await flow.async_step_keep_yandex_sign_in()
                self.assertEqual(form["step_id"], "yandex")
                self.assertEqual(form["errors"], {"base": "saved_sign_in_rejected"})
                if problem == "expired":
                    app._request.assert_not_awaited()
                else:
                    app._request.assert_awaited_once()
                self.assertIs(entry.data, data)
                flow.async_update_reload_and_abort.assert_not_called()

    async def test_yandex_reconfigure_checks_token_expiry_again_before_saving(self):
        entry, app, _, _ = self.yandex_renewal_account()
        flow, _ = await self.yandex_renewal(entry)
        await flow.async_step_keep_yandex_sign_in()
        await flow.async_step_contacts({})
        await flow.async_step_calendar_password({})
        flow.async_update_reload_and_abort = Mock()
        with patch(
            "custom_components.secretary.sign_in.time.time",
            return_value=entry.data["token"]["expires_at"] + 1,
        ):
            form = await flow.async_step_confirm({})
        self.assertEqual(form["step_id"], "yandex")
        self.assertEqual(form["errors"], {"base": "saved_sign_in_rejected"})
        app._request.assert_awaited_once()
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_yandex_reconfigure_aborts_when_settings_or_token_change_during_check(self):
        for change in ("options", "token"):
            with self.subTest(change=change):
                entry, app, _, info = self.yandex_renewal_account()
                flow, _ = await self.yandex_renewal(entry)
                flow.async_update_reload_and_abort = Mock()

                def update(*args, **kwargs):
                    if change == "options":
                        self.service.options = deepcopy(self.service.options)
                        return info
                    entry.data = {
                        **entry.data,
                        "token": {**entry.data["token"], "access_token": uuid4().hex},
                    }
                    raise Problem("reauth_required")

                app._request.side_effect = update
                result = await flow.async_step_keep_yandex_sign_in()
                self.assertEqual(result["reason"], "options_changed")
                app._request.assert_awaited_once()
                flow.async_update_reload_and_abort.assert_not_called()

    async def test_yandex_reconfigure_aborts_on_temporary_token_check_failure(self):
        entry, app, _, _ = self.yandex_renewal_account()
        flow, _ = await self.yandex_renewal(entry)
        flow.async_update_reload_and_abort = Mock()
        app._request.side_effect = Problem("unavailable")
        result = await flow.async_step_keep_yandex_sign_in()
        self.assertEqual(result["reason"], "unavailable")
        app._request.assert_awaited_once()
        flow.async_update_reload_and_abort.assert_not_called()

    async def test_yandex_reconfigure_rejects_a_saved_token_for_another_identity(self):
        entry, app, _, info = self.yandex_renewal_account()
        flow, _ = await self.yandex_renewal(entry)
        flow.async_update_reload_and_abort = Mock()
        app._request.return_value = {**info, "id": uuid4().hex}
        result = await flow.async_step_keep_yandex_sign_in()
        self.assertEqual(result["reason"], "mismatch")
        app._request.assert_awaited_once()
        flow.async_update_reload_and_abort.assert_not_called()

    async def new_yandex_contacts(self, operations, scopes):
        app, device, info = self.yandex()
        self.service.options = {}
        token = {**self.token, "scope": scopes}
        app._request = AsyncMock(side_effect=[device, token, info])
        flow = self.flow()
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        await flow.async_step_user()
        await flow.async_step_profile({
            "account": "Family", "provider": "yandex", "owner_id": self.user.id,
        })
        form = await flow.async_step_permissions({"operations": operations, "calendar_api": True})
        self.assertEqual(form["step_id"], "yandex")
        self.assertEqual(form["description_placeholders"]["scopes"].split(), scopes.split())
        await flow.async_step_yandex({"application": "test"})
        flow._challenge.next_poll = 0
        self.assertEqual((await flow.async_step_device({}))["step_id"], "contacts")
        return flow

    async def verify_yandex_contacts(self, flow):
        with (
            patch("custom_components.secretary.sign_in.async_get_clientsession"),
            patch("custom_components.secretary.sign_in.verify_contacts") as verify,
        ):
            review = await flow.async_step_contacts({"app_password": " ".join(["aaaa"] * 4)})
            verify.assert_awaited_once()
        self.assertEqual(review["step_id"], "confirm")
        return review

    async def test_new_yandex_device_and_optional_contacts_password(self):
        flow = await self.new_yandex_contacts(
            ["calendar_list", "contacts_read"], "calendar:calendars.read login:email login:info"
        )
        self.discover.return_value = [SimpleNamespace(id="team", name="Team", relation="reader")]
        for invalid in ("a" * 15, "A" * 16, "main password 1!"):
            form = await flow.async_step_contacts({"app_password": invalid})
            self.assertEqual(form["errors"], {"app_password": "app_password_format"})
        review = await self.verify_yandex_contacts(flow)
        self.assertEqual(
            review["description_placeholders"]["granted"], "calendar:calendars.read, CardDAV"
        )
        calendars = await flow.async_step_confirm({})
        self.assertEqual(calendars["step_id"], "wizard_calendars")
        self.discover.assert_awaited_once_with(self.hass, "yandex", self.token["access_token"])
        access = await flow.async_step_wizard_calendars({"calendars": ["team"]})
        self.assertEqual(set(access["data_schema"].schema), {
            "read_calendars", "propose_calendars", "read_contacts", "propose_contacts",
        })
        self.assertEqual(self.suggested(access, "read_contacts"), [self.user.id])
        saved = await flow.async_step_wizard_access({"read_contacts": [self.user.id]})
        self.assertIn("contacts_password", saved["data"])
        self.assertNotIn("contacts_password", str(self.service.options))
        profile = self.service.runtime_data.accounts["Family"]
        self.assertEqual(profile.features, ("calendars", "contacts"))
        self.assertEqual(profile.calendars, ("team",))

    async def test_yandex_contacts_only_uses_local_id_without_calendar_scopes_or_grants(self):
        scopes = "login:email login:info"
        flow = await self.new_yandex_contacts(["contacts_read"], scopes)
        review = await self.verify_yandex_contacts(flow)
        self.assertEqual(review["description_placeholders"], {"granted": "CardDAV", "missing": "—"})
        form = await flow.async_step_confirm({})
        self.assertEqual(form["step_id"], "wizard_calendars")
        self.discover.assert_not_awaited()
        self.assertEqual(form["description_placeholders"], {
            "account": "`Family`",
            "note": self.service.runtime_data.message("setup_contacts_calendar", "en"),
        })
        self.assertEqual(self.suggested(form, "calendars"), "")
        values = form["data_schema"]({"calendars": "contacts"})
        access = await flow.async_step_wizard_calendars(values)
        self.assertEqual(access["step_id"], "wizard_access")
        self.assertEqual(access["description_placeholders"]["note"], "")
        self.assertEqual(set(access["data_schema"].schema), {"read_contacts", "propose_contacts"})
        self.assertEqual(self.suggested(access, "read_contacts"), [self.user.id])
        self.assertEqual(self.service.options, {})
        # Unexpected fields must not turn a local ID into calendar access.
        saved = await flow.async_step_wizard_access({
            "read_contacts": [self.user.id], "read_calendars": [self.user.id],
            "propose_calendars": [self.user.id],
        })
        self.assertEqual(saved["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(saved["data"]["operations"], ["contacts_read"])
        self.assertEqual(saved["data"]["token"]["scope"], scopes)
        self.assertIn("contacts_password", saved["data"])
        profile = self.service.options["accounts"]["Family"]
        self.assertEqual(profile["features"], ["calendars", "contacts"])
        self.assertEqual(profile["calendars"], ["contacts"])
        self.assertEqual(profile["feature_read"], {"contacts": [self.user.id]})
        self.assertEqual(profile["feature_propose"], {})

    async def test_skipping_local_id_keeps_contacts_hint_and_calendars_disabled(self):
        flow = await self.new_yandex_contacts(["contacts_read"], "login:email login:info")
        await self.verify_yandex_contacts(flow)
        form = await flow.async_step_confirm({})
        access = await flow.async_step_wizard_calendars(form["data_schema"]({}))
        self.assertEqual(access["step_id"], "wizard_access")
        self.assertEqual(
            access["description_placeholders"]["note"],
            self.service.runtime_data.message("setup_contacts_calendar", "en"),
        )
        await flow.async_step_wizard_access({"read_contacts": [self.user.id]})
        profile = self.service.runtime_data.accounts["Family"]
        self.assertEqual(profile.features, ("contacts",))
        self.assertEqual(profile.calendars, ())

    async def test_local_tasks_only_require_yandex_identity(self):
        app, device, info = self.yandex()
        self.service.options["accounts"]["blue"].update(
            features=["tasks"], local_tasks=True
        )
        app._request = AsyncMock(
            side_effect=[device, {**self.token, "scope": "login:info"}, info]
        )
        flow = self.flow()
        self.assertEqual((await flow.async_step_user())["step_id"], "connect")
        form = await flow.async_step_connect({"account": "blue"})
        self.assertEqual(form["data_schema"]({}), {})
        await flow.async_step_permissions({})
        self.assertEqual(flow._scopes, ["login:info"])
        await flow.async_step_yandex({"application": "test"})
        flow._challenge.next_poll = 0
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        self.assertEqual((await flow.async_step_device({}))["step_id"], "confirm")
        saved = await self.finish(flow)
        self.assertEqual(saved["data"]["operations"], [])
        self.assertEqual(saved["data"]["token"]["scope"], "login:info")

    async def test_new_yandex_solo_calendar_setup_uses_no_email_scope(self):
        app, device, info = self.yandex()
        self.service.options = {}
        del info["default_email"]
        token = {**self.token}
        del token["scope"]
        app._request = AsyncMock(side_effect=[device, token, info])
        self.discover.return_value = [SimpleNamespace(id="team", name="Team", relation="owner")]

        flow = self.flow()
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        await flow.async_step_user()
        await flow.async_step_profile({
            "account": "Family", "provider": "yandex", "owner_id": self.user.id,
        })
        operations = ["calendar_list", "calendar_read", "calendar_write"]
        form = await flow.async_step_permissions({"operations": operations, "calendar_api": True})
        self.assertEqual(form["step_id"], "yandex")
        expected = "calendar:calendars.read calendar:events.read calendar:events.write login:info"
        self.assertEqual(form["description_placeholders"]["scopes"].split(), expected.split())

        device_form = await flow.async_step_yandex({"application": "test"})
        self.assertEqual(device_form["step_id"], "device")
        self.assertEqual(app._request.await_args.kwargs["data"]["scope"], expected)
        flow._challenge.next_poll = 0
        review = await flow.async_step_device({})
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(review["description_placeholders"], {
            "granted": "calendar:calendars.read, calendar:events.read, calendar:events.write",
            "missing": "—",
        })

        calendars = await flow.async_step_confirm({})
        self.assertEqual(calendars["step_id"], "wizard_calendars")
        self.discover.assert_awaited_once_with(self.hass, "yandex", token["access_token"])
        access = await flow.async_step_wizard_calendars({"calendars": ["team"]})
        self.assertEqual(access["step_id"], "wizard_access")
        self.assertEqual(set(access["data_schema"].schema), {"read_calendars", "propose_calendars"})
        saved = await flow.async_step_wizard_access({
            "read_calendars": [self.user.id], "propose_calendars": [self.user.id],
        })
        self.assertEqual(saved["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(saved["data"]["operations"], operations)
        self.assertEqual(saved["data"]["token"]["scope"], expected)
        profile = self.service.runtime_data.accounts["Family"]
        self.assertEqual(profile.calendars, ("team",))
        self.assertEqual(profile.features, ("calendars",))

    async def test_yandex_calendar_only_renewal_requests_default_address_explicitly(self):
        app, device, info = self.yandex()
        self.service.options["accounts"]["blue"].update(features=["calendars"])
        operations = ["calendar_list", "calendar_read", "free_busy", "calendar_write"]
        old = "calendar:calendars.read calendar:events.read calendar:events.write calendar:free_busy.read login:info"
        app._request = AsyncMock(side_effect=[device, {**self.token, "scope": old}, info])
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        form = await flow.async_step_permissions({"operations": operations, "calendar_api": True})
        requested = " ".join(form["description_placeholders"]["scopes"].split())
        self.assertEqual(set(requested.split()), {*old.split(), "login:email"})
        await flow.async_step_yandex({"application": "test"})
        flow._challenge.next_poll = 0
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        review = await flow.async_step_device({})
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(review["description_placeholders"]["missing"], "login:email")
        saved = await self.finish(flow, manual_ids="")
        self.assertNotIn(info["default_email"], str(saved))
        entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id="yandex:" + digest(info["id"]),
            state=ConfigEntryState.LOADED, data=saved["data"], runtime_data=Connection(),
        )
        self.entries[entry.entry_id] = entry
        renewal = self.flow()
        await renewal._renew(entry)
        await renewal.async_step_permissions({"operations": operations, "calendar_api": True})
        del self.token["scope"]
        app._request = AsyncMock(side_effect=[device, self.token, info])
        await renewal.async_step_yandex({"application": "test"})
        self.assertEqual(app._request.await_args.kwargs["data"]["scope"], requested)
        renewal._challenge.next_poll = 0
        review = await renewal.async_step_device({})
        self.assertIn("login:email", review["description_placeholders"]["granted"])
        self.assertEqual(entry.data["token"]["scope"], old)
        renewal.async_update_reload_and_abort = Mock()
        await renewal.async_step_confirm({})
        renewed = renewal.async_update_reload_and_abort.call_args.kwargs["data"]
        self.assertEqual(renewed["token"]["scope"], requested)
        self.assertNotIn(info["default_email"], str(renewed))
        self.assertNotIn("contacts_password", renewed)

    async def test_yandex_calendar_uses_a_separate_app_password_and_keeps_it(self):
        app, device, info = self.yandex()
        self.service.options["accounts"]["blue"].update(
            features=["calendars", "contacts"], calendars=["team"],
        )
        operations = ["calendar_list", "calendar_read", "contacts_read"]
        requested = "login:email login:info"
        token = {**self.token, "scope": requested}
        app._request = AsyncMock(side_effect=[device, token, info])
        self.enterContext(patch("custom_components.secretary.sign_in.async_get_clientsession"))
        contacts = self.enterContext(patch("custom_components.secretary.sign_in.verify_contacts"))
        calendar = self.enterContext(patch("custom_components.secretary.sign_in.verify_calendar"))
        self.hass.config.time_zone = "UTC"
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        menu = await flow.async_step_permissions({"operations": operations})
        self.assertEqual(menu["menu_options"], ["yandex_passwords", "yandex"])
        form = await flow.async_step_yandex()
        self.assertEqual(form["description_placeholders"]["scopes"].split(), requested.split())
        await flow.async_step_yandex({"application": "test"})
        flow._challenge.next_poll = 0
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        form = await flow.async_step_device({})
        self.assertEqual(form["step_id"], "contacts")
        self.assertNotIn("remove", form["data_schema"].schema)
        form = await flow.async_step_contacts({"app_password": "c" * 16})
        self.assertEqual(form["step_id"], "calendar_password")
        calendar.side_effect = Problem("invalid_calendar_password")
        form = await flow.async_step_calendar_password({"app_password": "d" * 16})
        self.assertEqual(form["errors"], {"base": "invalid_calendar_password"})
        self.assertNotIn("d" * 16, str(form))
        calendar.side_effect = None
        review = await flow.async_step_calendar_password({"app_password": "k" * 16})
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(review["description_placeholders"], {"granted": "CalDAV, CardDAV", "missing": "—"})
        self.discover.return_value = [SimpleNamespace(id="team", name="Team", relation="OWNER")]
        saved = await self.finish(flow, manual_ids=["team"])
        self.discover.assert_awaited_once_with(
            self.hass, "yandex", token["access_token"], caldav=(info["default_email"], "k" * 16),
        )
        self.assertNotIn(info["default_email"], str(saved))
        self.assertNotIn("k" * 16, str(self.service.options))

        entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id="yandex:" + digest(info["id"]),
            state=ConfigEntryState.LOADED, data=saved["data"], runtime_data=Connection(),
        )
        self.entries[entry.entry_id] = entry

        async def renew(*answers, email=info["default_email"]):
            app._request = AsyncMock(side_effect=[device, token, {**info, "default_email": email}])
            flow = self.flow()
            await flow._renew(entry)
            await flow.async_step_permissions({"operations": operations})
            await flow.async_step_yandex({"application": "test"})
            flow._challenge.next_poll = 0
            forms = [await flow.async_step_device({})]
            for step, answer in zip(("contacts", "calendar_password"), answers, strict=True):
                forms.append(await getattr(flow, f"async_step_{step}")(answer))
            return forms, flow._data

        contacts.reset_mock()
        calendar.reset_mock()
        forms, data = await renew({}, {})
        self.assertIn("remove", forms[0]["data_schema"].schema)
        self.assertEqual((data["contacts_password"], data["calendar_password"]), ("c" * 16, "k" * 16))
        contacts.assert_not_awaited()
        calendar.assert_not_awaited()
        forms, data = await renew({"app_password": "n" * 16}, {"remove": True})
        self.assertEqual(data["contacts_password"], "n" * 16)
        self.assertNotIn("calendar_password", data)
        self.assertEqual(forms[-1]["description_placeholders"], {"granted": "CardDAV", "missing": "CalDAV"})
        # Turning operations off skips the form, not the saved password.
        app._request = AsyncMock(side_effect=[device, token, info])
        flow = self.flow()
        form = await flow._renew(entry)
        values = {
            key.schema: key.description["suggested_value"]
            for key in form["data_schema"].schema if key.description
        }
        self.assertEqual(values["operations"], operations)
        self.assertFalse(values["calendar_api"])
        # Without login:email, Yandex can withhold the address.
        for answer in (info, {**info, "default_email": None}):
            app._request = AsyncMock(side_effect=[device, token, answer])
            flow = self.flow()
            await flow._renew(entry)
            await flow.async_step_permissions({"operations": ["calendar_list"], "calendar_api": True})
            await flow.async_step_yandex({"application": "test"})
            flow._challenge.next_poll = 0
            form = await flow.async_step_device({})
            self.assertEqual(form["step_id"], "confirm")
            self.assertNotIn("CardDAV", form["description_placeholders"]["granted"])
            self.assertEqual(
                (flow._data["contacts_password"], flow._data["calendar_password"]), ("c" * 16, "k" * 16)
            )
            self.assertFalse(uses_caldav(flow._data))
        # An account that used the paid API keeps it on renewal.
        paid = {k: v for k, v in entry.data.items() if not k.startswith("calendar_")}
        for previous, expected in (
            (operations, True), (["calendar_read"], True), (["contacts_read"], False),
        ):
            flow = self.flow()
            with patch.object(entry, "data", {**paid, "operations": previous}):
                form = await flow._renew(entry)
            values = {
                key.schema: key.description["suggested_value"]
                for key in form["data_schema"].schema if key.description
            }
            self.assertEqual(values["calendar_api"], expected)
        # A saved password belongs to one address. It stays, but never works with another.
        forms, data = await renew({}, {}, email=uuid4().hex + "@example.invalid")
        self.assertIn("remove", forms[0]["data_schema"].schema)
        self.assertEqual(data["calendar_password"], "k" * 16)
        self.assertEqual(forms[-1]["description_placeholders"]["missing"], "CalDAV, CardDAV")

    async def test_device_omission_grants_only_requested_oauth_scopes(self):
        _, device, info = self.yandex()
        profile = self.service.options["accounts"]["blue"]
        profile.update(
            features=["mail", "contacts", "calendars"], calendars=["team"],
            feature_propose={"mail": [self.user.id]},
        )
        del self.token["scope"]
        session = Mock()
        replies = []
        for body in (device, self.token, info):
            request = MagicMock()
            request.__aenter__.return_value = SimpleNamespace(
                status=200, json=AsyncMock(return_value=body)
            )
            replies.append(request)
        session.request.side_effect = replies
        self.enterContext(
            patch.object(credentials, "async_get_clientsession", return_value=session)
        )

        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        await flow.async_step_permissions({"operations": ["mail_read", "contacts_read"]})
        await flow.async_step_yandex()
        await flow.async_step_yandex({"application": "test"})
        requested = session.request.call_args.kwargs["data"]["scope"]
        self.assertEqual(requested, "login:email login:info mail:imap_ro")
        flow._challenge.next_poll = 0
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        contacts = await flow.async_step_device({})
        self.assertEqual(contacts["step_id"], "contacts")
        with patch("custom_components.secretary.sign_in.async_get_clientsession", return_value=session):
            for error in ("contact_server", "invalid_app_password"):
                with patch(
                    "custom_components.secretary.sign_in.verify_contacts",
                    side_effect=Problem(error),
                ):
                    failed = await flow.async_step_contacts({
                        "app_password": "a" * 16, "generated": True,
                    })
                    self.assertEqual(failed["errors"]["base"], error)
                    self.assertNotIn("contacts_password", flow._data)
        review = await flow.async_step_contacts({})
        self.assertEqual(
            review["description_placeholders"],
            {"granted": "mail:imap_ro", "missing": "CardDAV"},
        )
        saved = await self.finish(flow, manual_ids="team")
        self.assertEqual(saved["data"]["token"]["scope"], requested)
        self.assertNotIn("contacts_password", saved["data"])
        profile = self.service.options["accounts"]["blue"]
        self.assertEqual(profile["feature_read"], {})
        self.assertEqual(profile["feature_propose"], {})

    async def test_device_flow_and_same_identity_renewal(self):
        app, device, info = self.yandex()
        app._request = AsyncMock(
            side_effect=[device, {**self.token, "scope": "mail:imap_ro"}, info]
        )
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        await flow.async_step_permissions({"operations": ["mail_read", "mail_send"]})
        await flow.async_step_yandex()
        form = await flow.async_step_yandex({"application": "test"})
        self.assertEqual(form["step_id"], "device")
        self.assertEqual(form["description_placeholders"]["code"], device["user_code"])
        self.assertNotIn(device["device_code"], str(form))
        self.assertEqual((await flow.async_step_device({}))["errors"]["base"], "pending")
        self.assertEqual(app._request.await_count, 1)
        flow._challenge.next_poll = 0
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        review = await flow.async_step_device({})
        self.assertEqual(review["description_placeholders"]["missing"], "mail:smtp")
        self.assertEqual(
            app._request.await_args_list[1].args, ("POST", "https://oauth.yandex.ru/token")
        )
        result = await self.finish(flow)
        entry = SimpleNamespace(
            entry_id=uuid4().hex,
            unique_id="yandex:" + digest(info["id"]),
            state=ConfigEntryState.LOADED,
            data=result["data"],
            runtime_data=Connection(),
        )
        self.entries[entry.entry_id] = entry
        entry.data["token"]["expires_at"] = time.time() - 10
        app._request = AsyncMock(
            side_effect=[{"access_token": uuid4().hex, "expires_in": 3600}, info]
        )
        granted, _ = await entry.runtime_data.check(self.hass, entry)
        self.assertEqual(granted, ["mail_read"])
        self.assertEqual(entry.data["token"]["scope"], "mail:imap_ro")

        renewal = self.flow()
        await renewal._renew(entry)
        await renewal.async_step_permissions({"operations": ["mail_read"]})
        app._request = AsyncMock(
            side_effect=[device, {**self.token, "scope": "mail:imap_ro"}, info]
        )
        await renewal.async_step_yandex({"application": "test"})
        renewal._challenge.next_poll = 0
        await renewal.async_step_device({})
        runtime = entry.runtime_data
        runtime.calendar_cache[("team",)] = object()
        runtime.calendar_roles["team"] = object()
        runtime.on_calendar_reset = Mock()
        runtime.unregister_mail = release = Mock()
        renewal.async_update_reload_and_abort = Mock()
        await renewal.async_step_confirm({})
        release.assert_called_once_with()
        self.assertIsNone(runtime.unregister_mail)
        runtime.on_calendar_reset.assert_called_once_with()
        self.assertFalse(runtime.calendar_cache)
        self.assertFalse(runtime.calendar_roles)
        renewed = renewal.async_update_reload_and_abort.call_args.kwargs["data"]
        self.assertEqual(renewed["binding"], entry.data["binding"])
        self.assertEqual(renewed["operations"], ["mail_read"])

    async def test_reopened_dialog_keeps_the_same_google_sign_in(self):
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        await flow.async_step_permissions({"operations": ["mail_read"]})
        redirect = "https://my.home-assistant.io/redirect/oauth"
        self.app.google_url = AsyncMock(return_value=("https://example.invalid/sign-in", redirect))
        first = await flow.async_step_google({"application": "test"})
        again = await flow.async_step_auth()
        for step in (first, again):
            self.assertEqual(
                (step["type"], step["step_id"], step["url"]),
                (FlowResultType.EXTERNAL_STEP, "auth", "https://example.invalid/sign-in"),
            )
        self.app.google_url.assert_awaited_once()
        done = await flow.async_step_auth(
            {"state": {"flow_id": flow.flow_id, "redirect_uri": redirect}, "code": uuid4().hex}
        )
        self.assertEqual(done["type"], FlowResultType.EXTERNAL_STEP_DONE)
        self.app._request = AsyncMock(side_effect=[self.token, {"sub": self.subject}])
        flow.async_set_unique_id = AsyncMock()
        self.assertEqual((await flow.async_step_exchange())["step_id"], "confirm")

    async def passwords(self, operations):
        """Start a Yandex sign-in without an app. Return the flow and protocol checks."""
        self.enterContext(patch("custom_components.secretary.sign_in.async_get_clientsession"))
        checks = {
            step: self.enterContext(patch(f"custom_components.secretary.sign_in.{name}"))
            for step, name in (
                ("contacts", "verify_contacts"), ("calendar_password", "verify_calendar"),
                ("mail_password", "verify_mail"),
            )
        }
        self.hass.config.time_zone = "UTC"
        self.apps.clear()
        self.service.options = {}
        flow = self.flow()
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        await flow.async_step_user()
        await flow.async_step_profile({
            "account": "Work", "provider": "yandex", "owner_id": self.user.id,
        })
        menu = await flow.async_step_permissions({"operations": operations})
        self.assertEqual((menu["type"], menu["step_id"]), (FlowResultType.MENU, "method"))
        self.assertEqual(menu["menu_options"], ["yandex_passwords", "yandex"])
        # Core refuses a result whose step has no handler.
        for step in (menu["step_id"], *menu["menu_options"], *checks):
            self.assertTrue(hasattr(flow, f"async_step_{step}"), step)
        return flow, checks

    async def test_yandex_account_with_app_passwords_only(self):
        operations = [
            "calendar_list", "calendar_read", "calendar_write", "free_busy",
            "contacts_read", "mail_read", "mail_send",
        ]
        login = "First.Last@company.example"
        flow, checks = await self.passwords(operations)
        form = await flow.async_step_yandex_passwords()
        self.assertFalse(form["errors"])
        for bad in ("name", "", "a b@company.example", "name@"):
            form = await flow.async_step_yandex_passwords({"login": bad})
            self.assertEqual(form["errors"], {"login": "invalid_login"})
        form = await flow.async_step_yandex_passwords({"login": f" {login} "})
        self.assertEqual(form["step_id"], "contacts")
        uid = flow.async_set_unique_id.await_args.args[0]
        self.assertTrue(uid.startswith("yandex:"))
        self.assertNotIn("last", uid.lower())
        form = await flow.async_step_contacts({"app_password": "c" * 16})
        form = await flow.async_step_calendar_password({"app_password": "k" * 16})
        self.assertEqual(form["step_id"], "mail_password")
        checks["mail_password"].side_effect = Problem("invalid_mail_password")
        form = await flow.async_step_mail_password({"app_password": "x" * 16})
        self.assertEqual(form["errors"], {"base": "invalid_mail_password"})
        checks["mail_password"].side_effect = None
        review = await flow.async_step_mail_password({"app_password": "m" * 16})
        self.assertEqual(review["step_id"], "confirm")
        self.assertFalse(review["errors"])
        self.assertEqual(
            review["description_placeholders"],
            {"granted": "CalDAV, CardDAV, IMAP, SMTP", "missing": "—"},
        )
        for step, password in (
            ("contacts", "c"), ("calendar_password", "k"), ("mail_password", "m"),
        ):
            self.assertEqual(checks[step].await_args.args[1:3], (login, password * 16))
        self.discover.return_value = [SimpleNamespace(id="team", name="Team", relation="OWNER")]
        saved = await self.finish(flow, manual_ids=[])
        self.discover.assert_awaited_once_with(
            self.hass, "yandex", "", caldav=(login, "k" * 16),
        )
        data = saved["data"]
        self.assertNotIn("auth_implementation", data)
        self.assertNotIn("access_token", data["token"])
        for private in (login, "c" * 16, "k" * 16, "m" * 16):
            self.assertNotIn(private, saved["title"] + str(self.service.options))

        entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id=uid, state=ConfigEntryState.LOADED,
            data=data, runtime_data=Connection(), async_start_reauth=Mock(),
        )
        self.entries[entry.entry_id] = entry
        runtime = entry.runtime_data
        for name in ("_check_card", "_check_calendar", "_check_mail"):
            setattr(runtime, name, AsyncMock())
        allowed, email = await runtime.check(self.hass, entry, check_passwords=True)
        self.assertEqual((set(allowed), email), (set(operations), login))
        self.assertEqual(runtime.status, "ready")
        self.assertNotIn(login, json.dumps(summary(entry)))
        for operation in operations:
            self.assertTrue(operation_available(entry, operation), operation)
        # Each password covers its own feature only.
        runtime._check_mail.side_effect = Problem("invalid_mail_password")
        allowed, _ = await runtime.check(self.hass, entry, check_passwords=True)
        self.assertEqual(set(allowed), set(operations) - {"mail_read", "mail_send"})
        self.assertEqual(runtime.status, "partial")
        entry.async_start_reauth.assert_not_called()
        # The saved address has to stay the one this entry was created for.
        entry.data = {**data, "login": "other@company.example"}
        with self.assertRaisesRegex(Problem, "identity_error"):
            await runtime.check(self.hass, entry)
        entry.data = data
        entry.runtime_data = Connection()

        # Renewal keeps the method, the address and passwords that stay blank.
        for check in checks.values():
            check.reset_mock()
        renewal = self.flow()
        form = await renewal._renew(entry)
        self.assertNotIn("calendar_api", form["data_schema"].schema)
        form = await renewal.async_step_permissions({"operations": operations})
        self.assertEqual(form["step_id"], "contacts")
        await renewal.async_step_contacts({"remove": True})
        await renewal.async_step_calendar_password({"app_password": "n" * 16})
        review = await renewal.async_step_mail_password({})
        self.assertEqual(
            review["description_placeholders"],
            {"granted": "CalDAV, IMAP, SMTP", "missing": "CardDAV"},
        )
        self.assertEqual(renewal._data["login"], login)
        self.assertEqual(
            (renewal._data["calendar_password"], renewal._data["mail_password"]),
            ("n" * 16, "m" * 16),
        )
        self.assertNotIn("contacts_password", renewal._data)
        checks["mail_password"].assert_not_awaited()
        renewal.async_update_reload_and_abort = Mock()
        await renewal.async_step_confirm({})
        renewed = renewal.async_update_reload_and_abort.call_args.kwargs["data"]
        self.assertEqual(renewed["binding"], data["binding"])

        # A refused removal of the last password leaves the saved one in place.
        renewal = self.flow()
        await renewal._renew(entry)
        await renewal.async_step_permissions({"operations": operations})
        await renewal.async_step_contacts({"remove": True})
        await renewal.async_step_calendar_password({"remove": True})
        form = await renewal.async_step_mail_password({"remove": True})
        self.assertEqual(form["errors"], {"app_password": "app_password_required"})
        review = await renewal.async_step_mail_password({})
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(renewal._data["mail_password"], "m" * 16)

    async def test_app_password_account_needs_one_verified_password(self):
        flow, checks = await self.passwords(["contacts_read", "mail_read"])
        await flow.async_step_yandex_passwords({"login": "name@yandex.ru"})
        same = flow.async_set_unique_id.await_args.args[0]
        self.assertEqual((await flow.async_step_contacts({}))["step_id"], "mail_password")
        form = await flow.async_step_mail_password({})
        self.assertEqual(form["step_id"], "mail_password")
        self.assertEqual(form["errors"], {"app_password": "app_password_required"})
        review = await flow.async_step_mail_password({"app_password": "m" * 16})
        self.assertEqual(
            review["description_placeholders"], {"granted": "IMAP", "missing": "CardDAV"},
        )
        # Yandex aliases name one mailbox, so they cannot connect it twice.
        await flow.async_step_yandex_passwords({"login": "Name@ya.ru"})
        self.assertEqual(flow.async_set_unique_id.await_args.args[0], same)

    async def blocked(self, flow, app):
        """Yandex grants the token, then answers the profile request with 403."""
        self.apps["test"] = app
        reply = MagicMock()
        reply.__aenter__.return_value = SimpleNamespace(status=403)
        app._request_token = AsyncMock(return_value={**self.token, "scope": "login:email"})
        with (
            patch.object(app, "start_device", AsyncMock(return_value=SimpleNamespace(
                user_code="AB12", interval=5, poll=dict, token=lambda value: value,
            ))),
            patch.object(credentials, "async_get_clientsession") as session,
        ):
            session.return_value.request.return_value = reply
            await flow.async_step_yandex()
            await flow.async_step_yandex({"application": "test"})
            return await flow.async_step_device({})

    async def test_blocked_app_continues_with_app_passwords(self):
        app, _, info = self.yandex()
        for values in (
            {"operations": ["mail_read"]},
            {"operations": ["mail_read", "calendar_list"], "calendar_api": True},
        ):
            flow, _ = await self.passwords(["mail_read"])
            await flow.async_step_permissions(values)
            form = await self.blocked(flow, app)
            self.assertEqual(form["step_id"], "yandex_passwords")
            self.assertEqual(form["errors"], {"base": "app_blocked"})
            form = await flow.async_step_yandex_passwords({"login": info["default_email"]})
            self.assertEqual(
                form["step_id"], "calendar_password" if "calendar_api" in values else "mail_password"
            )
            self.assertNotIn("application_id", flow._data)

    async def test_blocked_app_never_saves_an_unproven_address(self):
        """A local task list alone asks for no password, so nothing could prove the address."""
        app, _, _ = self.yandex()
        flow, _ = await self.passwords(["mail_read"])
        self.apps["test"] = app
        await flow.async_step_permissions({"operations": [], "local_tasks": True})
        result = await self.blocked(flow, app)
        self.assertEqual((result["type"], result["reason"]), (FlowResultType.ABORT, "app_blocked"))

    async def test_app_password_account_can_keep_only_local_tasks(self):
        flow, _ = await self.passwords(["mail_read"])
        await flow.async_step_permissions({"operations": ["mail_read"], "local_tasks": True})
        await flow.async_step_yandex_passwords({"login": "name@company.example"})
        await flow.async_step_mail_password({"app_password": "m" * 16})
        saved = await self.finish(flow)
        entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id=flow.async_set_unique_id.await_args.args[0],
            state=ConfigEntryState.LOADED, data=saved["data"], runtime_data=Connection(),
        )
        self.entries[entry.entry_id] = entry
        renewal = self.flow()
        await renewal._renew(entry)
        review = await renewal.async_step_permissions({"operations": []})
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(renewal._uid, entry.unique_id)

    async def test_wrong_provider_never_receives_token(self):
        entry = self.account()
        self.credential.name = "yandex:example"
        other = credentials.Application(self.hass, "test", self.credential)
        self.apps["test"] = other
        other._request = AsyncMock()
        with self.assertRaisesRegex(Problem, "app_missing"):
            await entry.runtime_data.check(self.hass, entry)
        with self.assertRaisesRegex(Problem, "mismatch"):
            await other.async_resolve_external_data({})
        other._request.assert_not_awaited()
