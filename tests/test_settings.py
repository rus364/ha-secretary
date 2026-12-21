"""Offline checks with synthetic HA entry, user and Telegram references."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from custom_components.secretary import async_setup_entry, async_unload_entry
from custom_components.secretary.planner import Problem
from custom_components.secretary.settings import (
    Settings,
    account_options,
    private_chats,
)


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_empty_setup_reload_and_recreate_from_saved_options(self):
        def service(options):
            return SimpleNamespace(
                entry_id=uuid4().hex, options=options,
                add_update_listener=Mock(), async_on_unload=Mock(),
            )

        hass = SimpleNamespace(
            data={}, config_entries=SimpleNamespace(async_entries=lambda domain: [])
        )
        entry = service({})
        self.assertTrue(await async_setup_entry(hass, entry))
        self.assertEqual(entry.runtime_data.language, "follow")
        self.assertEqual(entry.runtime_data.accounts, {})
        self.assertIsNone(entry.runtime_data.telegram)
        self.assertTrue(await async_unload_entry(hass, entry))

        entry.options = {"language": "ru"}
        self.assertTrue(await async_setup_entry(hass, entry))
        current = entry.runtime_data
        self.assertEqual(current.message("welcome", "en"), "Чем могу помочь?")
        self.assertTrue(await async_unload_entry(hass, entry))

        restored = service(json.loads(json.dumps(entry.options)))
        self.assertTrue(await async_setup_entry(hass, restored))
        self.assertEqual(restored.runtime_data, current)
        self.assertIsNot(restored.runtime_data, current)


class AccessTest(unittest.TestCase):
    def setUp(self):
        self.reader = uuid4().hex
        self.proposer = uuid4().hex
        self.users = {self.reader: "Reader", self.proposer: "Proposer"}
        self.form = {
            "features": ["calendars", "mail", "tasks"],
            "calendars": " team \n\nteam\nproject ",
            "default_calendar": "team",
            "default_task_list": "queue",
            "read_users": [self.reader],
            "propose_users": [self.proposer],
        }
        self.saved = account_options({"provider": "google"}, self.form, self.users)

    def test_access_is_scoped_to_account_feature_and_calendar(self):
        options = {
            "accounts": {
                "blue": self.saved,
                "green": {"provider": "yandex", "features": ["mail"]},
            }
        }
        settings = Settings.from_options(json.loads(json.dumps(options)))
        self.assertTrue(settings.can_read("blue", self.reader, "mail"))
        self.assertFalse(settings.can_propose("blue", self.reader, "mail"))
        self.assertTrue(settings.can_propose("blue", self.proposer, "mail"))
        self.assertFalse(settings.can_read("blue", self.proposer, "mail"))
        self.assertFalse(settings.can_read("blue", self.reader, "contacts"))
        self.assertFalse(settings.can_propose("blue", self.proposer, "contacts"))
        for name in ("green", "missing"):
            self.assertFalse(settings.can_read(name, self.reader, "mail"))
            self.assertFalse(settings.can_propose(name, self.proposer, "mail"))

        profile = settings.accounts["blue"]
        self.assertEqual(profile.calendars, ("team", "project"))
        self.assertEqual(profile.default_calendar, "team")
        self.assertEqual(profile.default_task_list, "queue")
        for calendar, expected in (("team", True), ("other", False), (None, False)):
            self.assertEqual(
                settings.can_read("blue", self.reader, "calendars", calendar=calendar),
                expected,
            )
            self.assertEqual(
                settings.can_propose(
                    "blue", self.proposer, "calendars", calendar=calendar
                ),
                expected,
            )

    def test_publication_requires_a_connected_profile_and_allowed_calendar(self):
        profile = {
            **self.saved,
            "binding": uuid4().hex,
            "identity": "google:" + uuid4().hex,
            "published": ["team", "other", "team"],
        }

        def published(**changes):
            options = {"accounts": {"blue": {**profile, **changes}}}
            return Settings.from_options(options).accounts["blue"].published

        self.assertEqual(published(), ("team",))
        self.assertEqual(published(read_users=[], propose_users=[]), ("team",))
        for change in (
            {"identity": ""}, {"binding": True}, {"features": ["mail"]},
            {"calendars": ["project"]}, {"published": []},
        ):
            with self.subTest(change=change):
                self.assertEqual(published(**change), ())

    def test_malformed_grants_deny_even_when_they_contain_the_user(self):
        for grant in (
            None,
            True,
            self.reader,
            {self.reader: True},
            [self.reader, None],
            [self.reader, ""],
            [self.reader, {"user": self.reader}],
        ):
            with self.subTest(grant=grant):
                data = {**self.saved, "read_users": grant, "propose_users": grant}
                settings = Settings.from_options({"accounts": {"blue": data}})
                self.assertFalse(settings.can_read("blue", self.reader, "mail"))
                self.assertFalse(settings.can_propose("blue", self.reader, "mail"))

    def test_clear_grants_and_targets_without_losing_adapter_settings(self):
        previous = {
            **self.saved,
            "adapter": {"extra": True},
            "binding": uuid4().hex,
            "identity": "google:" + uuid4().hex,
        }
        updated = account_options(
            previous, {"features": ["mail"], "read_users": []}, self.users
        )
        self.assertEqual(updated["adapter"], previous["adapter"])
        self.assertEqual(previous["read_users"], [self.reader])
        settings = Settings.from_options({"accounts": {"blue": updated}})
        self.assertFalse(settings.can_read("blue", self.reader, "mail"))
        self.assertFalse(settings.can_propose("blue", self.proposer, "mail"))
        self.assertIsNone(settings.accounts["blue"].default_calendar)
        self.assertIsNone(settings.accounts["blue"].default_task_list)
        self.assertEqual(
            settings.accounts["blue"].connection,
            ("google", previous["binding"], previous["identity"]),
        )

    def test_bad_default_or_removed_user_cannot_be_saved(self):
        with self.assertRaisesRegex(Problem, "invalid_calendar"):
            account_options(self.saved, {"default_calendar": "unlisted"}, self.users)
        with self.assertRaisesRegex(Problem, "unknown_user"):
            account_options(self.saved, self.form, {self.reader: "Reader"})

    def test_unknown_provider_and_empty_calendar_list_deny_access(self):
        profiles = {
            "blue": {**self.saved, "calendars": []},
            "green": {**self.saved, "provider": "unknown"},
        }
        settings = Settings.from_options({"accounts": profiles})
        self.assertFalse(settings.can_read("green", self.reader, "mail"))
        self.assertFalse(
            settings.can_read("blue", self.reader, "calendars", calendar="team")
        )
        self.assertIsNone(settings.accounts["blue"].default_calendar)


class TelegramTest(unittest.TestCase):
    def test_only_private_chats_and_complete_references(self):
        sample = (uuid4().int >> 80) + 1
        reference = uuid4().hex

        def allowed(label, **data):
            return SimpleNamespace(
                subentry_type="allowed_chat_ids", title=label, data=data
            )

        chats = {
            reference: allowed("Private", chat_id=sample),
            uuid4().hex: allowed("Group", chat_id=-sample),
            uuid4().hex: allowed("Missing"),
            uuid4().hex: allowed("Invalid", chat_id=True),
            uuid4().hex: allowed("String", chat_id=str(sample)),
            uuid4().hex: SimpleNamespace(
                subentry_type="other", title="Other", data={"chat_id": sample}
            ),
        }
        self.assertEqual(private_chats(chats), {reference: "Private"})
        binding = {"bot_entry_id": uuid4().hex, "owner_id": uuid4().hex}
        self.assertIsNone(Settings.from_options({"telegram": binding}).telegram)
        binding["chat_subentry_id"] = reference
        self.assertIsNone(Settings.from_options({"telegram": binding}).telegram)
        binding["chat_id"] = sample
        self.assertIsNone(Settings.from_options({"telegram": binding}).telegram)
        binding["nonce"] = uuid4().hex
        for value in (None, True, -sample, 0, str(sample)):
            invalid = {**binding, "chat_id": value}
            self.assertIsNone(Settings.from_options({"telegram": invalid}).telegram)
        settings = Settings.from_options({"telegram": binding})
        self.assertEqual(settings.telegram.chat_id, sample)
        self.assertEqual(settings.telegram.nonce, binding["nonce"])
        self.assertEqual(settings.telegram.chat_subentry_id, reference)
        self.assertFalse(settings.can_read("blue", binding["owner_id"], "mail"))
