"""Offline transport, account authorization, agenda and availability tests."""

import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from custom_components.secretary import (
    accounts,
    async_setup_entry,
    async_unload_entry,
    calendars,
)
from custom_components.secretary.calendar_api import GOOGLE, YANDEX, CalendarRef, Occurrence
from custom_components.secretary.calendars import (
    CalendarInfo,
    VerifiedPerson,
    async_agenda,
    async_calendar,
    async_common_slots,
)
from custom_components.secretary.planner import DOMAIN, Problem
from custom_components.secretary.providers import OPERATIONS
from custom_components.secretary.settings import Settings, account_options

START = datetime(2026, 3, 3, 9, tzinfo=UTC)
END = START.replace(hour=17)
BLUE = CalendarRef("blue", "shared/a+b")
GREEN = CalendarRef("green", "42")
PERSON = "colleague@example.invalid"


def at(hour):
    return START.replace(hour=hour).isoformat()


def event(eid="1", uid="meeting", first=10, last=11, **extra):
    return {
        "id": eid, "iCalUID": uid, "summary": "Review",
        "start": {"dateTime": at(first)}, "end": {"dateTime": at(last)},
        "organizer": {"email": "organizer@example.invalid"}, **extra,
    }


def listing(role):
    return {"items": [{"id": BLUE.calendar, "accessRole": role}]}


def ytime(hour, minute=0):
    return {
        "date_time": f"2026-03-03T{hour:02d}:{minute:02d}:00",
        "time_zone": "Europe/Moscow",
    }


def ybusy(**extra):
    return {"event_id": "19", "start": ytime(15), "end": ytime(15, 45), **extra}


def yevent(**extra):
    return {
        "event_id": "19", "ical_uid": "meeting", "summary": "Review",
        "calendars": [{"calendar_id": "42"}], "relation_type": "ATTENDEE",
        "start": ytime(14), "end": ytime(15), "organizer": "host@example.invalid",
        "rules": {"visibility": "PRIVATE"}, "updated_at": at(9), "sequence": 1,
        **extra,
    }


def freebusy(*ranges):
    return {
        "timeMin": at(9), "timeMax": at(17),
        "calendars": {PERSON: {"busy": [
            {"start": at(start), "end": at(end)} for start, end in ranges
        ]}},
    }


class CalendarTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = SimpleNamespace(id=uuid4().hex, is_active=True, system_generated=False)
        self.service = SimpleNamespace(
            unique_id=DOMAIN, entry_id=uuid4().hex, data={},
            state=SimpleNamespace(value="loaded"),
            add_update_listener=Mock(), async_on_unload=Mock(),
            options={"language": "ru", "accounts": {}},
        )
        self.entries = {}
        self.hass = SimpleNamespace(
            config=SimpleNamespace(time_zone="UTC", language="en"),
            auth=SimpleNamespace(async_get_user=AsyncMock(return_value=self.user)),
            config_entries=SimpleNamespace(
                async_entries=lambda domain: [self.service, *self.entries.values()],
                async_get_entry=lambda uid: next(
                    (e for e in self.entries.values() if e.entry_id == uid), None
                ),
            ),
        )
        self.add(BLUE, "google")
        self.add(GREEN, "yandex")
        self.reload()
        self.enterContext(patch.object(accounts, "connection", self.connection))
        self.enterContext(patch.object(calendars, "_session", return_value=self))
        self.responses = []
        self.calls = []

    def connection(self, hass, name):
        if name not in self.entries:
            raise Problem("detached")
        return self.service, self.entries[name]

    def add(self, ref, provider):
        ops = ["calendar_list", "calendar_read", "free_busy"]
        uid, binding = uuid4().hex, uuid4().hex
        self.service.options["accounts"][ref.account] = {
            "provider": provider, "binding": binding, "identity": uid,
            "features": ["calendars"], "calendars": [ref.calendar],
            "feature_read": {"calendars": [self.user.id]},
        }
        runtime = accounts.Connection()
        runtime._verify = AsyncMock(return_value=None)
        self.entries[ref.account] = SimpleNamespace(
            entry_id=uuid4().hex, unique_id=uid, runtime_data=runtime,
            state=SimpleNamespace(value="loaded"), async_on_unload=Mock(),
            data={
                "profile": ref.account, "binding": binding, "provider": provider,
                "operations": ops, "service_id": self.service.entry_id,
                "token": {
                    "access_token": uuid4().hex,
                    "scope": " ".join(getattr(OPERATIONS[op], provider) for op in ops),
                },
            },
        )

    def reload(self):
        self.service.options = dict(self.service.options)
        self.service.runtime_data = Settings.from_options(self.service.options)

    @asynccontextmanager
    async def request(self, method, url, **kwargs):
        response = self.responses.pop(0)
        authorization = kwargs.pop("headers")["Authorization"]
        self.calls.append((method, url, authorization.split()[0], kwargs))
        if callable(response):
            response = response()
        if isinstance(response, Exception):
            raise response
        if not isinstance(response, SimpleNamespace):
            status = response if isinstance(response, int) else 200
            response = SimpleNamespace(status=status, json=AsyncMock(return_value=response))

        async def chunks(size):
            yield json.dumps(await response.json()).encode()

        response.content = SimpleNamespace(iter_chunked=chunks)
        yield response

    def agenda(self, *refs, refresh=False):
        return async_agenda(
            self.hass, self.user.id, refs or (BLUE,), START, END, refresh=refresh
        )

    def slots(self, via=BLUE, owners=()):
        return async_common_slots(
            self.hass, self.user.id, owners,
            [VerifiedPerson(self.user.id, via, PERSON)], START, END, 45, hours=(9, 16),
        )

    async def test_discovery_before_allowlist_and_restricted_user_listing(self):
        self.service.options["accounts"]["blue"]["calendars"] = []
        self.reload()
        owned = {"id": "work", "summary": "Work", "accessRole": "owner"}
        shared = {"id": BLUE.calendar, "summary": "Shared", "accessRole": "reader"}
        subscription = {"id": "feed", "summary": "Feed", "accessRole": "reader"}
        self.responses.extend([
            {"items": [owned], "nextPageToken": "page"},
            {"items": [shared, subscription]},
        ])
        found = await calendars._discover(self.hass, "blue")
        self.assertEqual([x.can_edit for x in found], [True, False, False])
        self.assertEqual(self.calls[1][3]["params"]["pageToken"], "page")
        with self.assertRaisesRegex(Problem, "no_access"):
            await async_calendar(self.hass, self.user.id, BLUE)
        self.assertEqual(len(self.calls), 2)
        self.service.options["accounts"]["blue"]["calendars"] = [BLUE.calendar]
        self.reload()
        self.responses.append({"items": [owned, shared]})
        info = await async_calendar(self.hass, self.user.id, BLUE)
        self.assertEqual(info.name, "Shared")
        self.assertFalse(info.can_create)

    async def test_google_primary_must_be_unique_across_all_list_pages(self):
        selected = {"id": BLUE.calendar, "accessRole": "owner", "primary": True}
        other = {"id": "unselected", "accessRole": "owner", "primary": True}
        for first, second, expected in (
            (selected, dict(other, primary=False), True),
            (dict(selected, primary=False), other, False),
            (selected, other, False),
            (other, selected, False),
        ):
            self.responses.extend([
                {"items": [first], "nextPageToken": "more"},
                {"items": [second]},
            ])
            info = await async_calendar(self.hass, self.user.id, BLUE)
            self.assertEqual(info.id, BLUE.calendar)
            self.assertIs(info.primary, expected)
            self.assertTrue(info.can_edit)

    async def test_yandex_discovery_relations_and_capabilities(self):
        page = {"items": [
            {
                "calendar_id": "41", "name": "Work",
                "relation_type": "OWNER", "type": "USER",
                "capabilities": {"can_create_events": True, "can_edit_events": True},
            },
            {
                "calendar_id": GREEN.calendar, "name": "Team",
                "relation_type": "SHARED", "type": "USER",
                "capabilities": {"can_create_events": False, "can_edit_events": False},
            },
            {
                "calendar_id": "43", "name": "Feed",
                "relation_type": "OWNER", "type": "EXTERNAL_FEED",
                # A subscription stays read-only even if both flags claim otherwise.
                "capabilities": {"can_create_events": True, "can_edit_events": True},
            },
            {
                "calendar_id": "44", "name": "Requests",
                "relation_type": "SHARED", "type": "USER",
                "capabilities": {"can_create_events": True, "can_edit_events": False},
            },
        ]}
        self.responses.extend([page, page])
        found = await calendars._discover(self.hass, GREEN.account)
        self.assertEqual(found, [
            CalendarInfo("41", "Work", "OWNER", True, True),
            CalendarInfo(GREEN.calendar, "Team", "SHARED", False, False),
            CalendarInfo("43", "Feed", "OWNER", False, False),
            CalendarInfo("44", "Requests", "SHARED", True, False),
        ])
        info = await async_calendar(self.hass, self.user.id, GREEN)
        self.assertEqual(info, found[1])
        self.assertEqual(
            self.calls[-1][:3], ("GET", YANDEX + "/user-calendars", "OAuth")
        )

    async def test_moved_shared_invitation_and_coincident_unrelated_meetings(self):
        original = {"dateTime": at(10)}
        self.responses.extend([
            {"accessRole": "reader", "items": [
                event(recurringEventId="series", originalStartTime=original),
                event("other", "different"), event("a", None), event("b", None),
            ]},
            {"items": [yevent(recurrence_id="2026-03-03T13:00:00+03:00", sequence=2)]},
        ])
        result = await self.agenda(BLUE, GREEN)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.events), 4)
        row = result.events[-1]
        self.assertEqual(row["start"].isoformat(), at(11))
        self.assertEqual(row["instance"], at(10))
        self.assertEqual([s["id"] for s in row["sources"]], ["1", "19"])
        self.assertEqual([s["access"] for s in row["sources"]], ["reader", "ATTENDEE"])
        self.assertEqual(row["title"], "Review")
        self.assertEqual(row["visibility"], "PRIVATE")
        self.assertEqual(row["updated"], at(9))
        self.assertEqual(row["organizer"], "host@example.invalid")
        self.assertNotEqual(*[s["organizer"] for s in row["sources"]])
        self.assertEqual(self.calls[0][1:3], (
            GOOGLE + "/calendars/shared%2Fa%2Bb/events", "Bearer"
        ))
        self.assertEqual(self.calls[1][3]["params"]["calendar_ids"], "42")
        self.assertTrue(all(not c[3]["allow_redirects"] for c in self.calls))

    async def test_yandex_slots_filter_at_source_and_preserve_full_agenda(self):
        transparent = yevent(
            event_id="20", ical_uid="free", summary="Reminder",
            start=ytime(12), end=ytime(13),
        )
        declined = yevent(
            event_id="21", ical_uid="declined", summary="Declined invitation",
            start=ytime(13), end=ytime(14),
        )
        self.responses.extend([
            {"items": [transparent, declined, yevent()]},
            {"items": [], "iteration_key": "opaque"},
            {"items": [yevent()]},
        ])
        agenda = await self.agenda(GREEN)
        self.assertEqual(
            [e["title"] for e in agenda.events],
            ["Reminder", "Declined invitation", "Review"],
        )
        self.assertIsNone(agenda.events[0]["transparent"])
        self.assertIsNone(agenda.events[1]["declined"])
        result = await async_common_slots(
            self.hass, self.user.id, [GREEN], [], START, END, 45
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.slots, ((at(9), at(11)), (at(12), at(17))))
        self.assertEqual(result.events, ())
        self.assertEqual(await self.agenda(GREEN), agenda)
        self.assertEqual(len(self.calls), 3)
        for i, (method, url, scheme, kwargs) in enumerate(self.calls):
            self.assertEqual((method, url, scheme), ("GET", YANDEX + "/events", "OAuth"))
            params = kwargs["params"]
            self.assertEqual(params["calendar_ids"], GREEN.calendar)
            self.assertEqual(params["opacity"], "OPAQUE_ONLY" if i else "ALL")
            self.assertEqual(params["include_declined_events"], "false" if i else "true")
        self.assertEqual(self.calls[2][3]["params"]["iteration_key"], "opaque")

    async def test_yandex_reused_series_id_and_cancelled_occurrence_on_refresh(self):
        moved = yevent(recurrence_id="2026-03-03T13:00:00")
        later = yevent(
            recurrence_id="2026-03-03T17:00:00", start=ytime(17), end=ytime(18)
        )
        self.responses.extend([
            {"items": [moved], "iteration_key": "more"}, {"items": [later]},
            {"items": [later]},
        ])
        result = await self.agenda(GREEN)
        self.assertEqual(
            [e["instance"] for e in result.events], [moved["recurrence_id"], later["recurrence_id"]]
        )
        self.assertEqual([e["id"] for e in result.events], ["19", "19"])
        self.assertEqual(result.events[0]["start"].isoformat(), at(11))
        refreshed = await self.agenda(GREEN, refresh=True)
        self.assertEqual([e["instance"] for e in refreshed.events], [later["recurrence_id"]])

    async def test_floating_original_cannot_prove_a_google_instant(self):
        original = "2026-03-03T13:00:00"
        self.responses.extend([
            {"accessRole": "reader", "items": [
                event(recurringEventId="series", originalStartTime={"dateTime": at(10)}),
            ]},
            {"items": [yevent(recurrence_id=original)]},
        ])
        result = await self.agenda(BLUE, GREEN)
        self.assertEqual(result.status, "ok")
        self.assertEqual([e["instance"] for e in result.events], [at(10), original])

        # An explicit offset belongs to the original, even after moving to Moscow.
        self.responses.extend([
            {"accessRole": "reader", "items": [
                event(recurringEventId="series", originalStartTime={"dateTime": at(10)}),
            ]},
            {"items": [yevent(recurrence_id="2026-03-03T14:00:00+04:00")]},
        ])
        result = await self.agenda(BLUE, GREEN, refresh=True)
        self.assertEqual(result.status, "ok")
        merged, = result.events
        self.assertEqual(merged["instance"], at(10))
        self.assertEqual(len(merged["sources"]), 2)

    async def test_yandex_conflicting_zones_for_one_occurrence_are_partial(self):
        original = "2026-03-03T13:00:00"
        first = yevent(recurrence_id=original)
        for hour in (11, 14):  # Same instant or same wall time in a different zone.
            other = yevent(
                recurrence_id=original,
                start={**ytime(hour), "time_zone": "UTC"},
                end={**ytime(hour + 1), "time_zone": "UTC"},
            )
            for read in (lambda: self.agenda(GREEN, refresh=True), lambda: self.slots(GREEN)):
                self.responses.extend([
                    {"items": [first], "iteration_key": "more"}, {"items": [other]},
                ])
                result = await read()
                self.assertEqual((result.status, result.events, result.slots), ("partial", (), ()))

    async def test_yandex_replacement_requires_raw_id_and_old_bounds_on_all_pages(self):
        original = "2027-03-14T02:30:00"
        a, b = START.replace(hour=11), START.replace(hour=12)
        replacing = Occurrence(GREEN, "19", original, a, b)
        person = VerifiedPerson(self.user.id, GREEN, PERSON)
        selected = yevent(recurrence_id=original)
        for extra, free in (
            (selected, True),
            (dict(selected, recurrence_id=original + "Z"), False),
            (dict(selected, recurrence_id=original + "+04:00"), False),
            (dict(selected, event_id="20"), False),
        ):
            self.responses.extend([
                {"items": [selected]}, {"items": [selected], "iteration_key": "more"},
                {"items": [extra]},
            ])
            result = await async_common_slots(
                self.hass, self.user.id, [GREEN], [person], a, b, 60, replacing=replacing
            )
            self.assertEqual((result.status, bool(result.slots)), ("ok", free))
        self.responses.append({"items": [dict(selected, start=ytime(14, 15))]})
        result = await async_common_slots(
            self.hass, self.user.id, [], [person], a, b, 60, replacing=replacing
        )
        self.assertEqual((result.status, result.slots), ("ok", ()))

    async def test_yandex_uncertain_owner_coverage_never_confirms_a_slot(self):
        for item in (
            yevent(repetition={}), yevent(recurrence_id="invalid"),
            yevent(calendars=[{"calendar_id": "other"}]), yevent(end=None),
        ):
            with self.subTest(item=item):
                self.responses.append({"items": [item]})
                result = await async_common_slots(
                    self.hass, self.user.id, [GREEN], [], START, END, 45
                )
                self.assertEqual((result.status, result.slots), ("partial", ()))
        self.assertFalse(self.entries["green"].runtime_data.calendar_cache)

    async def test_conflicting_active_records_are_partial_in_either_page_order(self):
        for ref, first, second in (
            (BLUE, event(sequence=2), event(first=13, last=14, sequence=1)),
            (BLUE, event(), event(transparency="transparent")),
            (BLUE, event(), event(first=17, last=18)),
            (GREEN, yevent(), yevent(start=ytime(20), end=ytime(21))),
        ):
            for a, b in ((first, second), (second, first)):
                with self.subTest(ref=ref, first=a, second=b):
                    if ref == BLUE:
                        self.responses.extend([
                            {"accessRole": "reader", "items": [a], "nextPageToken": "more"},
                            {"accessRole": "reader", "items": [b]},
                        ])
                    else:
                        self.responses.extend([
                            {"items": [a], "iteration_key": "more"}, {"items": [b]},
                        ])
                    result = await async_common_slots(
                        self.hass, self.user.id, [ref], [], START, END, 45
                    )
                    self.assertEqual((result.status, result.slots), ("partial", ()))

    async def test_equal_wall_times_in_different_folds_conflict(self):
        self.hass.config.time_zone = "America/New_York"
        start = datetime(2026, 11, 1, tzinfo=ZoneInfo(self.hass.config.time_zone))

        def instances(factory, field):
            return [
                factory(
                    start={field: f"2026-11-01T01:15:00{offset}"},
                    end={field: f"2026-11-01T01:45:00{offset}"},
                )
                for offset in ("-04:00", "-05:00")
            ]

        for ref, page in (
            (BLUE, {"accessRole": "reader", "items": instances(event, "dateTime")}),
            (GREEN, {"items": instances(yevent, "date_time")}),
        ):
            with self.subTest(ref=ref):
                self.responses.append(page)
                result = await async_common_slots(
                    self.hass, self.user.id, [ref], [], start, start.replace(hour=3), 30
                )
                self.assertEqual((result.status, result.slots), ("partial", ()))

    async def test_delta_allows_identical_moves_but_discards_conflicting_cursor(self):
        moved = event(first=17, last=18)
        self.responses.extend([
            {"accessRole": "reader", "items": [event()], "nextSyncToken": "initial"},
            {"accessRole": "reader", "items": [moved], "nextPageToken": "more"},
            {"accessRole": "reader", "items": [moved], "nextSyncToken": "changed"},
            {"accessRole": "reader", "items": [event(), moved], "nextSyncToken": "invalid"},
            {"accessRole": "reader", "items": [event()]},
        ])
        self.assertEqual(len((await self.agenda()).events), 1)
        changed = await self.agenda(refresh=True)
        self.assertEqual((changed.status, changed.events), ("ok", ()))
        self.assertEqual(self.calls[-1][3]["params"]["syncToken"], "initial")
        result = await async_common_slots(self.hass, self.user.id, [BLUE], [], START, END, 45)
        self.assertEqual((result.status, result.slots), ("partial", ()))
        self.assertEqual(self.calls[-1][3]["params"]["syncToken"], "changed")
        self.assertFalse(self.entries["blue"].runtime_data.calendar_cache)
        self.assertEqual(len((await self.agenda()).events), 1)
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])

    async def test_distinct_accounts_block_both_copies_of_the_same_event(self):
        other = CalendarRef("red", BLUE.calendar)
        self.add(other, "google")
        self.reload()
        self.responses.extend([
            {"accessRole": "reader", "items": [event(sequence=2), event(sequence=2)]},
            {"accessRole": "reader", "items": [event(first=13, last=14, sequence=1)]},
        ])
        result = await async_common_slots(
            self.hass, self.user.id, [BLUE, other], [], START, END, 45
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.slots, ((at(9), at(10)), (at(11), at(13)), (at(14), at(17))))

    async def test_paged_sync_sparse_cancellation_move_and_expired_cursor(self):
        original = {"recurringEventId": "s", "originalStartTime": {"dateTime": at(10)}}
        self.responses.extend([
            {"accessRole": "reader", "items": [event(**original)],
             "nextPageToken": "p", "nextSyncToken": "old"},
            {"accessRole": "reader", "items": [event("2", "second")],
             "nextSyncToken": "first"},
            {"accessRole": "reader", "items": [{"id": "2", "status": "cancelled"}],
             "nextPageToken": "q"},
            {"accessRole": "reader", "items": [event(first=13, last=14, **original)],
             "nextSyncToken": "second"},
            410, {"accessRole": "reader", "items": []},
        ])
        self.assertEqual(len((await self.agenda()).events), 2)
        changed = await self.agenda(refresh=True)
        self.assertEqual(len(changed.events), 1)
        self.assertEqual(changed.events[0]["start"].isoformat(), at(13))
        self.assertEqual(changed.events[0]["instance"], at(10))
        self.assertEqual((await self.agenda(refresh=True)).status, "ok")
        params = [call[3]["params"] for call in self.calls]
        self.assertEqual(params[0]["singleEvents"], "true")
        self.assertEqual(params[0]["showDeleted"], "true")
        for page in params[2:4]:
            self.assertNotIn("timeMin", page)
            self.assertNotIn("timeMax", page)
            self.assertEqual(page["syncToken"], "first")
        self.assertEqual(params[4]["syncToken"], "second")
        self.assertNotIn("syncToken", params[5])
        self.assertIn("timeMin", params[5])

    async def test_cancellation_before_older_copy_and_series_deletion(self):
        self.responses.extend([
            {"accessRole": "reader", "items": [{"id": "1", "status": "cancelled"}],
             "nextPageToken": "p"},
            {"accessRole": "reader", "items": [
                event(), event("2", "weekly", recurringEventId="s",
                               originalStartTime={"dateTime": at(10)}),
            ], "nextSyncToken": "delta"},
            {"accessRole": "reader", "items": [{"id": "s", "status": "cancelled"}]},
        ])
        self.assertEqual([e["id"] for e in (await self.agenda()).events], ["2"])
        result = await self.agenda(refresh=True)
        self.assertEqual((result.status, result.events), ("ok", ()))

    async def test_bad_event_time_or_incomplete_owner_never_confirms_a_slot(self):
        for response in (
            {"accessRole": "reader", "items": [event(start={
                "dateTime": "2026-11-01T01:30:00", "timeZone": "America/New_York",
            })]},
            {"accessRole": "reader", "items": [], "has_more": True},
            {"accessRole": "reader", "items": [], "total": 1},
        ):
            self.responses.append(response)
            result = await self.slots(GREEN, (BLUE,))
            self.assertEqual((result.status, result.slots), ("partial", ()))
        self.assertEqual(len(self.calls), 3)

    async def test_google_boundaries_require_one_valid_representation(self):
        for field, hour in (("start", 10), ("end", 11)):
            for invalid in (
                None, {}, {"date": "20260303"}, {"dateTime": ""},
                {"dateTime": "2026-03-03", "timeZone": "UTC"},
                {"dateTime": "2026-03-03T12:00:00+00:75"},
                {"date": "2026-03-03", "dateTime": at(hour)},
                {"date": None, "dateTime": at(hour)},
            ):
                with self.subTest(field=field, invalid=invalid):
                    self.responses.append({
                        "accessRole": "reader", "items": [event(**{field: invalid})],
                    })
                    result = await async_common_slots(
                        self.hass, self.user.id, [BLUE], [], START, START.replace(hour=12), 30
                    )
                    self.assertEqual((result.status, result.slots), ("partial", ()))
        self.responses.append({"accessRole": "reader", "items": [event(
            start={"dateTime": "2026-03-03T10:00:00", "timeZone": "UTC"}
        )]})
        result = await async_common_slots(
            self.hass, self.user.id, [BLUE], [], START, START.replace(hour=12), 30
        )
        self.assertEqual(result.slots, ((at(9), at(10)), (at(11), at(12))))

    async def test_invalid_provider_offsets_never_confirm_openings(self):
        early = "2026-03-03T10:00:00+00:75"
        late = "2026-03-03T17:00:00-00:75"
        busy = freebusy((10, 12))
        busy["calendars"][PERSON]["busy"][0]["start"] = early
        nested = freebusy()
        nested["calendars"][PERSON].update(timeMin=at(9), timeMax=late)
        for via, page in (
            (BLUE, busy), (BLUE, {**freebusy(), "timeMin": early}), (BLUE, nested),
            (GREEN, {"from": early, "to": at(17), "items": []}),
            (GREEN, {"items": [ybusy(start={"date_time": early})]}),
            (GREEN, {"items": [ybusy(recurrence_id=early)]}),
            (GREEN, {"items": [ybusy(recurrence_id="2026-03-03T15:00:00+24:00")]}),
            (GREEN, {"items": [ybusy(end={
                "date_time": "2026-03-03T15:45:00+02:00", "time_zone": "Europe/Moscow",
            })]}),
        ):
            with self.subTest(via=via, page=page):
                self.responses.append(page)
                result = await self.slots(via)
                self.assertEqual((result.status, result.slots), ("partial", ()))
        for ref, page in (
            (BLUE, {"accessRole": "reader", "items": [
                event(originalStartTime={"dateTime": early}),
            ]}),
            (BLUE, {"accessRole": "reader", "items": [event(originalStartTime={
                "dateTime": "2026-03-03T09:00:00-04:00", "timeZone": "America/New_York",
            })]}),
            (BLUE, {"accessRole": "reader", "items": [
                {"id": "1", "status": "cancelled", "originalStartTime": {"dateTime": early}},
            ]}),
            (BLUE, {"accessRole": "reader", "timeMin": early, "timeMax": at(17), "items": []}),
            (GREEN, {"items": [yevent(start={**ytime(14), "date_time": early})]}),
            (GREEN, {"items": [yevent(recurrence_id=early)]}),
            (GREEN, {"from": at(9), "to": late, "items": []}),
        ):
            with self.subTest(ref=ref, page=page):
                self.responses.append(page)
                result = await async_common_slots(
                    self.hass, self.user.id, [ref], [], START, END, 45
                )
                self.assertEqual((result.status, result.slots), ("partial", ()))

    async def test_valid_offsets_and_fractions_in_coverage_and_busy_times(self):
        google = freebusy((10, 12))
        google["timeMin"] = "2026-03-03T09:00:00.000Z"
        google["calendars"][PERSON]["busy"][0]["end"] = "2026-03-03T08:30:00-03:30"
        self.responses.extend([
            google,
            {"from": "2026-03-03T14:30:00+05:30", "to": at(17), "items": [ybusy(
                start=ytime(13), end={"date_time": "2026-03-03T12:00:00.000000Z"},
            )]},
        ])
        for via in (BLUE, GREEN):
            result = await self.slots(via)
            self.assertEqual(result.slots, ((at(9), at(10)), (at(12), at(16))))

    def allow_other(self):
        other = CalendarRef("blue", "other")
        self.service.options["accounts"]["blue"]["calendars"].append(other.calendar)
        self.reload()
        return other

    async def test_google_listing_revokes_only_affected_ranges_and_allows_upgrade(self):
        other = self.allow_other()
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        full = {"accessRole": "writer", "items": [event(visibility="private")],
                "nextSyncToken": "old"}
        self.responses.extend([
            full, full, {"accessRole": "reader", "items": [event("2", "other")]},
            {"items": [yevent()]},
            listing("freeBusyReader"), {"items": [event()]}, freebusy(),
            listing("reader"), {"accessRole": "reader", "items": [event(summary="New")]},
            listing("none"),
        ])
        self.assertEqual((await self.agenda()).status, "ok")
        second = await async_agenda(
            self.hass, self.user.id, [BLUE], START, END.replace(hour=16)
        )
        self.assertEqual(second.status, "ok")
        unaffected = await self.agenda(other, GREEN)
        info = await async_calendar(self.hass, self.user.id, BLUE)
        self.assertEqual(info.relation, "freeBusyReader")
        runtime.on_calendar_reset.assert_called_once_with(BLUE.calendar)
        self.assertEqual([key[0] for key in runtime.calendar_cache], [other.calendar])
        self.assertEqual(await self.agenda(other, GREEN), unaffected)
        denied = await self.agenda()
        self.assertEqual((denied.status, denied.events), ("denied", ()))
        self.assertEqual((await self.slots()).status, "ok")
        self.assertEqual((await calendars._discover(self.hass, "blue"))[0].relation, "reader")
        self.assertEqual((await self.agenda()).events[0]["title"], "New")
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])
        self.assertEqual((await calendars._discover(self.hass, "blue"))[0].relation, "none")
        self.assertEqual([key[0] for key in runtime.calendar_cache], [other.calendar])

    async def test_restriction_survives_identity_outage_until_explicit_upgrade(self):
        other = self.allow_other()
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        for outage in (Problem("unavailable"), OSError()):
            with self.subTest(outage=outage):
                self.responses.extend([
                    {"accessRole": "owner", "items": [event()], "nextSyncToken": "old"},
                    listing("freeBusyReader"), {"items": [event()]}, freebusy(),
                    {"accessRole": "reader", "items": [event(summary="Restored")]},
                ])
                self.assertEqual((await self.agenda(other)).status, "ok")
                await async_calendar(self.hass, self.user.id, BLUE)
                restriction = runtime.calendar_roles[BLUE.calendar]
                self.assertFalse(restriction.readable)
                runtime.on_calendar_reset.reset_mock()
                runtime._verify.side_effect = outage
                failed = await self.agenda()
                self.assertEqual((failed.status, failed.events), ("unavailable", ()))
                self.assertIs(runtime.calendar_roles[BLUE.calendar], restriction)
                self.assertFalse(runtime.calendar_cache)
                runtime.on_calendar_reset.assert_called_once_with()
                runtime._verify.side_effect = None
                denied = await self.agenda()
                self.assertEqual((denied.status, denied.events), ("denied", ()))
                self.assertFalse(runtime.calendar_cache)
                self.assertEqual((await self.slots()).status, "ok")
                restored = await self.agenda()
                self.assertEqual(restored.events[0]["title"], "Restored")
                self.assertEqual(runtime.calendar_roles[BLUE.calendar].role, "reader")
                self.assertNotIn("syncToken", self.calls[-1][3]["params"])

    async def test_task_identity_failure_revokes_titles_until_google_confirms_role(self):
        profile = self.service.options["accounts"]["blue"]
        profile.update(features=["calendars", "tasks"], published=[BLUE.calendar])
        profile["feature_read"]["tasks"] = [self.user.id]
        self.reload()
        entry = self.entries["blue"]
        entry.data["operations"].append("tasks_read")
        entry.data["token"]["scope"] += " " + OPERATIONS["tasks_read"].google
        runtime = entry.runtime_data
        runtime.on_calendar_reset = Mock()
        self.responses.extend([
            {"accessRole": "owner", "items": [event()], "nextSyncToken": "old"},
            {"items": [event()]},
            {"accessRole": "reader", "items": [event(summary="Confirmed")]},
        ])
        self.assertEqual((await self.agenda()).status, "ok")
        runtime._verify.side_effect = Problem("unavailable")
        with self.assertRaisesRegex(Problem, "unavailable"):
            await accounts.async_read_access(self.hass, "blue", "tasks_read", self.user.id)
        runtime.on_calendar_reset.assert_called_once_with()
        self.assertFalse(runtime.calendar_cache)
        runtime._verify.side_effect = None
        published = await calendars._read(self.hass, None, [BLUE], START, END, managed=True)
        self.assertEqual((published.status, published.events), ("denied", ()))
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])
        self.assertEqual((await self.agenda()).events[0]["title"], "Confirmed")

    async def test_google_publication_needs_event_role_after_reload_and_cold_start(self):
        self.hass.data = {}
        entry = self.entries["blue"]
        self.service.options["accounts"]["blue"]["published"] = [BLUE.calendar]
        self.reload()
        self.responses.extend([
            listing("freeBusyReader"), {"items": [event()]},
            {"items": [event()]}, listing("owner"), {"items": [event()]},
            {"accessRole": "reader", "items": [event(summary="Visible")]},
        ])
        await calendars._discover(self.hass, "blue")
        self.assertTrue(await async_unload_entry(self.hass, self.service))
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        with patch(
            "custom_components.secretary.telegram._store",
            return_value=SimpleNamespace(async_load=AsyncMock(return_value=None)),
        ):
            await async_setup_entry(self.hass, self.service)
        published = await calendars._read(self.hass, None, [BLUE], START, END, managed=True)
        self.assertEqual((published.status, published.events), ("denied", ()))
        self.assertTrue(await async_unload_entry(self.hass, entry))
        await async_setup_entry(self.hass, entry)
        entry.runtime_data._verify = AsyncMock(return_value=None)
        entry.runtime_data.on_calendar_reset = Mock()
        fresh = await self.agenda()
        self.assertEqual((fresh.status, fresh.events), ("denied", ()))
        await async_calendar(self.hass, self.user.id, BLUE)
        denied = await self.agenda()
        self.assertEqual((denied.status, denied.events), ("denied", ()))
        self.assertFalse(entry.runtime_data.calendar_cache)
        restored = await calendars._read(self.hass, None, [BLUE], START, END, managed=True)
        self.assertEqual(restored.events[0]["title"], "Visible")

    async def test_filtered_listing_observes_unselected_roles_and_deletions(self):
        other = self.allow_other()
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        selected = {"id": other.calendar, "summary": "Other", "accessRole": "reader"}
        self.responses.extend([
            {"accessRole": "reader", "items": [event("2", "other")]}, {"items": [yevent()]},
        ])
        unaffected = await self.agenda(other, GREEN)
        for change in (
            {"accessRole": "freeBusyReader"}, {"deleted": True}, {"accessRole": None},
            {"accessRole": "unknown"}, {},
        ):
            with self.subTest(change=change):
                self.responses.extend([
                    {"accessRole": "writer", "items": [event()], "nextSyncToken": "old"},
                    {"items": [selected], "nextPageToken": "more"},
                    {"items": [{"id": "outside", "accessRole": "owner"},
                               {"id": BLUE.calendar, **change}]},
                    {"items": [event()]}, freebusy(),
                ])
                self.assertEqual((await self.agenda()).events[0]["title"], "Review")
                self.assertNotIn("syncToken", self.calls[-1][3]["params"])
                runtime.on_calendar_reset.reset_mock()
                info = await async_calendar(self.hass, self.user.id, other)
                self.assertEqual(info, CalendarInfo("other", "Other", "reader", False, False))
                self.assertEqual(self.calls[-1][3]["params"]["showDeleted"], "true")
                runtime.on_calendar_reset.assert_called_once_with(BLUE.calendar)
                self.assertNotIn("outside", runtime.calendar_roles)
                self.assertEqual([key[0] for key in runtime.calendar_cache], [other.calendar])
                self.assertEqual(await self.agenda(other, GREEN), unaffected)
                self.assertEqual((await self.agenda()).status, "denied")
                self.assertEqual((await self.slots()).status, "ok")

    async def test_invalid_pages_cannot_hide_or_reverse_reductions(self):
        other = self.allow_other()
        runtime = self.entries["blue"].runtime_data
        revoke = {"id": BLUE.calendar, "accessRole": "freeBusyReader"}
        for page in (
            {"items": [None, revoke]}, {"items": [{}, revoke]},
            {"items": [revoke], "total": 2}, {"items": [revoke], "partial": True},
        ):
            with self.subTest(page=page):
                self.responses.extend([
                    {"accessRole": "owner", "items": [event()]}, page,
                    {**listing("writer"), "nextPageToken": "next"}, 503,
                    {"items": [event()]},
                ])
                self.assertEqual((await self.agenda()).status, "ok")
                with self.assertRaisesRegex(Problem, "partial"):
                    await async_calendar(self.hass, self.user.id, other)
                self.assertFalse(runtime.calendar_cache)
                with self.assertRaisesRegex(Problem, "unavailable"):
                    await calendars._discover(self.hass, "blue")
                self.assertFalse(runtime.calendar_roles[BLUE.calendar].readable)
                self.assertEqual((await self.agenda()).status, "denied")

    async def test_filtered_list_denial_invalidates_the_whole_account_only(self):
        other = self.allow_other()
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        self.responses.extend([
            {"accessRole": "reader", "items": [event()]},
            {"accessRole": "reader", "items": [event("2", "other")]}, {"items": [yevent()]},
            {"items": [], "nextPageToken": "next"}, 403, freebusy(),
        ])
        self.assertEqual((await self.agenda(BLUE, other)).status, "ok")
        unaffected = await self.agenda(GREEN)
        with self.assertRaisesRegex(Problem, "denied"):
            await async_calendar(self.hass, self.user.id, other)
        self.assertFalse(runtime.calendar_cache)
        self.assertCountEqual(
            [call.args[0] for call in runtime.on_calendar_reset.call_args_list],
            [BLUE.calendar, other.calendar],
        )
        self.assertEqual(await self.agenda(GREEN), unaffected)
        self.assertEqual((await self.slots(other)).status, "ok")
        self.responses.extend([
            {"items": [event()]},
            {"accessRole": "reader", "items": [event(summary="Restored")]},
        ])
        self.assertEqual((await self.agenda(other)).status, "denied")
        self.assertEqual((await self.agenda()).events[0]["title"], "Restored")
        self.assertFalse(runtime.calendar_roles[other.calendar].readable)

    async def test_restricted_writer_downgrade_discards_private_data(self):
        role = "writerWithoutPrivateAccess"
        self.responses.extend([
            {"accessRole": "writer", "items": [event(visibility="private")],
             "nextSyncToken": "old"},
            listing(role), {"accessRole": role, "items": []},
            {"accessRole": role, "items": [], "nextSyncToken": "new"},
        ])
        self.assertEqual((await self.agenda()).events[0]["title"], "Review")
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        info = await async_calendar(self.hass, self.user.id, BLUE)
        self.assertEqual((info.relation, info.can_create, info.can_edit), (role, True, True))
        runtime.on_calendar_reset.assert_called_once_with(BLUE.calendar)
        self.assertFalse(runtime.calendar_cache)
        self.assertEqual((await self.agenda()).events, ())
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])
        self.assertEqual((await self.agenda(refresh=True)).status, "ok")

    async def test_google_empty_range_downgrade_discards_more_privileged_projection(self):
        self.responses.extend([
            {"accessRole": "owner", "items": [event(visibility="private")],
             "nextSyncToken": "old"},
            {"accessRole": "reader", "items": []},
            {"accessRole": "reader", "items": [event(summary="")]},
        ])
        self.assertEqual((await self.agenda()).events[0]["title"], "Review")
        other = await async_agenda(self.hass, self.user.id, [BLUE], START, END.replace(hour=16))
        self.assertEqual(other.status, "ok")
        current = await self.agenda()
        self.assertEqual(current.events[0]["title"], "")
        self.assertEqual(current.events[0]["sources"][0]["access"], "reader")
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])

    async def test_interrupted_downgrade_sync_cannot_restore_old_private_rows(self):
        def downgrade():
            self.user.is_active = False
            return {"accessRole": "reader", "items": []}

        self.responses.extend([
            {"accessRole": "writer", "items": [event(visibility="private")],
             "nextSyncToken": "old"},
            downgrade, {"accessRole": "reader", "items": []},
        ])
        self.assertEqual((await self.agenda()).status, "ok")
        self.assertEqual((await self.agenda(refresh=True)).status, "denied")
        self.assertEqual(self.calls[-1][3]["params"]["syncToken"], "old")
        self.user.is_active = True
        fresh = await self.agenda()
        self.assertEqual((fresh.status, fresh.events), ("ok", ()))
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])

    async def test_google_unreadable_delta_page_discards_rows_cursor_and_slots(self):
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        full = {"accessRole": "writer", "items": [event()], "nextSyncToken": "old"}
        first = {"accessRole": "writer", "items": [], "nextPageToken": "more"}
        missing = {"items": [], "nextSyncToken": "invalid"}
        for pages in (
            [missing], [first, missing],
            [first, {"accessRole": None, "items": [], "nextSyncToken": "invalid"}],
            [first, {"accessRole": "unknown", "items": [], "nextSyncToken": "invalid"}],
        ):
            with self.subTest(pages=pages):
                self.responses.extend([full, *pages, {"items": [event()]}])
                self.assertEqual((await self.agenda()).status, "ok")
                self.assertNotIn("syncToken", self.calls[-1][3]["params"])
                runtime.on_calendar_reset.reset_mock()
                result = await async_common_slots(
                    self.hass, self.user.id, [BLUE], [], START, END, 45
                )
                self.assertEqual((result.status, result.slots), ("denied", ()))
                self.assertEqual(self.calls[-1][3]["params"]["syncToken"], "old")
                if len(pages) == 2:
                    self.assertEqual(self.calls[-1][3]["params"]["pageToken"], "more")
                runtime.on_calendar_reset.assert_called_once_with(BLUE.calendar)
                self.assertFalse(runtime.calendar_cache)
                self.assertEqual((await self.agenda()).status, "denied")

    async def test_google_interrupted_update_discards_published_projection(self):
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        self.responses.extend([
            {"accessRole": "reader", "items": [event()], "nextSyncToken": "old"},
            {"accessRole": "reader", "items": [], "nextPageToken": "more"},
            SimpleNamespace(status=200, json=AsyncMock(side_effect=asyncio.CancelledError)),
            {"accessRole": "reader", "items": []},
        ])
        self.assertEqual((await self.agenda()).status, "ok")
        with self.assertRaises(asyncio.CancelledError):
            await self.agenda(refresh=True)
        runtime.on_calendar_reset.assert_called_once_with(BLUE.calendar)
        self.assertFalse(runtime.calendar_cache)
        fresh = await self.agenda()
        self.assertEqual((fresh.status, fresh.events), ("ok", ()))
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])

    async def test_token_renewed_between_two_calendars_keeps_both_results(self):
        other = CalendarRef("blue", "team")
        self.service.options["accounts"]["blue"]["calendars"].append(other.calendar)
        self.reload()
        entry = self.entries["blue"]
        for change, status, count in (
            ({"access_token": "new"}, "ok", 2),
            ({"access_token": "new", "scope": "openid"}, "denied", 0),
        ):
            checks = []

            def rotate(hass, current):
                checks.append(current)
                if len(checks) == 2:
                    current.data = {**current.data, "token": {**current.data["token"], **change}}

            with self.subTest(change=change):
                self.responses[:] = [
                    {"accessRole": "owner", "items": [event("one", "one")]},
                    {"accessRole": "owner", "items": [event("two", "two")]},
                ]
                entry.runtime_data._verify.side_effect = rotate
                result = await self.agenda(BLUE, other, refresh=True)
                self.assertEqual((result.status, len(result.events)), (status, count))

    async def test_google_token_rotation_restarts_sync_and_requires_role(self):
        entry = self.entries["blue"]
        runtime = entry.runtime_data
        runtime.on_calendar_reset = Mock()

        def rotate(hass, current):
            current.data = {
                **current.data, "token": {**current.data["token"], "access_token": uuid4().hex}
            }
            runtime._verify.side_effect = None

        self.responses.extend([
            {"accessRole": "writer", "items": [event()], "nextSyncToken": "old"},
            {"items": [], "nextSyncToken": "invalid"},
        ])
        self.assertEqual((await self.agenda()).status, "ok")
        runtime._verify.side_effect = rotate
        result = await self.agenda(refresh=True)
        self.assertEqual((result.status, result.events), ("denied", ()))
        self.assertNotIn("syncToken", self.calls[-1][3]["params"])
        self.assertFalse(runtime.calendar_cache)
        runtime.on_calendar_reset.assert_any_call()

    async def test_google_api_denials_discard_other_ranges_and_allow_fresh_reads(self):
        for denied in (
            403, {"accessRole": "freeBusyReader", "items": []},
            {"accessRole": "freeBusyReader", "items": [None]},
            {"accessRole": None, "items": [event()]},
        ):
            self.responses.extend([{"accessRole": "owner", "items": [event()]}, denied])
            self.assertEqual((await self.agenda()).status, "ok")
            result = await async_agenda(
                self.hass, self.user.id, [BLUE], START, END.replace(hour=16)
            )
            self.assertEqual((result.status, result.events), ("denied", ()))
            self.assertFalse(self.entries["blue"].runtime_data.calendar_cache)
        self.responses.extend([{"accessRole": "reader", "items": [event()]}, 403])
        self.assertEqual((await self.agenda()).status, "ok")
        with self.assertRaisesRegex(Problem, "denied"):
            await async_calendar(self.hass, self.user.id, BLUE)
        self.assertFalse(self.entries["blue"].runtime_data.calendar_cache)

    async def test_unreadable_google_403_invalidates_earlier_range(self):
        failures = [ValueError(), TimeoutError(), OSError()]
        if find_spec("aiohttp"):
            from aiohttp import ClientPayloadError, ContentTypeError

            failures.extend([ClientPayloadError(), ContentTypeError(None, ())])
        decoders = [AsyncMock(side_effect=err) for err in failures]
        decoders.extend(AsyncMock(return_value=body) for body in (
            None, {"error": []}, {"error": {"errors": [{"reason": "rateLimitExceeded"}, {}]}},
        ))
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = Mock()
        for decode in decoders:
            with self.subTest(decode=decode):
                self.responses.extend([
                    {"accessRole": "owner", "items": [event()], "nextSyncToken": "old"},
                    SimpleNamespace(status=403, json=decode),
                ])
                self.assertEqual((await self.agenda()).status, "ok")
                runtime.on_calendar_reset.reset_mock()
                result = await async_agenda(
                    self.hass, self.user.id, [BLUE], START, END.replace(hour=16)
                )
                decode.assert_awaited_once()
                self.assertEqual((result.status, result.events), ("denied", ()))
                runtime.on_calendar_reset.assert_called_once_with(BLUE.calendar)
                self.assertFalse(runtime.calendar_cache)
                # The reason stays known although the read was interrupted before it.
                self.assertTrue(runtime.calendar_roles[BLUE.calendar].denied)

    async def test_timeout_and_cancellation_during_google_403_body(self):
        async def slow_json():
            await asyncio.sleep(0)

        timeout = asyncio.timeout
        runtime = self.entries["blue"].runtime_data
        full = {"accessRole": "owner", "items": [event()]}
        slow = SimpleNamespace(status=403, json=AsyncMock(side_effect=slow_json))
        cancel = SimpleNamespace(status=403, json=AsyncMock(side_effect=asyncio.CancelledError))
        self.responses.extend([full, slow, full, cancel])
        self.assertEqual((await self.agenda()).status, "ok")
        with patch.object(calendars.asyncio, "timeout", lambda _: timeout(0)):
            with self.assertRaisesRegex(Problem, "denied"):
                await async_calendar(self.hass, self.user.id, BLUE)
        slow.json.assert_awaited_once()
        self.assertFalse(runtime.calendar_cache)
        self.assertEqual((await self.agenda()).status, "ok")
        with self.assertRaises(asyncio.CancelledError):
            await async_calendar(self.hass, self.user.id, BLUE)
        self.assertFalse(runtime.calendar_cache)

    async def test_busy_denial_and_quota_errors_preserve_authorized_snapshots(self):
        self.responses.extend([{"accessRole": "owner", "items": [event()]}, 403])
        warm = await self.agenda()
        self.assertEqual((await self.slots()).status, "denied")
        self.assertEqual(await self.agenda(), warm)
        runtime = self.entries["blue"].runtime_data
        for reason in ("rateLimitExceeded", "userRateLimitExceeded", None):
            runtime.retry_at = 0
            error = {"error": {"errors": [{"reason": reason}]}}
            self.responses.append(
                SimpleNamespace(status=403, json=AsyncMock(return_value=error)) if reason else 429
            )
            with self.assertRaisesRegex(Problem, "rate_limited"):
                await async_calendar(self.hass, self.user.id, BLUE)
            self.assertEqual((await self.slots()).status, "rate_limited")
            self.assertEqual(await self.agenda(), warm)
        self.assertEqual(len(self.calls), 5)

    async def test_event_scope_loss_keeps_independently_authorized_operations(self):
        entry = self.entries["blue"]
        self.responses.extend([
            {"accessRole": "reader", "items": [event()]},
            listing("freeBusyReader"), freebusy(),
        ])
        self.assertEqual((await self.agenda()).status, "ok")
        entry.data["token"]["scope"] = " ".join(
            OPERATIONS[op].google for op in ("calendar_list", "free_busy")
        )
        info = await async_calendar(self.hass, self.user.id, BLUE)
        self.assertEqual(info.relation, "freeBusyReader")
        self.assertFalse(entry.runtime_data.calendar_cache)
        self.assertEqual((await self.slots()).status, "ok")
        self.assertEqual((await self.agenda()).status, "denied")

    async def test_concurrent_initial_reads_share_the_first_authorized_snapshot(self):
        self.responses.append({"accessRole": "reader", "items": [event()]})
        http = calendars._http

        async def yield_before_reply(*args):
            await asyncio.sleep(0)
            return await http(*args)

        with patch.object(calendars, "_http", yield_before_reply):
            first, second = await asyncio.gather(self.agenda(), self.agenda())
        self.assertEqual(first.status, "ok")
        self.assertEqual(first, second)
        self.assertEqual(len(self.calls), 1)

    async def test_late_event_page_after_reset_is_discarded(self):
        runtime = self.entries["blue"].runtime_data

        def reset():
            runtime.reset_calendars()
            return {"accessRole": "writer", "items": [event()]}

        self.responses.append(reset)
        result = await self.agenda()
        self.assertEqual((result.status, result.events), ("denied", ()))
        self.assertFalse(runtime.calendar_cache)
        self.assertFalse(runtime.calendar_roles)

    async def test_mixed_account_read_cannot_release_pre_downgrade_titles(self):
        other = self.allow_other()
        self.responses.extend([
            {"accessRole": "writer", "items": [event()]},
            {"items": [{"id": other.calendar, "accessRole": "reader"},
                       *listing("freeBusyReader")["items"]]},
            listing("writer"), {"items": [yevent()]},
        ])
        self.assertEqual((await self.agenda()).status, "ok")
        http = calendars._http

        async def interleaved(hass, access, url, params, body, on_denied):
            if url == YANDEX + "/events":
                # The Google lock is free while the combined read awaits Yandex.
                await async_calendar(hass, self.user.id, other)
                await async_calendar(hass, self.user.id, BLUE)
            return await http(hass, access, url, params, body, on_denied)

        with patch.object(calendars, "_http", interleaved):
            result = await self.agenda(BLUE, GREEN)
        self.assertEqual((result.status, result.events), ("denied", ()))
        self.assertEqual((await self.agenda(GREEN)).status, "ok")
        self.assertEqual(len(self.calls), 4)

    async def test_fresh_hits_reauthorize_and_never_return_mutable_cache(self):
        runtime = self.entries["blue"].runtime_data
        self.responses.append({"accessRole": "reader", "items": [event()]})
        result = await self.agenda()
        result.events[0]["sources"][0]["title"] = "tampered"
        again = await self.agenda()
        self.assertEqual(again.events[0]["sources"][0]["title"], "Review")
        self.assertEqual(again.checked_at, result.checked_at)
        self.assertEqual(runtime._verify.await_count, 2)
        self.user.is_active = False
        self.assertEqual((await self.agenda()).status, "denied")
        self.user.is_active = True
        self.entries["blue"].data["operations"].remove("calendar_read")
        self.assertEqual((await self.agenda()).status, "denied")
        self.assertFalse(runtime.calendar_cache)
        self.assertEqual(len(self.calls), 1)

    async def test_oldest_empty_snapshot_and_slow_people_check(self):
        self.responses.extend([{"items": []}, {"accessRole": "reader", "items": []}])
        first = await self.agenda(GREEN)
        self.assertEqual(first.status, "ok")
        combined = await self.agenda(BLUE, GREEN)
        self.assertEqual((combined.status, combined.checked_at), ("ok", first.checked_at))
        self.assertEqual(len(self.calls), 2)
        empty = await async_common_slots(self.hass, self.user.id, [], [], START, END, 45)
        self.assertEqual(empty.status, "denied")
        with patch.object(calendars, "datetime") as clock:
            clock.now.return_value = START

            def slow_page():
                clock.now.return_value = START + calendars.FRESH
                return {"items": []}

            self.responses.extend([{"items": [], "iteration_key": "next"}, slow_page])
            result = await self.slots(GREEN)
            self.assertEqual((result.status, result.slots), ("stale", ()))

    async def test_revoke_mid_read_disable_and_reconnect(self):
        def revoke():
            self.service.options["accounts"]["blue"]["feature_read"] = {}
            self.reload()
            return {"items": [yevent()]}

        self.responses.extend([{"accessRole": "reader", "items": [event()]}, revoke])
        result = await self.agenda(BLUE, GREEN)
        self.assertEqual(result.status, "denied")
        self.assertEqual(result.events, ())
        self.assertEqual((await self.agenda()).status, "denied")
        self.add(BLUE, "google")
        self.reload()
        self.responses.append({"accessRole": "reader", "items": []})
        self.assertEqual((await self.agenda()).events, ())
        self.service.options["accounts"]["blue"]["features"] = []
        self.reload()
        self.assertEqual((await self.agenda()).status, "denied")
        del self.entries["blue"]
        self.assertEqual((await self.agenda()).status, "unavailable")

    async def test_cache_bounded_and_expiry_requires_complete_refresh(self):
        page = {"accessRole": "reader", "items": [event()]}
        self.responses.extend([page] * (calendars.CACHE_SIZE + 1))
        for i in range(calendars.CACHE_SIZE + 1):
            await async_agenda(
                self.hass, self.user.id, [BLUE], START - timedelta(minutes=i), END
            )
        cache = self.entries["blue"].runtime_data.calendar_cache
        self.assertEqual(len(cache), calendars.CACHE_SIZE)
        next(reversed(cache.values())).checked_at -= timedelta(minutes=10)
        self.responses.append({"accessRole": "reader", "partial": True, "items": []})
        failed = await async_agenda(
            self.hass, self.user.id, [BLUE],
            START - timedelta(minutes=calendars.CACHE_SIZE), END,
        )
        self.assertEqual((failed.status, failed.events), ("partial", ()))

    async def test_free_busy_only_colleague_without_subscription(self):
        self.entries["green"].data["operations"] = ["free_busy"]
        self.responses.extend([
            {"accessRole": "reader", "items": [
                event(), event("d", "declined", 9, 10,
                               attendees=[{"self": True, "responseStatus": "declined"}]),
                event("t", "transparent", 13, 15, transparency="transparent"),
            ]},
            {
                "items": [ybusy(start=ytime(13), end=ytime(15))],
                "iteration_key": "continue",
            },
            {"items": [ybusy(event_id="20", start=ytime(18), end=ytime(19))]},
        ])
        result = await self.slots(GREEN, (BLUE,))
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.events, ())
        self.assertEqual(result.slots, ((at(9), at(10)), (at(12), at(15))))
        self.assertEqual(self.calls[1][:3], (
            "POST", YANDEX + "/free-busy/users/search", "OAuth"
        ))
        self.assertEqual(self.calls[1][3]["json"], {
            "user_email": PERSON, "from": at(9), "to": at(17),
        })
        self.assertEqual(self.calls[2][3]["params"]["iteration_key"], "continue")
        self.assertEqual((await self.agenda(GREEN)).status, "denied")

    async def test_yandex_moscow_busy_after_empty_page(self):
        self.responses.extend([
            {"items": [], "iteration_key": "second"},
            {"items": [ybusy(recurrence_id="2026-03-03T15:00:00")]},
        ])
        result = await self.slots(GREEN)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.events, ())
        end = START.replace(hour=12, minute=45).isoformat()
        self.assertEqual(result.slots, ((at(9), at(12)), (end, at(16))))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[1][3]["params"]["iteration_key"], "second")
        self.assertEqual(self.calls[1][3]["json"], self.calls[0][3]["json"])
        self.assertEqual(self.entries["green"].runtime_data._verify.await_count, 2)

    async def test_yandex_busy_requires_complete_intervals_and_pages(self):
        missing_end = ybusy()
        del missing_end["end"]
        for item in (
            missing_end, ybusy(end=None), ybusy(end={}), ybusy(end="15:45"),
            ybusy(end={"date": "2026-03-04"}), ybusy(end=ytime(14)),
            ybusy(end={"date_time": "2026-03-03T15:45:00"}),
            ybusy(end={**ytime(15, 45), "time_zone": "Invalid/Zone"}),
            ybusy(end={**ytime(15, 45), "date": "2026-03-03"}),
            ybusy(end={**ytime(15, 45), "date_time": "2026-03-03"}),
        ):
            with self.subTest(item=item):
                self.responses.append({"items": [item]})
                result = await self.slots(GREEN)
                self.assertEqual((result.status, result.slots), ("partial", ()))
        self.responses.extend([
            {"items": [], "iteration_key": "more", "total": 1}, {"items": []},
        ])
        incomplete = await self.slots(GREEN)
        self.assertEqual((incomplete.status, incomplete.slots), ("partial", ()))
        for page, expected in (
            ({"items": [], "from": at(10), "to": at(17)}, "partial"),
            ({"items": [], "user_email": "other@example.invalid"}, "partial"),
            ({"items": [], "has_more": True}, "partial"),
            ({"items": [], "iteration_key": 7}, "partial"),
            ({"items": [], "error": "incomplete"}, "partial"),
            ({"items": None}, "partial"),
            (403, "denied"), (206, "partial"),
            (503, "unavailable"), (429, "rate_limited"),
        ):
            with self.subTest(page=page):
                self.responses.extend([
                    {"items": [ybusy()], "iteration_key": "next"}, page,
                ])
                result = await self.slots(GREEN)
                self.assertEqual((result.status, result.slots), (expected, ()))

    async def test_yandex_all_day_occurrence_and_busy_exclusive_end_across_dst(self):
        self.hass.config.time_zone = "America/New_York"
        start = datetime(2026, 3, 8, tzinfo=ZoneInfo(self.hass.config.time_zone))
        end = start + timedelta(days=2)
        bounds = {"start": {"date": "2026-03-08"}, "end": {"date": "2026-03-09"}}
        owner = {"items": [yevent(recurrence_id="2026-03-01", **bounds)]}
        self.responses.extend([owner, owner, {"items": [ybusy(**bounds)]}])
        agenda = await async_agenda(self.hass, self.user.id, [GREEN], start, end)
        self.assertEqual(agenda.events[0]["instance"], "2026-03-01")
        self.assertEqual(agenda.events[0]["end"], date(2026, 3, 9))
        person = VerifiedPerson(self.user.id, GREEN, PERSON)
        for refs, people in (([GREEN], []), ([], [person])):
            result = await async_common_slots(
                self.hass, self.user.id, refs, people, start, end, 45
            )
            self.assertEqual(result.status, "ok")
            self.assertEqual(
                result.slots, (("2026-03-09T00:00:00-04:00", end.isoformat()),)
            )

    async def test_all_day_boundaries_and_availability_when_midnight_is_skipped(self):
        self.hass.config.time_zone = "America/Santiago"
        tz = ZoneInfo(self.hass.config.time_zone)
        start = datetime(2026, 9, 5, 21, tzinfo=tz)
        end = datetime(2026, 9, 7, 4, tzinfo=tz)
        person = VerifiedPerson(self.user.id, GREEN, PERSON)
        for day, expected in (
            (5, (("2026-09-06T01:00:00-03:00", "2026-09-06T04:00:00-03:00"),
                 ("2026-09-07T00:00:00-03:00", end.isoformat()))),
            (6, (("2026-09-07T00:00:00-03:00", end.isoformat()),)),
        ):
            bounds = {
                "start": {"date": date(2026, 9, day).isoformat()},
                "end": {"date": date(2026, 9, day + 1).isoformat()},
            }
            for refs, people, page in (
                ([BLUE], [], {"accessRole": "reader", "items": [event(**bounds)]}),
                ([GREEN], [], {"items": [yevent(**bounds)]}),
                ([], [person], {"items": [ybusy(**bounds)]}),
            ):
                with self.subTest(day=day, refs=refs):
                    self.responses.append(page)
                    result = await async_common_slots(
                        self.hass, self.user.id, refs, people, start, end, 180, hours=(0, 4)
                    )
                    self.assertEqual((result.status, result.slots), ("ok", expected))

    async def test_skipped_whole_date_is_partial(self):
        self.hass.config.time_zone = "Pacific/Apia"
        tz = ZoneInfo(self.hass.config.time_zone)
        self.responses.append({"accessRole": "reader", "items": [event(
            start={"date": "2011-12-30"}, end={"date": "2011-12-31"}
        )]})
        result = await async_common_slots(
            self.hass, self.user.id, [BLUE], [], datetime(2011, 12, 29, tzinfo=tz),
            datetime(2012, 1, 1, tzinfo=tz), 45,
        )
        self.assertEqual((result.status, result.slots), ("partial", ()))

    async def test_working_hours_follow_start_zone_across_dst(self):
        for name, offsets in (
            ("Europe/Istanbul", ("+03:00", "+03:00")),
            ("Europe/Berlin", ("+01:00", "+02:00")),
        ):
            with self.subTest(zone=name):
                start = datetime(2026, 3, 28, 8, tzinfo=ZoneInfo(name))
                end = start.replace(day=29, hour=21)
                self.responses.append({"accessRole": "reader", "items": []})
                result = await async_common_slots(
                    self.hass, self.user.id, [BLUE], [], start, end, 45, hours=(9, 17)
                )
                self.assertEqual(result.status, "ok")
                self.assertEqual(result.slots, tuple(
                    (f"2026-03-{day}T09:00:00{offset}", f"2026-03-{day}T17:00:00{offset}")
                    for day, offset in enumerate(offsets, 28)
                ))

    async def test_google_free_busy_checks_grant_target_and_full_coverage(self):
        self.responses.append(freebusy((10, 12), (11, 14)))
        result = await self.slots()
        self.assertEqual(result.slots, ((at(9), at(10)), (at(14), at(16))))
        self.assertEqual(self.calls[0][:2], ("POST", GOOGLE + "/freeBusy"))
        self.assertEqual(self.calls[0][3]["json"]["items"], [{"id": PERSON}])
        wrong = VerifiedPerson("other", BLUE, PERSON)
        result = await async_common_slots(
            self.hass, self.user.id, [BLUE], [wrong], START, END, 60
        )
        self.assertEqual(result.status, "denied")
        denied = await self.slots(CalendarRef("blue", "other"))
        self.assertEqual(denied.status, "denied")
        self.assertEqual(len(self.calls), 1)

    async def test_gaps_errors_and_rate_limits_never_make_free_slots(self):
        for response, expected in [
            (403, "denied"), (302, "unavailable"), (206, "partial"),
            (OSError("synthetic private error"), "unavailable"),
            ({**freebusy(), "timeMax": at(13)}, "partial"),
            ({**freebusy(), "calendars": {}}, "partial"),
            ({**freebusy(), "truncated": True}, "partial"),
            ({**freebusy(), "stale": True}, "stale"),
            ({**freebusy(), "calendars": {PERSON: {"errors": [{"reason": "notFound"}]}}},
             "denied"),
            (freebusy((12, 9)), "partial"), (429, "rate_limited"),
        ]:
            with self.subTest(expected=expected):
                self.responses.append(response)
                result = await self.slots()
                self.assertEqual(result.status, expected)
                self.assertEqual(result.slots, ())
        count = len(self.calls)
        self.assertEqual((await self.slots()).status, "rate_limited")
        self.assertEqual(len(self.calls), count)
        self.responses.append({"items": [], "iteration_key": "loop"})
        self.responses.append({"items": [], "iteration_key": "loop"})
        self.assertEqual((await self.slots(GREEN)).status, "partial")

    async def test_all_day_exclusive_end_in_home_zone_crossing_dst(self):
        self.hass.config.time_zone = "America/New_York"
        start = datetime(2026, 3, 8, tzinfo=ZoneInfo(self.hass.config.time_zone))
        end = start + timedelta(days=2)
        self.responses.extend([{"accessRole": "reader", "items": [event(
            start={"date": "2026-03-08"}, end={"date": "2026-03-09"}
        )]}] * 2)
        result = await async_agenda(self.hass, self.user.id, [BLUE], start, end)
        self.assertEqual(result.events[0]["end"], date(2026, 3, 9))
        slots = await async_common_slots(
            self.hass, self.user.id, [BLUE], [], start, end, 1440
        )
        self.assertEqual(slots.slots, (("2026-03-09T00:00:00-04:00", end.isoformat()),))

    async def test_deactivation_during_read_and_failed_busy_page(self):
        def deactivate():
            self.user.is_active = False
            return {"accessRole": "reader", "items": [event()]}

        self.responses.append(deactivate)
        self.assertEqual((await self.agenda()).status, "denied")
        self.user.is_active = True
        self.responses.extend([{"items": [], "iteration_key": "p"}, 503])
        result = await self.slots(GREEN)
        self.assertEqual((result.status, result.slots), ("unavailable", ()))

    async def test_platform_lifecycle_only_after_explicit_publication(self):
        self.hass.data = {}
        store = self.hass.config_entries
        store.async_forward_entry_setups = AsyncMock()
        store.async_unload_platforms = AsyncMock(return_value=True)
        await async_setup_entry(self.hass, self.service)
        store.async_forward_entry_setups.assert_not_awaited()
        self.assertTrue(await async_unload_entry(self.hass, self.service))
        self.service.options["accounts"]["blue"]["published"] = [BLUE.calendar]
        await async_setup_entry(self.hass, self.service)
        store.async_forward_entry_setups.assert_awaited_once_with(self.service, ["calendar"])
        self.responses.append({"accessRole": "reader", "items": [event()]})
        self.assertEqual((await self.agenda()).status, "ok")
        self.assertTrue(await async_unload_entry(self.hass, self.service))
        store.async_unload_platforms.assert_awaited_once_with(self.service, ["calendar"])
        self.assertFalse(self.entries["blue"].runtime_data.calendar_cache)

    async def test_publishing_is_separate_and_cleared_on_deselection(self):
        denied = await calendars._read(self.hass, None, [BLUE], START, END, managed=True)
        self.assertEqual(denied.status, "denied")
        profile = self.service.options["accounts"]["blue"]
        profile.update(published=[BLUE.calendar], feature_read={})
        self.reload()
        self.responses.append({"accessRole": "reader", "items": [event()]})
        result = await calendars._read(self.hass, None, [BLUE], START, END, managed=True)
        self.assertEqual(result.status, "ok")
        self.assertEqual((await self.agenda()).status, "denied")
        self.assertEqual(account_options(profile, {}, {})["published"], [])

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_ha_poll_skipped_midnight_and_immediate_role_reset(self):
        from custom_components.secretary import calendar

        self.hass.config.time_zone = "America/Santiago"
        self.service.options["accounts"]["blue"]["published"] = [BLUE.calendar]
        self.reload()
        add = Mock()
        await calendar.async_setup_entry(self.hass, self.service, add)
        entity, = add.call_args.args[0]
        entity.hass = self.hass
        runtime = self.entries["blue"].runtime_data
        runtime.on_calendar_reset = lambda cid: entity._invalidate("blue", cid)
        page = {"accessRole": "writer", "items": [event(
            start={"date": "2026-09-06"}, end={"date": "2026-09-07"}
        )]}
        self.responses.extend([page, listing("freeBusyReader"), listing("writer"), page])
        with (
            patch.object(calendar, "datetime") as clock,
            patch.object(calendar.PublishedCalendar, "async_write_ha_state") as write,
        ):
            clock.now.return_value = datetime(
                2026, 9, 6, 2, tzinfo=ZoneInfo(self.hass.config.time_zone)
            )
            await entity.async_update()
            self.assertTrue(entity.available)
            self.assertEqual(entity.event.summary, "Review")
            params = self.calls[0][3]["params"]
            self.assertEqual(params["timeMin"], "2026-09-06T04:00:00+00:00")
            self.assertEqual(params["timeMax"], "2026-09-13T03:00:00+00:00")
            await calendars._discover(self.hass, "blue")
            write.assert_called_once()
            self.assertFalse(entity.available)
            self.assertIsNone(entity.event)
            await async_calendar(self.hass, self.user.id, BLUE)
            await entity.async_update()
            self.assertTrue(entity.available)
            self.hass.config.time_zone = "Pacific/Apia"
            clock.now.return_value = datetime(2011, 12, 23, 9, tzinfo=ZoneInfo("Pacific/Apia"))
            await entity.async_update()
            self.assertFalse(entity.available)
            self.assertIsNone(entity.event)
            self.assertEqual(len(self.calls), 4)

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_old_entity_cannot_read_a_new_service_snapshot(self):
        from homeassistant.exceptions import HomeAssistantError
        from custom_components.secretary import calendar

        self.service.options["accounts"]["blue"]["published"] = [BLUE.calendar]
        self.reload()
        add = Mock()
        await calendar.async_setup_entry(self.hass, self.service, add)
        entity, = add.call_args.args[0]
        entity.hass = self.hass
        self.responses.append({"accessRole": "reader", "items": [event()]})
        with patch.object(calendar, "datetime") as clock:
            clock.now.return_value = START
            await entity.async_update()
        self.assertEqual(entity.event.summary, "Review")
        self.reload()
        self.assertFalse(entity.available)
        self.assertIsNone(entity.event)
        with self.assertRaises(HomeAssistantError):
            await entity.async_get_events(self.hass, START, END)
        self.assertEqual(len(self.calls), 1)

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_ha_filtered_list_and_interrupted_denial_clear_published_titles(self):
        from custom_components.secretary import calendar

        other = self.allow_other()
        self.service.options["accounts"]["blue"]["published"] = [BLUE.calendar, other.calendar]
        self.reload()
        add = Mock()
        await calendar.async_setup_entry(self.hass, self.service, add)
        first, second, combined = add.call_args.args[0]
        for entity in (first, second, combined):
            entity.hass = self.hass

        def invalidate(cid):
            for entity in (first, second, combined):
                entity._invalidate("blue", cid)

        self.entries["blue"].runtime_data.on_calendar_reset = invalidate
        page = {"accessRole": "writer", "items": [event()]}
        self.responses.extend([
            page, {"accessRole": "reader", "items": [event("2", "other", 13, 14)]},
            {"items": [{"id": other.calendar, "accessRole": "reader"},
                       *listing("freeBusyReader")["items"]]},
            page, SimpleNamespace(status=403, json=AsyncMock(side_effect=OSError())),
            page, {"items": [event()]},
        ])
        with (
            patch.object(calendar, "datetime") as clock,
            patch.object(calendar.PublishedCalendar, "async_write_ha_state") as write,
        ):
            clock.now.return_value = START
            for attempt in range(3):
                for entity in (first, second, combined):
                    await entity.async_update()
                    self.assertTrue(entity.available)
                    self.assertEqual(entity.event.summary, "Review")
                if attempt == 0:
                    await async_calendar(self.hass, self.user.id, other)
                else:
                    self.assertEqual((await self.agenda()).status, "denied")
                self.assertTrue(second.available)
                for entity in (first, combined):
                    self.assertFalse(entity.available)
                    self.assertIsNone(entity.event)
                self.assertEqual(write.call_count, 2)
                write.reset_mock()

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_ha_combined_view_matches_trusted_agenda(self):
        from custom_components.secretary.calendar import async_setup_entry

        for ref in (BLUE, GREEN):
            self.service.options["accounts"][ref.account]["published"] = [ref.calendar]
        self.reload()
        self.responses.extend([
            {"accessRole": "reader", "items": [event()]}, {"items": [yevent(sequence=2)]},
        ])
        result = await self.agenda(BLUE, GREEN)
        add = Mock()
        await async_setup_entry(self.hass, self.service, add)
        entities = add.call_args.args[0]
        self.assertEqual(len(entities), 3)
        combined = entities[-1]
        self.assertEqual(combined.supported_features, 0)
        self.assertIn("Общее расписание", combined.name)
        events = await combined.async_get_events(self.hass, START, END)
        self.assertEqual([e.summary for e in events], ["Review"])
        self.assertEqual(
            [(e.start, e.end, e.summary) for e in events],
            [(r["start"], r["end"], r["title"]) for r in result.events],
        )
        self.assertEqual(len(self.calls), 2)
