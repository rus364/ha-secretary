# Calendar reads and common openings

## Configure the account

1. [Connect an account](accounts.md) with Calendars enabled. Choose **List calendars** for discovery, **Read calendar events** for the agenda and **Check availability** for person lookups. These permissions are independent. Leave Change events off. No operation here creates, copies or deletes an event.
2. Open **Secretary → Configure → Discover and select calendars**. The administrator can list owned, shared, hidden and subscribed calendars even with an empty allowlist. Review each provider role and ID. Select only calendars that readers of this profile may see. Existing manual IDs remain selectable. Deselecting a calendar also clears its publication and any matching default.
3. Alternatively enter one allowed ID per line under **Edit features and access**. Grant read access only to the intended active HA users. A blank list or a disabled Calendars feature blocks reads. Read-only subscriptions work. A listing or a free/busy grant alone gives no event contents.
4. Optionally use **Publish calendars to Home Assistant**. Publication starts empty. A connected profile with **Read calendar events** can publish specific allowed calendars. HA gets one read-only calendar per selection and a combined calendar when there are multiple selections. HA controls entity visibility. Anyone able to read those entities, including automations, can see event times and titles, including private titles. Entity names include the profile and calendar ID. HA may record this information in history. **Secretary user grants do not protect published data.** Keep sensitive calendars unpublished.
5. Clear publication to remove a calendar from the dashboard. Revoking a user's Secretary grant alone leaves publication unchanged. Removing the connection or disabling Calendars clears publication. Reloading or renewing an account invalidates its cached reads. HA history and previous exports may remain.

The calendar platform runs inside the Secretary service and needs no Telegram bot. Publication grants no review or write permissions. The [private approval queue](telegram-approvals.md) uses its own chat selection and requires a separately registered adapter for Telegram browsing or execution.

An unavailable entity or a failed calendar query means coverage could not be confirmed. Check the service and account entries, provider permissions and calendar sharing. The entity state tracks current or upcoming events over seven local dates. The calendar view reads the requested range. Allow a polling cycle after setup or reload.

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

- `await async_calendar(hass, user_id, ref)` uses `calendar_list` and returns only that allowed ID's `CalendarInfo` with name, provider relation and create/edit capability flags. These flags confer no proposal or execution rights. Handle `planner.Problem` on failure.
- `async_agenda(..., refresh=False)` requires `calendar_read` for every reference. Each result event contains `start`, `end`, `title`, `uid`, `instance`, `sequence`, `updated`, `declined`, `transparent` and `sources`. Yandex agenda rows use `None` for `declined` and `transparent` because the event relation alone establishes neither value. The canonical copy uses the highest sequence and then latest update. Each source keeps provider, account, calendar, provider event ID (`id`), organizer, access, visibility and original occurrence identity. An unknown role remains unknown. Do not serialize the whole source list into a model prompt. Treat all provider text as untrusted.
- The caller constructs `VerifiedPerson(user_id, via, email)` **only after** resolving and authorizing the address for this user and account. Never construct it from unverified model input. The type carries the trusted resolution, it does not prove mailbox ownership. The adapter validates address syntax and caller match, and checks `free_busy` against the allowed calendar in `via`. The person's address can be outside the subscription list. The provider must allow the lookup. Do not guess an address from a name.
- `async_common_slots` refreshes all owner references and intersects their free time with every person's live free/busy result. For a free/busy-only owner with a verified address, include that owner among the people and omit their event reference. Supply at least one source. Only request people needed for the operation. The response contains no event titles or individual busy records. Recheck before proposing a time. No result reserves time or grants write authority.
- Pass aware datetimes for a half-open range of at most 62 days. Duration is 1–1440 elapsed minutes. Optional `hours=(first, last)` restricts every day to those whole hours in the start timezone, including weekends. Slots are maximal continuous pairs of ISO timestamps with offsets. A clock change splits a slot only if it takes the clock outside working hours. For example, on 5 April 2026 in `Pacific/Chatham`, the clock goes back from 03:45 to 02:45. With `hours=(3, 4)`, the 45 minutes before the change and the 60 minutes starting at the second 03:00 are separate openings.
- An all-day event includes its start date and excludes its end date in the HA timezone. Each date boundary uses the first valid local instant, which can be later than midnight. A nonexistent explicit wall time or a date skipped entirely by the timezone cannot establish event coverage. A moved instance retains its original occurrence key. Unrelated coincident meetings stay separate. Declined and transparent copies remain visible but do not block time. When active copies from different calendars or accounts disagree, each busy interval blocks time.
- `Result.status == "ok"` means full coverage for the requested sources. `checked_at` gives the oldest contributing UTC check. Empty calendar snapshots count too. Reusing a fresh snapshot preserves its original timestamp. Person checks count from the start of the first lookup, including time spent on authorization and pagination. Only an ok result with empty `slots` means no common opening of that duration. `denied`, `partial`, `unavailable`, `rate_limited` and `stale` return no events or slots. Localize the code with `Settings.message`. Handle invalid input as `planner.Problem`. Do not infer availability from an agenda gap, a missing calendar or an earlier successful result.

## Protocol and lifecycle

