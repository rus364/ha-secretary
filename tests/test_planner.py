"""Offline checks for the initial calendar prototype."""

import unittest
from datetime import UTC, datetime, timedelta

from custom_components.secretary.planner import free, merge


class PlannerTest(unittest.TestCase):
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
