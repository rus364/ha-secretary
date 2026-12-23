# Calendar reads and common openings

## Configure the account

1. [Connect an account](accounts.md) with Calendars enabled. Choose **List calendars** for discovery, **Read calendar events** for the agenda and **Check availability** for person lookups. These permissions are independent. Leave **Change calendar events** off for reads alone. No operation here creates, copies or deletes an event.
2. Select allowed calendars in the guided wizard. To revisit the list, open **Secretary → Configure → Manage accounts**, select the profile and choose **Discover and select calendars**. Review provider roles and IDs. Discovery includes owned, shared, hidden and subscribed calendars even with an empty allowlist. Deselecting an ID also clears its publication and any matching default.
3. If discovery is unavailable, enter one allowed ID per line under **Features and access → Advanced settings**. Grant calendar read access to the intended active HA users. A blank allowlist or a disabled Calendars feature blocks reads. Read-only subscriptions work. Listing and guest free/busy permissions alone provide no event contents.
4. Optionally use **Optional dashboard sharing (advanced)** to publish calendars. Publication starts empty. A connected profile with **Read calendar events** can publish specific allowed calendars. HA gets one read-only calendar per selection and a combined calendar when there are multiple selections. HA controls entity visibility. Anyone able to read those entities, including automations, can see event times and titles, including private titles. Entity names include the profile and calendar ID. HA may record this information in history. **Secretary user grants do not protect published data.** Keep sensitive calendars unpublished.
5. Clear publication to remove a calendar from the dashboard. Revoking a user's Secretary grant alone leaves publication unchanged. Removing the connection or disabling Calendars clears publication. Reloading or renewing an account invalidates its cached reads. HA history and previous exports may remain.

The calendar platform runs inside Secretary. Publication grants no review or write permissions. Eligible connections use the meeting adapter and the profile owner's private Telegram queue for reviewed changes. [Telegram approvals](telegram-approvals.md) · [Calendar changes](meetings.md)

An unavailable entity or a failed calendar query means coverage could not be confirmed. Check the service and account entries, provider permissions and calendar sharing. The entity state tracks current or upcoming events over seven local dates. The calendar view reads the requested range. Allow a polling cycle after setup or reload.

### Calendar card and automation

After publication, find the entity in **Settings → Devices & services → Entities**. Replace `calendar.secretary_example` in both examples. Paste this YAML into a manual dashboard card.

```yaml
type: calendar
entities:
  - calendar.secretary_example
```

In a new automation, choose **Edit in YAML**. This example posts a local notification at the start of each event, including overlapping events. It leaves the title out of the notification.

```yaml
alias: Notify when a shared calendar event starts
triggers:
  - trigger: calendar
    entity_id: calendar.secretary_example
    event: start
actions:
  - action: persistent_notification.create
    data:
      message: A shared calendar event is starting.
mode: queued
```

The entity is read-only. HA calendar actions cannot create, edit or delete its events. Use [Assist](assist.md) to propose changes for private review.

## Trusted integration API for tasks 6 and 9

Import the public functions and types below from `custom_components.secretary.calendars`. Use the authenticated HA context user ID. Resolve each profile and allowed calendar explicitly from `Settings`. Include every source needed for the answer. Omitting a source makes the answer apply to a narrower set. Do not use HA calendar entities or the settings discovery helper as an authorization path.

```python
owner = CalendarRef(account_name, allowed_calendar_id)
person = VerifiedPerson(user_id, owner, authorized_email)
agenda = await async_agenda(hass, user_id, [owner], start, end)
openings = await async_common_slots(
    hass, user_id, [owner], [person], start, end, 45, hours=(9, 17)
)
if openings.status != "ok":
    return settings.message(openings.status, hass.config.language)
return openings.slots
```

