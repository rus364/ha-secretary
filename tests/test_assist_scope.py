"""Requests without a selection, as voice agents send them."""

import asyncio
from dataclasses import replace
from datetime import date, timedelta
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from custom_components.secretary import (
    accounts, assist, assist_args, assist_scope, calendar_api, calendars, mail, mail_access, people,
    planner, tasks, watch_reads,
)
from custom_components.secretary.planner import Problem
from custom_components.secretary.providers import EMAIL, digest, scopes

if __package__:
    from . import test_llm as base, test_mail as inbox, test_meetings as schedule
else:
    import test_llm as base
    import test_mail as inbox
    import test_meetings as schedule

START, END = base.START, base.END
SPAN = {"start": START, "end": END}
WEEK = {"start": START, "end": (schedule.START + timedelta(days=7)).isoformat()}


def refreshed(entry):
    """Replace the entry data like HA does after an hourly token refresh."""
    entry.data = {**entry.data, "token": {**entry.data["token"], "expires_at": 1}}


class Scheduling(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(schedule.MeetingsTest)
        self.user = self.f.writer

    def profile(self, name):
        return self.f.service.options["accounts"][name]

    async def carddav_rows(self, *rows):
        entry = self.f.providers["green"]
        entry.data["operations"].append("contacts_read")
        entry.data["token"]["scope"] = " ".join(scopes("yandex", entry.data["operations"]))
        entry.data.update(contacts_user=digest(schedule.HOST), contacts_password="synthetic")
        entry.runtime_data._check_card = AsyncMock()
        await entry.runtime_data.check(self.hass, entry)
        lookup = AsyncMock(return_value=list(rows))
        self.enterContext(patch.dict("sys.modules", {
            "custom_components.secretary.yandex": NS(contacts=lookup),
        }))
        return lookup

    async def agenda(self, **changes):
        return await self.call("search", **{"kind": "agenda", **SPAN, **changes})

    async def test_agenda_covers_every_account_and_merges_copies(self):
        self.f.blue.existing()
        self.f.green.existing()
        self.f.blue.row.update(iCalUID="shared", sequence=1)
        self.f.green.row.update(ical_uid="shared", sequence=2)
        self.f.green.more = [
            dict(self.f.green.row, event_id="other", ical_uid="other", summary="Dentist"),
        ]
        rows = (await self.agenda())["items"]
        found = {row["untrusted_title"]: row for row in rows}
        self.assertEqual(found["Design"]["accounts"], ["blue", "green"])
        self.assertEqual(found["Dentist"]["accounts"], ["green"])
        self.assertIn("event", found["Dentist"])
        self.assertNotIn("calendars", found["Dentist"])
        for private in (schedule.HOST, schedule.GUEST, "shared"):
            self.assertNotIn(private, json.dumps(rows))
        named = (await self.agenda(account="blue"))["items"]
        self.assertEqual([row["accounts"] for row in named], [["blue"]])

    async def test_agenda_finds_events_by_words_of_visible_titles(self):
        self.f.blue.existing()
        self.f.green.existing()
        self.f.green.row["summary"] = "Annual team leave"
        for query, account in (("leave ANNUAL", "green"), ("design", "blue"), ("dentist", None)):
            with self.subTest(query=query):
                rows = (await self.agenda(query=query))["items"]
                self.assertEqual([row["accounts"] for row in rows], [[account]] if account else [])
        self.f.blue.row["summary"] = "Interview pat@example.invalid"
        for query, count in (("interview", 1), ("pat@example.invalid", 0), ("pat", 0)):
            with self.subTest(query=query):
                self.assertEqual(len((await self.agenda(query=query))["items"]), count)
        self.f.blue.row.update(summary="Design", visibility="private")
        self.assertEqual((await self.agenda(query="design"))["items"], [])

    async def test_watch_snapshot_keeps_the_agenda_window_without_action_handles(self):
        self.f.blue.existing()
        self.f.green.existing()
        self.f.green.row["summary"] = "Another event"
        result, _ = await assist_scope.run(
            self.f.hass, NS(user_id=self.f.owner.id), "search",
            {"kind": "agenda", **SPAN, "limit": 1}, watch_read=True,
        )
        self.assertEqual({item["untrusted_title"] for item in result["items"]}, {"Design", "Another event"})
        self.assertTrue(all("_watch_identity" in item and "event" not in item for item in result["items"]))
        public = await self.agenda(limit=1)
        self.assertEqual(len(public["items"]), 1)
        self.assertTrue(all("_watch_identity" not in item for item in public["items"]))

    async def test_missing_accounts_are_named_and_the_rest_is_answered(self):
        self.f.blue.existing()
        original = calendars.async_agenda

        async def outage(hass, user, refs, *args, **kwargs):
            if any(ref.account == "green" for ref in refs):
                raise Problem("unavailable")
            return await original(hass, user, refs, *args, **kwargs)

        with patch.object(calendars, "async_agenda", side_effect=outage):
            found = await self.agenda()
            free = await self.call("availability", **SPAN, minutes=30)
        self.assertEqual(found["not_checked"], {"green": "unavailable"})
        self.assertEqual(found["items"][0]["untrusted_title"], "Design")
        self.assertEqual(free["slots"], [])

        runtime = self.f.providers["green"].runtime_data
        for status in accounts.RENEW:
            with self.subTest(status=status), patch.object(runtime, "status", status):
                for found in (
                    await self.agenda(),
                    await self.call("availability", **SPAN, minutes=30),
                    await self.call("search", kind="calendars"),
                ):
                    self.assertEqual(found["not_checked"], {"green": "no_access"})

    async def test_every_account_failing_is_an_error(self):
        with patch.object(calendars, "async_agenda", side_effect=Problem("unavailable")):
            failed = await self.call("search", kind="agenda", **SPAN, error=True)
        self.assertEqual(failed["status"], "unavailable")

    async def test_reads_stay_inside_the_callers_grants(self):
        self.f.blue.existing()
        self.f.green.existing()
        self.profile("green")["feature_read"]["calendars"] = [self.f.owner.id]
        await self.f.restart()
        rows = await self.agenda()
        self.assertEqual({a for row in rows["items"] for a in row["accounts"]}, {"blue"})
        self.assertNotIn("green", json.dumps(rows))
        self.assertNotIn("green", json.dumps(await self.call("search", kind="calendars")))
        self.profile("blue")["feature_read"]["calendars"] = [self.f.owner.id]
        await self.f.restart()
        for tool, args in (("search", {"kind": "agenda"}), ("availability", {"minutes": 30})):
            denied = await self.call(tool, **SPAN, **args, error=True)
            self.assertEqual(denied["status"], "no_access")

    async def test_grant_lost_during_a_wide_read_removes_its_rows(self):
        self.f.blue.existing()
        original = calendars.async_agenda

        self.f.green.existing()
        self.f.green.row["summary"] = "Dentist"
        blue = self.f.providers["blue"].runtime_data
        changes = [
            lambda: setattr(blue, "status", "reauth_required"),
            lambda: blue.calendar_roles.update({schedule.HOST: None}),
        ]

        async def revoke(hass, user, refs, *args, **kwargs):
            if refs[0].account == "green":
                # The other account has been read by now.
                await asyncio.sleep(0.05)
                change()
            return await original(hass, user, refs, *args, **kwargs)

        with patch.object(calendars, "async_agenda", side_effect=revoke) as read:
            for change in reversed(changes):
                read.reset_mock()
                found = await self.agenda()
                self.assertEqual([row["untrusted_title"] for row in found["items"]], ["Dentist"])
                self.assertEqual(found["not_checked"], {"blue": "no_access"})
                # Copies are merged from the answers without another request.
                self.assertEqual(read.await_count, 2)
            blue.status = "ready"

            def change():
                self.f.service.options = dict(self.f.service.options)

            failed = await self.call("search", kind="agenda", **SPAN, error=True)
        self.assertEqual(failed["status"], "no_access")

    async def test_openings_need_every_role_until_the_end(self):
        original = calendars.async_common_slots
        handles = [
            (await self.call("search", kind="calendars", account=name))["items"][0]["calendar"]
            for name in ("blue", "green")
        ]
        # A Yandex calendar has no role of its own, so a refusal resets the account.
        for lost, other in (("blue", "green"), ("green", "blue")):
            async def revoke(hass, user, refs, *args, **kwargs):
                result = await original(hass, user, refs, *args, **kwargs)
                if refs[0].account == other:
                    await asyncio.sleep(0.05)
                    self.f.providers[lost].runtime_data.reset_calendars()
                return result

            with self.subTest(lost=lost), patch.object(
                calendars, "async_common_slots", side_effect=revoke,
            ) as read:
                found = await self.call("availability", **SPAN, minutes=30)
                self.assertEqual(found["accounts"], [other])
                self.assertEqual(found["not_checked"], {lost: "no_access"})
                read.reset_mock()
                failed = await self.call(
                    "availability", **SPAN, minutes=30, calendars=handles, error=True,
                )
                self.assertEqual(failed["status"], "no_access")
                # Each account has its own time limit.
                self.assertEqual(read.await_count, 2)

    async def test_chosen_calendars_of_two_accounts_are_read_side_by_side(self):
        handles = [
            (await self.call("search", kind="calendars", account=name))["items"][0]["calendar"]
            for name in ("blue", "green")
        ]
        together = asyncio.Barrier(2)
        for method, tool, extra in (
            ("async_agenda", "search", {"kind": "agenda"}),
            ("async_common_slots", "availability", {"minutes": 30}),
        ):
            original = getattr(calendars, method)

            async def wait(*args, **kwargs):
                # A serial read would never let the second one arrive.
                async with asyncio.timeout(2):
                    await together.wait()
                return await original(*args, **kwargs)

            with self.subTest(tool=tool), patch.object(calendars, method, wait):
                found = await self.call(tool, **SPAN, **extra, calendars=handles)
                self.assertEqual(found["status"], "ok")
                self.assertNotIn("not_checked", found)

    async def test_one_lost_calendar_does_not_hide_the_others(self):
        self.f.blue.existing()
        self.add_calendar("team@example.invalid")
        for number in range(25):
            self.add_calendar(f"more-{number}@example.invalid")
        await self.f.restart()
        agenda, slots = calendars.async_agenda, calendars.async_common_slots

        def only_primary(original):
            async def read(hass, user, refs, *args, **kwargs):
                if any(ref.calendar == "team@example.invalid" for ref in refs):
                    return calendars.Result("denied")
                if any(ref.calendar.startswith("more-") for ref in refs):
                    return calendars.Result(
                        "ok", schedule.START, events=(),
                        slots=((START, END),) if original is slots else (),
                    )
                return await original(hass, user, refs, *args, **kwargs)
            return read

        with (
            patch.object(calendars, "async_agenda", side_effect=only_primary(agenda)),
            patch.object(calendars, "async_common_slots", side_effect=only_primary(slots)),
        ):
            for account in ({}, {"account": "blue"}):
                found = await self.agenda(**account)
                self.assertEqual([row["untrusted_title"] for row in found["items"]], ["Design"])
                self.assertEqual(found["not_checked"], {"blue": "denied"})
            free = await self.call("availability", **SPAN, minutes=30)
        self.assertEqual((free["slots"], free["accounts"]), ([], ["green"]))
        self.assertEqual(free["not_checked"], {"blue": "denied"})

    async def test_availability_covers_every_account(self):
        minutes = (schedule.END - schedule.START) // timedelta(minutes=1)
        free = await self.call("availability", **SPAN, minutes=minutes)
        self.assertEqual((free["slots"], free["accounts"]), ([[START, END]], ["blue", "green"]))
        self.f.green.existing()
        busy = await self.call("availability", **SPAN, minutes=minutes)
        self.assertEqual(busy["slots"], [])
        blue = await self.call("availability", **SPAN, minutes=minutes, account="blue")
        self.assertEqual((blue["slots"], blue["accounts"]), ([[START, END]], ["blue"]))

    async def test_colleague_needs_only_a_name(self):
        self.profile("green")["hint"] = "Home calendar"
        await self.f.restart()
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual((found["email"], found["account"]), (schedule.GUEST, "blue"))
        free = await self.call(
            "availability", **SPAN, minutes=30, people=[found["person"]],
        )
        self.assertEqual(free["slots"], [[START, END]])
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])
        fields = dict(action="create", title="Review", start=START, minutes=30, people=[found["person"]])
        listed = await self.call("search", kind="calendars", people=fields["people"])
        suggested, = [row for row in listed["items"] if row.get("suggested")]
        self.assertEqual((suggested["account"], suggested["suggested_by"]), ("blue", "contact"))
        for account, named in (("blue", {}), ("green", {"account": "home"})):
            pending = await self.call("prepare", **fields, **named)
            self.assertEqual(pending["status"], "pending")
            self.assertEqual(pending["account"], account)
            self.assertIn("calendar_label", pending)
            self.assertIn(schedule.GUEST, self.f.sent[-1]["message"])
            proposal = self.f.book.data["pending"][0]["proposal"]
            proof, = proposal["meeting"]["proofs"]
            self.assertEqual(proposal["account"], account)
            self.assertEqual(tuple(proof[4:]), () if account == "blue" else ("blue",))
            await self.f.tap("Reject")
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_merged_books_rank_by_domain_and_keep_a_live_proof(self):
        await self.carddav_rows(("one", ["Lee"], [schedule.GUEST]))
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(found["accounts"], ["blue", "green"])
        person = found["person"]
        fields = dict(action="create", title="Review", start=START, minutes=30, people=[person])
        listed = await self.call("search", kind="calendars", people=[person])
        suggested, = [item for item in listed["items"] if item.get("suggested")]
        self.assertEqual((suggested["account"], suggested["suggested_by"]), ("green", "domain"))
        self.assertEqual((await self.call("prepare", **fields))["account"], "green")
        await self.f.tap("Reject")

        blue = self.f.providers["blue"]
        blue.data["operations"].remove("contacts_read")
        listed = await self.call("search", kind="calendars", people=[person])
        suggested, = [item for item in listed["items"] if item.get("suggested")]
        self.assertEqual((suggested["account"], suggested["suggested_by"]), ("green", "contact"))
        pending = await self.call("prepare", **fields)
        self.assertEqual((pending["status"], pending["account"]), ("pending", "green"))
        proof, = self.f.book.data["pending"][0]["proposal"]["meeting"]["proofs"]
        self.assertEqual(len(proof), 4)
        self.assertEqual(proof[1], "contacts")
        await self.f.tap("Reject")

    async def test_invitation_choice_for_disjoint_books_and_shared_candidates(self):
        other = "alex@example.com"
        await self.carddav_rows(("one", ["Lee"], [schedule.GUEST]), ("two", ["Alex"], [other]))
        self.f.blue.use_primary_calendar()
        self.f.blue.expected_guests.add(other)
        self.f.green.expected_guests.add(other)
        lee = (await self.call("search", kind="contact", query="Lee"))["person"]
        alex = (await self.call("search", kind="contact", query="Alex"))["person"]
        fields = dict(action="create", title="Review", start=START, minutes=30, people=[lee])
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        self.assertEqual([(row["account"], row["candidate"]) for row in choice["choices"]], [
            ("blue", True), ("green", True),
        ])
        only_blue = (await self.call("search", kind="contact", query="Lee", account="blue"))["person"]
        disjoint = await self.call("prepare", **{**fields, "people": [only_blue, alex]})
        self.assertEqual(disjoint["status"], "choose_account")
        self.assertEqual([row["account"] for row in disjoint["choices"]], ["blue", "green"])
        self.assertFalse(self.f.sent)
        pending = await self.call("prepare", **{**fields, "people": [lee, alex]})
        self.assertEqual((pending["status"], pending["account"]), ("pending", "green"))
        await self.f.tap("Reject")

    async def test_typed_address_uses_only_an_organization_domain(self):
        self.assertIn("gmail.com", assist_scope._PUBLIC_MAIL)
        self.enterContext(patch.object(assist_scope, "_PUBLIC_MAIL", assist_scope._PUBLIC_MAIL | {"example.net"}))
        green = self.f.providers["green"].runtime_data
        for email, own_email, expected in (
            ("guest@example.com", "host@example.com", "green"),
            ("guest@example.net", "host@example.net", None),
        ):
            with self.subTest(email=email):
                green._verify.return_value = own_email
                self.f.green.expected_guests.add(email)
                person = (await self.call("search", kind="contact", query=email, confirmed_email=email))["person"]
                fields = dict(action="create", title="Review", start=START, minutes=30, people=[person])
                listed = await self.call("search", kind="calendars", people=[person])
                pending = await self.call("prepare", **fields)
                suggested = [row for row in listed["items"] if row.get("suggested")]
                if expected:
                    self.assertEqual([(row["account"], row["suggested_by"]) for row in suggested], [(expected, "domain")])
                    self.assertEqual(pending["account"], expected)
                    await self.f.tap("Reject")
                else:
                    self.assertEqual(suggested, [])
                    self.assertEqual(pending["status"], "choose_account")

    async def test_invitation_chooses_only_accounts_with_free_busy(self):
        self.f.providers["green"].data["operations"].remove("free_busy")
        await self.f.restart()
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        fields = dict(action="create", title="Review", start=START, minutes=30)
        solo = await self.call("prepare", **fields)
        self.assertEqual([choice["account"] for choice in solo["choices"]], ["blue", "green"])
        pending = await self.call("prepare", **fields, people=[person])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.f.book.data["pending"][0]["proposal"]["account"], "blue")

        self.f.providers["blue"].data["operations"].remove("free_busy")
        denied = await self.call("prepare", **fields, people=[person], error=True)
        self.assertEqual(denied["status"], "no_access")

    async def test_yandex_invitation_requires_scope_and_verified_organizer(self):
        blue, green = (self.f.providers[name] for name in ("blue", "green"))
        token = green.data["token"]
        original_scope = token["scope"]
        for grant, email in ((False, schedule.HOST), (True, None)):
            with self.subTest(grant=grant, email=email):
                token["scope"] = " ".join(
                    scope for scope in original_scope.split() if grant or scope != EMAIL
                )
                await self.f.restart()
                green.runtime_data._verify.return_value = email
                listed = await self.call("search", kind="calendars")
                google, yandex = listed["items"]
                self.assertIs(google["can_invite"], True)
                self.assertIs(yandex["can_propose"], True)
                self.assertNotIn("can_invite", yandex)

                fields = dict(action="create", title="Review", start=START, minutes=30)
                solo = await self.call("prepare", **fields)
                self.assertEqual([choice["account"] for choice in solo["choices"]], ["blue", "green"])
                person = (await self.call("search", kind="contact", account="blue", query="Lee"))["person"]
                fields["people"] = [person]
                named = await self.call("prepare", **fields, account="green", error=True)
                self.assertEqual(named["status"], "yandex_organizer")
                self.assertIn("another account", named["hint"])
                pending = await self.call("prepare", **fields)
                self.assertEqual(pending["status"], "pending")
                self.assertEqual(self.f.book.data["pending"][0]["proposal"]["account"], "blue")
                await self.f.tap("Reject")

                operations = [op for op in blue.data["operations"] if op != "free_busy"]
                with patch.dict(blue.data, operations=operations):
                    denied = await self.call("prepare", **fields, error=True)
                self.assertEqual(denied["status"], "yandex_organizer")

    async def test_yandex_invitation_candidate_is_verified_when_listed_after_restart(self):
        fields = dict(action="create", title="Review", start=START, minutes=30)
        for email in (schedule.HOST, None):
            with self.subTest(verified_address=bool(email)):
                await self.f.restart()
                runtime = self.f.providers["green"].runtime_data
                runtime._verify.return_value = email
                person = (await self.call("search", kind="contact", account="blue", query="Lee"))["person"]
                self.assertEqual(runtime.status, "unchecked")

                choice = await self.call("prepare", **fields, people=[person])
                runtime._verify.assert_awaited()
                self.assertEqual((choice["status"], choice["account"]), ("pending", "blue"))
                await self.f.tap("Reject")

                listed = await self.call("search", kind="calendars", account="green")
                calendar, = listed["items"]
                self.assertIs(calendar["can_propose"], True)
                self.assertEqual(calendar.get("can_invite", False), bool(email))

    async def test_yandex_invitation_retries_after_an_organizer_check_outage(self):
        blue, green = (self.f.providers[name] for name in ("blue", "green"))
        blue.data["operations"].remove("free_busy")
        person = (await self.call("search", kind="contact", account="blue", query="Lee"))["person"]
        fields = dict(action="create", title="Review", start=START, minutes=30, people=[person])

        verify = green.runtime_data._verify
        verify.side_effect = Problem("unavailable")
        for _ in range(2):
            denied = await self.call("prepare", **fields, error=True)
            self.assertEqual(denied["status"], "unavailable")
        verify.side_effect = None
        pending = await self.call("prepare", **fields)
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.f.book.data["pending"][0]["proposal"]["account"], "green")

    async def test_invitation_excludes_destination_owner_without_contact_access(self):
        other = schedule.harness.user()
        self.f.users[other.id] = other
        self.profile("green")["owner_id"] = other.id
        self.profile("green")["feature_read"]["calendars"].append(other.id)
        self.profile("green")["feature_read"]["contacts"].remove(self.user.id)
        options = self.f.service.options
        options["telegram_channels"].update(
            schedule.harness.telegram_options(other.id, schedule.harness.private_chat())["telegram_channels"]
        )
        await self.f.restart()
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        listed = await self.call("search", kind="calendars", people=[person])
        blue, green = listed["items"]
        self.assertIs(blue["can_invite"], True)
        self.assertIs(green["can_propose"], True)
        self.assertNotIn("can_invite", green)
        fields = dict(action="create", title="Review", start=START, minutes=30)
        solo = await self.call("prepare", **fields)
        self.assertEqual([choice["account"] for choice in solo["choices"]], ["blue", "green"])
        pending = await self.call("prepare", **fields, calendar=blue["calendar"], people=[person])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.f.book.data["pending"][0]["proposal"]["account"], "blue")
        denied = await self.call("prepare", **fields, account="green", people=[person], error=True)
        self.assertEqual(denied["status"], "no_access")
        self.assertIn("guest's address book", denied["hint"])
        self.assertIn("another account", denied["hint"])
        await self.f.tap("Reject")
        literal = await self.call(
            "search", kind="contact", source="email", query=schedule.GUEST,
            confirmed_email=schedule.GUEST,
        )
        listed = await self.call("search", kind="calendars", account="green", people=[literal["person"]])
        self.assertIs(listed["items"][0]["can_invite"], True)
        pending = await self.call("prepare", **fields, account="green", people=[literal["person"]])
        self.assertEqual(pending["status"], "pending")

    async def test_invitation_excludes_owner_without_access_to_their_own_contacts(self):
        self.add_calendar("team@example.invalid")
        other = schedule.harness.user()
        self.f.users[other.id] = other
        self.profile("blue")["owner_id"] = other.id
        self.profile("blue")["feature_read"]["calendars"].append(other.id)
        self.profile("green")["feature_read"]["contacts"].append(other.id)
        self.f.service.options["telegram_channels"].update(
            schedule.harness.telegram_options(other.id, schedule.harness.private_chat())["telegram_channels"]
        )
        await self.f.restart()
        person = (await self.call("search", kind="contact", query="Lee", account="blue"))["person"]
        listed = await self.call("search", kind="calendars", account="blue", people=[person])
        self.assertEqual(len(listed["items"]), 2)
        for calendar in listed["items"]:
            self.assertIs(calendar["can_propose"], True)
            self.assertNotIn("can_invite", calendar)
        fields = dict(action="create", title="Review", start=START, minutes=30)
        solo = await self.call("prepare", **fields)
        self.assertEqual([choice["account"] for choice in solo["choices"]], ["blue", "green"])
        denied = await self.call("prepare", **fields, account="blue", people=[person], error=True)
        self.assertEqual(denied["status"], "no_access")
        self.assertIn("guest's address book", denied["hint"])
        self.assertIn("another account", denied["hint"])
        pending = await self.call("prepare", **fields, people=[person])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.f.book.data["pending"][0]["proposal"]["account"], "green")
        await self.f.tap("Reject")
        self.profile("green")["feature_read"]["contacts"].remove(self.f.owner.id)
        self.profile("blue")["feature_read"]["contacts"].remove(self.f.owner.id)
        await self.f.restart()
        person = (await self.call("search", kind="contact", query="Lee", account="blue"))["person"]
        named = await self.call("prepare", **fields, account="blue", people=[person], error=True)
        automatic = await self.call("prepare", **fields, people=[person], error=True)
        self.assertEqual(automatic["status"], "no_access")
        self.assertEqual(automatic["hint"], named["hint"])

    async def test_invitation_preserves_selected_spelling_when_destination_has_another_copy(self):
        guest = schedule.GUEST
        lookup = await self.carddav_rows(("other", ["Lee"], [guest.lower()]))
        fields = dict(action="create", title="Review", start=START, minutes=30, account="green")
        self.f.green.expected_guests.add(guest.lower())
        for copy, expected_book in ((guest.lower(), ["blue"]), (guest, [])):
            with self.subTest(copy=copy):
                lookup.return_value = [("other", ["Lee"], [copy])]
                found = await self.call("search", kind="contact", query="Lee")
                person = next(row["person"] for row in found["matches"] if row["account"] == "blue")
                pending = await self.call("prepare", **fields, people=[person])
                self.assertEqual(pending["status"], "pending")
                proposal = self.f.book.data["pending"][0]["proposal"]
                self.assertEqual(proposal["attendees"], [guest])
                self.assertEqual(proposal["meeting"]["proofs"][0][4:], expected_book)
                await self.f.tap("Reject")

    async def test_different_spelling_cannot_supply_the_calendar_owners_contact_proof(self):
        other = schedule.harness.user()
        self.f.users[other.id] = other
        green = self.profile("green")
        green["owner_id"] = other.id
        for feature in ("calendars", "contacts"):
            green["feature_read"][feature].append(other.id)
        self.f.service.options["telegram_channels"].update(
            schedule.harness.telegram_options(other.id, schedule.harness.private_chat())["telegram_channels"]
        )
        await self.f.restart()
        await self.carddav_rows(("other", ["Lee"], [schedule.GUEST.lower()]))
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(found["account"], "blue")
        person = found["person"]
        listed = await self.call("search", kind="calendars", people=[person])
        blue, green = listed["items"]
        self.assertTrue(blue["can_invite"])
        self.assertNotIn("can_invite", green)
        failed = await self.call(
            "prepare", action="create", title="Review", start=START, minutes=30,
            account="green", people=[person], error=True,
        )
        self.assertEqual(failed["status"], "no_access")
        self.assertIn("guest's address book", failed["hint"])

    async def test_reset_invitation_calendar_ranks_only_accounts_with_the_current_owner(self):
        other = schedule.harness.user()
        self.f.users[other.id] = other
        green = self.profile("green")
        green["owner_id"] = other.id
        for feature in ("calendars", "contacts"):
            green["feature_read"][feature].append(other.id)
        self.f.service.options["telegram_channels"].update(
            schedule.harness.telegram_options(other.id, schedule.harness.private_chat())["telegram_channels"]
        )
        await self.f.restart()
        await self.carddav_rows(("lee", ["Lee"], [schedule.GUEST]))
        person = (await self.call("search", kind="contact", query="Lee", account="green"))["person"]
        fields = dict(action="create", title="Review", start=START, minutes=30, people=[person])
        listed = await self.call("search", kind="calendars", people=[person])
        suggested, = [row for row in listed["items"] if row.get("suggested")]
        self.assertEqual(suggested["account"], "green")
        pending = await self.call("prepare", **fields, account="blue")
        revised = await self.call("prepare", action="revise", request=pending["request"], calendar="")
        self.assertEqual((revised["revised"], revised["request"], revised["account"]), (
            True, pending["request"], "blue",
        ))
        await self.f.tap("Reject")

    async def test_literal_guests_work_directly_in_search_availability_and_prepare(self):
        self.f.blue.use_primary_calendar()
        self.f.providers["green"].runtime_data._verify.return_value = "host@other.example.invalid"
        guest = schedule.GUEST
        typed = guest.replace("@example.invalid", "@EXAMPLE.INVALID")
        found = await self.call("search", kind="calendars", people=[typed])
        suggested, = [row for row in found["items"] if row.get("suggested")]
        self.assertEqual((suggested["account"], suggested["suggested_by"]), ("blue", "domain"))
        free = await self.call("availability", **SPAN, minutes=30, people=[typed])
        self.assertEqual(free["people_slots"], [[START, END]])
        self.assertEqual(self.f.blue.busy_queries, [guest])
        fields = dict(action="create", title="Review", start=START, minutes=30)
        solo = await self.call("prepare", **fields, account="blue")
        revised = await self.call("prepare", action="revise", request=solo["request"], people=[typed])
        self.assertTrue(revised["revised"])
        proposal = self.f.book.data["pending"][0]["proposal"]
        self.assertEqual(proposal["meeting"]["proofs"], [[guest, "email", guest, ""]])
        await self.f.tap("Reject")
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        pending = await self.call("prepare", **fields, people=[typed, person], error=True)
        self.assertEqual(pending["status"], "invalid_meeting")
        pending = await self.call("prepare", **fields, people=[typed])
        self.assertEqual((pending["status"], pending["account"]), ("pending", "blue"))
        proposal = self.f.book.data["pending"][0]["proposal"]
        self.assertEqual(proposal["meeting"]["proofs"], [[guest, "email", guest, ""]])
        self.assertIn(guest, self.f.sent[-1]["message"])
        await self.f.tap("Reject")
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_create_misplaced_guest_fields_point_to_people(self):
        for key in ("to", "cc", "query", "email", "confirmed_email"):
            with self.subTest(key=key):
                value = [schedule.GUEST] if key in ("to", "cc") else schedule.GUEST
                result = await self.call(
                    "prepare", action="create", title="Review", start=START, minutes=30,
                    error=True, **{key: value},
                )
                self.assertEqual(result["status"], "invalid_arguments")
                self.assertIn("people", result["hint"])
        self.assertFalse(self.f.sent)

    async def test_invitation_accepts_literal_addresses_from_different_accounts(self):
        self.f.blue.use_primary_calendar()
        first = await self.call(
            "search", kind="contact", source="email",
            query=schedule.GUEST, confirmed_email=schedule.GUEST,
        )
        self.assertEqual((first["status"], first["email"]), ("ok", schedule.GUEST))
        other = "second@example.invalid"
        second = await self.call(
            "search", kind="contact", account="green", source="email",
            query=other, confirmed_email=other,
        )
        for backend in (self.f.blue, self.f.green):
            backend.expected_guests.add(other)
        fields = dict(
            action="create", title="Review", start=START, minutes=30,
            people=[first["person"], second["person"]],
        )
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        self.assertEqual([item["account"] for item in choice["choices"]], ["blue", "green"])
        for account in ("blue", "green"):
            with self.subTest(account=account):
                pending = await self.call("prepare", **fields, account=account)
                self.assertEqual(pending["status"], "pending")
                proposal = self.f.book.data["pending"][0]["proposal"]
                self.assertEqual(proposal["account"], account)
                for email in (schedule.GUEST, other):
                    self.assertIn(email, self.f.sent[-1]["message"])
                await self.f.tap("Reject")
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_invitation_skips_the_calendar_that_belongs_to_the_guest(self):
        second = "second@example.invalid"
        await self.f.restart()
        self.f.providers["green"].runtime_data._verify.return_value = second
        for address, own, other in ((schedule.HOST, "blue", "green"), (second, "green", "blue")):
            with self.subTest(own=own):
                getattr(self.f, other).expected_guests.add(address)
                guest = await self.call(
                    "search", kind="contact", source="email", query=address, confirmed_email=address,
                )
                fields = dict(
                    action="create", title="Review", start=START, minutes=30, people=[guest["person"]],
                )
                listed = await self.call("search", kind="calendars", people=fields["people"])
                offered, = [item for item in listed["items"] if item.get("can_invite")]
                self.assertEqual(offered["account"], other)
                pending = await self.call("prepare", **fields, calendar=offered["calendar"])
                self.assertEqual(pending["status"], "pending")
                await self.f.tap("Reject")
                pending = await self.call("prepare", **fields)
                self.assertEqual(pending["status"], "pending")
                self.assertEqual(self.f.book.data["pending"][0]["proposal"]["account"], other)
                await self.f.tap("Reject")
                excluded, = [item for item in listed["items"] if item["account"] == own]
                self.assertIs(excluded["can_propose"], True)
                denied = await self.call("prepare", **fields, calendar=excluded["calendar"], error=True)
                self.assertEqual(denied["status"], "clarify_person")

    async def test_revision_recovers_after_an_address_book_outage(self):
        other = "second@example.invalid"
        await self.carddav_rows(("two", ["Alex"], [other]))
        self.f.blue.expected_guests.add(other)
        alex = (await self.call("search", kind="contact", query="Alex", account="green"))["person"]
        pending = await self.call(
            "prepare", action="create", title="Review", start=START, minutes=30, people=[alex], account="blue",
        )
        key = pending["request"]
        green = self.f.providers["green"]
        runtime = green.runtime_data
        for changes, down in (
            ({"title": "Updated"}, False),
            ({"people": []}, True),
            ({"people": [alex]}, False),
        ):
            with self.subTest(changes=changes):
                runtime._check_card.side_effect = Problem("contact_server")
                await runtime.check(self.hass, green)
                self.assertTrue(runtime._card_failed)
                item, = (await self.call("status"))["items"]
                if changes != {"people": [alex]}:
                    self.assertEqual(item["status"], "withdraw_only")
                    self.assertNotIn("untrusted_values", item)
                if not down:
                    failed = await self.call("prepare", action="revise", request=key, **changes, error=True)
                    self.assertNotEqual(failed["status"], "pending")
                    runtime._check_card.side_effect = None
                result = await self.call("prepare", action="revise", request=key, **changes)
                self.assertEqual((result["request"], result["revised"]), (key, True))
                item, = (await self.call("status"))["items"]
                for name, value in changes.items():
                    self.assertEqual(item["untrusted_values"][name], [other] if value == [alex] else value)
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_revision_adds_a_guest_from_the_same_account_after_an_outage(self):
        other = "second@example.invalid"
        await self.carddav_rows(("two", ["Alex"], [other]))
        self.f.green.expected_guests.add(other)
        alex = (await self.call("search", kind="contact", query="Alex", account="green"))["person"]
        key = (await self.call(
            "prepare", action="create", title="Review", start=START, minutes=30, account="green",
        ))["request"]
        green = self.f.providers["green"]
        runtime = green.runtime_data
        for changes in ({"people": [alex]}, {"people": [alex], "calendar": ""}):
            with self.subTest(changes=changes):
                runtime._check_card.side_effect = Problem("contact_server")
                await runtime.check(self.hass, green)
                self.assertTrue(runtime._card_failed)
                runtime._check_card.side_effect = None
                result = await self.call("prepare", action="revise", request=key, **changes)
                self.assertEqual((result["account"], result["revised"]), ("green", True))
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_removing_a_guest_ignores_an_identity_outage_of_their_book(self):
        other = "second@example.invalid"
        await self.carddav_rows(("two", ["Alex"], [other]))
        self.f.blue.expected_guests.add(other)
        alex = (await self.call("search", kind="contact", query="Alex", account="green"))["person"]
        key = (await self.call(
            "prepare", action="create", title="Review", start=START, minutes=30, people=[alex], account="blue",
        ))["request"]
        green = self.f.providers["green"]
        green.runtime_data.status = "unavailable"
        with patch.dict(green.data, operations=["calendar_read"]):
            denied = await self.call("prepare", action="revise", request=key, people=[], error=True)
            self.assertEqual(denied["status"], "no_access")
        result = await self.call("prepare", action="revise", request=key, people=[])
        self.assertEqual((result["request"], result["revised"]), (key, True))
        item, = (await self.call("status"))["items"]
        self.assertEqual(item["untrusted_values"]["people"], [])

    async def test_people_in_two_accounts_have_common_and_individual_coverage(self):
        other = "second@example.invalid"
        await self.carddav_rows(("two", ["Alex"], [other]))
        self.f.green.expected_guests.add(other)
        lee = (await self.call("search", kind="contact", query="Lee", account="blue"))["person"]
        alex = (await self.call("search", kind="contact", query="Alex", account="green"))["person"]
        fields = dict(**SPAN, minutes=30, people=[alex, lee])
        self.f.blue.busy = True
        free = await self.call("availability", **fields)
        self.assertEqual((free["slots"], free["people_slots"]), ([], []))
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])
        self.assertEqual(self.f.green.busy_queries, [other])
        self.f.blue.busy_error = "notFound"
        partial = await self.call("availability", **fields)
        self.assertEqual((partial["people_slots"], partial["unchecked"]), ([[START, END]], [lee]))
        self.f.blue.busy_error, self.f.blue.partial = None, True
        partial = await self.call("availability", **fields)
        self.assertEqual((partial["people_slots"], partial["unchecked"]), ([[START, END]], [lee]))
        self.assertEqual(partial["people_status"], "partial")
        self.f.blue.busy = self.f.blue.partial = False
        entry = self.f.providers["blue"]
        with patch.dict(entry.data, operations=["calendar_list", "calendar_read", "free_busy", "calendar_write"]):
            partial = await self.call("availability", **fields)
            shared_route = await self.call("availability", **fields, account="green")
        self.assertEqual((partial["people_slots"], partial["unchecked"]), ([[START, END]], [lee]))
        self.assertEqual(partial["people_status"], "no_access")
        self.assertEqual((shared_route["people_slots"], shared_route["unchecked"]), ([[START, END]], [lee]))
        self.assertEqual(shared_route["people_status"], "no_access")
        await entry.runtime_data.check(self.hass, entry)
        pending = await self.call(
            "prepare", action="create", title="Review", start=START, minutes=30,
            account="green", people=[alex, lee],
        )
        self.assertEqual(pending["status"], "pending")
        proofs = self.f.book.data["pending"][0]["proposal"]["meeting"]["proofs"]
        self.assertEqual({proof[0]: tuple(proof[4:]) for proof in proofs}, {schedule.GUEST: ("blue",), other: ()})

    async def test_guest_prefers_own_free_busy_account_outside_selected_calendars(self):
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        listed = await self.call("search", kind="calendars", account="green")
        calendar = listed["items"][0]["calendar"]
        self.f.blue.busy = True
        found = await self.call("availability", **SPAN, minutes=30, calendar=calendar, people=[person])
        self.assertEqual(found["accounts"], ["green"])
        self.assertEqual((found["slots"], found["people_slots"]), ([], []))
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])
        self.assertEqual(self.f.green.busy_queries, [])

        literal = (await self.call(
            "search", kind="contact", account="blue", source="email",
            query=schedule.GUEST, confirmed_email=schedule.GUEST,
        ))["person"]
        found = await self.call(
            "availability", **SPAN, minutes=30, calendar=calendar, people=[person, literal],
        )
        self.assertEqual(found["people_slots"], [])
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST] * 2)
        self.assertEqual(self.f.green.busy_queries, [schedule.GUEST])

    async def test_guest_free_busy_source_does_not_need_event_read_access(self):
        entry = self.f.providers["blue"]
        operations = ["contacts_read", "free_busy"]
        entry.data = {
            **entry.data, "operations": operations,
            "token": {**entry.data["token"], "scope": " ".join(scopes("google", operations))},
        }
        await self.f.restart()
        self.f.blue.busy = True
        person = (await self.call("search", kind="contact", query="Lee", account="blue"))["person"]
        found = await self.call(
            "availability", **SPAN, minutes=30, account="green", people=[person],
        )
        self.assertEqual(found["accounts"], ["green"])
        self.assertEqual((found["slots"], found["people_slots"]), ([], []))
        self.assertEqual(self.f.blue.busy_queries, [schedule.GUEST])
        self.assertEqual(self.f.green.busy_queries, [])

    async def test_contacts_only_guest_uses_the_selected_calendars_free_busy(self):
        self.profile("blue")["feature_read"]["calendars"] = []
        entry = self.f.providers["blue"]
        operations = ["contacts_read"]
        entry.data = {
            **entry.data, "operations": operations,
            "token": {**entry.data["token"], "scope": " ".join(scopes("google", operations))},
        }
        await self.f.restart()
        listed = await self.call("search", kind="calendars", account="blue")
        contact_only, = listed["items"]
        self.assertTrue(contact_only["contact_only"])
        self.assertNotIn("can_propose", contact_only)
        person = (await self.call("search", kind="contact", query="Lee", account="blue"))["person"]
        listed = await self.call("search", kind="calendars", account="green")
        calendar = listed["items"][0]["calendar"]
        fields = dict(**SPAN, minutes=30, people=[person])
        for selection in ({"account": "green"}, {"calendar": calendar}, {}):
            with self.subTest(selection=selection):
                found = await self.call("availability", **fields, **selection)
                self.assertEqual(found["accounts"], ["green"])
                self.assertEqual(found["slots"], [[START, END]])
                self.assertEqual(found["people_slots"], [[START, END]])
                self.assertNotIn("unchecked", found)
        self.assertEqual(self.f.blue.busy_queries, [])
        self.assertEqual(self.f.green.busy_queries, [schedule.GUEST] * 3)
        self.f.blue.contacts = [dict(schedule.CONTACT, resourceName="changed")]
        changed = await self.call("availability", **fields, account="green", error=True)
        self.assertEqual(changed["status"], "clarify_person")
        self.assertEqual(self.f.green.busy_queries, [schedule.GUEST] * 3)

    async def test_watch_retry_rechecks_the_cross_account_address_book_grant(self):
        self.profile("blue")["feature_read"]["calendars"] = []
        await self.f.restart()
        owner = self.f.owner.id
        person = (await self.call("search", kind="contact", query="Lee", account="blue", user=owner))["person"]
        fields = dict(**SPAN, minutes=30, account="green", people=[person])
        calls = []
        runtime = self.f.providers["blue"].runtime_data
        common_slots = calendars.async_common_slots

        async def outage_after_lookup(hass, user, refs, guests, *args, **kwargs):
            if guests:
                runtime.status, runtime.granted = "unavailable", ()
            return await common_slots(hass, user, refs, guests, *args, **kwargs)

        with patch.object(calendars, "async_common_slots", side_effect=outage_after_lookup):
            found, error = await assist.async_call(
                self.hass, NS(user_id=owner), "availability", fields, calls=calls,
            )
        self.assertFalse(error, found)
        self.assertEqual(found["accounts"], ["green"])
        self.assertEqual(found["people_slots"], [[START, END]])
        evidence = watch_reads.Evidence()
        evidence.pin(calls)
        evidence.check()
        snapshot = json.loads(json.dumps(evidence.snapshot()))
        contacts, = [proof for proof in snapshot["reads"] if proof["account"] == "blue"]
        self.assertEqual((contacts["feature"], contacts["operations"], contacts["positions"]),
                         ("contacts", ["contacts_read"], []))
        retry = watch_reads.Evidence.restore(self.hass, owner, snapshot, sources=["availability"])
        retry.check()

        self.profile("blue")["feature_read"]["contacts"].remove(owner)
        await self.f.restart()
        with self.assertRaisesRegex(Problem, "no_access"):
            retry.check()

    async def test_ambiguous_book_offers_redacted_full_names_and_preserves_other_matches(self):
        lookup = await self.carddav_rows()
        second_name = "Leon Franks (name@example.invalid)"
        self.f.blue.contacts = [schedule.CONTACT, dict(
            schedule.CONTACT, resourceName="people/2", names=[{"displayName": second_name}],
        )]
        found = await self.call("search", kind="contact", query="Lee", account="blue")
        self.assertEqual(found["status"], "clarify_person")
        self.assertEqual(found["suggestions"], ["Leslie Reed", "Leon Franks ([redacted])"])
        self.assertNotIn("name@example.invalid", json.dumps(found))
        self.assertNotIn("person", found)
        self.assertEqual(
            [choice["untrusted_name"] for choice in found["choices"]], found["suggestions"],
        )
        lookup.return_value = [("other", ["Lee"], ["other@example.invalid"])]
        combined = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(combined["status"], "clarify_person")
        self.assertEqual(combined["suggestions"], found["suggestions"])
        self.assertEqual([match["account"] for match in combined["matches"]], ["green"])
        self.assertEqual([choice["account"] for choice in combined["choices"]], ["blue", "blue"])

    async def test_first_name_matches_show_redacted_card_names_across_books(self):
        self.f.blue.contacts = [dict(schedule.CONTACT, names=[{
            "displayName": "Alex Kim (work@example.invalid)", "givenName": "Alex",
        }])]
        await self.carddav_rows((
            "other", ["Alex Park (home@example.invalid)", "Alex"], ["other@example.invalid"],
        ))
        found = await self.call("search", kind="contact", query="Alex")
        self.assertEqual(found["status"], "clarify_person")
        self.assertEqual([
            (match["account"], match["untrusted_name"], match["email"]) for match in found["matches"]
        ], [
            ("blue", "Alex Kim ([redacted])", schedule.GUEST),
            ("green", "Alex Park ([redacted])", "other@example.invalid"),
        ])
        self.assertTrue(all(len(match["person"]) == 32 for match in found["matches"]))
        self.assertNotIn("work@example.invalid", json.dumps(found))
        self.assertNotIn("home@example.invalid", json.dumps(found))

    async def test_phone_only_card_still_counts_toward_ambiguity_in_its_book(self):
        self.f.blue.contacts.append(dict(
            schedule.CONTACT, resourceName="people/2", names=[{"displayName": "Leon Franks"}],
            emailAddresses=[], phoneNumbers=[{"value": "+10000000000"}],
        ))
        found = await self.call("search", kind="contact", query="Lee", account="blue")
        self.assertEqual(found["status"], "clarify_person")
        self.assertEqual(found["suggestions"], ["Leslie Reed", "Leon Franks"])
        self.assertNotIn("person", found)
        self.assertEqual([choice["email"] for choice in found["choices"]], [schedule.GUEST])

    async def test_same_full_name_choice_needs_the_selected_card_at_approval(self):
        selected_address = "other@example.invalid"
        first = schedule.CONTACT
        second = dict(first, resourceName="people/2", emailAddresses=[{"value": selected_address}])
        self.f.blue.contacts = [first, second]
        found = await self.call("search", kind="contact", query="Leslie Reed", account="blue")
        self.assertEqual(found["status"], "clarify_person")
        self.assertEqual(found["suggestions"], ["Leslie Reed"])
        self.assertEqual(
            [choice["email"] for choice in found["choices"]], [schedule.GUEST, selected_address],
        )
        self.f.blue.expected_guests.add(selected_address)
        person = found["choices"][1]["person"]
        pending = await self.call(
            "prepare", action="create", title="Review", start=START, minutes=30, account="blue",
            people=[person],
        )
        self.assertEqual(pending["status"], "pending")
        self.assertIn(selected_address, self.f.sent[-1]["message"])
        self.assertNotIn(schedule.GUEST, self.f.sent[-1]["message"])
        self.assertFalse(self.f.blue.writes)

        for change, rows in (
            ("changed", [first, dict(second, nicknames=[{"value": "Les"}])]),
            ("vanished", [dict(first, emailAddresses=second["emailAddresses"])]),
            ("lost address", [first, dict(second, emailAddresses=[])]),
        ):
            with self.subTest(change=change):
                self.f.blue.contacts = rows
                refused = await self.call(
                    "availability", **SPAN, account="blue", minutes=30, people=[person], error=True,
                )
                self.assertEqual(refused["status"], "clarify_person")
                await self.f.tap("Approve")
                self.assertFalse(self.f.blue.writes)
                self.assertFalse(self.f.blue.notifications)
                self.f.blue.contacts = [first, second]
                await self.f.open_request(self.f.book.data["pending"][0]["id"])

        await self.f.tap("Approve")
        (_, _, _, body, _), = self.f.blue.writes
        self.assertEqual(body["attendees"], [{"email": selected_address}])
        self.assertEqual(self.f.book.data["history"][0]["status"], "applied")

    async def test_exact_ambiguity_names_come_before_earlier_fuzzy_suggestions(self):
        fuzzy = [f"Leena {surname}" for surname in ("Adams", "Baker", "Cole", "Drew", "Finch")]
        self.f.blue.contacts = [
            dict(schedule.CONTACT, resourceName=f"people/{index}",
                 names=[{"displayName": name}], nicknames=[])
            for index, name in enumerate(fuzzy)
        ]
        earlier = await self.call("search", kind="contact", query="Lee", account="blue")
        self.assertEqual(earlier["suggestions"], fuzzy)
        await self.carddav_rows(
            ("one", ["Leslie Reed", "Lee"], [schedule.GUEST]),
            ("two", ["Leon Franks", "Lee"], ["other@example.invalid"]),
        )
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(found["status"], "clarify_person")
        self.assertEqual(found["suggestions"], ["Leslie Reed", "Leon Franks", *fuzzy[:3]])

    async def test_multiple_emails_return_selectable_address_choices(self):
        other = "other@example.invalid"
        card = dict(schedule.CONTACT, emailAddresses=[{"value": schedule.GUEST}, {"value": other}])
        self.f.blue.contacts = [card]
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(found["status"], "clarify_address")
        self.assertNotIn("person", found)
        self.assertEqual([
            (choice["account"], choice["source"], choice["email"]) for choice in found["choices"]
        ], [("blue", "contacts", schedule.GUEST), ("blue", "contacts", other)])
        self.assertTrue(all(len(choice["person"]) == 32 for choice in found["choices"]))
        self.f.blue.expected_guests.add(other)
        chosen = found["choices"][1]["person"]
        self.assertEqual((await self.call("availability", **SPAN, minutes=30, people=[chosen]))["slots"], [[START, END]])
        self.assertEqual(self.f.blue.busy_queries, [other])
        for changed in (
            dict(card, resourceName="people/2"),
            dict(card, names=[{"displayName": "Leslie Changed"}]),
            dict(card, emailAddresses=[{"value": other}, {"value": "new@example.invalid"}]),
            dict(card, emailAddresses=[{"value": schedule.GUEST}]),
        ):
            self.f.blue.contacts = [changed]
            error = await self.call("availability", **SPAN, minutes=30, people=[chosen], error=True)
            self.assertEqual(error["status"], "clarify_person")
        self.f.blue.contacts = [card]
        await self.carddav_rows(("other", ["Lee"], ["separate@example.invalid"]))
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(found["status"], "clarify_person")
        self.assertEqual(len(found["choices"]), 2)
        self.assertEqual([match["account"] for match in found["matches"]], ["green"])

    async def test_address_choices_distinguish_people_from_different_books(self):
        self.f.blue.contacts = [dict(schedule.CONTACT, emailAddresses=[
            {"value": schedule.GUEST}, {"value": "work@example.invalid"},
        ])]
        lookup = await self.carddav_rows((
            "two", ["Leon Franks (name@example.invalid)", "Lee"],
            [schedule.GUEST, "other@example.invalid"],
        ))
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(found["status"], "clarify_person")
        self.assertEqual(
            [(choice["account"], choice["untrusted_name"]) for choice in found["choices"]],
            [("blue", "Leslie Reed")] * 2 + [("green", "Leon Franks ([redacted])")] * 2,
        )
        self.assertNotIn("name@example.invalid", json.dumps(found))
        lookup.return_value = [(
            "copy", ["Leslie Reed", "Lee"], [schedule.GUEST.lower(), "Work@example.invalid"],
        )]
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(found["status"], "clarify_address")
        self.assertEqual(
            [(choice["account"], choice["untrusted_name"]) for choice in found["choices"]],
            [("blue", "Leslie Reed")] * 2 + [("green", "Leslie Reed")] * 2,
        )

    async def test_phone_only_matches_do_not_mask_an_address_in_another_book(self):
        self.f.blue.contacts = [dict(schedule.CONTACT, emailAddresses=[])]
        absent = await self.call("search", kind="contact", query="Lee")
        self.assertEqual(absent["status"], "unknown_person")
        self.assertTrue(absent["no_email"])
        self.assertEqual(absent["suggestions"], ["Leslie Reed"])
        self.assertNotIn("person", absent)
        await self.carddav_rows(("other", ["Lee"], [schedule.GUEST]))
        found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual((found["status"], found["account"], found["email"]), ("ok", "green", schedule.GUEST))
        self.assertNotIn("no_email", found)

    async def test_unknown_name_offers_similar_people_only(self):
        unknown = await self.call("search", kind="contact", query="Leslie")
        self.assertEqual(
            (unknown["status"], unknown["suggestions"]), ("unknown_person", ["Leslie Reed"]),
        )
        self.assertNotIn(schedule.GUEST, json.dumps(unknown))
        self.assertNotIn("person", unknown)
        self.f.blue.contacts = []
        nobody = await self.call("search", kind="contact", query="Nobody")
        self.assertEqual(set(nobody), {"status", "message"})
        literal = await self.call(
            "search", kind="contact", query="someone@example.invalid", error=True,
        )
        self.assertEqual(literal["status"], "clarify_address")

    async def test_event_handle_carries_its_account_calendar_and_scope(self):
        for backend in (self.f.blue, self.f.green):
            for recurring in (False, True):
                with self.subTest(account=backend.ref.account, recurring=recurring):
                    backend.original = ""
                    backend.existing(recurring=recurring)
                    row, = (await self.agenda())["items"]
                    pending = await self.call("prepare", action="cancel", event=row["event"])
                    self.assertEqual(pending["status"], "pending")
                    await self.f.tap("Reject")
                    other = "green" if backend.google else "blue"
                    wrong = await self.call(
                        "prepare", action="cancel", event=row["event"], account=other, error=True,
                    )
                    self.assertEqual(wrong["status"], "select_again")
                    backend.row = None
        self.assertFalse(self.f.blue.writes + self.f.green.writes)

    async def test_new_event_asks_only_when_several_targets_fit(self):
        fields = {"action": "create", "title": "Dentist", "start": START, "minutes": 30}
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        self.assertEqual([c["account"] for c in choice["choices"]], ["blue", "green"])
        self.assertFalse(self.f.sent)
        for account in ("blue", "green"):
            named = await self.call("prepare", **fields, account=account)
            self.assertEqual(named["status"], "pending")
            await self.f.tap("Reject")
        self.profile("green")["feature_propose"]["calendars"] = []
        await self.f.restart()
        self.assertEqual((await self.call("prepare", **fields))["status"], "pending")
        await self.f.tap("Reject")
        denied = await self.call("prepare", **fields, account="green", error=True)
        self.assertEqual(denied["status"], "no_access")

    async def test_several_calendars_need_a_choice_or_the_configured_default(self):
        self.add_calendar("team@example.invalid")
        await self.f.restart()
        fields = {
            "action": "create", "title": "Dentist", "start": START, "minutes": 30, "account": "blue",
        }
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_calendar")
        self.assertEqual([c["position"] for c in choice["choices"]], [1, 2])
        self.assertNotIn("@", json.dumps(choice))
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        invited = await self.call("prepare", **fields, people=[person])
        self.assertEqual(invited["status"], "choose_calendar")
        self.assertEqual([c["position"] for c in invited["choices"]], [1, 2])
        self.f.blue.use_primary_calendar()
        solo = await self.call("prepare", **{**fields, "account": "green"})
        moved = await self.call("prepare", action="revise", request=solo["request"], account="blue")
        self.assertEqual((moved["request"], moved["account"]), (solo["request"], "blue"))
        self.assertEqual(self.f.book.data["pending"][0]["proposal"]["destination"], schedule.HOST)
        await self.f.tap("Reject")
        listed = await self.call("search", kind="calendars", account="blue", people=[person])
        suggested, = [item for item in listed["items"] if item.get("suggested")]
        self.assertEqual(suggested["position"], 1)
        self.profile("blue")["default_calendar"] = "team@example.invalid"
        await self.f.restart()
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        listed = await self.call("search", kind="calendars", account="blue", limit=1, people=[person])
        self.assertEqual(listed["suggestion"]["position"], 2)
        self.profile("blue")["default_calendar"] = schedule.HOST
        await self.f.restart()
        self.assertEqual((await self.call("prepare", **fields))["status"], "pending")

    async def test_account_choice_also_lists_its_writable_calendars(self):
        self.add_calendar("team@example.invalid")
        self.add_calendar("archive@example.invalid", writable=False)
        self.f.blue.name = "Work (host@example.invalid)"
        await self.f.restart()
        fields = {"action": "create", "title": "Dentist", "start": START, "minutes": 30}
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        blue, green = choice["choices"]
        self.assertEqual((blue["account"], green["account"]), ("blue", "green"))
        self.assertNotIn("calendars", green)
        self.assertEqual([c["position"] for c in blue["calendars"]], [1, 2])
        self.assertEqual([c["untrusted_label"] for c in blue["calendars"]], ["Work ([redacted])", "Team"])
        self.assertNotIn("@", json.dumps(choice))
        pending = await self.call("prepare", **fields, calendar=blue["calendars"][0]["calendar"])
        self.assertEqual(pending["status"], "pending")

    async def test_account_choice_lists_writable_calendars_even_with_a_default(self):
        self.add_calendar("team@example.invalid")
        self.add_calendar("archive@example.invalid", writable=False)
        self.profile("blue")["default_calendar"] = schedule.HOST
        await self.f.restart()
        fields = dict(action="create", title="Dentist", start=START, minutes=30)
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        blue, green = choice["choices"]
        self.assertEqual((blue["account"], green["account"]), ("blue", "green"))
        default, team = blue["calendars"]
        self.assertEqual((default["position"], team["position"]), (1, 2))
        self.assertIs(default["default"], True)
        self.assertNotIn("default", team)
        pending = await self.call("prepare", **fields, account="blue")
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.f.book.data["pending"][0]["proposal"]["destination"], schedule.HOST)

    def add_calendar(self, name, *, writable=True):
        """Give the first account another calendar next to its primary one."""
        self.profile("blue")["calendars"].append(name)
        self.f.blue.extra_calendars.append({
            "id": name, "accessRole": "writer" if writable else "reader", "summary": "Team",
        })

    async def test_calendar_search_lists_each_account_once_per_call(self):
        self.add_calendar("team@example.invalid")
        self.add_calendar("archive@example.invalid", writable=False)
        await self.f.restart()
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        for fields in ({}, {"people": [person]}):
            with self.subTest(fields=fields):
                self.f.blue.calls.clear()
                self.f.green.calls.clear()
                listed = await self.call("search", kind="calendars", **fields)
                blue = [row for row in listed["items"] if row["account"] == "blue"]
                self.assertEqual([row.get("can_propose", False) for row in blue], [True, True, False])
                for backend, suffix in ((self.f.blue, "/calendarList"), (self.f.green, "/user-calendars")):
                    self.assertEqual(sum(url.endswith(suffix) for _, url in backend.calls), 1)

    async def test_calendar_search_keeps_an_ambiguous_calendar_unavailable(self):
        self.add_calendar("team@example.invalid")
        self.f.blue.extra_calendars.append(dict(self.f.blue.extra_calendars[0], accessRole="owner"))
        await self.f.restart()
        listed = await self.call("search", kind="calendars", account="blue")
        primary, ambiguous = listed["items"]
        self.assertTrue(primary["can_propose"])
        self.assertEqual(ambiguous, {"position": 2, "unavailable": True})

    async def test_read_only_calendars_are_no_target(self):
        self.add_calendar("team@example.invalid", writable=False)
        await self.f.restart()
        listed = await self.call("search", kind="calendars", account="blue")
        self.assertEqual([c.get("read_only", False) for c in listed["items"]], [False, True])
        fields = {"action": "create", "title": "Dentist", "start": START, "minutes": 30}
        pending = await self.call("prepare", **fields, account="blue")
        self.assertEqual(pending["status"], "pending")
        await self.f.tap("Reject")
        self.f.green.writable = False
        self.assertEqual((await self.call("prepare", **fields))["status"], "pending")
        await self.f.tap("Reject")
        self.f.blue.role = "reader"
        denied = await self.call("prepare", **fields, error=True)
        self.assertEqual(denied["status"], "denied")

    async def test_calendar_discovery_marks_only_proposal_ready_calendars(self):
        self.add_calendar("archive@example.invalid", writable=False)
        await self.f.restart()
        listed = await self.call("search", kind="calendars")
        blue, archive, green = listed["items"]
        self.assertIs(blue["can_propose"], True)
        self.assertIs(blue["can_invite"], True)
        self.assertIs(green["can_propose"], True)
        self.assertIs(green["can_invite"], True)
        self.assertTrue(archive["read_only"])
        self.assertNotIn("can_propose", archive)
        self.assertNotIn("can_invite", archive)

        entry = self.f.providers["blue"]
        entry.data = {**entry.data, "operations": [
            op for op in entry.data["operations"] if op != "calendar_write"
        ]}
        self.profile("green")["feature_propose"]["calendars"] = []
        await self.f.restart()
        listed = await self.call("search", kind="calendars")
        self.assertEqual(len(listed["items"]), 3)
        self.assertTrue(all("calendar" in item for item in listed["items"]))
        self.assertTrue(all("can_propose" not in item for item in listed["items"]))
        self.assertTrue(all("can_invite" not in item for item in listed["items"]))

    async def test_calendar_discovery_requires_current_person_handles(self):
        person = (await self.call("search", kind="contact", query="Lee", account="blue"))["person"]
        foreign = await self.call("search", kind="calendars", people=[person], user=self.f.owner.id, error=True)
        self.assertEqual(foreign["status"], "select_again")
        choices = self.f.providers["blue"].runtime_data.assist_choices
        choices[person] = replace(choices[person], expires=0)
        for selection in ({}, {"account": "green"}):
            with self.subTest(selection=selection):
                expired = await self.call("search", kind="calendars", people=[person], error=True, **selection)
                self.assertEqual(expired["status"], "select_again")

    async def test_writable_calendar_without_free_busy_is_only_offered_for_solo_events(self):
        self.add_calendar("team@example.invalid")
        entry = self.f.providers["blue"]
        entry.data = {**entry.data, "operations": [
            op for op in entry.data["operations"] if op != "free_busy"
        ]}
        await self.f.restart()
        listed = await self.call("search", kind="calendars")
        blue, team, green = listed["items"]
        for item in (blue, team):
            self.assertIs(item["can_propose"], True)
            self.assertNotIn("can_invite", item)
        self.assertIs(green["can_invite"], True)
        fields = dict(action="create", title="Review", start=START, minutes=30)
        solo = await self.call("prepare", **fields)
        self.assertEqual([choice["account"] for choice in solo["choices"]], ["blue", "green"])
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        named = await self.call("prepare", **fields, account="blue", people=[person], error=True)
        self.assertEqual(named["status"], "no_access")
        self.assertIn("Check availability", named["hint"])
        self.assertIn("another account", named["hint"])
        explicit = await self.call(
            "prepare", **fields, calendar=blue["calendar"], people=[person], error=True,
        )
        self.assertEqual(explicit["status"], "denied")
        self.assertNotIn("hint", explicit)
        invited = await self.call("prepare", **fields, people=[person])
        self.assertEqual(invited["status"], "pending")
        self.assertEqual(self.f.book.data["pending"][0]["proposal"]["account"], "green")
        self.assertEqual(invited["invitation_skipped"], {"blue": "cannot_invite"})
        listed = await self.call("search", kind="calendars", people=[person])
        self.assertEqual(listed["invitation_skipped"], invited["invitation_skipped"])
        suggestion, = [row for row in listed["items"] if row.get("suggested")]
        self.assertEqual((suggestion["account"], suggestion["suggested_by"]), ("green", "only"))
        await self.f.tap("Reject")

    async def test_solo_event_uses_the_only_writable_calendar_after_a_read_only_default(self):
        self.add_calendar("team@example.invalid", writable=False)
        self.profile("blue")["default_calendar"] = "team@example.invalid"
        await self.f.restart()
        fields = {"action": "create", "title": "Dentist", "start": START, "minutes": 30}
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        self.assertEqual([c["account"] for c in choice["choices"]], ["blue", "green"])
        named = await self.call("prepare", **fields, account="blue")
        self.assertEqual((named["status"], named["account"]), ("pending", "blue"))
        await self.f.tap("Reject")
        self.f.green.writable = False
        pending = await self.call("prepare", **fields)
        self.assertEqual((pending["status"], pending["account"]), ("pending", "blue"))
        await self.f.tap("Reject")

    async def test_an_account_without_the_calendar_list_is_no_target(self):
        entry = self.f.providers["green"]
        entry.data["operations"] = [
            op for op in entry.data["operations"] if op != "calendar_list"
        ]
        pending = await self.call(
            "prepare", action="create", title="Dentist", start=START, minutes=30,
        )
        self.assertEqual(pending["status"], "pending")

    async def test_a_time_zone_from_yaml_settings_works(self):
        class NodeStr(str):
            """Home Assistant loads strings from YAML into its own type."""

        with patch.object(self.hass.config, "time_zone", NodeStr("Asia/Tokyo")):
            # Zones are cached by name. The first use decides the type of the key.
            ZoneInfo.clear_cache()
            self.addCleanup(ZoneInfo.clear_cache)
            day = START[:10]
            for fields in ({}, {"first_hour": 9, "last_hour": 18}):
                found = await self.call("availability", start=day, end=day, minutes=30, **fields)
                self.assertEqual(found["status"], "ok")
            pending = await self.call(
                "prepare", action="create", title="Dentist", start=START, minutes=30, account="blue",
            )
            self.assertEqual(pending["status"], "pending")

    async def test_an_account_that_the_caller_cannot_read_is_no_target(self):
        self.profile("blue")["feature_read"]["calendars"].remove(self.user.id)
        await self.f.restart()
        pending = await self.call(
            "prepare", action="create", title="Dentist", start=START, minutes=30,
        )
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["account"], "green")
        await self.f.tap("Reject")
        denied = await self.call(
            "prepare", action="create", title="Dentist", start=START, minutes=30, account="blue", error=True,
        )
        self.assertEqual(denied["status"], "no_access")

    async def test_an_unreachable_account_prevents_an_automatic_target(self):
        fields = {"action": "create", "title": "Dentist", "start": START, "minutes": 30}
        original = calendars.async_calendar_list

        async def outage(hass, user, account, selected):
            if account == "green":
                raise Problem("unavailable")
            return await original(hass, user, account, selected)

        with patch.object(calendars, "async_calendar_list", side_effect=outage):
            choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        self.assertEqual(choice["choices"], [{"account": "blue"}])
        self.assertEqual(choice["not_checked"], {"green": "unavailable"})
        self.assertFalse(self.f.sent)

    async def test_a_target_beyond_the_first_page_still_needs_a_choice(self):
        self.add_calendar("team@example.invalid")
        for number in range(25):
            self.add_calendar(f"read-only-{number}@example.invalid", writable=False)
        names = self.profile("blue")["calendars"]
        names.append(names.pop(1))
        await self.f.restart()
        choice = await self.call(
            "prepare", action="create", title="Dentist", start=START, minutes=30, account="blue",
        )
        self.assertEqual(choice["status"], "choose_calendar")
        self.assertEqual([c["position"] for c in choice["choices"]], [1, 27])

    async def test_an_owner_without_a_paired_chat_is_no_target(self):
        other = schedule.harness.user()
        self.f.users[other.id] = other
        self.profile("green")["owner_id"] = other.id
        self.profile("green")["feature_read"]["calendars"].append(other.id)
        await self.f.restart()
        listed = await self.call("search", kind="calendars", account="green")
        self.assertIn("calendar", listed["items"][0])
        self.assertNotIn("can_propose", listed["items"][0])
        fields = {"action": "create", "title": "Dentist", "start": START, "minutes": 30}
        self.assertEqual((await self.call("prepare", **fields))["status"], "pending")

    @staticmethod
    def paid_guests(original):
        """The provider sells the schedules of other people only."""
        async def slots(hass, user, refs, people, *args, **kwargs):
            if people:
                return calendars.Result("calendar_plan")
            return await original(hass, user, refs, people, *args, **kwargs)

        return slots

    async def test_guest_outage_keeps_the_callers_openings(self):
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        args = {**SPAN, "minutes": 30, "people": [person]}
        self.f.blue.partial = True
        found = await self.call("availability", **args)
        self.assertEqual((found["slots"], found["unchecked"]), ([[START, END]], [person]))
        self.assertEqual(found["people_status"], "partial")
        self.assertNotIn("people_slots", found)
        listed = await self.call("search", kind="calendars", account="green")
        chosen = [listed["items"][0]["calendar"]]
        found = await self.call("availability", **args, calendars=chosen)
        self.assertEqual((found["slots"], found["calendars"]), ([[START, END]], chosen))
        with patch.object(
            calendars, "async_common_slots", side_effect=self.paid_guests(calendars.async_common_slots),
        ):
            found = await self.call("availability", **args, calendars=chosen)
        self.assertEqual((found["slots"], found["people_status"]), ([[START, END]], "calendar_plan"))
        with patch.object(people, "verify", side_effect=Problem("contact_server")):
            found = await self.call("availability", **args)
        self.assertEqual((found["slots"], found["unchecked"]), ([[START, END]], [person]))
        with patch.object(self.f.providers["green"].runtime_data, "retry_at", float("inf")):
            failed = await self.call("availability", **args, calendars=chosen, error=True)
        self.assertEqual(failed["status"], "rate_limited")
        self.f.blue.partial = False
        self.f.blue.contacts = [dict(schedule.CONTACT, resourceName="changed")]
        failed = await self.call("availability", **args, error=True)
        self.assertEqual(failed["status"], "clarify_person")

    async def test_literal_address_uses_a_readable_account(self):
        self.profile("blue")["feature_read"]["calendars"] = [self.f.owner.id]
        await self.f.restart()
        address = {"source": "email", "query": schedule.GUEST, "confirmed_email": schedule.GUEST}
        found = await self.call("search", kind="contact", **address)
        self.assertEqual(found["email"], schedule.GUEST)
        self.assertIn(found["person"], self.f.providers["green"].runtime_data.assist_choices)
        denied = await self.call("search", kind="contact", **address, account="blue", error=True)
        self.assertEqual(denied["status"], "no_access")

    async def test_both_books_of_one_account_failing_is_an_outage(self):
        with patch.object(people, "async_resolve", side_effect=Problem("contact_server")), \
                patch.object(accounts, "operation_available", return_value=True):
            failed = await self.call("search", kind="contact", query="Lee", error=True)
        self.assertEqual(failed["status"], "unavailable")

    async def test_a_lost_book_is_named_next_to_a_match_in_another_one(self):
        entry = self.f.providers["blue"]
        entry.data["operations"] = [*entry.data["operations"], "directory_read"]
        allowed = accounts.operation_available
        with patch.object(
            accounts, "operation_available",
            side_effect=lambda e, op, **kw: op != "directory_read" and allowed(e, op, **kw),
        ):
            found = await self.call("search", kind="contact", query="Lee")
        self.assertEqual((found["email"], found["source"]), (schedule.GUEST, "contacts"))
        self.assertEqual(found["not_checked"], {"blue": "no_access"})

    async def test_a_calendar_limits_the_lookup_and_keeps_suggestions(self):
        blue = (await self.call("search", kind="calendars", account="blue"))["items"][0]["calendar"]
        for source in ({}, {"source": "contacts"}):
            unknown = await self.call(
                "search", kind="contact", query="Leslie", calendar=blue, **source,
            )
            self.assertEqual(unknown["suggestions"], ["Leslie Reed"])

    async def test_account_without_allowed_calendars_does_not_break_the_rest(self):
        self.f.blue.existing()
        self.profile("green")["calendars"] = []
        await self.f.restart()
        for found in (
            await self.agenda(), await self.call("availability", **SPAN, minutes=30),
            await self.call("search", kind="calendars"),
        ):
            self.assertNotIn("not_checked", found)

    async def test_failed_check_of_a_chosen_operation_is_reported(self):
        runtime = self.f.providers["green"].runtime_data
        await self.agenda()
        granted = tuple(op for op in runtime.granted if not op.startswith("calendar"))
        with patch.object(runtime, "status", "partial"), patch.object(runtime, "granted", granted):
            free = await self.call("availability", **SPAN, minutes=30)
        self.assertEqual(free["not_checked"], {"green": "no_access"})
        self.assertEqual(free["accounts"], ["blue"])

    async def test_a_stalled_account_is_left_out_in_time(self):
        original = calendars.async_common_slots

        async def stall(hass, user, refs, *args, **kwargs):
            if any(ref.account == "green" for ref in refs):
                await asyncio.sleep(60)
            return await original(hass, user, refs, *args, **kwargs)

        with (
            patch.object(assist_scope, "_SOURCE_SECONDS", 0.2),
            patch.object(calendars, "async_common_slots", side_effect=stall),
        ):
            free = await self.call("availability", **SPAN, minutes=30)
        self.assertEqual(free["not_checked"], {"green": "unavailable"})
        self.assertEqual(free["slots"], [[START, END]])

    async def test_guest_openings_are_told_apart_from_common_ones(self):
        self.f.blue.existing()
        person = (await self.call("search", kind="contact", query="Lee"))["person"]
        args = {**SPAN, "minutes": 30, "people": [person]}
        found = await self.call("availability", **args)
        self.assertEqual((found["slots"], found["people_slots"]), ([], [[START, END]]))
        self.f.blue.busy_error = "notFound"
        hidden = await self.call("availability", **args)
        self.assertEqual(hidden["unchecked"], [person])
        self.assertNotIn("people_slots", hidden)

    async def test_names_from_a_revoked_book_are_discarded(self):
        self.profile("green")["feature_read"]["contacts"] = list(self.f.users)
        original = people.async_resolve
        missed = asyncio.Event()

        async def slow(hass, user, via, *args, source, **kwargs):
            if via.account == "green":
                await missed.wait()
                for _ in range(20):
                    await asyncio.sleep(0)
                self.f.providers["blue"].runtime_data.status = "reauth_required"
                raise people.UnknownPerson()
            try:
                return await original(hass, user, via, *args, source=source, **kwargs)
            finally:
                missed.set()

        entry = self.f.providers["green"]
        entry.data["operations"].append("contacts_read")
        entry.data["contacts_password"] = "synthetic"
        entry.data["token"]["scope"] = " ".join(
            scopes("yandex", entry.data["operations"])
        ) + " login:email"
        with patch.object(people, "async_resolve", side_effect=slow):
            failed = await self.call("search", kind="contact", query="Leslie", error=True)
        self.assertEqual(failed["status"], "no_access")
        self.assertNotIn("Leslie", json.dumps(failed))

    async def test_disabled_caller_gets_no_choices(self):
        self.user.is_active = False
        for args in (
            {"action": "create", "title": "Dentist", "start": START, "minutes": 30},
            {"action": "create_task", "title": "Milk"},
        ):
            denied = await self.call("prepare", **args, error=True)
            self.assertEqual(set(denied), {"status", "message"})
            self.assertEqual(denied["status"], "no_access")

    async def test_contact_selectors_are_honoured(self):
        green = (await self.call("search", kind="calendars", account="green"))["items"][0]["calendar"]
        for args, status in (
            ({"calendar": green}, "no_access"),
            ({"calendar": green, "account": "blue"}, "select_again"),
            ({"calendar": green, "account": "blue", "source": "contacts"}, "select_again"),
            ({"source": "directory"}, "no_access"),
        ):
            with self.subTest(args=args):
                failed = await self.call("search", kind="contact", query="Lee", **args, error=True)
                self.assertEqual(failed["status"], status)
        self.assertFalse(self.f.blue.searches)

    async def test_personal_google_account_has_an_empty_directory(self):
        self.f.providers["blue"].data["operations"].append("directory_read")
        self.f.providers["blue"].data["token"]["scope"] = " ".join(
            scopes("google", self.f.providers["blue"].data["operations"])
        )
        await self.f.restart()
        respond = self.f.blue.respond

        def refuse(method, url, *args):
            if "searchDirectoryPeople" in url:
                return 400, {"error": {"status": self.reason}}
            return respond(method, url, *args)

        with patch.object(self.f.blue, "respond", side_effect=refuse):
            self.reason = "FAILED_PRECONDITION"
            found = await self.call("search", kind="contact", query="Lee")
            self.assertEqual((found["source"], found["email"]), ("contacts", schedule.GUEST))
            self.assertNotIn("not_checked", found)
            self.reason = "INVALID_ARGUMENT"
            found = await self.call("search", kind="contact", query="Lee")
            self.assertEqual(found["not_checked"], {"blue": "unavailable"})

    async def test_calendar_pages_continue_across_accounts(self):
        self.add_calendar("team@example.invalid")
        await self.f.restart()
        first = await self.call("search", kind="calendars", limit=1)
        self.assertEqual([c["account"] for c in first["items"]], ["blue", "green"])
        second = await self.call(
            "search", kind="calendars", limit=1, offset=first["next_offset"],
        )
        self.assertEqual([c["untrusted_label"] for c in second["items"]], ["Team"])
        self.assertNotIn("next_offset", second)

    async def test_one_calendar_in_an_array_keeps_the_array_answer(self):
        self.f.blue.existing()
        key = (await self.call("search", kind="calendars", account="blue"))["items"][0]["calendar"]
        row, = (await self.agenda(calendars=[key]))["items"]
        self.assertEqual(row["calendars"], [key])
        free = await self.call("availability", **SPAN, minutes=30, calendars=[key])
        self.assertEqual(free["calendars"], [key])

    async def test_only_own_ordinary_yandex_events_are_not_secret(self):
        for backend, level, relation, shown in (
            (self.f.blue, "private", None, False),
            (self.f.blue, "confidential", None, False),
            (self.f.green, "PRIVATE", "ORGANIZER", True),
            (self.f.green, "PRIVATE", "ATTENDEE", True),
            (self.f.green, "PRIVATE", "NONE", False),
            (self.f.green, "CONFIDENTIAL", "ORGANIZER", False),
            (self.f.green, "CONFIDENTIAL", "NONE", False),
        ):
            with self.subTest(account=backend.ref.account, level=level, relation=relation):
                backend.existing()
                if backend.google:
                    backend.row["visibility"] = level
                else:
                    backend.row.update(rules={"visibility": level}, relation_type=relation)
                row, = (await self.agenda(account=backend.ref.account))["items"]
                self.assertEqual("untrusted_title" in row, shown)
                self.assertEqual("event" in row, shown)
                self.assertEqual("Design" in json.dumps(row), shown)

    async def test_token_refresh_between_queued_reads_is_not_a_lost_grant(self):
        self.f.blue.existing()
        self.f.green.existing()
        entry = self.f.providers["blue"]
        original = accounts.async_read_access

        async def rotate(*args, **kwargs):
            refreshed(entry)
            return await original(*args, **kwargs)

        with patch.object(accounts, "async_read_access", side_effect=rotate):
            for found in await asyncio.gather(*(self.agenda() for _ in range(4))):
                self.assertNotIn("not_checked", found)
                self.assertEqual(
                    {a for row in found["items"] for a in row["accounts"]}, {"blue", "green"},
                )

    def test_same_grant_accepts_only_a_new_token(self):
        data = self.f.providers["blue"].data
        token = data["token"]
        self.assertTrue(accounts.same_grant(data, {**data, "token": {**token, "access_token": "x"}}))
        self.assertTrue(accounts.same_grant(data, {
            **data, "token": {**token, "scope": " ".join(reversed(token["scope"].split()))},
        }))
        for change in (
            {"binding": "x"}, {"operations": []}, {"profile": "x"}, {"token": None}, {"token": {}},
            {"token": {**token, "scope": token["scope"].split()[0]}},
        ):
            with self.subTest(change=change):
                self.assertFalse(accounts.same_grant(data, {**data, **change}))


