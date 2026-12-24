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

    def test_assist_reference_distinguishes_paused_next_runs(self):
        assist = (ROOT / "docs" / "assist.md").read_text(encoding="utf-8")
        watch = assist.split("## secretary__watch", 1)[1].split("## Daily briefing in scripts", 1)[0]
        self.assertRegex(watch, r"paused recurring task[^.]*`null` `next_run`")
        self.assertRegex(watch, r"paused one-time task[^.]*UTC `next_run`[^.]*resuming")
