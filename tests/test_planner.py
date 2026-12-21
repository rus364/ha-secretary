"""Offline checks for the initial calendar prototype."""

import unittest
from datetime import UTC, datetime, timedelta

from zoneinfo import ZoneInfo

from custom_components.secretary.planner import Problem, free, merge, window


class PlannerTest(unittest.TestCase):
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
