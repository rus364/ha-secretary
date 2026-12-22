"""Exercise Secretary's options steps with concurrent synthetic HA dialogs."""

import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary.accounts import bound, set_binding
from custom_components.secretary.assist_args import LENGTHS
from custom_components.secretary.planner import DOMAIN
from custom_components.secretary.settings import Settings

HAS_HA = find_spec("homeassistant") is not None
if HAS_HA:
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.secretary.config_flow import (
        SecretaryConfigFlow,
        SecretaryOptionsFlow,
    )


@unittest.skipUnless(HAS_HA, "Requires Home Assistant Core")
class OptionsFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = SimpleNamespace(
            id=uuid4().hex, name="Reader", is_active=True, system_generated=False
        )
        self.grants = {"features": ["mail"], "read_mail": [self.user.id]}
        self.entry = SimpleNamespace(
            entry_id=uuid4().hex,
            options={
                "language": "en",
                "accounts": {"blue": {
                    "provider": "google", "features": ["mail"],
                    "feature_read": {"mail": [self.user.id]},
                }},
            },
        )
        self.hass = SimpleNamespace(
            config=SimpleNamespace(language="en"),
            auth=SimpleNamespace(async_get_users=AsyncMock(return_value=[self.user])),
        )
        self.enterContext(
            patch.object(SecretaryOptionsFlow, "config_entry", self.entry)
        )

    async def open_dialog(self):
        flow = SecretaryConfigFlow.async_get_options_flow(self.entry)
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = uuid4().hex
        flow.context = {"source": "init"}
        await flow.async_step_init()
        return flow

    def save(self, result):
        """Apply a successful flow result as Core would, replacing the mapping."""
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.entry.options = result["data"]

    def save_during_user_lookup(self, result):
        """Finish another dialog while the pending step is awaiting HA users."""

        def finish_dialog():
            self.save(result)
            return [self.user]

        self.hass.auth.async_get_users.side_effect = finish_dialog

    def assert_stale(self, result):
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "options_changed")

    async def edit_profile(self):
        flow = await self.open_dialog()
        await flow.async_step_edit_account()
        form = await flow.async_step_edit_account({"account": "blue"})
        self.assertEqual(form["step_id"], "account")
        return flow

    async def test_discovery_and_publication_are_separate_dialogs(self):
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], binding=uuid4().hex, identity="google:" + uuid4().hex
        )
        flow = await self.open_dialog()
        selection = {"account": "blue"}
        found = [SimpleNamespace(id="team", name="Shared", relation="reader")]
        with patch(
            "custom_components.secretary.config_flow._discover",
            AsyncMock(return_value=found),
        ):
            form = await flow.async_step_discover(selection)
        self.assertEqual(form["step_id"], "select_calendars")
        self.save(await flow.async_step_select_calendars({"calendars": ["team"]}))
        profile = self.entry.options["accounts"]["blue"]
        self.assertEqual(profile["calendars"], ["team"])
        self.assertFalse(profile["published"])
        publisher = await self.open_dialog()
        publish = await publisher.async_step_publish(selection)
        self.assertEqual(publish["step_id"], "publish_calendars")
        self.save(await publisher.async_step_publish_calendars({"published": ["team"]}))
        self.assertEqual(self.entry.options["accounts"]["blue"]["published"], ["team"])
        clear = await self.open_dialog()
        await clear.async_step_publish(selection)
        self.save(await clear.async_step_publish_calendars({}))
        self.assertEqual(self.entry.options["accounts"]["blue"]["published"], [])

    async def test_contacts_only_offer_read_access(self):
        flow = await self.open_dialog()
        form = await flow.async_step_edit_account({"account": "blue"})
        fields = form["data_schema"].schema
        self.assertIn("read_contacts", fields)
        self.assertNotIn("propose_contacts", fields)
        self.save(await flow.async_step_account({
            "features": ["contacts"],
            "read_contacts": [self.user.id],
            "propose_contacts": [self.user.id],
        }))
        profile = Settings.from_options(self.entry.options).accounts["blue"]
        self.assertEqual(profile.readers("contacts"), (self.user.id,))
        self.assertFalse(profile.proposers("contacts"))

    async def test_connected_profile_binding_and_separate_grants_survive_edits(self):
        self.entry.unique_id = DOMAIN
        self.entry.data = {}
        proposer = SimpleNamespace(
            id=uuid4().hex, name="Proposer", is_active=True, system_generated=False
        )
        self.hass.auth.async_get_users.return_value = [self.user, proposer]
        provider = SimpleNamespace(
            unique_id="google:" + uuid4().hex,
            data={
                "service_id": self.entry.entry_id,
                "provider": "google",
                "binding": uuid4().hex,
                "profile": "blue",
            },
        )
        self.hass.config_entries = SimpleNamespace(
            async_entries=lambda domain: [self.entry, provider],
            async_update_entry=lambda entry, **changes: vars(entry).update(changes),
        )
        stale = await self.edit_profile()
        set_binding(
            self.hass, self.entry, "blue",
            identity=provider.unique_id, binding=provider.data["binding"],
        )
        self.assert_stale(await stale.async_step_account(self.grants))
        self.assertFalse(self.entry.options["accounts"]["blue"]["feature_read"])
        grants = {
            **self.grants,
            "features": ["mail", "calendars"],
            "calendars": "team\nproject",
            "default_calendar": "team",
            "propose_mail": [proposer.id], "owner_id": self.user.id, "hint": "Work",
        }
        editor = await self.edit_profile()
        self.save(await editor.async_step_account(grants))
        publisher = await self.open_dialog()
        await publisher.async_step_publish({"account": "blue"})
        self.save(await publisher.async_step_publish_calendars({"published": ["team"]}))
        editor = await self.edit_profile()
        expanded = {
            **grants, "features": ["mail", "calendars", "tasks"],
            "local_tasks": True, "task_reader": self.user.id, "default_task_list": "queue",
            "read_tasks": [self.user.id],
        }
        self.save(await editor.async_step_account(expanded))
        self.assertEqual(self.entry.options["accounts"]["blue"]["published"], ["team"])
        publisher = await self.open_dialog()
        await publisher.async_step_publish({"account": "blue"})
        self.save(await publisher.async_step_publish_calendars({"published": ["project"]}))
        language = await self.open_dialog()
        self.save(await language.async_step_language({"language": "ru"}))

        self.assertTrue(bound(self.entry, provider))
        profile = Settings.from_options(self.entry.options).accounts["blue"]
        self.assertEqual(
            profile.connection, ("google", provider.data["binding"], provider.unique_id)
        )
        self.assertEqual(profile.readers("mail"), (self.user.id,))
        self.assertEqual(profile.proposers("mail"), (proposer.id,))
        self.assertFalse(profile.readers("calendars"))
        self.assertEqual(profile.owner_id, self.user.id)
        self.assertEqual(profile.hint, "Work")
        self.assertEqual(profile.calendars, ("team", "project"))
        self.assertEqual(profile.default_calendar, "team")
        self.assertEqual(profile.published, ("project",))
        self.assertTrue(profile.local_tasks)
        self.assertEqual(profile.task_reader, self.user.id)
        self.assertEqual(profile.default_task_list, "queue")
        removal = await self.open_dialog()
        blocked = await removal.async_step_remove_account({"account": "blue"})
        self.assertEqual(blocked["reason"], "still_connected")

    async def test_removal_invalidates_open_editor_and_both_pickers(self):
        editor = await self.edit_profile()
        edit_picker = await self.open_dialog()
        await edit_picker.async_step_edit_account()
        remove_picker = await self.open_dialog()
        await remove_picker.async_step_remove_account()

        removal = await self.open_dialog()
        await removal.async_step_remove_account()
        selection = {"account": "blue"}
        self.save(await removal.async_step_remove_account(selection))

        self.assert_stale(await editor.async_step_account(self.grants))
        self.assert_stale(await edit_picker.async_step_edit_account(selection))
        self.assert_stale(await remove_picker.async_step_remove_account(selection))
        self.assertEqual(self.entry.options["accounts"], {})

    async def test_account_nickname_must_be_usable_in_assist(self):
        flow = await self.open_dialog()
        limit = LENGTHS["account"]
        for name in ("   ", "home\u00a0office", "\u00a0home", "a\nb", "x" * (limit + 1)):
            with self.subTest(name=name):
                result = await flow.async_step_add_account({"provider": "google", "account": name})
                self.assertEqual(result["type"], FlowResultType.FORM)
                self.assertEqual(result["step_id"], "add_account")
                self.assertEqual(result["errors"], {"account": "invalid_name"})
        name = "я" * limit
        form = await flow.async_step_add_account({"provider": "google", "account": name})
        self.assertEqual(form["step_id"], "account")
        self.save(await flow.async_step_account({}))
        self.assertIn(name, self.entry.options["accounts"])

    async def test_new_nickname_cannot_shadow_legacy_assist_alias(self):
        self.entry.options["accounts"]["Home\u00a0Office"] = {"provider": "google"}
        flow = await self.open_dialog()
        result = await flow.async_step_add_account(
            {"provider": "yandex", "account": "Home Office"}
        )
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "add_account")
        self.assertEqual(result["errors"], {"account": "duplicate_account"})

    async def test_concurrent_add_cannot_replace_new_profile(self):
        self.entry.options = {"language": "en"}
        first = await self.open_dialog()
        second = await self.open_dialog()
        for flow, provider in ((first, "google"), (second, "yandex")):
            await flow.async_step_add_account()
            form = await flow.async_step_add_account(
                {"account": "blue", "provider": provider}
            )
            self.assertEqual(form["step_id"], "account")

        self.save(await first.async_step_account({}))
        self.assert_stale(await second.async_step_account(self.grants))
        profile = self.entry.options["accounts"]["blue"]
        self.assertEqual(profile["provider"], "google")
        self.assertEqual(profile["feature_read"], {})

    async def test_revocation_during_user_lookup_invalidates_submission(self):
        editor = await self.edit_profile()
        revoker = await self.edit_profile()
        revoked = await revoker.async_step_account({"features": ["mail"]})
        self.save_during_user_lookup(revoked)
        self.assert_stale(await editor.async_step_account(self.grants))
        self.assertEqual(self.entry.options["accounts"]["blue"]["feature_read"], {})

    async def test_language_change_invalidates_open_menu_and_language_form(self):
        menu = await self.open_dialog()
        stale = await self.open_dialog()
        await stale.async_step_language()
        current = await self.open_dialog()
        await current.async_step_language()
        self.save(await current.async_step_language({"language": "ru"}))
        self.assert_stale(await menu.async_step_add_account())
        self.assert_stale(await stale.async_step_language({"language": "en"}))

        fresh = await self.open_dialog()
        form = await fresh.async_step_language()
        self.assertEqual(
            form["description_placeholders"]["preview"], "Чем могу помочь?"
        )
        unchanged = await fresh.async_step_language({"language": "ru"})
        self.assertEqual(unchanged["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(unchanged["data"], self.entry.options)

    async def test_disconnecting_one_owner_preserves_other_channels_and_profiles(self):
        second = uuid4().hex
        channels = {
            owner: {"owner_id": owner, "chat_id": (uuid4().int >> 80) + 1, "nonce": uuid4().hex}
            for owner in (self.user.id, second)
        }
        self.entry.options.update(
            telegram_channels=channels,
            telegram_bot={"bot_id": uuid4().int, "token": uuid4().hex, "username": "test_bot"},
        )
        accounts = self.entry.options["accounts"]
        stale = await self.open_dialog()
        await stale.async_step_clear_telegram()
        clear = await self.open_dialog()
        await clear.async_step_clear_telegram()
        self.save_during_user_lookup(
            await clear.async_step_clear_telegram({"owner_id": self.user.id})
        )
        self.assert_stale(await stale.async_step_clear_telegram({"owner_id": second}))
        self.assertEqual(self.entry.options["telegram_channels"], {second: channels[second]})
        self.assertEqual(self.entry.options["accounts"], accounts)
        self.assertIsNotNone(Settings.from_options(self.entry.options).telegram_for(second))
