"""Synthetic HA flow and OAuth2Session checks. Never contact a provider."""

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
)
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import GOOGLE, VERIFY, digest, token_data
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
            id=uuid4().hex, is_active=True, system_generated=False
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
            auth=SimpleNamespace(async_get_user=AsyncMock(return_value=self.user)),
            config_entries=SimpleNamespace(
                async_entries=lambda *args, **kwargs: list(self.entries.values()),
                async_get_entry=self.entries.get,
                async_update_entry=lambda entry, **kwargs: vars(entry).update(kwargs),
            ),
        )
        self.credential = SimpleNamespace(
            name="google:example", client_id=uuid4().hex, client_secret=uuid4().hex
        )
        self.app = credentials.Application(self.hass, "test", self.credential)
        self.apps = {"test": self.app}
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
        saved = await flow.async_step_confirm({})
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
        saved = await flow.async_step_confirm({})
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
        saved = await flow.async_step_confirm({})
        self.assertEqual(saved["data"]["operations"], [])
        self.assertEqual(saved["data"]["token"]["scope"], "login:info")

    async def test_yandex_calendar_only_renewal_requests_default_address_explicitly(self):
        app, device, info = self.yandex()
        self.service.options["accounts"]["blue"].update(features=["calendars"])
        operations = ["calendar_list", "calendar_read", "free_busy", "calendar_write"]
        old = "calendar:calendars.read calendar:events.read calendar:events.write calendar:free_busy.read login:info"
        app._request = AsyncMock(side_effect=[device, {**self.token, "scope": old}, info])
        flow = self.flow()
        await flow.async_step_user()
        await flow.async_step_connect({"account": "blue"})
        form = await flow.async_step_permissions({"operations": operations})
        requested = form["description_placeholders"]["scopes"]
        self.assertEqual(set(requested.split()), {*old.split(), "login:email"})
        await flow.async_step_yandex({"application": "test"})
        flow._challenge.next_poll = 0
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        review = await flow.async_step_device({})
        self.assertEqual(review["step_id"], "confirm")
        self.assertEqual(review["description_placeholders"]["missing"], "login:email")
        saved = await flow.async_step_confirm({})
        self.assertNotIn(info["default_email"], str(saved))
        entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id="yandex:" + digest(info["id"]),
            state=ConfigEntryState.LOADED, data=saved["data"], runtime_data=Connection(),
        )
        self.entries[entry.entry_id] = entry
        renewal = self.flow()
        await renewal._renew(entry)
        await renewal.async_step_permissions({"operations": operations})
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

    async def test_device_omission_grants_only_requested_oauth_scopes(self):
        _, device, info = self.yandex()
        profile = self.service.options["accounts"]["blue"]
        profile.update(features=["mail", "contacts"], feature_propose={"mail": [self.user.id]})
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
        saved = await flow.async_step_confirm({})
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
        result = await flow.async_step_confirm({})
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
