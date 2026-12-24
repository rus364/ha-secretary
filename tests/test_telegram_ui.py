from dataclasses import replace
from datetime import date, datetime, timedelta
import re
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from custom_components.secretary import telegram_ui
from custom_components.secretary.approvals import Proposal, Request
from custom_components.secretary.settings import Settings
from custom_components.secretary.telegram_ui import Listing, Menu, Row, exact, plain

HOME = ZoneInfo("Europe/Paris")
TODAY = date(2026, 12, 30)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 30, 8, tzinfo=HOME).astimezone(tz)


def at(days, hour, minute=0):
    return Clock(2026, 12, 30, hour, minute, tzinfo=HOME) + timedelta(days=days)


def shown(screen):
    return screen.text.replace("\u2060", "")


class TelegramScreenTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(telegram_ui, "datetime", Clock))
        self.settings = Settings.from_options({})

    def menu(self, language="en"):
        return Menu(replace(self.settings, language=language), language, HOME)

    def page(self, section, *rows, language="en", place="", notes=()):
        screen = self.menu(language).target(
            section, "Home", None, Listing(rows, place, notes), 0, 1
        )
        self.assertTrue(screen.fits())
        return shown(screen)

    def test_mail_names_the_sender_subject_day_and_unread_messages(self):
        rows = (
            Row("Report", TODAY, sender="Ann", marked=True),
            Row("", TODAY - timedelta(days=1), sender="Shop"),
            Row("Old", date(2025, 2, 3), sender="Lee"),
        )
        self.assertEqual(self.page("mail", *rows), (
            "<b>✉️ Mail</b>\nHome\n\n"
            "<b>Today, 30 December</b>\n🔵 <b>Ann</b>\nReport\n\n"
            "<b>Yesterday, 29 December</b>\n<b>Shop</b>\nNo subject\n\n"
            "<b>Monday, 3 February 2025</b>\n<b>Lee</b>\nOld\n\n🔵 Unread"
        ))
        text = self.page("mail", *rows, language="ru")
        for value in ("<b>Сегодня, 30 декабря</b>", "<b>Вчера, 29 декабря</b>", "Без темы",
                      "<b>Понедельник, 3 февраля 2025</b>", "🔵 Не прочитано"):
            self.assertIn(value, text)
        self.assertNotIn("Unread", self.page("mail", rows[1]))
        self.assertIn("\n• Report", self.page("drafts", Row("Report", TODAY)))

    def test_agenda_groups_events_by_day_in_home_time(self):
        rows = (
            Row("Night shift", at(-1, 22), at(0, 9)),
            Row("Trip", TODAY - timedelta(days=2), TODAY + timedelta(days=2)),
            Row("Call", at(0, 12), at(0, 12, 30)),
            Row("Holiday", date(2026, 12, 31), date(2027, 1, 1)),
            Row("Train", at(1, 23), at(2, 7)),
            Row("", at(2, 10), at(2, 11)),
        )
        self.assertEqual(self.page("agenda", *rows, place="Family"), (
            "<b>📅 Agenda</b>\nHome · Family\n\n"
            "<b>Today, 30 December</b>\n• until 09:00 — Night shift\n"
            "• all day until tomorrow, 31 December — Trip\n• 12:00–12:30 — Call\n\n"
            "<b>Tomorrow, 31 December</b>\n• all day — Holiday\n"
            "• 23:00 – 1 January 2027, 07:00 — Train\n\n"
            "<b>Friday, 1 January 2027</b>\n• 10:00–11:00 — Untitled event"
        ))
        text = self.page("invitations", *rows, language="ru")
        for value in ("• до 09:00 — Night shift", "• весь день — Holiday", "Событие без названия"):
            self.assertIn(value, text)

    def test_tasks_are_grouped_by_list_with_readable_dates(self):
        text = self.page(
            "tasks",
            Row("Bread", TODAY, group="Shop · Google Tasks"),
            Row("Tax", date(2026, 12, 1), group="Shop · Google Tasks", deadline=True),
            Row("Send", date(2027, 1, 9), group="Work · Google Tasks", deadline=True),
            Row("Done", date(2026, 12, 1), group="Work · Google Tasks", marked=True),
            Row("Later", group="Work · Google Tasks"),
            notes=("More tasks",),
        )
        self.assertEqual(text, (
            "<b>☑️ Tasks</b>\nHome\n\n"
            "<b>Shop · Google Tasks</b>\n▫️ Bread — today, 30 December\n"
            "▫️ Tax — ⚠️ overdue, 1 December\n\n"
            "<b>Work · Google Tasks</b>\n▫️ Send — by 9 January 2027\n"
            "✅ Done — 1 December\n▫️ Later\n\nMore tasks"
        ))

    def test_provider_text_cannot_format_link_or_command(self):
        text = "<b>x</b> & https://evil.invalid t.me/evil @bot /secretary #tag\nnext\u202e"
        screen = self.menu().target("mail", "Home", None, Listing((
            Row(text, TODAY, sender="<a href='x'>/secretary_do_x</a>"),
        ), text, (text,)), 0, 1)
        self.assertNotRegex(re.sub("</?b>", "", screen.text), r"[/@#.:][A-Za-z]")
        self.assertEqual(set(re.findall(r"<[^>]+>", screen.text)), {"<b>", "</b>"})
        self.assertNotIn("\u202e", screen.text)
        self.assertEqual(len(screen.rows), 2)
        self.assertEqual(plain("a" * 9, 5), "aaaa…")

    def test_long_lists_are_cut_at_an_entry(self):
        rows = [Row(f"{n} " + "😀" * 90, TODAY, sender=f"<{n}>" * 9) for n in range(60)]
        text = self.page("mail", *rows)
        left = int(re.search(r"Not shown · (\d+)$", text)[1])
        self.assertIn(f"\n{59 - left} 😀", text)
        self.assertNotIn(f"\n{60 - left} 😀", text)
        self.assertEqual(text.count("<b>"), text.count("</b>"))

    def test_plain_text_from_a_custom_handler_keeps_its_lines(self):
        menu = self.menu()
        text = shown(menu.target("agenda", "Home", "team", "One <x>\nTwo", 1, 3))
        self.assertEqual(text, "<b>📅 Agenda</b> · 2/3\nHome\nteam\nOne &lt;x&gt;\nTwo")
        self.assertIn("Nothing here yet", menu.target("mail", "Home", None, "", 0, 1).text)
        self.assertIn("Nothing here yet", menu.target("mail", "Home", None, Listing(), 0, 1).text)
        self.assertIn("Unavailable", menu.target("mail", "Home", None, None, 0, 1).text)

    def test_review_keeps_invisible_characters_and_line_breaks_visible(self):
        self.assertEqual(exact("Team <1>"), "<code>Team &lt;1&gt;</code>")
        for value in ("a\u202eb", "a\u200bb", " a", "a  b", "a\nb"):
            with self.subTest(value=value):
                self.assertTrue(exact(value).startswith('<code>"'))
        proposal = Proposal(
            action="send", account="Home", provider="google", feature="mail",
            source="me@example.invalid", destination="To: you@example.invalid | Cc: - | Bcc: -",
            resource="internal-id", revision="internal-revision", title="Hello",
            content="Line <1>\nLine 2", conflicts=(), builtin=True,
        )
        expires = int(at(1, 9).timestamp())
        request = Request("proposer", proposal, expires)
        text = self.menu().detail(request).text
        for value in (
            "To: <code>you@example.invalid</code>\n", "Subject: <code>Hello</code>\n",
            "<pre>Line &lt;1&gt;\nLine 2</pre>", "Expires: 31 December 2026, 09:00",
        ):
            self.assertIn(value, text)
        self.assertNotIn("internal", text)
        self.assertNotIn("Cc:", text)
        single = replace(request, proposal=replace(proposal, destination="you@example.invalid"))
        self.assertIn(": <code>you@example.invalid</code>\n", self.menu().detail(single).text)
        hidden = replace(request, proposal=replace(proposal, content="Line\u200b 1\nLine 2"))
        self.assertIn(r'<code>"Line\u200b 1\nLine 2"</code>', self.menu().detail(hidden).text)

    def test_review_times_name_a_zone_that_differs_from_home(self):
        menu = self.menu()
        self.assertEqual(
            menu.moment("2026-12-31T12:00:00+01:00", "Europe/Paris"),
            "Thursday, 31 December 2026, 12:00",
        )
        self.assertEqual(
            menu.moment("2026-12-31T12:00:05.5+05:30", "Asia/Kolkata"),
            "Thursday, 31 December 2026, 12:00:05.500000 (Asia/Kolkata, UTC+05:30)",
        )
        # 02:30 happens twice when the clocks go back.
        for offset in ("+02:00", "+01:00"):
            self.assertIn(f"UTC{offset}", menu.moment(f"2026-10-25T02:30:00{offset}"))
        self.assertEqual(menu.moment("later"), "<code>later</code>")


if __name__ == "__main__":
    unittest.main()
