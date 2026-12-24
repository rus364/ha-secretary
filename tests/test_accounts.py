"""Exercise account isolation and removal against a synthetic HA entry store."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from custom_components.secretary import (
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.secretary.accounts import (
    Connection,
    ReadAccess,
    async_check_proposal,
    async_read_access,
    bound,
    operation_available,
    set_binding,
    summary,
)
from custom_components.secretary.diagnostics import async_get_config_entry_diagnostics
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import GOOGLE, digest, identity, token_data
from custom_components.secretary.settings import Settings


class AccountTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(
            patch("custom_components.secretary.task_data.store", return_value=AsyncMock())
        )
        self.enterContext(patch(
            "custom_components.secretary.telegram._store",
            return_value=SimpleNamespace(async_load=AsyncMock(return_value=None)),
        ))
        self.meeting_store = AsyncMock()
        self.enterContext(
            patch("custom_components.secretary.meetings.receipt_store", return_value=self.meeting_store)
        )
        self.entries = {}
        self.service = SimpleNamespace(
            unique_id=DOMAIN, entry_id=uuid4().hex, state=SimpleNamespace(value="loaded"),
            options={"accounts": {}, "language": "ru"},
            data={}, add_update_listener=Mock(), async_on_unload=Mock(),
        )
        self.entries[self.service.entry_id] = self.service
        self.hass = SimpleNamespace(
            data={},
            config_entries=SimpleNamespace(
                async_entries=lambda domain: list(self.entries.values()),
                async_get_entry=self.entries.get,
                async_update_entry=lambda entry, **kwargs: vars(entry).update(kwargs),
                async_remove=AsyncMock(side_effect=self.entries.pop),
            )
        )
        self.user = uuid4().hex
        self.first = self.add_account()
        self.second = self.add_account()
        for entry in self.entries.values():
            await async_setup_entry(self.hass, entry)
        self.assertIsInstance(self.service.runtime_data, Settings)
        self.assertIsInstance(self.first.runtime_data, Connection)
        self.assertIsNot(self.first.runtime_data, self.second.runtime_data)

    def add_account(self):
        name = uuid4().hex
        binding = uuid4().hex
        uid, _ = identity("google", "", {"sub": uuid4().hex})
        self.service.options["accounts"][name] = {
            "provider": "google",
            "identity": uid,
            "binding": binding,
            "owner_id": self.user,
            "hint": "Shared calendar",
            "feature_read": {"mail": [self.user]},
            "feature_propose": {"mail": [self.user]},
            "features": ["mail"],
        }
        data = {
            "profile": name,
            "provider": "google",
            "binding": binding,
            "service_id": self.service.entry_id,
            "operations": ["mail_read", "mail_send"],
            "token": token_data(
                {
                    "expires_in": 3600,
                    "access_token": uuid4().hex,
                    "refresh_token": uuid4().hex,
                    "scope": GOOGLE + "gmail.readonly",
                }
            ),
        }
        entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id=uid, data=data, async_start_reauth=Mock(),
            state=SimpleNamespace(value="loaded"), async_on_unload=Mock(),
        )
        self.entries[entry.entry_id] = entry
        return entry

    async def test_provider_unload_resets_only_its_own_calendar_state(self):
        self.service.add_update_listener.assert_called_once()
        current = self.service.runtime_data
        first, second = self.first.runtime_data, self.second.runtime_data
        for runtime in (first, second):
            runtime.calendar_settings = current
            runtime.calendar_cache[("team",)] = object()
            runtime.calendar_roles["team"] = object()

        self.assertTrue(await async_unload_entry(self.hass, self.first))
        self.assertFalse(first.calendar_cache)
        self.assertFalse(first.calendar_roles)
        self.assertIsNone(first.calendar_settings)
        self.assertTrue(second.calendar_cache)
        self.assertTrue(second.calendar_roles)
        self.assertIs(second.calendar_settings, current)
        self.assertIs(self.service.runtime_data, current)

    async def test_removing_one_clears_grants_and_stales_open_forms(self):
        old = self.service.options
        first, second = (entry.data["profile"] for entry in (self.first, self.second))
        self.entries.pop(self.first.entry_id)
        await async_remove_entry(self.hass, self.first)
        self.meeting_store.async_remove.assert_awaited_once()
        self.assertIsNot(self.service.options, old)
        self.assertTrue(old["accounts"][first]["feature_read"])
        current = self.service.runtime_data
        self.assertEqual(current.language, "ru")
        for grant in (current.can_read, current.can_propose):
            self.assertFalse(grant(first, self.user, "mail"))
            self.assertTrue(grant(second, self.user, "mail"))
        self.assertTrue(bound(self.service, self.second))
        self.assertFalse(bound(self.service, self.first))
        profile = self.service.options["accounts"][first]
        self.assertNotIn("identity", profile)
        self.assertNotIn("binding", profile)
        self.assertEqual(profile["owner_id"], self.user)
        self.assertEqual(profile["hint"], "Shared calendar")
        self.assertEqual(profile["feature_read"], {})
        self.assertEqual(profile["feature_propose"], {})

    async def test_removal_preserves_settings_installed_by_eager_reload(self):
        forwarded = None

        def eager_update(entry, *, options):
            nonlocal forwarded
            entry.options = options
            entry.runtime_data = forwarded = Settings.from_options(options)

        self.hass.config_entries.async_update_entry = eager_update
        self.entries.pop(self.first.entry_id)
        await async_remove_entry(self.hass, self.first)

        self.assertIs(self.service.runtime_data, forwarded)
        can_read = self.service.runtime_data.can_read
        self.assertFalse(can_read(self.first.data["profile"], self.user, "mail"))
        self.assertTrue(can_read(self.second.data["profile"], self.user, "mail"))

    async def test_profile_reuse_cannot_inherit_or_lose_grants_to_old_entry(self):
        name = self.first.data["profile"]
        self.service.options["accounts"][name].update(
            features=["mail", "calendars", "tasks"], calendars=["team"], published=["team"],
            feature_read={"tasks": [self.user], "mail": [self.user]}, task_reader=self.user,
        )
        new_id = uuid4().hex
        set_binding(self.hass, self.service, name, identity=new_id, binding=uuid4().hex)
        replacement = self.service.options
        self.assertFalse(bound(self.service, self.first))
        profile = replacement["accounts"][name]
        self.assertEqual(profile["feature_read"], {})
        self.assertEqual(profile["feature_propose"], {})
        self.assertNotIn("published", profile)
        self.assertIsNone(profile["task_reader"])
        self.assertEqual(profile["owner_id"], self.user)
        self.assertEqual(profile["hint"], "Shared calendar")
        self.assertEqual(profile["calendars"], ["team"])
        await async_remove_entry(self.hass, self.first)
        self.assertIs(self.service.options, replacement)
        self.assertEqual(replacement["accounts"][name]["identity"], new_id)

    async def test_account_operations_require_their_own_feature_grant(self):
        entry = self.first
        name = entry.data["profile"]
        self.service.options["accounts"][name].update(
            features=["calendars", "tasks", "mail", "contacts"], calendars=["team"],
            feature_read={"calendars": [self.user], "tasks": [self.user]},
            feature_propose={"tasks": [self.user]},
        )
        entry.runtime_data._verify = AsyncMock(return_value=None)
        self.hass.auth = SimpleNamespace(async_get_user=AsyncMock(
            return_value=SimpleNamespace(is_active=True, system_generated=False)
        ))
        for operation in ("mail_read", "contacts_read", "directory_read"):
            with self.assertRaisesRegex(Problem, "no_access"):
                await async_read_access(self.hass, name, operation, self.user)
        with self.assertRaisesRegex(Problem, "no_access"):
            await async_check_proposal(self.hass, name, "mail_send", self.user)
        entry.runtime_data._verify.assert_not_awaited()
        self.service.options["accounts"][name]["feature_read"]["mail"] = [self.user]
        access = await async_read_access(self.hass, name, "mail_read", self.user)
        self.assertEqual(access.credential, entry.data["token"]["access_token"])

    async def test_bot_credentials_never_enter_service_diagnostics(self):
        secret = uuid4().hex
        self.service.options["telegram_bot"] = {
            "token": secret, "bot_id": uuid4().int, "username": "test_bot",
        }
        self.service.runtime_data = Settings.from_options(self.service.options)
        self.assertIsNotNone(self.service.runtime_data.telegram_bot)
        report = await async_get_config_entry_diagnostics(self.hass, self.service)
        self.assertEqual(summary(self.service), {"profiles": 2})
        self.assertEqual(report, summary(self.service))
        self.assertNotIn(secret, repr(self.service.runtime_data) + json.dumps(report))

    async def test_service_removal_cascades_only_to_its_entries(self):
        self.second.data["service_id"] = uuid4().hex
        self.entries.pop(self.service.entry_id)
        with patch("custom_components.secretary.telegram._store") as store:
            store.return_value = AsyncMock()
            store.return_value.async_load.return_value = None
            await async_remove_entry(self.hass, self.service)
            store.assert_called_with(self.hass, self.service.entry_id)
            store.return_value.async_remove.assert_awaited_once()
        self.assertEqual(list(self.entries), [self.second.entry_id])

    async def test_revocation_is_local_and_diagnostics_are_allowlisted(self):
        bad, good = self.first, self.second
        bad.runtime_data._verify = AsyncMock(side_effect=Problem("reauth_required"))
        good.runtime_data._verify = AsyncMock(return_value=None)
        for _ in range(2):
            with self.assertRaisesRegex(Problem, "reauth_required"):
                await bad.runtime_data.check(self.hass, bad)
        bad.async_start_reauth.assert_called_once_with(self.hass)
        self.assertEqual(bad.runtime_data.status, "reauth_required")
        self.assertEqual(await good.runtime_data.check(self.hass, good), (["mail_read"], None))
        good.async_start_reauth.assert_not_called()
        good.data["contacts_password"] = uuid4().hex
        good.data["operations"].append(uuid4().hex)
        report = await async_get_config_entry_diagnostics(self.hass, good)
        self.assertEqual(
            report,
            {
                "provider": "google", "status": "partial",
                "requested": ["mail_read", "mail_send"], "granted": ["mail_read"],
            },
        )
        self.assertEqual(
            await async_get_config_entry_diagnostics(self.hass, self.service),
            {"profiles": 2},
        )
        access = ReadAccess("google", good.data["token"]["access_token"])
        self.assertNotIn(access.credential, repr(access) + json.dumps(report))

    async def test_revoked_card_password_leaves_calendar_available(self):
        entry = self.first
        email = uuid4().hex + "@example.invalid"
        uid, _ = identity("yandex", "app", {"client_id": "app", "id": uuid4().hex})
        entry.unique_id = uid
        self.service.options["accounts"][entry.data["profile"]].update(
            provider="yandex", identity=uid, features=["contacts", "calendars"]
        )
        entry.data.update(
            provider="yandex", operations=["contacts_read", "contacts_write", "calendar_read"],
            contacts_password=uuid4().hex, contacts_user=digest(email),
        )
        entry.data["token"]["scope"] = "login:email calendar:events.read"
        self.assertTrue(operation_available(entry, "contacts_write"))
        entry.runtime_data._verify = AsyncMock(return_value=email)
        entry.runtime_data._check_card = AsyncMock(side_effect=Problem("invalid_app_password"))
        allowed, _ = await entry.runtime_data.check(self.hass, entry)
        self.assertEqual(allowed, ["calendar_read"])
        self.assertEqual(entry.runtime_data.status, "partial")
        self.assertFalse(operation_available(entry, "contacts_write"))
        entry.async_start_reauth.assert_not_called()

    async def test_transient_failure_is_retryable_and_redacted(self):
        secret = uuid4().hex
        runtime = self.first.runtime_data
        runtime._verify = AsyncMock(side_effect=[ValueError(secret), None])
        with self.assertRaisesRegex(Problem, "^unavailable$"):
            await runtime.check(self.hass, self.first)
        self.assertEqual(runtime.status, "unavailable")
        await runtime.check(self.hass, self.first)
        self.assertEqual(runtime.status, "partial")
        self.first.async_start_reauth.assert_not_called()