class TaskCalls(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(base.todo.TaskTest)
        self.user = self.f.writer
        for profile in self.f.service.options["accounts"].values():
            profile["feature_read"]["tasks"].append(self.user.id)
        await self.f.restart()

    async def test_tasks_and_lists_cover_every_account_and_source(self):
        found = await self.call("search", kind="tasks", limit=10)
        self.assertEqual({row["account"] for row in found["items"]}, {"one", "two"})
        self.assertIn("Second account", [row["untrusted_title"] for row in found["items"]])
        lists = await self.call("search", kind="lists")
        self.assertEqual(
            {(row["account"], row["source"]) for row in lists["items"]},
            {("one", "google"), ("two", "google"), ("home", "local")},
        )
        due = await self.call("search", kind="tasks", view="overdue")
        self.assertEqual(due["status"], "ok")
        paged = await self.call("search", kind="tasks", offset=5, error=True)
        self.assertIn("task_list", paged["hint"])

    async def test_missing_task_account_is_named(self):
        runtime = self.f.providers["two"].runtime_data
        with patch.object(runtime, "status", "reauth_required"):
            found = await self.call("search", kind="tasks", limit=10)
        self.assertEqual(found["not_checked"], {"two": "no_access"})
        self.assertEqual({row["account"] for row in found["items"]}, {"one"})

    async def test_task_handle_is_enough_and_contradictions_are_refused(self):
        found = await self.call("search", kind="tasks", account="one")
        task = found["items"][0]["task"]
        pending = await self.call("prepare", action="complete_task", task=task)
        self.assertEqual(pending["status"], "pending")
        await self.f.tap("Reject")
        for change in ({"account": "two"}, {"source": "local"}):
            wrong = await self.call(
                "prepare", action="complete_task", task=task, **change, error=True,
            )
            self.assertEqual(wrong["status"], "select_again")
        self.assertFalse(self.f.google.writes)

    async def test_local_source_leaves_one_account(self):
        pending = await self.call(
            "prepare", action="create_task", title="Buy milk", source="local",
        )
        self.assertEqual(pending["status"], "pending")

    async def test_every_list_page_is_searched(self):
        for count, more in ((11, False), (60, True)):
            original = tasks.async_lists

            async def many(hass, user, account, *, source, offset, limit):
                target, *_ = await original(hass, user, account, source=source, offset=0, limit=1)
                rows = [replace(target, list_id=f"list-{n}", label=f"L{n}") for n in range(count)]
                return rows[offset:offset + limit]

            async def one(hass, user, target, **kwargs):
                if target.list_id != "list-10":
                    return []
                return [NS(
                    title="Last list", done=False, scheduled="", deadline="", assigned=False,
                    source=target.source, list_id=target.list_id, task_id="t", revision="r",
                )]

            with self.subTest(count=count), patch.object(tasks, "async_lists", side_effect=many):
                with patch.object(tasks, "async_search", side_effect=one):
                    found = await self.call("search", kind="tasks", account="one")
                self.assertEqual([r["untrusted_title"] for r in found["items"]], ["Last list"])
                self.assertEqual("more" in found, more)

    async def test_account_lost_after_its_lists_is_left_out(self):
        original = tasks.async_search
        runtime = self.f.providers["two"].runtime_data

        async def lose(hass, user, target, **kwargs):
            if target.account == "two":
                runtime.status = "reauth_required"
                raise Problem("no_access")
            return await original(hass, user, target, **kwargs)

        with patch.object(tasks, "async_search", side_effect=lose):
            found = await self.call("search", kind="tasks", limit=10)
            self.assertEqual({row["account"] for row in found["items"]}, {"one"})
            self.assertEqual(found["not_checked"], {"two": "no_access"})
            runtime.status = "ready"
            failed = await self.call("search", kind="tasks", account="two", error=True)
        self.assertEqual(failed["status"], "no_access")

    async def test_local_lists_survive_a_lost_google_grant(self):
        self.f.service.options["accounts"]["one"]["local_tasks"] = True
        await self.f.restart()
        entry = self.f.providers["one"]
        original = tasks.async_search

        async def lose(hass, user, target, **kwargs):
            if target.source == "google":
                entry.runtime_data.granted = tuple(
                    op for op in entry.runtime_data.granted if not op.startswith("tasks_")
                )
                raise Problem("no_access")
            return [NS(
                title="Local", done=False, scheduled="", deadline="", assigned=False,
                source=target.source, list_id=target.list_id, task_id="t", revision="r",
            )]

        with patch.object(tasks, "async_search", side_effect=lose):
            found = await self.call("search", kind="tasks", account="one")
        self.assertEqual([row["untrusted_title"] for row in found["items"]], ["Local"])
        self.assertEqual(found["not_checked"], {"one": "no_access"})

    async def test_a_proposal_never_pushes_out_its_own_task(self):
        found = await self.call("search", kind="tasks", account="one")
        task = found["items"][0]["task"]
        await self.call("search", kind="tasks", account="one")
        choices = self.f.providers["one"].runtime_data.assist_choices
        while next(iter(choices)) != task:
            choices.pop(next(iter(choices))).cleanup.cancel()
        with patch.object(assist, "_MAX_CHOICES", len(choices)):
            pending = await self.call("prepare", action="complete_task", task=task)
        self.assertEqual(pending["status"], "pending")

    async def test_returned_tasks_stay_usable_among_many_lists(self):
        original = tasks.async_lists

        async def many(hass, user, account, *, source, offset, limit):
            target, *_ = await original(hass, user, account, source=source, offset=0, limit=1)
            return [replace(target, list_id=f"list-{n}") for n in range(14)][offset:offset + limit]

        async def ten(hass, user, target, **kwargs):
            number = int(target.list_id.removeprefix("list-"))
            return [NS(
                title="Task", done=False, scheduled="", deadline=f"2027-01-{number + 1:02}",
                assigned=False, source=target.source, list_id=target.list_id,
                task_id=f"task-{n}", revision="r",
            ) for n in range(10)]

        with (
            patch.object(tasks, "async_lists", side_effect=many),
            patch.object(tasks, "async_search", side_effect=ten),
        ):
            found = await self.call("search", kind="tasks", account="one", limit=10)
        self.assertEqual({row["deadline"] for row in found["items"]}, {"2027-01-01"})
        choices = self.f.providers["one"].runtime_data.assist_choices
        self.assertEqual(
            [choices[row["task"]].value for row in found["items"]],
            [("google", "list-0", f"task-{n}", "r") for n in range(10)],
        )

    async def test_failure_on_a_later_page_keeps_the_other_accounts(self):
        original = tasks.async_lists

        async def lists(hass, user, account, *, source, offset, limit):
            if account != "two":
                return await original(
                    hass, user, account, source=source, offset=offset, limit=limit,
                )
            if offset:
                raise Problem("unavailable")
            target, *_ = await original(hass, user, account, source=source, offset=0, limit=1)
            return [replace(target, list_id=f"list-{n}") for n in range(limit)]

        search = tasks.async_search

        async def rows(hass, user, target, **kwargs):
            return [] if target.account == "two" else await search(hass, user, target, **kwargs)

        with (
            patch.object(tasks, "async_lists", side_effect=lists),
            patch.object(tasks, "async_search", side_effect=rows),
        ):
            found = await self.call("search", kind="tasks", limit=10)
        self.assertEqual(found["not_checked"], {"two": "unavailable"})
        self.assertIn("one", {row["account"] for row in found["items"]})

    async def test_new_task_uses_the_only_or_the_default_list(self):
        fields = {"action": "create_task", "title": "Buy milk"}
        choice = await self.call("prepare", **fields)
        self.assertEqual(choice["status"], "choose_account")
        local = await self.call("prepare", **fields, account="home")
        self.assertEqual(local["status"], "pending")
        await self.f.tap("Reject")
        choice = await self.call("prepare", **fields, account="one")
        self.assertEqual(choice["status"], "choose_list")
        self.assertEqual(len(choice["choices"]), 2)
        value = self.f.providers["one"].runtime_data.assist_choices[
            choice["choices"][1]["task_list"]
        ].value
        self.f.service.options["accounts"]["one"]["default_task_list"] = value.list_id
        await self.f.restart()
        chosen = await self.call("prepare", **fields, account="one")
        self.assertEqual(chosen["status"], "pending")
        await self.f.tap("Reject")
        # Another list never replaces a default that is gone.
        original = tasks.async_lists

        async def one_left(*args, **kwargs):
            return [x for x in await original(*args, **kwargs) if x.list_id != value.list_id]

        with patch.object(tasks, "async_lists", side_effect=one_left):
            choice = await self.call("prepare", **fields, account="one")
        self.assertEqual((choice["status"], len(choice["choices"])), ("choose_list", 1))


class MailCalls(base.Calls):
    async def asyncSetUp(self):
        self.f = await self.setup_fixture(inbox.MailTest)
        await self.f.grant_read()
        self.t = self.f.t
        self.user = self.t.proposer
        await self.f.connect("red")

    async def test_mail_counts_per_account_and_names_senders_without_addresses(self):
        self.f.google.inbox = inbox.received(From="Pat Lee <pat@example.invalid>")
        found = await self.call("search", kind="mail", details=True)
        self.assertEqual((found["count"], found["counts"]), (2, {"blue": 1, "red": 1}))
        self.assertEqual({row["account"] for row in found["items"]}, {"blue", "red"})
        self.assertEqual({row["untrusted_sender"] for row in found["items"]}, {"Pat Lee"})
        self.assertNotIn("pat@", json.dumps(found))
        self.f.google.inbox = inbox.received(From="pat@example.invalid")
        found = await self.call("search", kind="mail", details=True, account="blue")
        self.assertEqual(found["items"][0]["untrusted_sender"], "example.invalid")

    async def test_failed_mailbox_is_named(self):
        original = mail.async_search

        async def outage(hass, name, *args, **kwargs):
            if name == "red":
                raise RuntimeError("private details")
            return await original(hass, name, *args, **kwargs)

        with patch.object(assist.mail, "async_search", side_effect=outage):
            found = await self.call("search", kind="mail")
        self.assertEqual((found["count"], found["not_checked"]), (1, {"red": "unavailable"}))
        self.assertNotIn("private", json.dumps(found))

    async def test_account_lost_while_a_slower_one_is_read_is_left_out(self):
        original = mail.async_search
        first = asyncio.Event()

        async def slow(hass, name, *args, **kwargs):
            if name == "red":
                await first.wait()
                # Let the finished account pass its own check before it is lost.
                for _ in range(20):
                    await asyncio.sleep(0)
                self.f.primary.runtime_data.status = "reauth_required"
                return await original(hass, name, *args, **kwargs)
            result = await original(hass, name, *args, **kwargs)
            first.set()
            return result

        with patch.object(assist.mail, "async_search", side_effect=slow):
            found = await self.call("search", kind="mail", details=True)
        self.assertEqual(found["not_checked"], {"blue": "no_access"})
        self.assertEqual(set(found["counts"]), {"red"})
        self.assertEqual({row["account"] for row in found["items"]}, {"red"})

    async def test_token_refresh_during_a_read_keeps_the_answer(self):
        entry = self.f.primary

        def refresh(path):
            if path.startswith("messages/"):
                refreshed(entry)
                entry.data["token"]["access_token"] = "synthetic-new"

        self.f.google.hook = refresh
        found = await self.call("search", kind="mail", account="blue")
        self.assertEqual(found["count"], 1)

        # A draft still ends with the credential that it started with.
        gate = mail_access.Gate(
            self.hass, "blue", reader=self.t.owner.id, proposer=self.user.id,
        )
        access = await gate.authorize()
        refreshed(entry)
        with self.assertRaisesRegex(Problem, "no_access"):
            await gate.check(access)

    async def test_empty_gmail_answer_means_no_messages(self):
        self.f.google.inbox = None
        self.f.google.statuses["messages"] = 204
        found = await self.call("search", kind="mail", unread=True)
        self.assertEqual((found["count"], found["counts"]), (0, {"blue": 0, "red": 0}))
        self.assertNotIn("not_checked", found)

    async def test_new_mail_asks_for_the_sender_account_and_reply_does_not(self):
        fields = {"action": "send", "to": [inbox.BILLING], "subject": "Hi", "body": "Hello"}
        self.assertEqual((await self.call("prepare", **fields))["status"], "choose_account")
        found = await self.call("search", kind="mail", details=True, account="blue")
        pending = await self.call(
            "prepare", action="reply", message=found["items"][0]["message"],
            recipient=inbox.AUTHOR, body="Thanks",
        )
        self.assertEqual(pending["status"], "pending")
        self.assertFalse(self.f.google.posts)

    async def test_an_account_without_mail_reading_is_no_sender(self):
        _, entry = accounts.connection(self.hass, "red")
        entry.data["operations"] = [op for op in entry.data["operations"] if op != "mail_read"]
        pending = await self.call(
            "prepare", action="send", to=[inbox.BILLING], subject="Hi", body="Hello",
        )
        self.assertEqual(pending["status"], "pending")


class Arguments(unittest.TestCase):
    ZONE = ZoneInfo("Europe/Berlin")

    def normal(self, tool, **args):
        return assist_args.normalize_arguments(tool, args, self.ZONE, date(2027, 3, 10))

    def test_blank_and_paging_fields_are_dropped(self):
        found = self.normal(
            "search", kind="mail", account="", sender=None, limit=50, offset=0, unread=False,
        )
        self.assertEqual(found, {"kind": "mail", "limit": 10, "unread": False})
        self.assertEqual(self.normal("search", kind="calendars", limit=10)["limit"], 3)
        self.assertEqual(self.normal("search", kind="profiles", query="work"), {"kind": "profiles"})
        self.assertEqual(
            self.normal("prepare", action="edit_task", task="x", notes="", title=" "),
            {"action": "edit_task", "task": "x", "notes": ""},
        )
        for args in (
            {"kind": "contact", "query": "Lee", "topic": "x"}, {"kind": "agenda", "approve": True},
        ):
            with self.assertRaises(Problem):
                assist_args.validate("search", self.normal("search", **args))

    def test_local_dates_and_times_get_the_home_zone(self):
        for start, end, expected in (
            ("2027-03-15", "2027-03-16", ("2027-03-15T00:00:00+01:00", "2027-03-16T00:00:00+01:00")),
            ("2027-03-15 09:00", "2027-03-15 10:00:00",
             ("2027-03-15T09:00:00+01:00", "2027-03-15T10:00:00+01:00")),
            ("2027-03-28", "2027-03-28", ("2027-03-28T00:00:00+01:00", "2027-03-29T00:00:00+02:00")),
            ("2027-03-15T09:00", "2027-03-15T10:00Z", ("2027-03-15T09:00:00+01:00", "2027-03-15T10:00Z")),
        ):
            with self.subTest(start=start):
                found = self.normal("search", kind="agenda", start=start, end=end)
                self.assertEqual((found["start"], found["end"]), expected)
                assist_args.validate("search", found)
        found = self.normal(
            "search", kind="agenda", start="2027-03-15T09:00", end="2027-03-15T10:00",
            time_zone="Asia/Tokyo",
        )
        self.assertEqual(found["start"], "2027-03-15T09:00:00+09:00")
        self.assertNotIn("time_zone", found)
        self.assertEqual(self.normal("search", kind="tasks", view="due")["on"], "2027-03-10")
        found = self.normal(
            "search", kind="agenda", start="2027-03-15T09:00", end="2027-03-15T10:00", time_zone=" ",
        )
        self.assertEqual(found["start"], "2027-03-15T09:00:00+01:00")

    def test_working_hours_follow_the_local_clock(self):
        span = {"start": "2027-03-27", "end": "2027-03-29", "minutes": 60}
        found = self.normal("availability", **span, first_hour=9, last_hour=17)
        self.assertEqual(found["time_zone"], "Europe/Berlin")
        values = assist._arguments("availability", found)
        slots = planner.free(values["start"], values["end"], [], 60, (9, 17))
        self.assertEqual(
            tuple(slots[-1]),
            ("2027-03-28T09:00:00+02:00", "2027-03-28T17:00:00+02:00"),
        )
        self.assertEqual(self.normal("availability", **span, time_zone="UTC")["time_zone"], "UTC")
        for end in ("2027-03-29T10:00Z", "2027-03-29 10:00+05:00"):
            self.assertNotIn("time_zone", self.normal("availability", **{**span, "end": end}))
        # Wrong values stay as they are, so validation can name them.
        for changes, field in (
            ({"time_zone": False}, "time_zone"), ({"start": "some" * 9}, "start"),
            ({"start": "2027-03-27 09:00:00.123456"}, "start"),
        ):
            with self.subTest(field=field), self.assertRaises(Problem) as caught:
                assist._arguments("availability", self.normal("availability", **{**span, **changes}))
            self.assertIn(field, caught.exception.hint)

    def test_a_wrong_address_names_its_field(self):
        fields = {
            "action": "reply", "message": "0" * 32, "recipient": "pat@example.com", "body": "Hi",
        }
        for name in ("cc", "bcc", "recipient"):
            bad = "secret@@example.com"
            with self.subTest(name=name), self.assertRaisesRegex(Problem, "invalid_email") as caught:
                assist_args.validate("prepare", {**fields, name: bad if name == "recipient" else [bad]})
            self.assertEqual(caught.exception.hint, f"Invalid value: {name}")

    def test_a_skipped_local_time_is_refused(self):
        with self.assertRaisesRegex(Problem, "bad_interval") as caught:
            self.normal(
                "prepare", action="create", title="Call", start="2027-03-28T02:30", minutes=30,
            )
        self.assertIn("start", caught.exception.hint)
        found = self.normal("search", kind="agenda", start="2027-10-31T02:30", end="2027-11-01")
        self.assertEqual(found["start"], "2027-10-31T02:30:00+02:00")

    def test_missing_dates_are_named_next_to_a_zone(self):
        with self.assertRaises(Problem) as caught:
            assist._arguments("availability", {"time_zone": "UTC", "minutes": 30, "end": END})
        self.assertEqual(caught.exception.hint, "Missing: start")

    def test_hints_name_fields_and_never_values(self):
        for tool, args, hint in (
            ("search", {"kind": "agenda"}, "Missing: end, start"),
            ("search", {}, "Missing: kind"),
            ("prepare", {"title": "secret"}, "Missing: action"),
            ("prepare", {"action": "secret"}, "Invalid value: action"),
            ("prepare", {"action": "create_task", "title": "x", "scheduled": "secret"},
             "Invalid value: scheduled"),
            ("search", {"kind": "mail", "since": "secret"}, "Invalid value: since"),
            ("search", {"kind": "mail", "query": "secret"}, "Not used here: query"),
            ("search", {"kind": "mail", "from": "secret"}, "Not used here: from"),
            ("search", {"kind": "mail", "timeZone": "secret"}, "Not used here: timeZone"),
            ("search", {"kind": "mail", "secret value": 1}, "Not used here: unknown field"),
            ("search", {"kind": "agenda", "start": START, "end": "2027-02-30T10:00Z"},
             "Invalid value: end"),
            ("search", {"kind": "agenda", "start": "secret", "end": END}, "Invalid value: start"),
            ("search", {"kind": "agenda", "start": START, "end": "secret"}, "Invalid value: end"),
            ("search", {"kind": "tasks", "view": "secret"}, "Invalid value: view"),
            ("prepare", {"action": "edit_task", "task": "0" * 32}, "Missing: title, notes"),
        ):
            with self.subTest(args=args), self.assertRaises(Problem) as caught:
                assist_args.validate(tool, args)
            self.assertTrue(caught.exception.hint.startswith(hint), caught.exception.hint)
            self.assertNotIn("secret", caught.exception.hint)

    def test_availability_names_the_wrong_boundary(self):
        for bad in ("secret", "2027-02-30T10:00Z"):
            for field in ("start", "end"):
                args = {"start": START, "end": END, "minutes": 30, "time_zone": "UTC", field: bad}
                with self.subTest(args=args), self.assertRaises(Problem) as caught:
                    assist._arguments("availability", args)
                self.assertTrue(caught.exception.hint.startswith(f"Invalid value: {field}"))
        for zone in ("x" * 129, "Invalid/Zone", 5):
            args = {"start": START, "end": END, "minutes": 30, "time_zone": zone}
            with self.subTest(zone=zone), self.assertRaises(Problem) as caught:
                assist._arguments("availability", args)
            self.assertTrue(caught.exception.hint.startswith("Invalid value: time_zone"))

    def test_similar_names_share_a_whole_word_and_stay_few(self):
        book = [("Pat Lee",), ("Pat Reed", "Patty"), ("Lee Wong",)]
        self.assertEqual(people._similar("pat reed", book), ("Pat Reed",))
        self.assertEqual(people._similar("Pat", book), ("Pat Lee", "Pat Reed"))
        self.assertEqual(people._similar("Pa", book), ())
        self.assertEqual(people._similar("nat", [("Natalie Reed",), ("Pat Nat",)]), ("Pat Nat",))
        self.assertEqual(people._similar("Nat Ree", [("Natalie Reed",)]), ("Natalie Reed",))
        self.assertEqual(people._similar("Pat", [(f"Pat {n}",) for n in "ABCDEF"]), ())

    def test_similar_names_share_reverse_prefixes_and_strong_stems(self):
        book = [("Кристина Орлова",), ("Крипа Петрова",), ("Маша Белова",)]
        for query in ("Кристинка", "Кристиной"):
            self.assertEqual(people._similar(query, book), ("Кристина Орлова",))
        self.assertEqual(people._similar("Машами", book), ("Маша Белова",))
        self.assertEqual(people._similar("Кромка", book), ())


if __name__ == "__main__":
    unittest.main()
