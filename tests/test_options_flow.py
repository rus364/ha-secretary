"""Exercise Secretary's options steps with concurrent synthetic HA dialogs."""

import unittest
from copy import deepcopy
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from custom_components.secretary.accounts import bound, set_binding
from custom_components.secretary import telegram_bot_api as api
from custom_components.secretary import watch
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import scopes
from custom_components.secretary.settings import Settings

HAS_HA = find_spec("homeassistant") is not None
if HAS_HA:
    from homeassistant.components.http import KEY_HASS_USER, current_request
    from homeassistant.data_entry_flow import FlowResultType
    from homeassistant.helpers import config_validation
    import probatio

    from custom_components.secretary.config_flow import (
        SecretaryConfigFlow,
        SecretaryOptionsFlow,
    )

if __package__:
    from .test_watch import paired_options
else:
    from test_watch import paired_options


@unittest.skipUnless(HAS_HA, "Requires Home Assistant Core")
class OptionsFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = SimpleNamespace(
            id=uuid4().hex, name="Reader", is_active=True, system_generated=False
        )
        self.grants = {"features": ["mail"], "access_mail": {"read_mail": [self.user.id]}}
        self.entry = SimpleNamespace(
            entry_id=uuid4().hex, unique_id=DOMAIN, data={},
            options={
                "language": "en",
                "accounts": {"blue": {
                    "provider": "google", "features": ["mail"],
                    "feature_read": {"mail": [self.user.id]},
                }},
            },
        )
        self.entries = [self.entry]
        self.hass = SimpleNamespace(
            data={},
            config_entries=SimpleNamespace(
                async_entries=lambda domain: self.entries,
                async_update_entry=lambda entry, **changes: vars(entry).update(changes),
            ),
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
        self.menu = await flow.async_step_init()
        return flow

    def save(self, result):
        """Apply a successful flow result as Core would, replacing the mapping."""
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.entry.options = result["data"]

    async def test_watch_settings_serialization_missing_requirements_and_draft(self):
        flow = await self.open_dialog()
        step = await flow.async_step_watch_settings()
        self.assertIn("No private chat", step["description_placeholders"]["notice"])
        second = SimpleNamespace(id=uuid4().hex, name="Other", is_active=True, system_generated=False)
        manager = SimpleNamespace(id=uuid4().hex, name="Voice", is_active=True, system_generated=False)
        self.hass.auth.async_get_users.return_value = [self.user, second, manager]
        self.entry.options = {**self.entry.options, **paired_options(self.user.id, second.id), "watch": {
            second.id: {"managers": [manager.id]},
        }}
        self.hass.states = SimpleNamespace(async_entity_ids=lambda domain: [])
        flow = await self.open_dialog()
        picker = await flow.async_step_watch_settings()
        self.assertEqual(picker["step_id"], "watch_settings")
        form = await flow.async_step_watch_settings({"owner_id": self.user.id})
        self.assertIn("No suitable AI Task", form["description_placeholders"]["notice"])
        opts = {"enabled": True, "entity_id": "preferred", "managers": [manager.id]}
        self.assertEqual((await flow.async_step_watch_settings_edit(opts))["errors"], {"base": "watch_no_ai"})
        self.hass.states.async_entity_ids = lambda domain: {
            "ai_task": ["ai_task.demo"], "stt": ["stt.demo"],
        }[domain]
        form = await flow.async_step_watch_settings_edit()
        serialized = probatio.to_field_list(form["data_schema"], custom_serializer=config_validation.custom_serializer)
        self.assertLessEqual({"entity_id", "voice"}, {field["name"] for field in serialized})
        self.assertEqual((await flow.async_step_watch_settings_edit(
            form["data_schema"](opts),
        ))["errors"], {"base": "watch_manager_conflict"})
        await flow.async_step_watch_settings_edit(form["data_schema"]({**opts, "managers": [], "voice": "stt.demo"}))
        self.assertNotIn(self.user.id, self.entry.options["watch"])
        self.save(await flow.async_step_save_and_close())
        saved = Settings.from_options(self.entry.options).watch_for(self.user.id)
        self.assertEqual((saved.enabled, saved.entity_id, saved.first_hour), (True, "", 8))
        self.assertEqual(saved.voice, "stt.demo")

    async def test_watch_pages_use_saved_access_and_apply_immediately(self):
        self.entry.options = {**self.entry.options, **paired_options(self.user.id), "watch": {self.user.id: {}}}
        self.entry.runtime_data = Settings.from_options(self.entry.options)
        self.hass.config.time_zone = "UTC"
        self.hass.states = SimpleNamespace(async_entity_ids=lambda domain: [])
        self.hass.auth.async_get_user = AsyncMock(return_value=self.user)
        self.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
        data = {}

        async def load():
            return deepcopy(data) if data else None

        async def save(update):
            data.clear()
            data.update(deepcopy(update))

        self.enterContext(patch.object(watch, "_store", return_value=SimpleNamespace(async_load=load, async_save=save)))
        await watch.async_start(self.hass, self.entry)
        self.addAsyncCleanup(watch.async_stop, self.hass)
        flow = await self.open_dialog()
        self.assertNotIn("watch_wishes", (await flow.async_step_watch_menu())["menu_options"])
        token = current_request.set({KEY_HASS_USER: self.user})
        try:
            menu = await flow.async_step_watch_menu()
            self.assertIn("watch_wishes", menu["menu_options"])
            self.assertNotIn("watch_undo", menu["menu_options"])
            menu = await flow.async_step_watch_wishes({"wishes": "Check the garden"})
            page = await flow.async_step_watch_wishes()
            schema = probatio.to_field_list(page["data_schema"], custom_serializer=config_validation.custom_serializer)
            self.assertEqual(schema[0]["description"]["suggested_value"], "Check the garden")
            self.assertIn("watch_undo", menu["menu_options"])
            other_flow = await self.open_dialog()
            await other_flow.async_step_watch_wishes({"wishes": "Check the porch"})
            menu = await flow.async_step_watch_undo()
            self.assertIn("watch_undo", menu["menu_options"])
            self.assertEqual(data["wishes"], "Check the porch")
            await flow.async_step_watch_undo()
            self.assertEqual(data["wishes"], "Check the garden")
            menu = await flow.async_step_watch_undo()
            self.assertEqual(menu["step_id"], "watch_menu")
            self.assertEqual(data["wishes"], "")
            self.assertNotIn("watch_undo", menu["menu_options"])
            await flow.async_step_watch_tasks({"task": "new"})
            await flow.async_step_watch_task({"text": "Check the workshop", "schedule": "Every 2 Hours"})
            item = data["tasks"][1]
            self.assertEqual(item["schedule"], "every 2h")
            await flow.async_step_watch_tasks({"task": item["id"]})
            await flow.async_step_watch_task({"paused": True})
            self.assertIsNone(data["tasks"][1]["next_run"])
            await flow.async_step_watch_tasks({"task": item["id"]})
            await flow.async_step_watch_task({"remove": True})
            self.assertEqual(len(data["tasks"]), 1)
            menu = await flow.async_step_watch_menu()
            self.assertIn("watch_undo", menu["menu_options"])
            await flow.async_step_watch_undo()
            self.assertEqual(data["tasks"][1], {**item, "paused": True, "next_run": None})
            await flow.async_step_watch_undo()
            self.assertEqual(data["tasks"][1], item)
        finally:
            current_request.reset(token)
        self.assertFalse(flow._dirty)

    def save_during_user_lookup(self, result):
        """Finish another dialog while the pending step is awaiting HA users."""

        def finish_dialog():
            self.save(result)
            return [self.user]

        self.hass.auth.async_get_users.side_effect = finish_dialog

    def assert_stale(self, result):
        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "options_changed")

    def set_operations(self, provider, operations):
        requested = scopes(provider.data["provider"], operations)
        provider.data = {
            **provider.data, "operations": operations, "token": {"scope": " ".join(requested)},
        }

    def connect(self, operations=None):
        name = self.entry.options["accounts"]["blue"]["provider"]
        provider = SimpleNamespace(
            unique_id=name + ":" + uuid4().hex,
            data={
                "service_id": self.entry.entry_id,
                "provider": name,
                "binding": uuid4().hex,
                "profile": "blue",
            },
        )
        if operations is None:
            operations = ["mail_read", "calendar_list", "calendar_read"]
        self.set_operations(provider, operations)
        self.entries.append(provider)
        set_binding(
            self.hass, self.entry, "blue",
            identity=provider.unique_id, binding=provider.data["binding"],
        )
        return provider

    async def edit_profile(self):
        flow = await self.open_dialog()
        menu = await flow.async_step_manage_account()
        self.assertEqual(menu["step_id"], "account_menu")
        self.assertIn("blue", menu["description_placeholders"]["account"])
        form = await flow.async_step_account()
        self.assertEqual(form["step_id"], "account")
        return flow

    async def test_persistent_navigation_and_save_only_on_request(self):
        flow = await self.open_dialog()
        self.assertEqual(self.menu["menu_options"], [
            "manage_account", "telegram_menu", "watch_menu", "language", "guides_menu", "close"
        ])
        self.assertIn("blue", self.menu["description_placeholders"]["summary"])
        self.assertEqual((await flow.async_step_close())["reason"], "closed")
        flow = await self.open_dialog()
        self.assertEqual((await flow.async_step_language())["step_id"], "language")
        result = await flow.async_step_language({"language": "ru"})
        self.assertEqual(result["step_id"], "init")
        self.assertIn("save_and_close", result["menu_options"])
        self.assertNotIn("close", result["menu_options"])
        self.assertIn("несохранённые", result["description_placeholders"]["summary"])
        preview = await flow.async_step_language()
        self.assertEqual(preview["description_placeholders"]["preview"], "Чем могу помочь?")
        await flow.async_step_manage_account()
        await flow.async_step_account()
        menu = await flow.async_step_account({**self.grants, "hint": "Work"})
        self.assertEqual(menu["step_id"], "account_menu")
        self.assertEqual(menu["menu_options"], ["account", "remove_account", "back"])
        main = await flow.async_step_back()
        self.assertEqual(main["step_id"], "init")
        self.assertIn("Work", main["description_placeholders"]["summary"])
        self.assertEqual(self.entry.options["language"], "en")
        self.assertNotIn("hint", self.entry.options["accounts"]["blue"])
        self.save(await flow.async_step_save_and_close())
        self.assertEqual(self.entry.options["language"], "ru")
        self.assertEqual(self.entry.options["accounts"]["blue"]["hint"], "Work")

    async def test_back_discards_only_the_current_form(self):
        self.connect()
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], calendars=["old"], default_calendar="old", published=["old"],
        )
        self.entry.options["accounts"]["second"] = {"provider": "yandex"}
        flow = await self.open_dialog()
        await flow.async_step_language({"language": "ru"})
        staged = deepcopy(flow._draft)

        language = await flow.async_step_language()
        values = language["data_schema"]({"language": "en", "back": True})
        self.assertEqual((await flow.async_step_language(values))["step_id"], "init")
        self.assertEqual(flow._draft, staged)

        for values in ({"back": True}, {"back": True, "account": "second"}, {}):
            picker = await flow.async_step_manage_account()
            result = await flow.async_step_manage_account(picker["data_schema"](values))
            self.assertEqual(result["step_id"], "init")
            self.assertEqual(flow._draft, staged)

        await flow.async_step_manage_account()
        await flow.async_step_manage_account({"account": "blue"})
        form = await flow.async_step_account()
        invalid = {"hint": "Changed", "advanced": {"default_calendar": "missing"}}
        failed = await flow.async_step_account(form["data_schema"](invalid))
        self.assertEqual(failed["errors"], {"base": "invalid_calendar"})
        result = await flow.async_step_account(failed["data_schema"]({**invalid, "back": True}))
        self.assertEqual(result["step_id"], "account_menu")
        self.assertEqual(flow._draft, staged)

        found = [SimpleNamespace(id="team", name="Shared", relation="reader")]
        with patch("custom_components.secretary.config_flow._discover", return_value=found):
            form = await flow.async_step_discover()
        values = form["data_schema"]({"calendars": ["team"], "back": True})
        result = await flow.async_step_select_calendars(values)
        self.assertEqual(result["step_id"], "account_menu")
        self.assertEqual(flow._draft, staged)

        form = await flow.async_step_publish()
        values = form["data_schema"]({"back": True})
        result = await flow.async_step_publish_calendars(values)
        self.assertEqual(result["step_id"], "account_menu")
        self.assertEqual(flow._draft, staged)
        await flow.async_step_back()
        self.save(await flow.async_step_save_and_close())
        self.assertEqual(self.entry.options, staged)
        self.assertEqual(self.entry.options["language"], "ru")

    async def test_empty_service_and_guides_loop(self):
        self.entry.options = {}
        flow = await self.open_dialog()
        self.assertNotIn("manage_account", self.menu["menu_options"])
        self.assertIn("Add service", self.menu["description_placeholders"]["summary"])
        guides = await flow.async_step_guides_menu()
        expected = ["guide_google", "guide_yandex", "guide_telegram", "guide_assist", "back"]
        self.assertEqual(guides["menu_options"], expected)
        for step in expected[:-1]:
            page = getattr(flow, "async_step_" + step)
            form = await page()
            self.assertEqual(form["step_id"], step)
            self.assertEqual(form["data_schema"].schema, {})
            self.assertEqual((await page({}))["step_id"], "guides_menu")
        main = await flow.async_step_back()
        self.assertEqual(main["step_id"], "init")
        self.assertIn("close", main["menu_options"])

    async def test_picker_removal_and_stale_editor(self):
        self.entry.options["accounts"]["second"] = {"provider": "yandex"}
        stale = await self.open_dialog()
        flow = await self.open_dialog()
        picker = await flow.async_step_manage_account()
        self.assertEqual(picker["step_id"], "manage_account")
        await flow.async_step_manage_account({"account": "second"})
        await flow.async_step_remove_account()
        menu = await flow.async_step_remove_account({})
        self.assertEqual(menu["step_id"], "init")
        self.assertIn("second", self.entry.options["accounts"])
        self.save(await flow.async_step_save_and_close())
        self.assertEqual(set(self.entry.options["accounts"]), {"blue"})
        self.assert_stale(await stale.async_step_manage_account({"account": "second"}))

    async def test_discovery_note_distinguishes_missing_operation_from_unsaved_feature(self):
        provider = self.connect(["mail_read"])
        flow = await self.edit_profile()
        menu = await flow.async_step_account({**self.grants, "features": ["mail", "calendars"]})
        settings = Settings.from_options(self.entry.options)
        reconfigure = settings.message("setup_reconfigure_calendars", "en")
        save = settings.message("setup_save_calendars", "en")
        self.assertNotIn("discover", menu["menu_options"])
        self.assertEqual(menu["description_placeholders"]["note"], reconfigure)
        self.assertNotEqual(reconfigure, save)

        self.set_operations(provider, ["mail_read", "calendar_list"])
        menu = await flow.async_step_account_menu()
        self.assertNotIn("discover", menu["menu_options"])
        self.assertEqual(menu["description_placeholders"]["note"], save)

        self.save(await flow.async_step_save_and_close())
        reopened = await self.open_dialog()
        menu = await reopened.async_step_manage_account()
        self.assertIn("discover", menu["menu_options"])
        self.assertEqual(menu["description_placeholders"]["note"], "")
        self.set_operations(provider, ["mail_read"])
        menu = await reopened.async_step_account_menu()
        self.assertNotIn("discover", menu["menu_options"])
        self.assertEqual(menu["description_placeholders"]["note"], reconfigure)

    async def test_partial_consent_requires_reconfigure_for_calendar_discovery(self):
        provider = self.connect(["calendar_list", "calendar_read"])
        provider.data["token"]["scope"] = " ".join(scopes("google", ["calendar_read"]))
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], calendars=["team"],
        )
        flow = await self.open_dialog()
        menu = await flow.async_step_manage_account()
        self.assertNotIn("discover", menu["menu_options"])
        self.assertIn("publish", menu["menu_options"])
        settings = Settings.from_options(self.entry.options)
        self.assertEqual(
            menu["description_placeholders"]["note"],
            settings.message("setup_reconfigure_calendars", "en"),
        )

    async def test_contacts_only_cannot_publish_local_calendar_id(self):
        self.entry.options["accounts"]["blue"].update(
            provider="yandex", features=["calendars", "contacts"], calendars=["contacts"],
        )
        provider = self.connect(["contacts_read"])
        self.assertTrue(bound(self.entry, provider))
        flow = await self.open_dialog()
        menu = await flow.async_step_manage_account()
        self.assertNotIn("publish", menu["menu_options"])
        self.assertNotIn("discover", menu["menu_options"])
        self.assertEqual((await flow.async_step_publish())["step_id"], "account_menu")

    async def publication_dialog(self):
        flow = await self.open_dialog()
        await flow.async_step_manage_account()
        form = await flow.async_step_publish()
        self.assertEqual(form["step_id"], "publish_calendars")
        return flow, form["data_schema"]

    async def test_save_rechecks_calendar_read_for_staged_publication(self):
        provider = self.connect(["calendar_list", "calendar_read"])
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], calendars=["team"],
        )
        original = deepcopy(self.entry.options)
        flow, schema = await self.publication_dialog()
        await flow.async_step_publish_calendars(schema({"published": ["team"]}))
        self.assertEqual(flow._draft_settings.accounts["blue"].published, ("team",))
        await flow.async_step_back()

        self.set_operations(provider, ["calendar_list"])
        self.assertTrue(bound(self.entry, provider))
        self.assertIs(self.entry.options, flow._initial_options)
        self.assert_stale(await flow.async_step_save_and_close())
        self.assertEqual(self.entry.options, original)

    async def test_open_publication_form_rechecks_additions_but_allows_removal(self):
        provider = self.connect(["calendar_list", "calendar_read"])
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], calendars=["team", "other"], published=["team"],
        )
        adding, add_schema = await self.publication_dialog()
        clearing, clear_schema = await self.publication_dialog()
        self.set_operations(provider, ["calendar_list"])

        values = add_schema({"published": ["team", "other"]})
        self.assert_stale(await adding.async_step_publish_calendars(values))
        self.assertEqual(adding._draft, self.entry.options)

        menu = await clearing.async_step_publish_calendars(clear_schema({"published": []}))
        self.assertEqual(menu["step_id"], "account_menu")
        await clearing.async_step_back()
        self.save(await clearing.async_step_save_and_close())
        self.assertEqual(self.entry.options["accounts"]["blue"]["published"], [])

    async def test_existing_publication_can_survive_unrelated_save_after_reconfigure(self):
        provider = self.connect(["calendar_list", "calendar_read"])
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], calendars=["team"], published=["team"],
        )
        flow, schema = await self.publication_dialog()
        self.set_operations(provider, ["calendar_list"])
        menu = await flow.async_step_publish_calendars(schema({"published": ["team"]}))
        self.assertEqual(menu["step_id"], "account_menu")
        await flow.async_step_back()
        await flow.async_step_language({"language": "ru"})
        self.save(await flow.async_step_save_and_close())
        self.assertEqual(self.entry.options["language"], "ru")
        self.assertEqual(self.entry.options["accounts"]["blue"]["published"], ["team"])

    async def test_lost_calendar_read_allows_only_removing_publications(self):
        provider = self.connect(["calendar_list", "calendar_read"])
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], calendars=["team", "other"], published=["team"],
        )
        provider.data["token"]["scope"] = " ".join(scopes("google", ["calendar_list"]))
        flow = await self.open_dialog()
        menu = await flow.async_step_manage_account()
        self.assertIn("discover", menu["menu_options"])
        self.assertIn("publish", menu["menu_options"])
        form = await flow.async_step_publish()
        self.assertEqual(form["step_id"], "publish_calendars")
        self.assertEqual(flow._labels, {"team": "team"})
        self.assert_stale(await flow.async_step_publish_calendars({"published": ["other"]}))
        self.assertEqual(flow._draft, self.entry.options)

        flow = await self.open_dialog()
        await flow.async_step_manage_account()
        form = await flow.async_step_publish()
        menu = await flow.async_step_publish_calendars(form["data_schema"]({"published": []}))
        self.assertNotIn("publish", menu["menu_options"])
        await flow.async_step_back()
        self.save(await flow.async_step_save_and_close())
        profile = self.entry.options["accounts"]["blue"]
        self.assertEqual(profile["published"], [])
        self.assertEqual(profile["calendars"], ["team", "other"])

    async def test_connected_editor_advanced_settings_grants_and_publication(self):
        stale = await self.edit_profile()
        provider = self.connect()
        self.assert_stale(await stale.async_step_account(self.grants))
        kiosk = SimpleNamespace(
            id=uuid4().hex, name="Kiosk", is_active=True, system_generated=False
        )
        self.hass.auth.async_get_users.return_value = [self.user, kiosk]
        flow = await self.edit_profile()
        form = await flow.async_step_account()
        schema = form["data_schema"]
        self.assertIn("advanced", schema.schema)
        self.assertIn("access_contacts", schema.schema)
        values = {
            **self.grants, "features": ["calendars", "contacts", "mail", "tasks"],
            "owner_id": self.user.id, "hint": "Work",
            "access_contacts": {"read_contacts": [self.user.id]},
            "access_tasks": {"read_tasks": [kiosk.id]},
            "access_calendars": {"read_calendars": [kiosk.id]},
            "access_mail": {
                "read_mail": [self.user.id], "propose_mail": [self.user.id],
                "text_mail": [self.user.id, kiosk.id],
            },
            "advanced": {
                "calendars": "team\nproject", "default_calendar": "team",
                "local_tasks": True, "default_task_list": "queue", "task_reader": kiosk.id,
            },
        }
        invalid = await flow.async_step_account({
            **values, "advanced": {"default_calendar": "missing"},
        })
        self.assertEqual(invalid["errors"]["base"], "invalid_calendar")
        menu = await flow.async_step_account(schema(values))
        self.assertEqual(menu["step_id"], "account_menu")
        self.assertNotIn("discover", menu["menu_options"])
        self.assertIn("Save & close", menu["description_placeholders"]["note"])
        self.assertIn("Configure", menu["description_placeholders"]["note"])
        self.assertIn("publish", menu["menu_options"])
        publish = await flow.async_step_publish()
        self.assertEqual(publish["step_id"], "publish_calendars")
        saved = await flow.async_step_publish_calendars({"published": ["team"]})
        self.assertEqual(saved["step_id"], "account_menu")
        await flow.async_step_account()
        del values["advanced"]
        values["access_contacts"]["propose_contacts"] = [self.user.id]
        await flow.async_step_account(values)
        blocked = await flow.async_step_remove_account({})
        self.assertEqual(blocked["errors"]["base"], "still_connected")
        self.assertEqual((await flow.async_step_remove_account({"back": True}))["step_id"], "account_menu")
        await flow.async_step_back()
        self.save(await flow.async_step_save_and_close())
        self.assertTrue(bound(self.entry, provider))
        profile = Settings.from_options(self.entry.options).accounts["blue"]
        self.assertEqual(profile.owner_id, self.user.id)
        self.assertEqual(profile.hint, "Work")
        self.assertEqual(profile.readers("calendars"), (kiosk.id,))
        self.assertEqual(profile.readers("tasks"), (kiosk.id,))
        self.assertEqual(profile.readers("mail"), (self.user.id,))
        self.assertEqual(profile.mail_text, (self.user.id,))
        self.assertEqual(profile.proposers("mail"), (self.user.id,))
        self.assertEqual(profile.proposers("contacts"), (self.user.id,))
        self.assertEqual(profile.calendars, ("team", "project"))
        self.assertEqual(profile.default_calendar, "team")
        self.assertEqual(profile.published, ("team",))
        self.assertEqual(profile.default_task_list, "queue")
        self.assertEqual(profile.task_reader, kiosk.id)
        self.assertTrue(profile.local_tasks)

        reopened = await self.open_dialog()
        menu = await reopened.async_step_manage_account()
        self.assertIn("discover", menu["menu_options"])
        self.assertEqual(menu["description_placeholders"]["note"], "")
        form = await reopened.async_step_account()
        mail_section = form["data_schema"].schema["access_mail"]
        fields = mail_section.schema.schema
        text = next(key for key in fields if key == "text_mail")
        self.assertEqual(text.description["suggested_value"], [self.user.id])
        disabled = await reopened.async_step_account(self.grants)
        self.assertEqual(reopened._draft["accounts"]["blue"]["mail_text"], [])
        self.assertNotIn("discover", disabled["menu_options"])
        self.assertEqual(disabled["description_placeholders"]["note"], "")

    async def test_contact_proposal_default_and_explicit_empty_survive_other_edits(self):
        owner = self.user.id
        self.entry.options["accounts"]["blue"].update(
            features=["contacts"], owner_id=owner, feature_read={"contacts": [owner]},
        )
        values = {"features": ["contacts"], "owner_id": owner}
        for index, (submitted, stored, effective) in enumerate((
            ({"read_contacts": [owner], "propose_contacts": [owner]}, {}, [owner]),
            ({"read_contacts": [owner]}, {}, [owner]),
            ({"read_contacts": [owner], "propose_contacts": []}, {"contacts": []}, [owner]),
            ({"read_contacts": [owner]}, {"contacts": []}, []),
        )):
            with self.subTest(submitted=submitted, stored=stored):
                flow = await self.edit_profile()
                form = await flow.async_step_account()
                section = form["data_schema"].schema["access_contacts"]
                marker = next(key for key in section.schema.schema if key == "propose_contacts")
                self.assertEqual(marker.description["suggested_value"], effective)
                menu = await flow.async_step_account({
                    **values, "hint": f"Work {index}", "access_contacts": submitted,
                })
                self.assertEqual(menu["step_id"], "account_menu")
                self.save(await flow.async_step_save_and_close())
                profile = self.entry.options["accounts"]["blue"]
                self.assertEqual(profile["feature_propose"], stored)
                self.assertEqual(
                    Settings.from_options(self.entry.options).can_propose("blue", owner, "contacts"),
                    not stored,
                )

    async def test_discovery_failure_retry_selection_and_publication(self):
        self.connect()
        self.entry.options["accounts"]["blue"].update(
            features=["calendars"], calendars=["old"], default_calendar="old",
            published=["old"],
        )
        flow = await self.open_dialog()
        await flow.async_step_language({"language": "ru"})
        await flow.async_step_manage_account()
        found = [SimpleNamespace(id="team", name="Shared", relation="reader")]
        with patch(
            "custom_components.secretary.config_flow._discover",
            AsyncMock(side_effect=[Problem("rate_limited"), found]),
        ):
            failed = await flow.async_step_discover()
            self.assertEqual(failed["errors"]["base"], "rate_limited")
            self.assertEqual((await flow.async_step_discover({}))["step_id"], "account_menu")
            form = await flow.async_step_discover()
        self.assertEqual(form["step_id"], "select_calendars")
        self.assertIn("old", flow._labels)
        result = await flow.async_step_select_calendars({"calendars": ["team"]})
        self.assertEqual(result["step_id"], "account_menu")
        self.assertFalse(flow._draft_settings.accounts["blue"].published)
        self.assertIsNone(flow._draft_settings.accounts["blue"].default_calendar)
        await flow.async_step_publish()
        menu = await flow.async_step_publish_calendars({"published": ["team"]})
        self.assertEqual(menu["step_id"], "account_menu")
        await flow.async_step_publish()
        await flow.async_step_publish_calendars({})
        await flow.async_step_back()
        self.save(await flow.async_step_save_and_close())
        self.assertEqual(self.entry.options["language"], "ru")
        self.assertEqual(self.entry.options["accounts"]["blue"]["calendars"], ["team"])
        self.assertEqual(self.entry.options["accounts"]["blue"]["published"], [])

    async def test_revocation_during_lookup_and_concurrent_save(self):
        editor = await self.edit_profile()
        stale = await self.open_dialog()
        await stale.async_step_language({"language": "ru"})
        revoker = await self.edit_profile()
        await revoker.async_step_account({"features": ["mail"]})
        self.save_during_user_lookup(await revoker.async_step_save_and_close())
        self.assert_stale(await editor.async_step_account(self.grants))
        self.assert_stale(await stale.async_step_save_and_close())
        self.assert_stale(await stale.async_step_language({"language": "ru"}))
        self.assert_stale(await stale.async_step_back())
        self.assertEqual(self.entry.options["accounts"]["blue"]["feature_read"], {})
        self.assertEqual(self.entry.options["language"], "en")

    async def bot_dialog(self):
        flow = await self.open_dialog()
        self.token, self.bot_id = uuid4().hex, uuid4().int
        self.chat = (uuid4().int >> 80) + 1
        menu = await flow.async_step_telegram_menu()
        self.assertEqual(menu["menu_options"], ["telegram_bot", "back"])
        with patch.object(api, "async_get_me", return_value=(self.bot_id, "test_bot")) as get:
            result = await flow.async_step_telegram_bot({"token": self.token})
            get.assert_awaited_once_with(self.hass, self.token)
        self.assertIn("telegram_add_owner", result["menu_options"])
        self.assertIn("@test_bot", result["description_placeholders"]["summary"])
        self.assertNotIn(self.token, str(result))
        return flow

    async def manual(self, flow, owner, chat_id):
        step = await flow.async_step_telegram_add_owner({"owner_id": owner, "method": "manual"})
        self.assertEqual(step["step_id"], "telegram_manual")
        check = await flow.async_step_telegram_manual({"chat_id": str(chat_id), "label": "Home"})
        self.assertEqual(check["step_id"], "telegram_confirm_owner")
        self.assertEqual(check["description_placeholders"]["chat_id"], str(chat_id))
        result = await flow.async_step_telegram_confirm_owner({})
        self.assertEqual(result["step_id"], "telegram_menu")
        self.assertIn("telegram_remove_owner", result["menu_options"])

    async def test_bot_validation_replacement_and_disconnect(self):
        flow = await self.bot_dialog()
        await self.manual(flow, self.user.id, self.chat)
        first = flow._draft_settings.telegram_for(self.user.id)
        form = await flow.async_step_telegram_bot()
        self.assertNotIn(self.token, str(form))
        self.assertEqual(form["data_schema"].schema["token"].config["type"], "password")
        for error in ("invalid_token", "conflict", "unavailable"):
            with patch.object(api, "async_get_me", side_effect=Problem(error)):
                form = await flow.async_step_telegram_bot({"token": self.token})
            self.assertEqual(form["errors"]["base"], error)
            self.assertNotIn(self.token, str(form))
            self.assertEqual(flow._draft_settings.telegram_for(self.user.id), first)
        replacement = uuid4().hex
        with patch.object(api, "async_get_me", return_value=(self.bot_id, "renamed_bot")):
            await flow.async_step_telegram_bot({"token": replacement})
        self.assertEqual(flow._draft_settings.telegram_bot.token, replacement)
        self.assertEqual(flow._draft_settings.telegram_for(self.user.id), first)
        with patch.object(api, "async_get_me", return_value=(uuid4().int, "new_bot")):
            menu = await flow.async_step_telegram_bot({"token": uuid4().hex})
        self.assertNotIn("telegram_remove_owner", menu["menu_options"])
        self.assertFalse(flow._draft_settings.telegram_channels)
        await self.manual(flow, self.user.id, self.chat)
        await flow.async_step_telegram_remove_bot()
        menu = await flow.async_step_telegram_remove_bot({})
        self.assertEqual(menu["menu_options"], ["telegram_bot", "back"])
        self.assertNotIn("telegram_channels", flow._draft)
        self.assertIn("close", (await flow.async_step_back())["menu_options"])

    async def test_replacement_token_for_same_bot_blocks_only_pairing_until_saved(self):
        flow = await self.bot_dialog()
        self.save(await flow.async_step_save_and_close())
        flow = await self.open_dialog()
        replacement = uuid4().hex
        pair = {"owner_id": self.user.id, "method": "pair"}
        with patch.object(api, "async_get_me", return_value=(self.bot_id, "test_bot")):
            menu = await flow.async_step_telegram_bot({"token": replacement})
        self.assertIn("Save & close", menu["description_placeholders"]["summary"])
        self.assertNotIn(replacement, str(menu))
        with patch.object(api, "start_pairing") as start:
            blocked = await flow.async_step_telegram_add_owner(pair)
            self.assertEqual(blocked["step_id"], "telegram_add_owner")
            self.assertEqual(blocked["errors"], {"base": "save_bot_first"})
            start.assert_not_called()
        await self.manual(flow, self.user.id, self.chat)
        self.assertEqual(flow._draft_settings.telegram_for(self.user.id).chat_id, self.chat)
        self.save(await flow.async_step_save_and_close())

        flow = await self.open_dialog()
        menu = await flow.async_step_telegram_menu()
        self.assertNotIn("Save & close", menu["description_placeholders"]["summary"])
        step = await flow.async_step_telegram_add_owner(pair)
        self.assertEqual(step["step_id"], "telegram_pair")
        await flow.async_step_telegram_pair({"back": True})

        other_id = uuid4().int
        with patch.object(api, "async_get_me", return_value=(other_id, "other_bot")):
            menu = await flow.async_step_telegram_bot({"token": uuid4().hex})
        self.assertNotIn("Save & close", menu["description_placeholders"]["summary"])
        with patch.object(api, "start_pairing", return_value=uuid4().hex) as start:
            step = await flow.async_step_telegram_add_owner(pair)
            self.assertEqual(step["step_id"], "telegram_pair")
            start.assert_called_once_with(self.hass, self.user.id, other_id)

    async def test_pending_and_conflicting_pairing_retry_then_confirm(self):
        flow = await self.bot_dialog()
        owner = self.user.id
        with (
            patch.object(api, "start_pairing", wraps=api.start_pairing) as start,
            patch.object(api, "poll_pairing", side_effect=[
                None, Problem("conflict"), Problem("unavailable"), (self.chat, "Private")
            ]) as poll,
            patch.object(api, "clear_pairing", wraps=api.clear_pairing) as clear,
        ):
            step = await flow.async_step_telegram_add_owner({"owner_id": owner, "method": "pair"})
            self.assertEqual(step["step_id"], "telegram_pair")
            code = step["description_placeholders"]["code"]
            self.assertEqual(step["description_placeholders"]["link"], f"https://t.me/test_bot?start={code}")
            for error in ("pairing_pending", "bot_conflict", "unavailable"):
                step = await flow.async_step_telegram_pair({})
                self.assertEqual(step["errors"]["base"], error)
                self.assertEqual(step["description_placeholders"]["code"], code)
                self.assertNotIn(self.token, str(step))
            confirm = await flow.async_step_telegram_pair({})
            self.assertEqual(confirm["step_id"], "telegram_confirm_owner")
            start.assert_called_once_with(self.hass, owner, self.bot_id)
            poll.assert_awaited_with(self.hass, self.token, self.bot_id, owner, code=code)
            for value in ("Reader", "Private", str(self.chat)):
                self.assertIn(value, str(confirm["description_placeholders"]))
            self.assertFalse(flow._draft_settings.telegram_channels)
            await flow.async_step_telegram_confirm_owner({})
            clear.assert_called_once_with(self.hass, owner, code)
        self.assertNotIn("telegram_bot", self.entry.options)
        main = await flow.async_step_back()
        self.assertNotIn(self.token, str(main))
        self.save(await flow.async_step_save_and_close())
        self.assertEqual(Settings.from_options(self.entry.options).telegram_for(owner).chat_id, self.chat)

    async def test_superseded_pairing_tab_gets_fresh_code_instead_of_other_tabs_match(self):
        configured = await self.bot_dialog()
        self.save(await configured.async_step_save_and_close())
        owner = self.user.id
        pair = {"owner_id": owner, "method": "pair"}
        first = await self.open_dialog()
        first_step = await first.async_step_telegram_add_owner(pair)
        second = await self.open_dialog()
        second_step = await second.async_step_telegram_add_owner(pair)
        code = second_step["description_placeholders"]["code"]
        chat = {"id": self.chat, "type": "private"}
        self.assertTrue(api._manager(self.hass).receive(self.bot_id, {
            "message": {"chat": chat, "from": {"id": self.chat}, "text": "/start " + code},
        }))

        with patch.object(api, "async_get_updates") as fetch:
            refreshed = await first.async_step_telegram_pair({})
            fetch.assert_not_awaited()
        self.assertEqual(refreshed["step_id"], "telegram_pair")
        self.assertEqual(refreshed["errors"], {"base": "pairing_pending"})
        self.assertNotIn(
            refreshed["description_placeholders"]["code"],
            (code, first_step["description_placeholders"]["code"]),
        )
        self.assertFalse(first._draft_settings.telegram_channels)

    async def test_back_in_superseded_pairing_tab_keeps_other_tabs_challenge_active(self):
        configured = await self.bot_dialog()
        self.save(await configured.async_step_save_and_close())
        pair = {"owner_id": self.user.id, "method": "pair"}
        first = await self.open_dialog()
        await first.async_step_telegram_add_owner(pair)
        second = await self.open_dialog()
        step = await second.async_step_telegram_add_owner(pair)
        code = step["description_placeholders"]["code"]

        menu = await first.async_step_telegram_pair({"back": True})
        self.assertEqual(menu["step_id"], "telegram_menu")
        chat = {"id": self.chat, "type": "private"}
        self.assertTrue(api._manager(self.hass).receive(self.bot_id, {
            "message": {"chat": chat, "from": {"id": self.chat}, "text": "/start " + code},
        }))
        with patch.object(api, "async_get_updates") as fetch:
            confirm = await second.async_step_telegram_pair({})
            fetch.assert_not_awaited()
        self.assertEqual(confirm["step_id"], "telegram_confirm_owner")
        self.assertEqual(confirm["description_placeholders"]["chat_id"], str(self.chat))

    async def test_manual_validation_duplicate_pairing_nonces_and_owner_removal(self):
        flow = await self.bot_dialog()
        other = SimpleNamespace(
            id=uuid4().hex, name="Second", is_active=True, system_generated=False
        )
        self.hass.auth.async_get_users.return_value = [self.user, other]
        await self.manual(flow, self.user.id, self.chat)
        nonce = flow._draft_settings.telegram_for(self.user.id).nonce
        await self.manual(flow, self.user.id, self.chat)
        self.assertEqual(flow._draft_settings.telegram_for(self.user.id).nonce, nonce)
        await flow.async_step_telegram_add_owner({"owner_id": other.id, "method": "manual"})
        invalid = await flow.async_step_telegram_manual({"chat_id": "-1"})
        self.assertEqual(invalid["errors"]["chat_id"], "invalid_chat_id")
        duplicate = await flow.async_step_telegram_manual({"chat_id": str(self.chat)})
        self.assertEqual(duplicate["errors"]["base"], "duplicate_chat")
        await flow.async_step_telegram_manual({"back": True})
        step = await flow.async_step_telegram_add_owner({"owner_id": other.id, "method": "pair"})
        with (
            patch.object(api, "poll_pairing", return_value=(self.chat, "Duplicate")),
            patch.object(api, "clear_pairing", wraps=api.clear_pairing) as clear,
        ):
            duplicate = await flow.async_step_telegram_pair({})
            self.assertEqual(duplicate["errors"]["base"], "duplicate_chat")
            clear.assert_called_once_with(
                self.hass, other.id, step["description_placeholders"]["code"]
            )
        self.assertEqual(duplicate["step_id"], "telegram_add_owner")
        self.assertEqual((await flow.async_step_telegram_add_owner({}))["step_id"], "telegram_menu")
        await self.manual(flow, other.id, self.chat + 1)
        self.assertEqual(len(flow._draft_settings.telegram_channels), 2)
        await flow.async_step_telegram_remove_owner()
        result = await flow.async_step_telegram_remove_owner({"owner_id": other.id})
        self.assertEqual(result["step_id"], "telegram_menu")
        await flow.async_step_back()
        self.save(await flow.async_step_save_and_close())
        channels = self.entry.options["telegram_channels"]
        self.assertEqual(set(channels), {self.user.id})
        self.assertEqual(channels[self.user.id]["nonce"], nonce)

    async def test_options_change_while_verifying_bot(self):
        flow = await self.open_dialog()

        def replace(*args):
            self.entry.options = {"language": "ru"}
            return uuid4().int, "test_bot"

        with patch.object(api, "async_get_me", side_effect=replace):
            self.assert_stale(await flow.async_step_telegram_bot({"token": uuid4().hex}))
        self.assertNotIn("telegram_bot", flow._draft)
