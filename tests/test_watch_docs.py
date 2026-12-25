"""Check that the Watch setup and Assist reference describe their user contracts."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WatchDocumentation(unittest.TestCase):
    def test_readme_watch_setup_discloses_model_cost_and_data(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        setup = readme.split("## Set up Secretary", 1)[1].split("## Talk to Secretary", 1)[0].lower()
        for disclosure in (
            "charge", "silent or failed", "mail headers", "permitted text previews",
            "today's and tomorrow's agenda", "due tasks", "wishes", "recent reports",
        ):
            with self.subTest(disclosure=disclosure):
                self.assertIn(disclosure, setup)

    def test_watch_guide_describes_answers_cards_and_schedule_words(self):
        watch = (ROOT / "docs" / "watch.md").read_text(encoding="utf-8")
        self.assertNotIn("—", watch)
        for phrase in (
            "answers at once with a short toast",
            "nothing new since the last check",
            "new items that are not worth a message",
            "not saved as reports",
            "do not count toward the daily message limit",
            "Scheduled checks and follow-ups stay silent",
            "remembers the press and sends one answer",
            "last built-in account check",
            "no wishes are set",
            "call or message limit is reached",
            "every 30 minutes",
            "on weekdays at 9:00",
            "Other cron expressions stay as written",
            "loses its buttons and shows",
            "**This evening** is offered only before 18:00",
            "I could not answer",
            "model answer is empty",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, watch)

    def test_watch_guide_describes_files_and_where_they_go(self):
        watch = (ROOT / "docs" / "watch.md").read_text(encoding="utf-8")
        section = watch.split("### Photos and documents", 1)[1].split("\n## ", 1)[0]
        for phrase in (
            "must support attachments", "`docx`, `xlsx`, `pptx`", "An album counts as one request", "20 MB",
            "read-only tools", "goes from Telegram to the AI provider", "keeps no copy",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, section)

    def test_assist_reference_distinguishes_paused_next_runs(self):
        assist = (ROOT / "docs" / "assist.md").read_text(encoding="utf-8")
        watch = assist.split("## secretary__watch", 1)[1].split("## Daily briefing in scripts", 1)[0]
        self.assertRegex(watch, r"paused recurring task[^.]*`null` `next_run`")
        self.assertRegex(watch, r"paused one-time task[^.]*UTC `next_run`[^.]*resuming")