HA's Google integration uses gcal-sync 9.2.2 (Apache 2.0). Its CalendarEventSyncManager and Event model cover Google's iCalUID (ical_uuid), recurring_event_id and original_start_time. HA's public CalendarEntity is suitable for display across Google, CalDAV and local calendars. A local calendar would require copying events. A CalDAV subscription would introduce a separate connection and would not supply both providers' per-user availability APIs. The HA calendar read interface has no Secretary caller context and does not provide per-person free/busy or all source metadata. Secretary needs to authorize every page, bind short-lived credentials to fixed endpoints, limit ranges and apply the same coverage rules across both providers. The adapters therefore reuse HA's session, account checks and calendar platform with direct provider reads. They do not depend on another integration's private cache or add a library.

The cache is in memory on each connection. It holds at most eight ranges of up to 2,000 events each. Reads older than 60 seconds require refresh. Each hit rechecks access. A slot check bypasses the freshness shortcut. Pagination stops after 20 pages of up to 100 items, repeated cursors or an error. A rate limit pauses calendar requests on that connection for 60 seconds. Incomplete pages never produce an opening. Google uses expanded instances and deleted records, keeps the final sync token only and rebuilds the range on HTTP 410. Yandex reloads the requested range using iteration keys. No credentials, calendar records or cursors are added to persisted settings.

Within one calendar fetch, active records with the same Google event ID or the same Yandex event ID and recurrence ID must agree across all pages. Identical duplicates are harmless. Conflicts return `partial` with no slots or new sync token, even if one record moved outside the requested range. A later Google sync can replace a previous version. A cancellation removes the occurrence or series regardless of page order.

Google list requests return only the selected calendar to a user. Secretary still checks role changes and deletions for every allowed calendar on each page, even if another entry or a later page is invalid. A role change or denied event read clears that calendar's cached ranges, sync tokens and current HA state, including the combined entity. If Google denies a list request, Secretary clears those results for every readable calendar on the account. A Google 403 counts as denied even if its body cannot be read, unless Google explicitly reports a rate limit.

After access is restricted, a complete list or event read must confirm a readable role before titles can reappear. Authorized free/busy lookups remain independent. Changes made at Google can remain unknown until the next provider read. HA history can retain previously published data.

Each Google event boundary must supply exactly one valid `date` or `dateTime`. Both providers use the same timestamp checks for events, recurrence instances, busy intervals and reported coverage. Invalid offsets such as `+00:75` make coverage partial and prevent confirmation of any opening.

[Google Freebusy](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query) must cover the full range and return the requested calendar with an explicit busy list and no errors.

### Yandex

[GET /user-calendars](https://yandex.ru/dev/yandex-360/calendar/ru/api/user-calendars/get-user-calendars) returns each calendar's string `calendar_id`, `name`, `relation_type` (`OWNER` or `SHARED`) and `type` (`USER` or `EXTERNAL_FEED`). Discovery keeps both types and uses `relation_type` for the calendar relation. For `USER` calendars, Secretary reports `capabilities.can_create_events` and `capabilities.can_edit_events` independently. External feed subscriptions are always read-only.

[Event reads](https://yandex.ru/dev/yandex-360/calendar/ru/api/events/get-events) use one allowed calendar ID and verify membership in each event's `calendars` list. The title comes from `summary`. Sources retain the string `event_id`, organizer email, the event's own `relation_type` and `rules.visibility`. A shared `ical_uid` and original `recurrence_id` identify a recurring invitation across accounts even after it moves. A complete range refresh removes vanished occurrences locally. A `repetition` descriptor without an occurrence ID makes coverage partial.

The agenda requests `opacity=ALL` and `include_declined_events=true`. For owner availability, Secretary requests `opacity=OPAQUE_ONLY` and explicitly keeps `include_declined_events=false`. This blocks both BUSY and MAYBE while excluding FREE and declined events. Filtered reads bypass the agenda cache and never replace its contents.

[User availability](https://yandex.ru/dev/yandex-360/calendar/ru/api/free-busy/search-users) posts `from`, `to` and the verified `user_email`. Each returned item has an `event_id`, optional `recurrence_id` and `start` and `end` boundaries. Only the time intervals contribute to the result. Both endpoints use `EventDateTime`. Timed boundaries use `date_time` with `time_zone`. For example, 15:00–15:45 in Europe/Moscow on 3 March 2026 blocks 12:00–12:45 UTC. Floating `date` boundaries run from the first valid local instant of the start date to the first valid instant of the exclusive end date, using the HA timezone for agenda events and the request's start timezone for person lookups.

An empty page with an iteration key still requires another read. Only a complete result with no intervals confirms no blocks. A missing end, an invalid zone, an ambiguous wall time without an offset, a mismatched address or a gap in the reported range prevents confirmation of any slot.

## Verification

Run `python3 -m unittest discover -s tests` offline, then repeat under Core 2026.12.3 for HA-specific checks. In an isolated Core instance, compare the combined entity with a trusted agenda using two published synthetic calendars. Check both UI languages and a Secretary language override. Confirm disabled publication exposes nothing, then revoke one user, remove publication, reload, disconnect and reconnect. Confirm the old event disappears. Provider acceptance still requires a read-only shared calendar, a free/busy-only colleague, denied access, an exception moved across a DST boundary and an expired Google cursor.