- `await async_calendar(hass, user_id, ref)` uses `calendar_list` and returns only that allowed ID's `CalendarInfo` with name, provider relation, create/edit capability flags and `primary`. Only a unique, explicit Google primary marker for this calendar across the complete listing sets `primary` to true. No other calendar ID is returned. These flags confer no proposal or execution rights. Handle `planner.Problem` on failure.
- `async_agenda(..., refresh=False)` requires `calendar_read` for every reference. Each result event contains `start`, `end`, `title`, `uid`, `instance`, `sequence`, `updated`, `declined`, `transparent` and `sources`. Yandex agenda rows use `None` for `declined` and `transparent` because the event relation alone establishes neither value. The canonical copy uses the highest sequence and then latest update. Each source keeps provider, account, calendar, provider event ID (`id`), organizer, access, visibility and original occurrence identity. Do not serialize the whole source list into a model prompt. Treat all provider text as untrusted.
- The caller constructs `VerifiedPerson(user_id, via, email)` **only after** resolving and authorizing the address for this user and account. Never construct it from unverified model input. The type carries the trusted resolution, it does not prove mailbox ownership. The adapter validates address syntax and caller match, and checks `free_busy` against the allowed calendar in `via`. The person's address can be outside the subscription list. The provider must allow the lookup. Do not guess an address from a name.
- `async_common_slots` refreshes all owner references and intersects their free time with every person's live free/busy result. For a free/busy-only owner with a verified address, include that owner among the people and omit their event reference. Supply at least one source. Only request people needed for the operation. The response contains no event titles or individual busy records. Recheck before proposing a time. No result reserves time or grants write authority. A provider can refuse to share one person's availability. That denies the whole result, unless the caller passes `allow_unchecked=True`. `Result.unchecked` then names those people and the openings ignore them. Always report them as unknown.
- Pass aware datetimes for a half-open range of at most 62 days. Duration is 1–1440 elapsed minutes. Optional `hours=(first, last)` restricts every day to those whole hours in the start timezone, including weekends. Slots are maximal continuous pairs of ISO timestamps with offsets. A clock change splits a slot only if it takes the clock outside working hours. For example, on 5 April 2026 in `Pacific/Chatham`, the clock goes back from 03:45 to 02:45. With `hours=(3, 4)`, the 45 minutes before the change and the 60 minutes starting at the second 03:00 are separate openings.
- An all-day event includes its start date and excludes its end date in the HA timezone. Each date boundary uses the first valid local instant, which can be later than midnight. A nonexistent explicit wall time or a date skipped entirely by the timezone cannot establish event coverage. A moved instance retains its original occurrence key. Unrelated coincident meetings stay separate. Declined and transparent copies remain visible but do not block time. When active copies from different calendars or accounts disagree, each busy interval blocks time.
- `Result.status == "ok"` means full coverage for the requested sources, except for people in `Result.unchecked`. Only calls with `allow_unchecked=True` can return them, so check that field before describing an opening. `checked_at` gives the oldest contributing UTC check. Empty calendar snapshots count too. Reusing a fresh snapshot preserves its original timestamp. Person checks count from the start of the first lookup, including time spent on authorization and pagination. Only an ok result with empty `slots` means no common opening of that duration. `denied`, `partial`, `unavailable`, `rate_limited` and `stale` return no events or slots. Localize the code with `Settings.message`. Handle invalid input as `planner.Problem`. Do not infer availability from an agenda gap, a missing calendar or an earlier successful result.

## Protocol and lifecycle

HA's Google integration uses gcal-sync 9.2.2 (Apache 2.0). Its CalendarEventSyncManager and Event model cover Google's iCalUID (ical_uuid), recurring_event_id and original_start_time. HA's public CalendarEntity is suitable for display across Google, CalDAV and local calendars. A local calendar would require copying events. A CalDAV subscription would introduce a separate connection and would not supply both providers' per-user availability APIs. The HA calendar read interface has no Secretary caller context and does not provide per-person free/busy or all source metadata. Secretary needs to authorize every page, bind short-lived credentials to fixed endpoints, limit ranges and apply the same coverage rules across both providers. The adapters therefore reuse HA's session, account checks and calendar platform with direct provider reads. They do not depend on another integration's private cache. Only Yandex CalDAV adds libraries, `icalendar` in the version Core pins and `recurring-ical-events`, to parse events and expand series.

The cache is in memory on each connection. It holds at most eight ranges of up to 2,000 events each. Reads older than 60 seconds require refresh. Each hit rechecks access. A slot check bypasses the freshness shortcut. Pagination stops after 20 pages of up to 100 items, repeated cursors or an error. A rate limit pauses calendar requests on that connection for 60 seconds, including single-event reads, participant pages and reviewed mutations. Google HTTP 403 responses count as quota errors only when every reported reason is `rateLimitExceeded` or `userRateLimitExceeded`. Both providers can also return HTTP 429. Incomplete pages never produce an opening. Google uses expanded instances and deleted records, keeps the final sync token only and rebuilds the range on HTTP 410. Yandex reloads the requested range using iteration keys. No credentials, calendar records or cursors are added to persisted settings.

