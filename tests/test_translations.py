"""Offline checks for HA's forms and Secretary's independent output language."""

import json
import unittest
from pathlib import Path
from string import Formatter
from unittest.mock import patch

from custom_components.secretary.approvals import BUILTIN_ACTIONS
from custom_components.secretary.messages import ENGLISH, LANGUAGES, RUSSIAN
from custom_components.secretary.providers import OPERATIONS, VERIFY
from custom_components.secretary.settings import FEATURES, PROVIDERS, Settings
from custom_components.secretary.telegram_ui import Menu

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "secretary"


def placeholders(tree):
    if isinstance(tree, dict):
        return {key: placeholders(value) for key, value in tree.items()}
    if not tree.strip():
        raise AssertionError("Empty translation")
    return sorted(field for _, field, _, _ in Formatter().parse(tree) if field)


class TranslationTest(unittest.TestCase):
    def test_forms_have_matching_keys_placeholders_and_selectors(self):
        source = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
        translations = COMPONENT / "translations"
        en = json.loads((translations / "en.json").read_text(encoding="utf-8"))
        ru = json.loads((translations / "ru.json").read_text(encoding="utf-8"))
        self.assertEqual(source, en)
        self.assertEqual(
            (COMPONENT / "strings.json").read_bytes(), (translations / "en.json").read_bytes()
        )
        self.assertEqual(placeholders(en), placeholders(ru))
        for forms in (en, ru):
            config = forms["config"]
            steps = forms["options"]["step"]
            self.assertIn("login:email", config["step"]["yandex_app"]["description"])
            self.assertIn("login:email", steps["status"]["description"])
            for provider in PROVIDERS:
                register = config["step"][provider + "_app"]
                self.assertIn("]({guide})", register["description"])
                self.assertIn("]({guide})", config["step"][provider]["description"])
                self.assertEqual(set(register["data"]), {"client_id", "client_secret"})
                self.assertIn("invalid_client_id_" + provider, config["error"])
            # Nested in the list item, or HA's markdown restarts the numbering.
            self.assertIn(
                "\n   ```\n   {scopes}\n   ```\n", config["step"]["yandex_app"]["description"]
            )
            self.assertIn("```\n{scopes}\n```", config["step"]["yandex"]["description"])
            google = config["step"]["google_app"]["description"]
            self.assertIn("\n   ```\n   {redirect}\n   ```\n", google)
            self.assertIn("Publish app", google)
            # HA shows form errors as plain text.
            for form in ("config", "options"):
                self.assertNotRegex(" ".join(forms[form].get("error", {}).values()), r"\]\(|\*\*|`")
            operations = forms["selector"]["operation"]["options"]
            for error, required in (
                ("mail_requires_read", "mail_read"),
                ("tasks_requires_read", "tasks_read"),
                ("contacts_requires_read", "contacts_read"),
                ("calendar_requires_read", "calendar_write"),
                ("calendar_requires_read", "calendar_list"),
                ("calendar_requires_read", "calendar_read"),
            ):
                self.assertIn(operations[required], config["error"][error])
            self.assertNotIn("contacts_requires_calendar", config["error"])
            self.assertNotIn(operations["free_busy"], config["error"]["calendar_requires_read"])
            for step in ("wizard_calendars", "wizard_access"):
                self.assertEqual(
                    placeholders(config["step"][step]["description"]), ["account", "note"]
                )
            messages = ENGLISH if forms is en else RUSSIAN
            self.assertIn(operations["calendar_list"], messages["setup_reconfigure_calendars"])
            self.assertIn("`contacts`", messages["setup_contacts_calendar"])
            self.assertIn("OAuth", messages["setup_contacts_calendar"])
            save = steps["init"]["menu_options"]["save_and_close"]
            self.assertIn(save, forms["options"]["error"]["save_bot_first"])
            self.assertEqual(
                placeholders(steps["account_menu"]["description"]), ["account", "note"]
            )
            for step in (
                "account", "select_calendars", "publish_calendars", "language", "manage_account",
            ):
                self.assertIn("←", steps[step]["data"]["back"])
            for step in ("status", "telegram_remove_owner", "telegram_remove_bot"):
                notice = steps[step]["description"]
                self.assertIn("telegram-approvals.md#recovery-and-retention", notice)
                self.assertIn("unresolved attempts" if forms is en else "неизвестным результатом", notice)
            for step, page in steps.items():
                if "menu_options" in page:
                    self.assertTrue(set(page["menu_options"]).issubset(steps), step)
                    if step != "init":
                        self.assertIn("←", page["menu_options"]["back"])
            for key in ("init", "telegram_menu"):
                self.assertEqual(placeholders(steps[key]["description"]), ["summary"])
            for key, terms in (
                ("google", ("google:", "redirect/oauth", "7", "Testing", "Gmail")),
                ("yandex", ("IMAP", "app-passwords", "SSO", "API")),
                ("telegram", ("@BotFather", "/start", "/secretary")),
                ("assist", ("Assist", "HA")),
            ):
                for term in terms:
                    self.assertIn(term, steps["guide_" + key]["description"])
        self.assertIn("Configure", en["options"]["abort"]["options_changed"])
        self.assertIn("Настроить", ru["options"]["abort"]["options_changed"])
        for name, values in (
            ("operation", OPERATIONS),
            ("language", LANGUAGES),
            ("feature", FEATURES),
            ("provider", PROVIDERS),
            ("pairing_method", ("pair", "manual")),
        ):
            self.assertCountEqual(en["selector"][name]["options"], values)
        account = en["options"]["step"]["account"]
        grants = {
            *(f"read_{feature}" for feature in FEATURES),
            *(f"propose_{feature}" for feature in BUILTIN_ACTIONS),
            "text_mail",
        }
        self.assertEqual(set(en["config"]["step"]["wizard_access"]["data"]), grants)
        self.assertEqual(set(account["data"]), {"features", "owner_id", "hint", "back"})
        for feature in FEATURES:
            section = account["sections"][f"access_{feature}"]
            self.assertEqual(
                set(section["data"]), {key for key in grants if key.endswith("_" + feature)}
            )
            self.assertEqual(section["data"].keys(), section["data_description"].keys())
        self.assertEqual(
            set(account["sections"]["advanced"]["data"]),
            {"calendars", "default_calendar", "default_task_list", "local_tasks", "task_reader"},
        )

    def test_qr_and_clickable_fallback_are_public_and_constant(self):
        for lang in ("en", "ru"):
            path = COMPONENT / "translations" / f"{lang}.json"
            forms = json.loads(path.read_text(encoding="utf-8"))["config"]["step"]
            device = forms["device"]["description"]
            self.assertIn(f"]({VERIFY})", device)
            self.assertIn("](/api/secretary/device.png)", device)
            self.assertCountEqual(placeholders(device), ["code", "interval"])
        image = (COMPONENT / "qr.py").read_text(encoding="utf-8")
        self.assertIn("segno.make_qr(VERIFY)", image)

    def test_follow_system_or_override_for_every_output(self):
        self.assertEqual(ENGLISH.keys(), RUSSIAN.keys())
        for key in ("setup_save_calendars", "setup_save_bot"):
            self.assertIn("Save & close", ENGLISH[key])
            self.assertIn("Сохранить и закрыть", RUSSIAN[key])
        follow = Settings.from_options({})
        russian = Settings.from_options({"language": "ru"})
        english = Settings.from_options({"language": "en"})
        for key, text in ENGLISH.items():
            with self.subTest(key=key):
                self.assertTrue(RUSSIAN[key].strip())
                self.assertEqual(follow.message(key, "ru-RU"), RUSSIAN[key])
                self.assertEqual(follow.message(key, "de"), text)
                self.assertEqual(english.message(key, "ru"), text)
                self.assertEqual(russian.message(key, "en"), RUSSIAN[key])

    def test_telegram_labels_are_distinct_from_account_errors(self):
        settings = Settings.from_options({})
        for language, unavailable, expired in (
            ("en", "Unavailable. Check access and the account connection.", "Expired"),
            (
                "ru",
                "Недоступно. Проверьте права доступа и подключение аккаунта.",
                "Срок истёк",
            ),
        ):
            menu = Menu(settings, language)
            for key, label in (("unavailable", unavailable), ("expired", expired)):
                with self.subTest(language=language, key=key):
                    self.assertEqual(menu.label(key), label)
                    self.assertNotEqual(settings.message(key, language), label)

    def test_telegram_sections_keep_their_own_labels(self):
        settings = Settings.from_options({})
        for language, agenda, combined, pending in (
            ("en", "Agenda", "Combined agenda", "Pending requests"),
            ("ru", "Расписание", "Общее расписание", "Ожидают решения"),
        ):
            with self.subTest(language=language):
                menu = Menu(settings, language)
                self.assertEqual(menu.label("agenda"), agenda)
                self.assertEqual(settings.message("agenda", language), combined)
                self.assertEqual(menu.label("pending"), pending)
                self.assertNotEqual(settings.message("pending", language), pending)

    def test_watch_answers_and_schedule_words_cover_both_languages(self):
        keys = (
            "watch_message_limit", "watch_no_wishes", "watch_last_check",
            "watch_outcome_report_sent", "watch_outcome_report_queued",
            "watch_outcome_nothing_new", "watch_outcome_nothing_to_report",
            "watch_outcome_message_limit", "watch_outcome_failed",
            "watch_checking", "watch_check_running", "watch_check_nothing_new",
            "watch_check_nothing_to_report", "watch_check_call_limit",
            "watch_check_message_limit", "watch_check_failed", "watch_check_failed_next",
            "watch_check_report_queued", "watch_feedback_busy", "watch_answer_failed",
            "watch_saved", "watch_not_saved", "watch_reminder_set",
            "schedule_minutes_one", "schedule_minutes_few",
            "schedule_minutes_many", "schedule_hour", "schedule_hours_one",
            "schedule_hours_few", "schedule_hours_many", "schedule_day",
            "schedule_days_one", "schedule_days_few", "schedule_days_many",
            "schedule_daily", "schedule_weekdays", "schedule_weekday_list",
            "schedule_and", "weekdays_plural",
        )
        for key in keys:
            with self.subTest(key=key):
                self.assertIn(key, ENGLISH)
                self.assertIn(key, RUSSIAN)
                self.assertTrue(ENGLISH[key].strip())
                self.assertTrue(RUSSIAN[key].strip())
                self.assertNotIn("—", ENGLISH[key])
                self.assertNotIn("—", RUSSIAN[key])
                self.assertEqual(
                    sorted(field for _, field, _, _ in Formatter().parse(ENGLISH[key]) if field),
                    sorted(field for _, field, _, _ in Formatter().parse(RUSSIAN[key]) if field),
                )

    def test_missing_translation_and_unknown_preference_use_english(self):
        russian = Settings.from_options({"language": "ru"})
        with patch.dict(RUSSIAN):
            del RUSSIAN["welcome"]
            self.assertEqual(russian.message("welcome", "ru"), ENGLISH["welcome"])
        unknown = Settings.from_options({"language": "unknown"})
        self.assertEqual(unknown.message("welcome", "ru"), ENGLISH["welcome"])
