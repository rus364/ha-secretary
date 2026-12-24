"""Offline tests for guided setup and draft transformations."""

from copy import deepcopy
import unittest
from uuid import uuid4

from custom_components.secretary.flow_helpers import (
    apply_telegram_bot,
    apply_telegram_owner,
    apply_wizard_account,
    default_owner_grants,
    derive_features,
    display_text,
    format_status_summary,
    format_telegram_summary,
    granted_operations,
    parse_chat_id,
    parse_manual_calendars,
    provider_operations,
    remove_telegram_owner,
    telegram_token_pending_save,
    validate_new_publications,
    validate_nickname,
    validate_operations,
)
from custom_components.secretary.planner import Problem
from custom_components.secretary.providers import GOOGLE, OPERATIONS
from custom_components.secretary.settings import FEATURES, Settings, TelegramBotConfig


class GrantedOperationsTests(unittest.TestCase):
    def test_google_full_and_partial_consent(self):
        read = f"openid {GOOGLE}calendar.events.readonly"
        data = {
            "provider": "google",
            "operations": ["calendar_list", "calendar_read"],
            "token": {"scope": f"{read} {GOOGLE}calendar.calendarlist.readonly"},
        }
        self.assertEqual(granted_operations(data), {"calendar_list", "calendar_read"})
        data["token"]["scope"] = read
        self.assertEqual(granted_operations(data), {"calendar_read"})

    def test_google_event_write_scope_includes_only_requested_operations(self):
        data = {
            "provider": "google",
            "operations": ["calendar_list", "calendar_read", "calendar_write"],
            "token": {"scope": f"openid {GOOGLE}calendar.events"},
        }
        self.assertEqual(granted_operations(data), {"calendar_read", "calendar_write"})
        data["operations"] = ["calendar_read"]
        self.assertEqual(granted_operations(data), {"calendar_read"})

    def test_yandex_contacts_and_availability_grant_no_event_access(self):
        data = {
            "provider": "yandex",
            "operations": ["contacts_read"],
            "token": {"scope": "login:info login:email"},
        }
        self.assertEqual(granted_operations(data), set())
        data["operations"] = ["free_busy"]
        data["token"]["scope"] = "login:info calendar:free_busy.read"
        self.assertEqual(granted_operations(data), {"free_busy"})

    def test_only_new_publications_require_current_calendar_read(self):
        initial = {"accounts": {"blue": {
            "provider": "google", "binding": uuid4().hex, "identity": "google:" + uuid4().hex,
            "features": ["calendars"], "calendars": ["team", "other"], "published": ["team"],
        }}}
        draft = deepcopy(initial)
        profile = draft["accounts"]["blue"]
        profile["published"].append("other")
        listing = f"openid {GOOGLE}calendar.calendarlist.readonly"
        data = {
            "provider": "google",
            "operations": ["calendar_list", "calendar_read"],
            "token": {"scope": f"{listing} {GOOGLE}calendar.events.readonly"},
        }
        validate_new_publications(initial, draft, {"blue": data})

        data["token"]["scope"] = listing
        for connected in ({"blue": data}, {}):
            with self.subTest(connected=bool(connected)):
                with self.assertRaisesRegex(Problem, "^options_changed$"):
                    validate_new_publications(initial, draft, connected)

        for retained in (["team"], []):
            with self.subTest(retained=retained):
                profile["published"] = retained
                validate_new_publications(initial, draft, {"blue": data})

    def test_missing_or_malformed_entry_grants_nothing(self):
        data = {"provider": "google", "operations": ["calendar_read"]}
        token = {"scope": f"openid {GOOGLE}calendar.events.readonly"}
        for entry in (
            None, data, {**data, "token": None}, {**data, "token": "invalid"},
            {**data, "token": {}}, {**data, "token": {"scope": None}},
            {**data, "token": {"scope": [token["scope"]]}},
            {**data, "token": token, "provider": "unknown"},
            {**data, "token": token, "operations": "calendar_read"},
        ):
            with self.subTest(entry=entry):
                self.assertEqual(granted_operations(entry), set())


