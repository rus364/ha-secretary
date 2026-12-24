"""Offline checks with synthetic HA entry, user and Telegram references."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from custom_components.secretary import async_setup_entry, async_unload_entry
from custom_components.secretary.planner import Problem
from custom_components.secretary.settings import (
    Settings,
    WatchConfig,
    account_options,
    TelegramBotConfig,
)

if __package__:
    from .test_watch import paired_options
else:
    from test_watch import paired_options


class WatchSettingsTest(unittest.TestCase):
    def test_defaults_are_off_and_invalid_rows_are_dropped(self):
        options = paired_options("valid", "hours", "limit", "entity", "managers", "flag")
        options["watch"] = {
            "valid": {}, "hours": {"first_hour": 22, "last_hour": 8},
            "limit": {"calls": 0}, "entity": {"entity_id": "conversation.demo"},
            "managers": {"managers": ["demo", 42]}, "flag": {"enabled": 1},
            "unpaired": {"enabled": True},
        }
        settings = Settings.from_options(options)
        self.assertEqual(settings.watch, {"valid": WatchConfig()})
        self.assertFalse(settings.watch_enabled())
        self.assertIsNone(settings.watch_owner_for("valid"))
        self.assertEqual(settings.watch_owner_for("valid", enabled_only=False), "valid")

    def test_owner_priority_and_disputed_managers(self):
        options = paired_options("first", "second", "third")
        options["watch"] = {
            "first": {"enabled": True, "managers": ["shared", "third", "voice"]},
            "second": {"enabled": False, "managers": ["shared"]},
            "third": {"enabled": False},
        }
        settings = Settings.from_options(options)
        self.assertTrue(settings.watch_enabled())
        self.assertEqual(settings.watch_owner_for("voice"), "first")
        for access in (True, False):
            self.assertIsNone(settings.watch_owner_for("shared", enabled_only=access))
        self.assertEqual(settings.watch_owner_for("third", enabled_only=False), "third")
        self.assertIsNone(settings.watch_owner_for("third"))


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_empty_setup_reload_and_recreate_from_saved_options(self):
        self.enterContext(patch(
            "custom_components.secretary.telegram._store",
            side_effect=ModuleNotFoundError(name="homeassistant.helpers.storage"),
        ))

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
        self.assertIsNone(entry.runtime_data.telegram_bot)
        self.assertEqual(entry.runtime_data.telegram_channels, {})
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
            "feature_read": {key: [self.reader] for key in ("calendars", "mail", "tasks")},
            "feature_propose": {key: [self.proposer] for key in ("calendars", "mail")},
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
        self.assertEqual(published(feature_read={}, feature_propose={}), ("team",))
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
                data = {
                    **self.saved,
                    "feature_read": {"mail": grant, "tasks": [self.reader]},
                    "feature_propose": {"mail": grant},
                }
                settings = Settings.from_options({"accounts": {"blue": data}})
                self.assertFalse(settings.can_read("blue", self.reader, "mail"))
                self.assertFalse(settings.can_propose("blue", self.reader, "mail"))
                self.assertTrue(settings.can_read("blue", self.reader, "tasks"))

    def test_message_text_grant_requires_a_mail_reader_and_is_cleared_when_omitted(self):
        self.assertEqual(self.saved["mail_text"], [])
        form = {**self.form, "mail_text": [self.reader, self.proposer]}
        saved = account_options(self.saved, form, self.users)
        settings = Settings.from_options({"accounts": {"blue": saved}})
        self.assertEqual(saved["mail_text"], [self.reader])
        self.assertTrue(settings.can_read_text("blue", self.reader))
        self.assertFalse(settings.can_read_text("blue", self.proposer))
        self.assertFalse(settings.can_read_text("missing", self.reader))
        for value in (None, True, self.reader, [self.reader, None], {self.reader: True}):
            profile = {**saved, "mail_text": value}
            malformed = Settings.from_options({"accounts": {"blue": profile}})
            self.assertFalse(malformed.can_read_text("blue", self.reader))
            updated = account_options(saved, {**form, "mail_text": value}, self.users)
            self.assertEqual(updated["mail_text"], [])
        self.assertEqual(account_options(saved, self.form, self.users)["mail_text"], [])

    def test_clear_grants_and_targets_without_losing_adapter_settings(self):
        previous = {
            **self.saved,
            "adapter": {"extra": True},
            "binding": uuid4().hex,
            "identity": "google:" + uuid4().hex,
        }
        updated = account_options(
            previous, {"features": ["mail"], "feature_read": {}}, self.users
        )
        self.assertEqual(updated["adapter"], previous["adapter"])
        self.assertEqual(previous["feature_read"]["mail"], [self.reader])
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

    def test_feature_grants_do_not_cross_enabled_features(self):
        shared = self.reader
        form = {
            **self.form, "features": ["calendars", "tasks", "mail", "contacts", "other"],
            "feature_read": {
                "calendars": [shared, shared], "tasks": [shared], "other": [shared],
            },
            "feature_propose": {"tasks": [self.proposer]},
            "owner_id": self.proposer, "hint": "  Shared schedule  ",
            "task_reader": shared,
        }
        data = account_options(self.saved, form, self.users)
        settings = Settings.from_options({"accounts": {"blue": data}})
        profile = settings.accounts["blue"]
        self.assertEqual(settings.owner_for("blue"), self.proposer)
        self.assertIsNone(settings.owner_for("missing"))
        self.assertEqual(profile.hint, "Shared schedule")
        self.assertEqual(profile.task_reader, shared)
        self.assertEqual(profile.readers(), (shared,))
        self.assertEqual(profile.proposers(), (self.proposer,))
        self.assertEqual(profile.readers("calendars"), (shared,))
        self.assertEqual(profile.proposers("mail"), ())
        self.assertNotIn("other", profile.feature_read)
        self.assertTrue(settings.can_read("blue", shared, "calendars", calendar="team"))
        self.assertTrue(settings.can_read("blue", shared, "tasks"))
        self.assertTrue(settings.can_propose("blue", self.proposer, "tasks"))
        for feature in ("mail", "contacts", "other"):
            self.assertFalse(settings.can_read("blue", shared, feature))
            self.assertFalse(settings.can_propose("blue", self.proposer, feature))
        self.assertFalse(settings.can_propose("blue", self.proposer, "calendars", calendar="team"))
        self.assertFalse(settings.can_read("blue", self.proposer, "tasks"))

    def test_snapshots_detect_grant_changes_even_with_the_same_users(self):
        def snapshot(feature):
            data = {**self.saved, "feature_read": {feature: [self.reader]}}
            return Settings.from_options({"accounts": {"blue": data}})

        mail = snapshot("mail")
        tasks = snapshot("tasks")
        self.assertEqual(mail, snapshot("mail"))
        self.assertEqual(mail.accounts["blue"].readers(), tasks.accounts["blue"].readers())
        self.assertNotEqual(mail, tasks)
        with self.assertRaises(TypeError):
            mail.accounts["blue"].feature_read["tasks"] = (self.reader,)

    def test_reader_requires_tasks_grant_on_save_and_load(self):
        for features, grants in (
            (["calendars", "tasks"], {"calendars": [self.reader]}),
            (["calendars"], {"tasks": [self.reader]}),
            (["tasks"], {"tasks": [self.reader, None]}),
            (["tasks"], [self.reader]),
        ):
            with self.subTest(features=features, grants=grants):
                form = {
                    "features": features, "feature_read": grants,
                    "task_reader": self.reader, "local_tasks": True,
                }
                saved = account_options(self.saved, form, self.users)
                self.assertIsNone(saved["task_reader"])
                raw = {**self.saved, **form}
                settings = Settings.from_options({"accounts": {"blue": raw}})
                self.assertIsNone(settings.accounts["blue"].task_reader)
                self.assertFalse(settings.can_read("blue", self.reader, "tasks"))

    def test_owner_nonce_tracks_each_assignment_across_edits(self):
        form = {**self.form, "owner_id": self.reader}
        first = account_options(self.saved, form, self.users)
        self.assertRegex(first["owner_nonce"], r"^[0-9a-f]{32}$")
        edited = account_options(first, {**form, "hint": "Work"}, self.users)
        self.assertEqual(edited["owner_nonce"], first["owner_nonce"])

        second = account_options(edited, {**form, "owner_id": self.proposer}, self.users)
        restored = account_options(second, form, self.users)
        self.assertEqual(len({p["owner_nonce"] for p in (first, second, restored)}), 3)
        settings = Settings.from_options({"accounts": {"blue": restored}})
        self.assertEqual(settings.accounts["blue"].owner_nonce, restored["owner_nonce"])
        cleared = account_options(restored, self.form, self.users)
        self.assertEqual(cleared["owner_nonce"], "")

    def test_invalid_assignment_nonce_is_ignored_and_replaced_on_save(self):
        form = {**self.form, "owner_id": self.reader}
        for nonce in ("", None, True, " padded "):
            with self.subTest(nonce=nonce):
                previous = {**self.saved, "owner_id": self.reader, "owner_nonce": nonce}
                settings = Settings.from_options({"accounts": {"blue": previous}})
                self.assertEqual(settings.accounts["blue"].owner_nonce, "")
                saved = account_options(previous, form, self.users)
                self.assertRegex(saved["owner_nonce"], r"^[0-9a-f]{32}$")

    def test_invalid_owners_and_hints(self):
        for owner in ("", " padded ", None, True, []):
            data = {**self.saved, "owner_id": owner, "owner_nonce": uuid4().hex}
            settings = Settings.from_options({"accounts": {"a": data}})
            self.assertIsNone(settings.owner_for("a"))
            self.assertEqual(settings.accounts["a"].owner_nonce, "")
        with self.assertRaisesRegex(Problem, "unknown_user"):
            account_options(self.saved, {"owner_id": uuid4().hex}, self.users)
        for hint in ("x" * 129, "bad\nline", True, None):
            with self.assertRaisesRegex(Problem, "invalid_hint"):
                account_options(self.saved, {"hint": hint}, self.users)
            data = {**self.saved, "hint": hint}
            settings = Settings.from_options({"accounts": {"a": data}})
            self.assertEqual(settings.accounts["a"].hint, "")
        self.assertEqual(account_options(self.saved, {"hint": "x" * 128}, {})["hint"], "x" * 128)


class TelegramTest(unittest.TestCase):
    def setUp(self):
        self.bot = {"token": uuid4().hex, "bot_id": uuid4().int, "username": "test_bot"}
        self.owner, self.other = uuid4().hex, uuid4().hex
        self.channel = {
            "owner_id": self.owner, "chat_id": (uuid4().int >> 80) + 1,
            "nonce": uuid4().hex, "label": "Private",
        }
        self.options = {
            "telegram_bot": self.bot,
            "telegram_channels": {self.owner: self.channel},
        }

    def test_bot_identity_and_redaction(self):
        settings = Settings.from_options(self.options)
        self.assertEqual(settings.telegram_bot, TelegramBotConfig(**self.bot))
        self.assertNotIn(self.bot["token"], repr(settings.telegram_bot))
        self.assertNotIn(self.bot["token"], repr(settings))
        for key, invalid in (
            ("token", ("", " a", "b c", "a\t", None, False)),
            ("bot_id", (True, 0, -1, "1", 1.0)),
            ("username", ("", " bot", "test bot", "bot@", "@bot", None)),
        ):
            for value in invalid:
                with self.subTest(field=key, value=value):
                    bot = {**self.bot, key: value}
                    invalid_settings = Settings.from_options({**self.options, "telegram_bot": bot})
                    self.assertIsNone(invalid_settings.telegram_bot)
                    self.assertIsNone(invalid_settings.telegram_for(self.owner))

    def test_owner_channels_are_independent_and_need_a_bot(self):
        channels = self.options["telegram_channels"]
        channels[self.other] = {
            "owner_id": self.other, "chat_id": self.channel["chat_id"] + 1, "nonce": uuid4().hex,
        }
        settings = Settings.from_options(json.loads(json.dumps(self.options)))
        self.assertEqual(settings.telegram_for(self.owner).chat_id, self.channel["chat_id"])
        self.assertEqual(settings.telegram_for(self.owner).label, "Private")
        self.assertEqual(settings.telegram_for(self.other).nonce, channels[self.other]["nonce"])
        self.assertEqual(settings.telegram_for(self.other).label, "")
        self.assertIsNone(settings.telegram_for(None))
        self.assertIsNone(settings.telegram_for(uuid4().hex))
        unbound = Settings.from_options({"telegram_channels": channels})
        self.assertIsNone(unbound.telegram_for(self.owner))
        channels[self.other]["chat_id"] = self.channel["chat_id"]
        self.assertEqual(Settings.from_options(self.options).telegram_channels, {})

    def test_optional_label_does_not_change_channel_identity(self):
        for label, expected in (
            ("Household approvals ", "Household approvals"),
            (" padded ", "padded"),
            (123, ""),
            ("x" * 200, ""),
            ("\x00", ""),
            ("two\nlines", ""),
            ("x" * 129, ""),
            (None, ""),
        ):
            with self.subTest(label=label):
                channels = {self.owner: {**self.channel, "label": label}}
                settings = Settings.from_options({**self.options, "telegram_channels": channels})
                binding = settings.telegram_for(self.owner)
                self.assertIsNotNone(binding)
                self.assertEqual(binding.owner_id, self.owner)
                self.assertEqual(binding.chat_id, self.channel["chat_id"])
                self.assertEqual(binding.nonce, self.channel["nonce"])
                self.assertEqual(binding.label, expected)

    def test_bad_bindings_fail_closed(self):
        for key, invalid in (
            ("owner_id", ("", " padded ", None, self.other)),
            ("chat_id", (True, -1, 0, None, "1", 1.0)),
            ("nonce", ("", " padded", False, None)),
        ):
            for value in invalid:
                with self.subTest(field=key, value=value):
                    channels = {self.owner: {**self.channel, key: value}}
                    settings = Settings.from_options({
                        **self.options, "telegram_channels": channels,
                    })
                    self.assertIsNone(settings.telegram_for(self.owner))
