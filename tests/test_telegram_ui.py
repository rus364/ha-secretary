from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
import re
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from custom_components.secretary import telegram_ui
from custom_components.secretary.approvals import Decision, Meeting, Proposal, Request
from custom_components.secretary.contact_review import ContactReview
from custom_components.secretary.messages import ENGLISH, RUSSIAN
from custom_components.secretary.settings import Settings
from custom_components.secretary.telegram_ui import (
    Listing, Menu, Row, block, exact, plain,
)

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

    def test_edit_buttons_and_tomorrow_shortcut_use_localized_labels(self):
        self.assertEqual(ENGLISH.keys(), RUSSIAN.keys())
        for language, labels in (
            ("en", ("✏️ Edit", "✏️ Edit content", "Time and duration", "Tomorrow", "tomorrow")),
            ("ru", ("✏️ Изменить", "✏️ Изменить текст", "Время и длительность", "Завтра", "завтра")),
        ):
            with self.subTest(language=language):
                menu = self.menu(language)
                for key, label in zip(("edit_fields", "edit", "edit_time"), labels[:3], strict=True):
                    self.assertEqual(menu.card_button(key, "sec:dtest"), f"{label}:sec:dtest")
                self.assertEqual(menu.label("menu_tomorrow"), labels[3])
                self.assertEqual(menu.label("tomorrow"), labels[4])
                for key in ENGLISH:
                    if key.startswith("edit_") or key == "menu_tomorrow":
                        self.assertNotIn("—", menu.label(key))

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
        # The UTC day of this message is yesterday, but it came after local midnight.
        early = Clock(2026, 12, 29, 23, 30, tzinfo=UTC)
        self.assertIn("<b>Today, 30 December</b>", self.page("mail", Row("Hi", early, sender="Ann")))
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
            Row("Tax", group="Shop · Google Tasks", deadline=date(2026, 12, 1)),
            Row("Send", date(2027, 1, 4), group="Work · Google Tasks", deadline=date(2027, 1, 9)),
            Row("Done", date(2026, 12, 1), group="Work · Google Tasks", marked=True),
            Row("Later", group="Work · Google Tasks"),
            notes=("More tasks",),
        )
        self.assertEqual(text, (
            "<b>☑️ Tasks</b>\nHome\n\n"
            "<b>Shop · Google Tasks</b>\n▫️ Bread — today, 30 December\n"
            "▫️ Tax — ⚠️ overdue · by 1 December\n\n"
            "<b>Work · Google Tasks</b>\n▫️ Send — 4 January 2027 · by 9 January 2027\n"
            "✅ Done — 1 December\n▫️ Later\n\nMore tasks"
        ))

    def test_a_calendar_that_failed_has_a_number_instead_of_its_id(self):
        menu = self.menu()
        accounts = {"Home": NS(calendars=("c0ffee", "f00d@group.calendar.google.com"))}
        with patch.object(menu, "settings", NS(accounts=accounts, message=menu.settings.message)):
            text = menu.target("agenda", "Home", accounts["Home"].calendars[1], None, 1, 2).text
        self.assertIn("Home\nHome · Calendar 2\nUnavailable", text)

    def test_mail_requests_read_the_same_in_every_language(self):
        mail = {
            "action": "Send email", "feature": "mail", "title": "Lunch", "list_title": "",
            "destination": "To: you@example.invalid | Cc: - | Bcc: -",
        }
        done = Decision(
            account="Home", provider="google", binding="b", feature="mail", calendar=None,
            action="Send email", status="applied", when=int(at(0, 9).timestamp()),
        )
        for language in ("en", "ru"):
            menu = self.menu(language)
            with self.subTest(language=language):
                self.assertIn(
                    f"1. {menu.action(self.request(**mail).proposal)} · Lunch · Home\n",
                    shown(menu.pending([self.request(**mail)])),
                )
                self.assertNotIn("<code>", menu.recent([done]).text)
        custom = shown(self.menu().pending([self.request(**mail, builtin=False)]))
        self.assertIn('<code>"Send email"</code>', custom)
        self.assertIn(" · Lunch · Home\n", custom)

    def test_a_repeated_hour_shows_its_offset(self):
        menu = Menu(self.settings, "en", ZoneInfo("Europe/Paris"))
        first = int(datetime(2026, 10, 25, 0, 30, tzinfo=UTC).timestamp())
        self.assertIn("02:30 (UTC+02:00)", menu.timestamp(first))
        self.assertIn("02:30 (UTC+01:00)", menu.timestamp(first + 3600))

    def test_long_names_of_lists_stay_different(self):
        names = [f"{'Quarterly office maintenance ' * 3}{side}{' with others' * 5}" for side in "NS"]
        text = self.page("tasks", *(Row("Bread", group=name) for name in names))
        for name in names:
            self.assertIn(f"<b>{name}</b>\n▫️ Bread", text)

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
        text = shown(menu.target("agenda", "Home", "team", "One <x>\nTwo", 1, 3, calendar_label="Team calendar"))
        self.assertEqual(text, "<b>📅 Agenda</b> · 2/3\nHome\nTeam calendar\nOne &lt;x&gt;\nTwo")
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
            resource="", revision="internal-revision", title="Hello",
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
        reply = replace(request, proposal=replace(proposal, resource="<a@example.invalid>"))
        self.assertIn(
            "In reply to: <code>&lt;a@example.invalid&gt;</code>", self.menu().detail(reply).text,
        )
        single = replace(request, proposal=replace(proposal, destination="you@example.invalid"))
        self.assertIn(": <code>you@example.invalid</code>\n", self.menu().detail(single).text)
        hidden = replace(request, proposal=replace(proposal, content="Line\u200b 1\nLine 2"))
        self.assertIn("<pre>Line\\u200b 1\nLine 2</pre>", self.menu().detail(hidden).text)

    def test_blocks_keep_paragraphs_and_show_hidden_characters(self):
        for value, text in (
            ("First\n\nSecond\n", "First\n\nSecond\n"),
            ("One\r\nTwo", "One\\r\nTwo"),
            ("a\u034fb\nc", "a\\u034fb\nc"),
            ("a\u200bb\n\\u200b", "a\\u200bb\n\\\\u200b"),
            ("ok ❤️", "ok ❤️"),
            ("1\ufe0f\u20e3 ↔\ufe0f", "1\ufe0f\u20e3 ↔\ufe0f"),
            ("Budget\ufe0f", "Budget\\ufe0f"),
        ):
            with self.subTest(value=value):
                self.assertEqual(block(value), f"<pre>{text}</pre>")
        # Text that spells a code out never looks like the hidden character.
        for show, hidden, spelled in (
            (block, "a\u034fb", "a\\u034fb"), (exact, "a\u034fb", '"a\\u034fb"'),
        ):
            self.assertNotEqual(show(hidden), show(spelled))
        self.assertEqual(block(" \n"), '<code>" \\n"</code>')
        self.assertEqual(exact("Bu\u034fy"), '<code>"Bu\\u034fy"</code>')
        self.assertEqual(plain("Bu\u034fy"), "Bu y")
        self.assertEqual(exact("A\u2800B"), '<code>"A\\u2800B"</code>')
        self.assertEqual(exact("Budget\ufe0f"), '<code>"Budget\\ufe0f"</code>')
        self.assertEqual(exact("№\ufe0f 1"), '<code>"№\\ufe0f 1"</code>')
        self.assertEqual(exact("Love ❤️"), "<code>Love ❤️</code>")
        for char in "№⌀…a":
            self.assertIn("\\ufe0f", exact(f"{char}\ufe0f"))
        for char in "🌡✔©↔":
            self.assertEqual(exact(f"{char}\ufe0f"), f"<code>{char}\ufe0f</code>")

    def request(self, **changes):
        proposal = Proposal(
            action="create", account="Home", provider="google", feature="tasks", source="google",
            destination="list", resource="", revision="1", title="Bread", content="",
            conflicts=(), builtin=True, list_title="Shop",
        )
        return Request("proposer", replace(proposal, **changes), int(at(1, 9).timestamp()))

    def test_meeting_card_shows_labeled_contacts_and_skips_duplicate_addresses(self):
        host, literal, contact, directory = (
            f"{name}@example.invalid" for name in ("host", "literal", "contact", "directory")
        )
        proofs = (
            (literal, "email", literal, ""),
            (contact, "contacts", "Pat", "proof"),
            (directory, "directory", "Lee", "proof"),
        )
        meeting = Meeting(
            scope="single", original="", notification="all", organizer=host,
            proofs=proofs, unchecked=(contact,),
        )
        request = self.request(
            feature="calendars", source=host, destination=host, title="Planning", meeting=meeting,
            attendees=(literal, contact, directory), start=at(0, 10).isoformat(),
            end=at(0, 11).isoformat(), time_zone=HOME.key,
        )
        for language, clear in (
            ("en", "No conflicts in the calendars Secretary can see"),
            ("ru", "В доступных календарях конфликтов нет"),
        ):
            with self.subTest(language=language):
                menu = self.menu(language)
                organizer = menu.label("meeting_source")
                text = menu.detail(request).text
                self.assertIn(clear, text)
                self.assertEqual(text.count(literal), 1)
                self.assertEqual(text.count(host), 1)
                self.assertNotIn(organizer, text)
                self.assertIn(f"{menu.label('meeting_contacts')}: {exact('Pat')} → {exact(contact)}", text)
                self.assertIn(f"{menu.label('meeting_directory')}: {exact('Lee')} → {exact(directory)}", text)
                other = "other@example.invalid"
                different = replace(request, proposal=replace(request.proposal, source=other))
                self.assertIn(f"{organizer}: {exact(other)}", menu.detail(different).text)
                existing = replace(request, proposal=replace(request.proposal, action="cancel"))
                self.assertIn(f"{organizer}: {exact(host)}", menu.detail(existing).text)

    def test_conflict_card_drops_the_outdated_notice_before_its_details(self):
        host = "host@example.invalid"
        request = self.request(
            feature="calendars", source=host, destination=host, title="Planning",
            meeting=Meeting(scope="single", original="", notification="all", organizer=host),
            attendees=("guest@example.invalid",), start=at(0, 10).isoformat(),
            end=at(0, 11).isoformat(), time_zone=HOME.key,
        )
        menu = self.menu()
        full = menu.detail(request, conflict=True)
        self.assertIn("Planning", full.text)
        limit = len(full.text.encode("utf-16-le")) // 2 + 1
        with patch.object(telegram_ui, "MESSAGE_LIMIT", limit):
            self.assertEqual(menu.detail(request, "telegram_outdated", conflict=True), full)

    def test_verified_conflict_card_keeps_localized_edit_error_when_compact(self):
        host, guest = "host@example.invalid", "guest@example.invalid"
        meeting = Meeting(scope="single", original="", notification="all", organizer=host)
        request = self.request(
            feature="calendars", source=host, destination=host, title="Planning", meeting=meeting,
            attendees=(guest,), start=at(0, 10).isoformat(), end=at(0, 11).isoformat(),
            time_zone=HOME.key,
        )
        for language in ("en", "ru"):
            menu = self.menu(language)
            conflict, error = menu.label("meeting_conflict"), menu.label("edit_bad_time")
            for unchecked, key in (((), "meeting_clear"), ((guest,), "meeting_clear_known")):
                with self.subTest(language=language, unchecked=unchecked):
                    draft = replace(request, proposal=replace(
                        request.proposal, meeting=replace(meeting, unchecked=unchecked),
                    ))
                    clear = menu.label(key)
                    self.assertIn(clear, menu.detail(draft).text)
                    screen = menu.detail(draft, "edit_bad_time", conflict=True)
                    self.assertTrue(screen.text.startswith(f"{conflict}\n{error}\n"))
                    self.assertNotIn(clear, screen.text)
                    self.assertIn(guest, screen.text)
                    with patch.object(telegram_ui, "MESSAGE_LIMIT", 250):
                        self.assertFalse(screen.fits())
                        compact = menu.detail(draft, "edit_bad_time", conflict=True)
                        self.assertTrue(compact.fits())
                        self.assertEqual(compact.text, f"{conflict}\n{error}")
                        self.assertEqual(menu.detail(draft, "meeting_conflict", conflict=True).text, conflict)

    def test_long_deletion_cards_shorten_the_address_book_and_name(self):
        for language in ("en", "ru"):
            menu = self.menu(language)
            hidden_name = "\U000e0100" * 512
            hidden_book = "\U000e0100" * 512
            for provider, book in (("google", ""), ("yandex", hidden_book)):
                with self.subTest(language=language, provider=provider):
                    proposal = Proposal(
                        action="delete", account="Home", provider=provider,
                        feature="contacts", source=provider, destination="book",
                        resource="people/p1", content="", revision="v1", conflicts=(),
                        contact=ContactReview(name=hidden_name, book=book),
                        builtin=True,
                    )
                    request = Request("proposer", proposal, int(at(1, 9).timestamp()))
                    screen = menu.detail(request)
                    self.assertTrue(screen.fits())
                    self.assertIn(f"{menu.label('account')}: <code>Home</code>", screen.text)
                    self.assertIn("…", screen.text)
                    self.assertNotIn(hidden_name, screen.text)
                    if book:
                        self.assertIn(f"{menu.label('contact_book')}:", screen.text)
                    else:
                        self.assertNotIn(menu.label("contact_book"), screen.text)

    def test_pending_requests_show_their_time_and_hide_unknown_ones(self):
        text = shown(self.menu().pending([self.request()]))
        self.assertIn("1. Create task · Bread · Home\nExpires: tomorrow, 31 December, 09:00", text)
        text = shown(self.menu().pending([self.request(builtin=None)]))
        self.assertNotIn("Bread", text)
        self.assertIn("Expires: tomorrow", text)

        text = shown(self.menu().pending([replace(self.request(), uncertain=True)]))
        self.assertIn("1. Create task · Check result", text)
        self.assertNotIn("Bread", text)
        self.assertNotIn("Home", text)

    def test_pending_list_names_builtin_requests_and_labels_buttons_by_action(self):
        meeting = Meeting(
            scope="single", original="", notification="all",
            organizer="owner@example.invalid",
        )
        proposals = (
            Proposal(
                action="create", account="Personal <b>", provider="google", feature="tasks",
                source="google", destination="list", revision="1", content="", conflicts=(),
                title="<b>Bread</b>", builtin=True, list_title="Shop",
            ),
            Proposal(
                action="Send email", account="Work", provider="google", feature="mail",
                source="owner@example.invalid",
                destination="To: you@example.invalid | Cc: - | Bcc: -",
                revision="1", content="", conflicts=(), title="Lunch", builtin=True,
            ),
            Proposal(
                action="create", account="Work", provider="google", feature="calendars",
                source="owner@example.invalid", destination="team", revision="1",
                content="", conflicts=(), title="Planning", builtin=True, meeting=meeting,
                start="2026-12-26T09:00:00+00:00", end="2026-12-26T10:00:00+00:00",
                time_zone="UTC",
            ),
            Proposal(
                action="delete", account="Personal", provider="google", feature="contacts",
                source="google", destination="books", resource="people/p1", revision="1",
                content="", conflicts=(), builtin=True,
                contact=ContactReview(name="<i>Alex</i>", book="Friends"),
            ),
        )
        for language in ("en", "ru"):
            menu = self.menu(language)
            requests = [self.request_with(proposal) for proposal in proposals]
            screen = menu.pending(requests)
            text = shown(screen)
            for position, proposal in enumerate(proposals, 1):
                action = menu.action(proposal)
                self.assertIn(f"{position}. {action} · ", text)
                self.assertTrue(screen.rows[position - 1].startswith(f"{position}. {action}:"))
            self.assertIn("Bread", text)
            self.assertNotIn("<b>Bread</b>", text)
            self.assertIn("&lt;b&gt;Bread&lt;/b&gt;", text)
            self.assertIn("Alex", text)
            self.assertNotIn("<i>Alex</i>", text)
            self.assertIn("Personal &lt;b&gt;", text)
            self.assertIn("· Work", text)
            self.assertIn(menu.moment(proposals[2].start, proposals[2].time_zone), text)

    def test_pending_list_hides_uncertain_and_unknown_handler_details(self):
        meeting = Meeting(
            scope="single", original="", notification="all",
            organizer="owner@example.invalid",
        )
        hidden = (
            Proposal(
                action="create", account="Home", provider="google", feature="calendars",
                source="owner@example.invalid", destination="team", revision="1",
                content="", conflicts=(), title="Private meeting", builtin=True,
                meeting=meeting, start="2026-12-26T09:00:00+00:00",
                end="2026-12-26T10:00:00+00:00", time_zone="UTC",
            ),
            Proposal(
                action="delete", account="Home", provider="google", feature="contacts",
                source="google", destination="books", resource="people/p1", revision="1",
                content="", conflicts=(), builtin=True,
                contact=ContactReview(name="Private Name", book="Friends"),
            ),
        )
        for language in ("en", "ru"):
            menu = self.menu(language)
            screen = menu.pending([self.request_with(p, uncertain=True) for p in hidden])
            text = shown(screen)
            for proposal in hidden:
                self.assertIn(f"{menu.action(proposal)} · {menu.label('check')}", text)
            for detail in ("Private meeting", "Private Name", "Home", "Friends", "Saturday"):
                self.assertNotIn(detail, text)
            self.assertEqual(
                [row.split(":", 1)[0] for row in screen.rows[:2]],
                [f"1. {menu.label('check')}", f"2. {menu.label('check')}"],
            )

            custom = self.request(builtin=False, title="Visible title")
            screen = menu.pending([custom])
            self.assertIn('<code>"create"</code> · Visible title · Home', shown(screen))
            self.assertTrue(screen.rows[0].startswith("1. create:"))
            custom.uncertain = True
            text = shown(menu.pending([custom]))
            self.assertIn(f"1. {menu.label('tasks')} · {menu.label('check')}\n", text)
            self.assertNotIn("Home", text)

            unknown = self.request(builtin=None, title="Hidden title")
            unknown_screen = menu.pending([unknown], summary="TOP")
            text = shown(unknown_screen)
            self.assertIn("TOP\n", text)
            self.assertIn(menu.label("tasks") + ' · <code>"Home"</code> · <code>"create"</code>', text)
            self.assertNotIn("Hidden title", text)
            self.assertTrue(unknown_screen.rows[0].startswith(f"1. {menu.label('tasks')}:"))

    def request_with(self, proposal, *, uncertain=False):
        return Request("proposer", proposal, int(at(1, 9).timestamp()), uncertain=uncertain)

    def test_a_renamed_task_shows_its_current_name(self):
        edit = self.request(action="edit", title="Book appointment", previous_title="Book vet")
        text = self.menu().detail(edit).text
        self.assertIn("Name: <code>Book appointment</code>\nNow called: <code>Book vet</code>", text)
        self.assertNotIn("Now called", self.menu().detail(self.request()).text)

    def test_a_moved_task_shows_its_current_days(self):
        edit = self.request(
            action="edit", scheduled="2027-01-05", previous_scheduled="2027-01-02",
            previous_deadline="2027-01-09",
        )
        text = shown(self.menu().detail(edit))
        self.assertRegex(text, r"5 January.* · now: .*2 January")
        self.assertRegex(text, r"No date · now: .*9 January")
        self.assertNotIn(" · now: ", shown(self.menu().detail(self.request())))
        edit = self.request(action="edit", scheduled="2027-01-05", previous_scheduled="")
        self.assertRegex(shown(self.menu().detail(edit)), r"5 January.* · now: No date")
        old = "Old\n\u200b" + "x" * 400
        edit = self.request(action="edit", content="New", previous_content=old)
        self.assertIn(
            "Replaces: \n<pre>Old\n\\u200b" + "x" * 400 + "</pre>", self.menu().detail(edit).text,
        )
        edit = self.request(action="edit", content="New", previous_content="Old\n" + "x" * 4000)
        self.assertRegex(shown(self.menu().detail(edit)), r'New</pre>\nReplaces: <code>"Old\\nx{296}"</code>…\n')
        edit = self.request(action="edit", content="New", previous_content="")
        self.assertIn("Replaces: —", shown(self.menu().detail(edit)))
        edit = self.request(action="edit", previous_title="")
        self.assertIn("Now called: —", shown(self.menu().detail(edit)))

    def test_long_queues_and_histories_say_what_is_missing(self):
        requests = [self.request(title="<&" * 200, content=str(n)) for n in range(20)]
        screen = self.menu().pending(requests)
        self.assertTrue(screen.fits())
        self.assertEqual(len(screen.rows), 21)
        left = int(re.search(r"Not shown · (\d+)$", screen.text)[1])
        self.assertIn(f"\n{20 - left}. ", screen.text)
        self.assertNotIn(f"\n{21 - left}. ", screen.text)
        self.assertGreater(20 - left, 3)
        decisions = [
            NS(feature="tasks", action="create", when=int(at(0, 9).timestamp()),
               account="<&" * 12, status="applied") for _ in range(60)
        ]
        screen = self.menu().recent(decisions)
        self.assertTrue(screen.fits())
        self.assertRegex(screen.text, r"Not shown · \d+$")

    def test_a_repeated_hour_is_told_apart(self):
        night = Clock(2027, 10, 31, 2, 45, tzinfo=HOME)
        text = self.page("agenda", Row("Shift", night, night.replace(minute=15, fold=1)))
        self.assertIn("• 02:45 (UTC+02:00)–02:15 (UTC+01:00) — Shift", text)

    def test_the_original_time_of_an_occurrence_is_local(self):
        self.assertEqual(
            self.menu().original("2026-12-31T11:00:00Z"), "Thursday, 31 December 2026, 12:00",
        )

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
        self.assertEqual(
            menu.moment("2026-12-31T12:00:00+01:00", "Africa/Lagos"),
            "Thursday, 31 December 2026, 12:00 (Africa/Lagos)",
        )
        # 02:30 happens twice when the clocks go back.
        for offset in ("+02:00", "+01:00"):
            self.assertIn(f"UTC{offset}", menu.moment(f"2026-10-25T02:30:00{offset}"))
        self.assertEqual(menu.moment("later"), "<code>later</code>")


if __name__ == "__main__":
    unittest.main()