class WizardTests(unittest.TestCase):
    def setUp(self):
        self.owner = uuid4().hex
        self.kiosk = uuid4().hex
        self.fields = {
            "name": "Personal", "provider": "google",
            "binding": uuid4().hex, "identity": "google:" + uuid4().hex,
            "features": ["calendars", "mail", "tasks"], "local_tasks": True,
            "owner_id": self.owner, "hint": "  Home  ", "calendars": ["team", "team"],
            "users": {self.owner: "Alex", self.kiosk: "Kiosk"},
            "feature_read": {
                "mail": [self.owner], "tasks": [self.kiosk], "calendars": [self.kiosk]
            },
            "feature_propose": {"mail": [self.owner]},
        }

    def test_operations_and_features_use_canonical_order(self):
        self.assertEqual(provider_operations("google"), tuple(OPERATIONS))
        self.assertEqual(provider_operations("yandex"), (
            "calendar_list", "calendar_read", "free_busy", "calendar_write",
            "contacts_read", "contacts_write", "mail_read", "mail_send",
        ))
        selected = ["mail_read", "contacts_read", "mail_send", "calendar_list"]
        self.assertEqual(
            derive_features("yandex", iter(selected), local_tasks=True), list(FEATURES)
        )
        self.assertEqual(derive_features("yandex", [], local_tasks=True), ["tasks"])
        self.assertEqual(derive_features("google", []), [])
        self.assertEqual(derive_features("google", ["tasks_read", "tasks_write"]), ["tasks"])
        for provider, op in (("other", "mail_read"), ("yandex", "tasks_read"),
                             ("yandex", "directory_read"), ("google", "unknown")):
            with self.assertRaisesRegex(Problem, "unsupported"):
                derive_features(provider, [op])

    def test_operation_prerequisites_are_explicit_and_ordered(self):
        selected = ["contacts_read", "free_busy", "calendar_write", "tasks_write", "mail_send"]
        for error, prerequisite in (
            ("mail_requires_read", "mail_read"),
            ("tasks_requires_read", "tasks_read"),
            ("calendar_requires_read", "calendar_read"),
            ("calendar_requires_read", "calendar_list"),
        ):
            with self.subTest(prerequisite=prerequisite), self.assertRaisesRegex(Problem, error):
                validate_operations("google", selected, local_tasks=True)
            self.assertNotIn(prerequisite, selected)
            selected.append(prerequisite)
        validate_operations("google", iter(selected))

    def test_writes_require_their_read_operations(self):
        for operation, error in (
            ("mail_send", "mail_requires_read"), ("tasks_write", "tasks_requires_read"),
        ):
            with self.subTest(operation=operation), self.assertRaisesRegex(Problem, error):
                validate_operations("google", [operation])
        for provider in ("google", "yandex"):
            for selected in (
                ["calendar_write"],
                ["calendar_write", "calendar_read"],
                ["calendar_write", "calendar_list"],
            ):
                with self.subTest(provider=provider, selected=selected):
                    with self.assertRaisesRegex(Problem, "calendar_requires_read"):
                        validate_operations(provider, selected)
            validate_operations(provider, ["calendar_write", "calendar_read", "calendar_list"])

    def test_availability_and_contacts_need_no_other_operations(self):
        for provider in ("google", "yandex"):
            for operation in ("free_busy", "contacts_read"):
                with self.subTest(provider=provider, operation=operation):
                    validate_operations(provider, [operation])
        validate_operations("google", ["directory_read"])

    def test_manual_calendar_ids_keep_first_occurrence_and_ignore_blank_lines(self):
        self.assertEqual(
            parse_manual_calendars(" team \r\n\n work list\t\nteam\n\t\nWork List "),
            ["team", "work list", "Work List"],
        )
        for raw in ("", "\t\r\n ", None, ["team"]):
            self.assertEqual(parse_manual_calendars(raw), [])

    def test_operations_must_be_supported_even_with_local_tasks(self):
        with self.assertRaisesRegex(Problem, "select_operations"):
            validate_operations("google", [])
        validate_operations("yandex", [], local_tasks=True)
        for provider, selected in (
            ("other", []), ("google", ["unknown"]), ("yandex", ["tasks_write"]),
            ("yandex", ["directory_read", "mail_send"]),
        ):
            with self.subTest(provider=provider, selected=selected), self.assertRaisesRegex(
                Problem, "unsupported"
            ):
                validate_operations(provider, selected, local_tasks=True)

    def test_suggest_only_the_owner_and_supported_actions(self):
        read, propose = default_owner_grants(iter(FEATURES), self.owner)
        self.assertEqual(read, {key: [self.owner] for key in FEATURES})
        self.assertEqual(propose, {
            key: [self.owner] for key in ("calendars", "mail", "tasks")
        })
        for missing in (None, ""):
            self.assertEqual(default_owner_grants(FEATURES, missing), ({}, {}))

    def test_validation_before_installing_a_profile(self):
        initial = {"accounts": {"Home\u00a0Office": {"provider": "yandex"}}}
        validate_nickname(initial, "Personal")
        for error, change in (
            ("invalid_name", {"name": "x\ny"}),
            ("duplicate_account", {"name": "Home Office"}),
            ("unsupported", {"provider": "other"}),
            ("invalid_calendar", {"calendars": ["team\nother"]}),
            ("invalid_hint", {"hint": "x" * 129}),
            ("invalid_hint", {"hint": "a\nb"}),
            ("unknown_user", {"owner_id": uuid4().hex}),
            ("unknown_user", {"feature_read": {"mail": [uuid4().hex]}}),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(Problem, error):
                apply_wizard_account(initial, **{**self.fields, **change})
        self.assertEqual(len(initial["accounts"]), 1)

    def test_connection_and_grants_arrive_together(self):
        initial = {"language": "ru", "accounts": {"other": {"provider": "yandex"}}}
        snapshot = deepcopy(initial)
        result = apply_wizard_account(initial, **self.fields)
        self.assertEqual(initial, snapshot)
        self.assertEqual(result["language"], "ru")
        self.assertEqual(result["accounts"]["other"], initial["accounts"]["other"])
        settings = Settings.from_options(result)
        profile = settings.accounts["Personal"]
        self.assertEqual(profile.connection, (
            "google", self.fields["binding"], self.fields["identity"]
        ))
        self.assertEqual(profile.hint, "Home")
        self.assertEqual(profile.calendars, ("team",))
        self.assertTrue(profile.local_tasks)
        self.assertTrue(settings.can_read("Personal", self.kiosk, "calendars", calendar="team"))
        self.assertFalse(settings.can_read("Personal", self.kiosk, "mail"))
        self.assertTrue(settings.can_propose("Personal", self.owner, "mail"))
        self.assertTrue(profile.owner_nonce)
        with self.assertRaisesRegex(Problem, "duplicate_account"):
            apply_wizard_account(result, **self.fields)

    def test_reconnect_preserves_owner_nonce_but_drops_old_publication(self):
        old = {
            "provider": "google", "owner_id": self.owner, "owner_nonce": uuid4().hex,
            "published": ["team"], "default_calendar": "team",
            "default_task_list": "queue", "task_reader": self.kiosk,
            "feature_read": {"mail": [self.kiosk]},
        }
        for owner in (self.owner, self.kiosk):
            updated = apply_wizard_account(
                {"accounts": {"Personal": old}}, existing_profile=old,
                **{**self.fields, "owner_id": owner},
            )
            profile = Settings.from_options(updated).accounts["Personal"]
            self.assertEqual(profile.owner_nonce == old["owner_nonce"], owner == self.owner)
            self.assertTrue(profile.owner_nonce)
            self.assertFalse(profile.published)
            self.assertIsNone(profile.task_reader)
            self.assertEqual(profile.default_calendar, "team")
            self.assertEqual(profile.default_task_list, "queue")
            self.assertEqual(profile.readers("mail"), (self.owner,))
        self.assertIn("published", old)


class TelegramDraftTests(unittest.TestCase):
    def setUp(self):
        self.bot = TelegramBotConfig(uuid4().hex, uuid4().int, "test_bot")
        self.owner, self.other = uuid4().hex, uuid4().hex
        self.chat = (uuid4().int >> 80) + 1
        self.draft = apply_telegram_bot({"language": "follow"}, self.bot)
        self.paired = apply_telegram_owner(self.draft, self.owner, self.chat, "Private")

    def test_chat_id_requires_positive_ascii_digits(self):
        for value in (self.chat, str(self.chat), "0" + str(self.chat)):
            self.assertEqual(parse_chat_id(value), self.chat)
        for value in (
            None, False, True, 0, -1, 1.0, "", "0", " 1", "1 ", "+1", "-1",
            "1.0", "１２", "١", "1\n2", "1_2",
        ):
            with self.subTest(value=value), self.assertRaisesRegex(Problem, "invalid_chat_id"):
                parse_chat_id(value)

    def test_bot_replacement_and_removal(self):
        snapshot = deepcopy(self.paired)
        replacement = TelegramBotConfig(uuid4().hex, self.bot.bot_id, "renamed_bot")
        updated = apply_telegram_bot(self.paired, replacement)
        self.assertEqual(Settings.from_options(updated).telegram_bot, replacement)
        self.assertEqual(updated["telegram_channels"], self.paired["telegram_channels"])
        other = TelegramBotConfig(uuid4().hex, uuid4().int, "other_bot")
        self.assertNotIn("telegram_channels", apply_telegram_bot(self.paired, other))
        for previous in (None, {"bot_id": self.bot.bot_id}):
            bad = {**self.paired, "telegram_bot": previous}
            self.assertNotIn("telegram_channels", apply_telegram_bot(bad, replacement))
        self.assertEqual(apply_telegram_bot(self.paired, None), {"language": "follow"})
        self.assertEqual(self.paired, snapshot)

    def test_only_a_new_token_for_the_saved_bot_requires_saving_before_pairing(self):
        renamed = TelegramBotConfig(self.bot.token, self.bot.bot_id, "renamed_bot")
        replaced = TelegramBotConfig(uuid4().hex, self.bot.bot_id, self.bot.username)
        other = TelegramBotConfig(uuid4().hex, uuid4().int, "other_bot")
        self.assertFalse(telegram_token_pending_save({}, self.draft))
        for bot in (self.bot, renamed, other, None):
            draft = apply_telegram_bot(self.paired, bot)
            self.assertFalse(telegram_token_pending_save(self.paired, draft))
        updated = apply_telegram_bot(self.paired, replaced)
        self.assertTrue(telegram_token_pending_save(self.paired, updated))
        settings = Settings.from_options(updated)
        for language in ("en", "ru"):
            reminder = settings.message("setup_save_bot", language)
            self.assertNotIn(reminder, format_telegram_summary(settings, {}, language))
            summary = format_telegram_summary(settings, {}, language, token_pending_save=True)
            self.assertIn(reminder, summary)
            self.assertIn("@" + self.bot.username, summary)
            self.assertNotIn(replaced.token, summary)

    def test_owner_is_unique_and_unchanged_chat_keeps_nonce(self):
        self.assertNotIn("telegram_channels", self.draft)
        with self.assertRaisesRegex(Problem, "no_bot"):
            apply_telegram_owner({}, self.owner, self.chat)
        with self.assertRaisesRegex(Problem, "duplicate_chat"):
            apply_telegram_owner(self.paired, self.other, self.chat)
        first = self.paired["telegram_channels"][self.owner]
        renamed = apply_telegram_owner(self.paired, self.owner, self.chat, "Renamed")
        self.assertEqual(renamed["telegram_channels"][self.owner]["nonce"], first["nonce"])
        moved = apply_telegram_owner(self.paired, self.owner, self.chat + 1)
        self.assertNotEqual(moved["telegram_channels"][self.owner]["nonce"], first["nonce"])
        both = apply_telegram_owner(self.paired, self.other, self.chat + 1)
        self.assertEqual(remove_telegram_owner(both, self.other), self.paired)
        self.assertEqual(len(both["telegram_channels"]), 2)
        with self.assertRaisesRegex(Problem, "options_changed"):
            remove_telegram_owner(self.paired, self.other)

    def test_localized_summaries_show_public_identity_only(self):
        users = {self.owner: "Alex"}
        accounts = {"Blue": {
            "provider": "google", "owner_id": self.owner, "hint": "Personal",
            "features": ["contacts", "mail"],
        }}
        settings = Settings.from_options({**self.paired, "accounts": accounts})
        for language, dirty, connected, feature, owner, add, missing in (
            ("en", "Unsaved changes", "connected", "Contacts", "Approval owners",
             "Add service", "not configured"),
            ("ru-RU", "несохранённые", "подключён", "Контакты", "Владельцы",
             "Добавить службу", "не настроен"),
        ):
            summary = format_status_summary(
                settings, users, language, dirty=True, connected={"Blue": True}
            )
            telegram = format_telegram_summary(settings, users, language)
            for item in ("Blue", "Google", "Personal", feature, connected, dirty):
                self.assertIn(item, summary)
            for item in ("@test_bot", owner, "Alex", "Private", str(self.chat)):
                self.assertIn(item, telegram)
            self.assertIn(telegram, summary)
            self.assertNotIn(self.bot.token, summary)
            self.assertNotIn(settings.telegram_channels[self.owner].nonce, summary)
            empty = format_status_summary(Settings.from_options({}), {}, language)
            self.assertNotIn(dirty, empty)
            self.assertIn(add, empty)
            self.assertIn(missing, empty)
        override = Settings.from_options({**self.draft, "language": "ru"})
        self.assertIn("привяжите", format_telegram_summary(override, {}, "en"))
        self.assertNotIn(self.bot.token, format_status_summary(override, {}, "en"))
        self.assertNotIn("\n", display_text("A\nB"))
