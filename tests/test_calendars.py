"""Offline transport, account authorization, agenda and availability tests."""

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
from custom_components.secretary.calendar_api import GOOGLE, YANDEX, CalendarRef
from custom_components.secretary.calendars import (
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
            "read_users": [self.user.id],
        }
        runtime = accounts.Connection()
        runtime._verify = AsyncMock(return_value=None)
        self.entries[ref.account] = SimpleNamespace(
            entry_id=uuid4().hex, unique_id=uid, runtime_data=runtime,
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
        status = response if isinstance(response, int) else 200
        yield SimpleNamespace(status=status, json=AsyncMock(return_value=response))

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
        self.responses.append({"items": [{
            "calendar_id": "42", "name": "Team", "role": "SUBSCRIBER",
            "capabilities": {"can_edit_events": False, "can_create_events": False},
        }]})
        yinfo = await async_calendar(self.hass, self.user.id, GREEN)
        self.assertEqual(
            (yinfo.id, yinfo.name, yinfo.relation), ("42", "Team", "SUBSCRIBER")
        )
        self.assertFalse(yinfo.can_edit)
        self.assertFalse(yinfo.can_create)
        self.assertEqual(self.calls[-1][1:3], (YANDEX + "/user-calendars", "OAuth"))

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
        self.assertEqual([e["instance"] for e in result.events], [at(10), at(14)])
        self.assertEqual([e["id"] for e in result.events], ["19", "19"])
        self.assertEqual(result.events[0]["start"].isoformat(), at(11))
        refreshed = await self.agenda(GREEN, refresh=True)
        self.assertEqual([e["instance"] for e in refreshed.events], [at(14)])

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

    async def test_paged_sync_sparse_cancellation_move_and_expired_cursor(self):
        original = {"recurringEventId": "s", "originalStartTime": {"dateTime": at(10)}}
        self.responses.extend([
            {"items": [event(**original)], "nextPageToken": "p", "nextSyncToken": "old"},
            {"items": [event("2", "second")], "nextSyncToken": "first"},
            {"items": [{"id": "2", "status": "cancelled"}], "nextPageToken": "q"},
            {"items": [event(first=13, last=14, **original)], "nextSyncToken": "second"},
            410, {"items": []},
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
            {"items": [{"id": "1", "status": "cancelled"}], "nextPageToken": "p"},
            {"items": [
                event(), event("2", "weekly", recurringEventId="s",
                               originalStartTime={"dateTime": at(10)}),
            ], "nextSyncToken": "delta"},
            {"items": [{"id": "s", "status": "cancelled"}]},
        ])
        self.assertEqual([e["id"] for e in (await self.agenda()).events], ["2"])
        result = await self.agenda(refresh=True)
        self.assertEqual((result.status, result.events), ("ok", ()))

    async def test_bad_event_time_or_incomplete_owner_never_confirms_a_slot(self):
        for response in (
            {"items": [event(start={
                "dateTime": "2026-11-01T01:30:00", "timeZone": "America/New_York",
            })]},
            {"items": [], "has_more": True},
            {"items": [], "total": 1},
        ):
            self.responses.append(response)
            result = await self.slots(GREEN, (BLUE,))
            self.assertEqual((result.status, result.slots), ("partial", ()))
        self.assertEqual(len(self.calls), 3)

    async def test_fresh_hits_reauthorize_and_never_return_mutable_cache(self):
        runtime = self.entries["blue"].runtime_data
        self.responses.append({"items": [event()]})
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
        self.responses.extend([{"items": []}, {"items": []}])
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
            self.service.options["accounts"]["blue"]["read_users"] = []
            self.reload()
            return {"items": [yevent()]}

        self.responses.extend([{"items": [event()]}, revoke])
        result = await self.agenda(BLUE, GREEN)
        self.assertEqual(result.status, "denied")
        self.assertEqual(result.events, ())
        self.assertEqual((await self.agenda()).status, "denied")
        self.add(BLUE, "google")
        self.reload()
        self.responses.append({"items": []})
        self.assertEqual((await self.agenda()).events, ())
        self.service.options["accounts"]["blue"]["features"] = []
        self.reload()
        self.assertEqual((await self.agenda()).status, "denied")
        del self.entries["blue"]
        self.assertEqual((await self.agenda()).status, "unavailable")

    async def test_cache_bounded_and_expiry_requires_complete_refresh(self):
        self.responses.extend([{"items": [event()]}] * (calendars.CACHE_SIZE + 1))
        for i in range(calendars.CACHE_SIZE + 1):
            await async_agenda(
                self.hass, self.user.id, [BLUE], START - timedelta(minutes=i), END
            )
        cache = self.entries["blue"].runtime_data.calendar_cache
        self.assertEqual(len(cache), calendars.CACHE_SIZE)
        next(reversed(cache.values())).checked_at -= timedelta(minutes=10)
        self.responses.append({"partial": True, "items": []})
        failed = await async_agenda(
            self.hass, self.user.id, [BLUE],
            START - timedelta(minutes=calendars.CACHE_SIZE), END,
        )
        self.assertEqual((failed.status, failed.events), ("partial", ()))

    async def test_free_busy_only_colleague_without_subscription(self):
        self.entries["green"].data["operations"] = ["free_busy"]
        self.responses.extend([
            {"items": [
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
        self.responses.extend([{"items": [event(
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
            return {"items": [event()]}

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
        self.responses.append({"items": [event()]})
        self.assertEqual((await self.agenda()).status, "ok")
        self.assertTrue(await async_unload_entry(self.hass, self.service))
        store.async_unload_platforms.assert_awaited_once_with(self.service, ["calendar"])
        self.assertFalse(self.entries["blue"].runtime_data.calendar_cache)

    async def test_publishing_is_separate_and_cleared_on_deselection(self):
        denied = await calendars._read(self.hass, None, [BLUE], START, END, managed=True)
        self.assertEqual(denied.status, "denied")
        profile = self.service.options["accounts"]["blue"]
        profile.update(published=[BLUE.calendar], read_users=[])
        self.reload()
        self.responses.append({"items": [event()]})
        result = await calendars._read(self.hass, None, [BLUE], START, END, managed=True)
        self.assertEqual(result.status, "ok")
        self.assertEqual((await self.agenda()).status, "denied")
        self.assertEqual(account_options(profile, {}, {})["published"], [])

    @unittest.skipUnless(find_spec("homeassistant"), "Requires Home Assistant Core")
    async def test_ha_combined_view_matches_trusted_agenda(self):
        from custom_components.secretary.calendar import async_setup_entry

        for ref in (BLUE, GREEN):
            self.service.options["accounts"][ref.account]["published"] = [ref.calendar]
        self.reload()
        self.responses.extend([{"items": [event()]}, {"items": [yevent(sequence=2)]}])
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
