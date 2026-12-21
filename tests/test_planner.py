"""Offline checks for the initial calendar prototype."""

import unittest
from datetime import UTC, date, datetime, timedelta

from zoneinfo import ZoneInfo

from custom_components.secretary.planner import (
    Problem, address, free, literal_address, local, merge, window,
)


class PlannerTest(unittest.TestCase):
    def test_address_literal_and_comparison_key(self):
        email = "Taylor+Team@EXAMPLE.INVALID"
        self.assertEqual(literal_address(email), "Taylor+Team@example.invalid")
        self.assertEqual(address(email), "taylor+team@example.invalid")
        for parse in (literal_address, address):
            for invalid in (None, "Taylor", " " + email, "x" * 239 + "@example.invalid"):
                with self.assertRaisesRegex(Problem, "invalid_email"):
                    parse(invalid)

    def test_both_sides_of_the_repeated_hour_follow_elapsed_time(self):
        zone = ZoneInfo("America/New_York")
        start = datetime(2026, 11, 1, 1, 40, tzinfo=zone)
        end = start.replace(minute=10, fold=1)
        self.assertEqual(window({"end": end}, start)[1].fold, 1)
        self.assertEqual(free(start, end, [], 30), [[start.isoformat(), end.isoformat()]])
        self.assertEqual(free(start, end, [], 31), [])
        self.assertEqual(free(start, end, [(start, end)], 1), [])
        rows = merge([{"uid": "b", "start": end}, {"uid": "a", "start": start}], zone)
        self.assertEqual([row["uid"] for row in rows], ["a", "b"])

    def test_work_starts_or_ends_inside_chatham_repeated_hour(self):
        start = datetime(2026, 4, 5, 2, tzinfo=ZoneInfo("Pacific/Chatham"))
        end = start.replace(hour=4)
        first = "2026-04-05T03:00:00+13:45"
        jump = "2026-04-05T02:45:00+12:45"
        second = "2026-04-05T03:00:00+12:45"
        self.assertEqual(free(start, end, [], 90, (3, 4)), [])
        self.assertEqual(free(start, end, [], 45, (3, 4)), [
            [first, jump], [second, end.isoformat()],
        ])
        self.assertEqual(free(start, end, [], 15, (2, 3)), [
            [start.isoformat(), first], [jump, second],
        ])
        self.assertEqual(free(start, end, [], 180, (2, 4)), [
            [start.isoformat(), end.isoformat()],
        ])

    def test_work_during_fold_is_clipped_by_query_and_busy_times(self):
        start = datetime(2026, 4, 5, 3, 30, tzinfo=ZoneInfo("Pacific/Chatham"))
        end = start.replace(minute=20, fold=1)
        busy = [(end.replace(minute=10), end.replace(minute=15))]
        self.assertEqual(free(start, end, busy, 10, (3, 24)), [
            [start.isoformat(), "2026-04-05T02:45:00+12:45"],
            ["2026-04-05T03:00:00+12:45", "2026-04-05T03:10:00+12:45"],
        ])

    def test_repeated_whole_hour_stays_continuous(self):
        start = datetime(2026, 11, 1, tzinfo=ZoneInfo("America/New_York"))
        end = start + timedelta(days=1)
        self.assertEqual(free(start, end, [], 120, (1, 2)), [[
            "2026-11-01T01:00:00-04:00", "2026-11-01T02:00:00-05:00"
        ]])
        self.assertEqual(free(start, end, [], 1440, (0, 24)), [
            [start.isoformat(), end.isoformat()],
        ])

    def test_work_boundary_inside_chatham_spring_gap(self):
        start = datetime(2026, 9, 27, 2, tzinfo=ZoneInfo("Pacific/Chatham"))
        end = start.replace(hour=4)
        jump = "2026-09-27T03:45:00+13:45"
        self.assertEqual(free(start, end, [], 45, (2, 3)), [[start.isoformat(), jump]])
        self.assertEqual(free(start, end, [], 15, (3, 4)), [[jump, end.isoformat()]])

    def test_spring_gap_and_working_hours(self):
        start = datetime(2026, 3, 8, 0, tzinfo=ZoneInfo("America/New_York"))
        end = start.replace(hour=6)
        self.assertEqual(free(start, end, [], 121, (1, 4)), [])
        self.assertEqual(free(start, end, [], 120, (1, 4)), [[
            "2026-03-08T01:00:00-05:00", "2026-03-08T04:00:00-04:00"
        ]])
        with self.assertRaisesRegex(Problem, "bad_interval"):
            window({"start": "2026-03-08T02:15:00"}, start)
        with self.assertRaisesRegex(Problem, "bad_interval"):
            free(start, end, [], 1, (18, 8))

    def test_missing_midnight_is_only_adjusted_for_date_boundaries(self):
        tz = ZoneInfo("America/Santiago")
        day = date(2026, 9, 6)
        start = local(day, tz)
        end = local(day + timedelta(days=1), tz)
        self.assertEqual(start.isoformat(), "2026-09-06T01:00:00-03:00")
        self.assertEqual(end.isoformat(), "2026-09-07T00:00:00-03:00")
        for zone in (None, tz):
            with self.assertRaisesRegex(Problem, "bad_interval"):
                local(datetime(2026, 9, 6, tzinfo=zone), tz)
        with self.assertRaisesRegex(Problem, "bad_interval"):
            local(date(2011, 12, 30), ZoneInfo("Pacific/Apia"))
        self.assertEqual(free(start, end, [], 180, (0, 4)), [[
            start.isoformat(), "2026-09-06T04:00:00-03:00"
        ]])
        self.assertEqual(free(start, end, [], 181, (0, 4)), [])
        self.assertEqual(free(start, end, [], 480, (9, 17)), [[
            "2026-09-06T09:00:00-03:00", "2026-09-06T17:00:00-03:00"
        ]])

    def test_overlapping_meetings_block_one_continuous_interval(self):
        start = datetime(2026, 3, 3, 9, tzinfo=UTC)
        hour = timedelta(hours=1)
        busy = [(start, start + 2 * hour), (start + hour, start + 3 * hour)]
        self.assertEqual(
            free(start, start + 4 * hour, busy, 45),
            [[(start + 3 * hour).isoformat(), (start + 4 * hour).isoformat()]],
        )

    def test_one_copy_per_occurrence_with_sources(self):
        start = datetime(2026, 3, 3, 9, tzinfo=UTC)
        first = {"uid": "shared", "start": start, "instance": start.isoformat()}
        following = start + timedelta(days=7)
        second = {**first, "instance": following.isoformat(), "start": following}
        rows = merge(
            [{**first, "account": "a"}, {**first, "account": "b"}, second], UTC
        )
        self.assertEqual([len(row["sources"]) for row in rows], [2, 1])
        self.assertEqual([row["start"] for row in rows], [start, following])

    def test_unrelated_coincident_events_are_distinct(self):
        event = {"start": datetime(2026, 3, 3, 9, tzinfo=UTC), "title": "Stand-up"}
        rows = merge([{**event, "uid": uid} for uid in ("one", "two")], UTC)
        self.assertEqual(len(rows), 2)