Within one calendar fetch, active records with the same Google event ID or the same Yandex event ID and recurrence ID must agree across all pages. Identical duplicates are harmless. Conflicts return `partial` with no slots or new sync token, even if one record moved outside the requested range. A later Google sync can replace a previous version. A cancellation removes the occurrence or series regardless of page order.

Google list requests return only the selected calendar to a user. Secretary still checks role changes and deletions for every allowed calendar on each page, even if another entry or a later page is invalid. A role change or provider denial of an event read clears that calendar's cached ranges, sync tokens and current HA state, including the combined entity. If Google denies a list request, Secretary clears those results for every readable calendar on the account. A Google 403 counts as denied even if its body cannot be read, unless Google explicitly reports a rate limit.

Every Google [Events.list](https://developers.google.com/workspace/calendar/api/v3/reference/events/list) page must report the same readable `accessRole` (`owner`, `writer`, `writerWithoutPrivateAccess` or `reader`) within a fetch. This includes empty pages, incremental updates and reads for published HA calendars. A missing, null, unknown or free/busy-only role denies the read, even after a readable Calendar List response or a previous successful event read. A change between readable roles across pages makes the result partial. Neither outcome can supply titles or confirm an opening.

A failed identity check clears the connection's event snapshots, sync tokens and current HA state. Known restrictions survive transient verification failures on that connection. No roles are persisted. After a reload or restart, event reads require the same explicit confirmation. When HA refreshes the token during a calendar read, Secretary clears the old projections and restarts any incremental event fetch as a full read. A complete readable event response can restore details without a new listing. An incomplete listing cannot lift a restriction. An interrupted event fetch discards the affected Google calendar's old results. Authorized free/busy lookups remain independent. Changes made at Google can remain unknown until the next provider read. HA history can retain previously published data.

The limited writer role is a separate projection. It can create and edit accessible events. Losing full writer access clears earlier details and cursors. Restricted private copies cannot be approved. Unknown Google visibility values hide the title and organizer and block selection. A calendar list relation of `none` or `freeBusyReader` confers no event permission.

Selecting a meeting checks the individual event and its participants. A successful read can still reveal a locked event, hidden guests, a different calendar or incomplete details. In that case Secretary refuses the change and keeps the authorized agenda, sync tokens and published state. An HTTP access denial still invalidates previous reads.

For meeting changes, choose one exact agenda source. Google uses its `id` and canonical `instance`. Yandex uses its `id` and exact raw `recurrence_id`. See [the scheduling API](meetings.md#trusted-python-api) for the per-occurrence availability exception.

Each Google event boundary must supply exactly one valid `date` or `dateTime`. Both providers validate event times, original occurrence identifiers, busy intervals and reported coverage. Each endpoint can have its own time zone. An explicit offset must agree with the named zone at that instant, including on a Google original occurrence with its own zone. Invalid offsets such as `+00:75` or contradictory zone and offset pairs make coverage partial and prevent confirmation of any opening.

[Google Freebusy](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query) must cover the full range and return the requested calendar with an explicit busy list and no errors.

### Yandex CalDAV

An account with a saved Calendar app password uses `https://caldav.yandex.ru`. `yandex_calendar.py` turns the replies into the record shapes described under [Yandex 360 Calendar API](#yandex-360-calendar-api). Grants, coverage, approval, receipts and readback are shared.

- Only collections in the account's own home that hold events are listed. The owner and the write privilege come from the server. Task lists are skipped.
- Yandex ignores the request to expand a series, so Secretary expands it locally in a worker thread. Rules that repeat more often than daily, unknown zones and unreadable times make coverage partial. A floating time uses the HA timezone. An event without a duration takes no time and is omitted.
- `event_id` is the resource name. An occurrence is identified by its original UTC instant or date. Cancelled events are omitted. For availability, events marked free and invitations this account declined are omitted too.
- Yandex marks events as private by default. In a calendar shared by someone else, an event without this account as organizer or guest hides its title and organizer. An event that names no participants belongs to the calendar's owner. Only the owner can change it.
- Availability of other people comes from the scheduling outbox. Yandex answers only for people whose calendar it can read. For anyone else the availability is unknown, never free. Secretary can still prepare the invitation and [warns the owner](meetings.md#guests-with-unknown-availability). As with Google, a guest's busy time does not say which meeting it belongs to. Moving a meeting to a time that overlaps its old one is therefore refused while the guest shows as busy.
- A new event gets an ID derived from the approved request. A lost reply can be checked by reading that ID.
- Each edit reads the resource again and compares its version with the reviewed one. `PUT` also sends `If-Match`. Yandex ignores that header on `DELETE` and drops `STATUS:CANCELLED` from an update, so it has no conditional way to cancel a single event. A change in the moment between that last read and the deletion can go unnoticed. If this read fails or the versions differ, nothing is sent and the request can be reviewed again.
- Cancelling one occurrence takes two updates. The first stores the occurrence separately without changing it, the second excludes it. Yandex stores a directly added exclusion twice and removes repeated exclusions on the next update, which would bring a cancelled occurrence back. If the occurrence changes between the two updates or the second one fails, the result stays uncertain. Secretary refuses to change a series that already has repeated exclusions or an override for "this and future" events, and checks all exclusions after each change to a series. Edit such a series in Yandex Calendar.
- Yandex can rename a zone, such as `Europe/Kiev` to `Europe/Kyiv`. Confirmation compares the instants and offsets.

### Yandex 360 Calendar API

The API is a paid option for organizations. HTTP 402 means that the plan does not include it.

[GET /user-calendars](https://yandex.ru/dev/yandex-360/calendar/ru/api/user-calendars/get-user-calendars) returns each calendar's string `calendar_id`, `name`, `relation_type` (`OWNER` or `SHARED`) and `type` (`USER` or `EXTERNAL_FEED`). Discovery keeps both types and uses `relation_type` for the calendar relation. For `USER` calendars, Secretary reports `capabilities.can_create_events` and `capabilities.can_edit_events` independently. External feed subscriptions are always read-only.

[Event reads](https://yandex.ru/dev/yandex-360/calendar/ru/api/events/get-events) use one allowed calendar ID and verify membership in each event's `calendars` list. The title comes from `summary`. Sources retain the string `event_id`, organizer email, the event's own `relation_type` and `rules.visibility`. A private item without a recognized organizer or attendee relation exposes neither title nor organizer. A shared `ical_uid` and matching original occurrence identify copies of an invitation even after it moves. A complete range refresh removes vanished occurrences locally. A `repetition` descriptor without an occurrence ID makes coverage partial.

For a Yandex occurrence with an explicit offset, `instance` is the original UTC instant and can match a Google original with the same UID. A date stays a date. A timed `recurrence_id` without an offset stays a floating identifier in `instance`. The event’s current start zone cannot establish the original instant. For example, moving an occurrence from UTC to New York can put the original clock reading in a New York daylight-saving gap. Never attach the new zone to that ID. Conflicting copies of one event ID and raw recurrence ID make the read partial, including across pages of busy intervals. Actual start and end times still require valid, unambiguous boundaries.

The agenda requests `opacity=ALL` and `include_declined_events=true`. For owner availability, Secretary requests `opacity=OPAQUE_ONLY` and explicitly keeps `include_declined_events=false`. This blocks both BUSY and MAYBE while excluding FREE and declined events. Filtered reads bypass the agenda cache and never replace its contents.

[User availability](https://yandex.ru/dev/yandex-360/calendar/ru/api/free-busy/search-users) posts `from`, `to` and the verified `user_email`. Each returned item has an `event_id`, optional `recurrence_id` and `start` and `end` boundaries. Only the time intervals contribute to the result. Both endpoints use `EventDateTime`. Timed boundaries use `date_time` with `time_zone`. For example, 15:00–15:45 in Europe/Moscow on 3 March 2026 blocks 12:00–12:45 UTC. Floating `date` boundaries run from the first valid local instant of the start date to the first valid instant of the exclusive end date, using the HA timezone for agenda events and the request's start timezone for person lookups.

An empty page with an iteration key still requires another read. Only a complete result with no intervals confirms no blocks. A missing end, an invalid zone, an ambiguous wall time without an offset, a mismatched address or a gap in the reported range prevents confirmation of any slot.

## Verification

Run `python3 -m unittest discover -s tests` offline, then repeat under Core 2026.12.3 for HA-specific checks. In an isolated Core instance, compare the combined entity with a trusted agenda using two published synthetic calendars. Check both UI languages and a Secretary language override. Confirm disabled publication exposes nothing, then revoke one user, remove publication, reload, disconnect and reconnect. Confirm the old event disappears. Provider acceptance still requires a read-only shared calendar, a free/busy-only colleague, denied access, an exception moved across a DST boundary and an expired Google cursor.
