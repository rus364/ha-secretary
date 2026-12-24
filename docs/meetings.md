# Calendar events and meeting invitations

## Set up and review

1. Use the guided account wizard to enable Calendars, allow the exact calendar, and authorize **List calendars**, **Read calendar events** and **Change calendar events**. The calendar must grant the appropriate create or edit permission. Guest scheduling also uses **Check availability**. [Account setup](accounts.md) · [Calendar setup](calendars.md)
2. To resolve names, enable Contacts and select **Read contacts**. Google uses personal contacts by default. Yandex needs an authenticated Contacts app password and also searches the company address book of a work account. Select Workspace directory search only if your organization permits it. Secretary keeps searches in the address book the caller selects.
3. Give the requester Calendar read and proposal grants and give the profile owner Calendar read access. Both need read access to any contact source used. A confirmed literal email works without contact lookup. Pair the owner's private chat with Secretary's built-in bot before preparing changes. [Telegram approvals](telegram-approvals.md)
4. Open `/secretary`. Agenda shows the next seven days. Invitations shows Google invitations awaiting your response and Yandex events where the account is an attendee. The latter relation alone cannot tell you whether an answer is pending. Use the navigation buttons for other allowed calendars. A failed or oversized view is reported separately.
5. Under Pending requests, inspect the account, calendar, organizer, attendees, location or link, interval, duration, time zone, scope and notification behavior. Reply to the card to correct a new meeting or reschedule, or use **Edit** on a new meeting when Telegram conversation is off. Under **Time and duration**, reply with minutes alone (`60`), a start time and minutes (`10:30 45`), a same-day time range (`09:00-10:30`), or a new date, start time and minutes (`2027-01-12 10:30 45`). Use **Location** to set a place or link and **Clear location** to remove it. Use **Add guest** and reply with one email address to confirm it, or choose **Clear guests** to return to a solo event. Solo events use **Create calendar event** and omit attendee and notification lines. With conversation off, reject and prepare again to change a field outside the menu. Reopening a pending meeting repeats the calendar and participant checks, any contact or directory lookups and the applicable availability check. If Secretary cannot verify the saved details, it hides them and offers only **Reject** and **Decide later** to authorized reviewers. After a temporary failure or reload, send `/secretary` and open **Pending requests** for a fresh link to the numbered calendar request. Reopening it repeats the checks even if account verification previously timed out. Prepare a new proposal if the selection has changed. **Check result** only reads provider state.

The attendee list shows each exact guest address. Contact and directory lines also show the name used to find the address. On a new event, the calendar ID also serves as the organizer label when the two values match. If a reopened new event has a verified time conflict, choose another time before approval. If a field edit fails and Secretary can still verify the draft, the card opens with the error at the top.

The integration supplies Python calls and Assist tools for preparation. Telegram is the only approval path. The integration language setting controls review messages, including Russian on an English HA installation.

## Trusted Python API

Derive the user ID from Home Assistant's authenticated context. Ask for clarification when a name, account, calendar, address, event or scope has multiple interpretations. Keep the selected objects inside trusted code. Never construct a person or event from a model-provided object. Do not pass raw provider records, contact identifiers, credentials, contact proofs or other attendees' calendars to a model.

```python
from custom_components.secretary import meetings, people
from custom_components.secretary.calendars import CalendarRef

via = CalendarRef(selected_profile, allowed_calendar_id)
person = await people.async_resolve(hass, user_id, via, "Lee")
result = await people.async_openings(
    hass, user_id, via, [person], start, end, 45, hours=(9, 17)
)
if result.status != "ok":
    return settings.message(result.status, hass.config.language)
return result.slots
```

- Supply one account and one allowed calendar. The caller explicitly chooses a permitted address book. The default `source="contacts"` looks up an exact name or nickname on that profile. Use `source="directory"` only for an explicit Google Workspace profile search. [Google contact search](https://developers.google.com/people/api/rest/v1/people/searchContacts) warms its cache with an empty query. [Directory search](https://developers.google.com/people/api/rest/v1/people/searchDirectoryPeople) uses its own scope. A name must match one returned identity. Cap-sized or incomplete results require clarification.
- Offer the names in `ClarifyPerson.names` or `UnknownPerson.names`. Search again with the full name the caller confirms. When several cards match exactly and have up to five addresses in total, `ClarifyPerson.choices` contains `(email, fingerprint, name)` entries. Pass the selected address and its trusted fingerprint as `selected_email` and `selected_fingerprint` on the next exact lookup. For one card with several addresses, offer the addresses in `ClarifyAddress.choices` and use the same arguments. Secretary verifies the selected card again during preparation and approval. Keep the fingerprints in trusted code and sanitize names before displaying them.
- If no contact choice fits, ask for the literal email and a separate confirmation. Pass the original address as the query with `source="email", confirmed_email=confirmed_address`. The local part before `@` must match exactly. Only the domain is lowercased for contact selection, confirmation, free/busy queries, review and invitations. Never fill confirmation from an inferred address. The confirmation records the caller's explicit choice of address.
- Handle `planner.Problem` using `settings.message(str(error), hass.config.language)`. The statuses `clarify_person`, `clarify_address`, `unknown_person` and `choose_calendar` require a new selection.
- [Common openings](calendars.md#trusted-integration-api-for-tasks-6-and-9) require complete live coverage. A guest need not be a subscribed calendar. The provider must permit a lookup through the selected calendar. A failed check cannot confirm free time. A guest whose provider hides their schedule is [reported separately](#guests-with-unknown-availability).

After the user chooses an exact time, prepare a calendar event or invitation. Supply a nonblank title, timezone-aware start, IANA time zone and 1–1440 elapsed whole minutes. Secretary handles timed events. A location or meeting link is optional.

```python
target = await meetings.async_select(hass, user_id, via, scope="single")
prepared = await meetings.async_prepare(
    hass, user_id, target, action="create", notification="all",
    attendees=[person], title="Design review", location="Room A",
    start=chosen_start, minutes=45, time_zone="Europe/Istanbul",
)
```

Use `notification="all"` for Google and `notification="provider"` for Yandex. Google requests guest updates on invitations. Yandex controls delivery. Supply a link as the location when needed. The review identifies the organizing account and calendar. For Google, exclude the organizing calendar address from the guests, including on a secondary calendar.

For a solo event, omit `attendees` or pass `attendees=[]`. Leave `location` omitted or set it to `""`. Secretary still checks for overlaps on the selected calendar and waits for the profile owner's approval. Solo events need calendar listing, reads and writes. They use neither Contacts nor guest free/busy. Google requests no guest notifications. On the paid Yandex 360 API, a setup used only for solo events can select those three calendar operations to connect without `login:email`.

For Yandex, the calendar ID can be opaque. Secretary verifies the signed-in account’s default address with [Yandex ID](https://yandex.ru/dev/id/doc/ru/user-information) and excludes it from all guest selections, including contact matches and mixed lists. Organizer checks, duplicate detection, retry matching and receipt verification compare attendee addresses case-insensitively. Creating an invitation with guests requires a valid default address and [consent to `login:email`](accounts.md#yandex). If Secretary reports `yandex_organizer`, check the default address and renew consent with both **Change calendar events** and **Check availability** selected. CalDAV connections already include this consent. A confirmed guest email is enough. No Contacts password or mail access is needed.

For Yandex invitations, Secretary checks the organizer during preparation, review and final authorization. The private proposal revision holds a digest tied to the connection. The review continues to show the account and calendar. If the address changes, or a pending creation predates this check, reject the old draft and prepare a new one. For a new creation, confirmation requires the matching organizer, the organizer role and the exact guest set. Previously uncertain requests remain eligible for read-only checks without renewed consent.

A `Preparation` with status `meeting_conflict` has no request ID. For creation and rescheduling, `alternatives` contains up to three verified continuous openings in the following week. Invitation replies report the conflict without suggesting alternate times. `pending` returns a private review ID. Keep it with the original caller and calendar. Use `await meetings.async_status(hass, user_id, via, request_id)` for `pending`, `uncertain`, `applied`, `rejected`, `expired` or `not_applied`. After the owner moves a pending meeting, the original calendar still finds it if the requester can use both calendars. Status is limited to that authorized requester, the active binding and the retained queue or history. A missing status gives no evidence of delivery or absence. For display use the Telegram labels for pending and expired, and `meeting_applied` for applied.

When a chat change detached an uncertain attempt, an authorized matching preparation checks the provider before looking for openings. A confirmed insert may itself occupy the requested time. For the original requester, `Problem("applied")` ends that submission without a new review. Display `meeting_applied` and stop. The new channel cannot retrieve the old decision by request ID. Other requesters receive no decision details.

### Existing meetings

In the private Telegram menu, choose a calendar by name under **Agenda** or **Invitations** and tap the event number. The detail view offers cancellation to an eligible organizer and available responses to an eligible invitee. Each action opens a proposal. Changes to a repeating event apply to the selected occurrence.

Read a fresh `calendars.async_agenda(..., refresh=True)` and verify `status == "ok"`. Let the user select one exact source, including the account and calendar. Never use the combined event's title or iCalendar UID as a target. Pass `event_id=source["id"]` to `async_select`. For a non-recurring event use `scope="single"`. For one explicitly selected occurrence use `scope="instance"` and supply the original occurrence identifier.

```python
target = await meetings.async_select(
    hass, user_id, via, scope="instance", event_id=source["id"],
    original=source["instance"] if google else source["recurrence_id"],
)
prepared = await meetings.async_prepare(
    hass, user_id, target, action="reschedule",
    notification="all" if google else "provider",
    start=chosen_start, minutes=45, time_zone="Europe/Istanbul",
)
```

For `cancel`, `accept`, `decline` or `tentative`, pass only the target, action and notification policy after the caller arguments. Only the organizer can move or cancel an event. Responses change the selected account's own decision. Existing recipients, title and location come from the verified event. No series creation, series-wide mutation, participant editing or implicit master fallback is available. Ambiguous times, missing identities, obscured private events and unsupported capabilities stop preparation.

When an existing Google or Yandex event has an empty or omitted summary, the proposal keeps an empty title. The agenda and private review show a localized **Untitled event** label. Rescheduling, cancelling or replying never writes that label to the event.

A timed event can start and end in different IANA time zones. For example, on 15 January, 09:00 in New York (UTC−05:00) to 09:00 in Chicago (UTC−06:00) takes one hour. The review shows each local timestamp with its own offset and zone. Availability and duration use elapsed time. Rescheduling shows that original interval alongside the new start and end in the chosen booking zone. Responses and cancellations leave the provider's times untouched. An explicit offset must agree with the named zone, including during a repeated hour. Keep using the original occurrence identifier even when an instance has moved. For Yandex, pass the [raw recurrence ID](calendars.md#yandex-360-calendar-api) unchanged, including any explicit offset. A floating original has no implied connection to the current start zone.

Google marks the attendee for the [event copy](https://developers.google.com/workspace/calendar/api/v3/reference/events) with `self`. A shared calendar can therefore identify someone else. To reply, select the signed-in account's primary calendar. Secretary requires a single `primary: true` in the [calendar list](https://developers.google.com/workspace/calendar/api/v3/reference/calendarList), the owner role and one self-attendee whose normalized email matches that calendar ID. Secretary checks these conditions again before sending. Authorized organizers can still create, move and cancel on secondary calendars. Yandex identifies the responder through `participants/me`.

Create and move operations check the selected calendar and any guests. Acceptance and tentative responses check the selected calendar. These booking actions allow at most 25 attendees and require 1–1440 elapsed whole minutes. Declining or cancelling reserves no new time and needs no free/busy lookup. Both actions require the complete participant list and the full review must fit in one Telegram message in both supported languages. The review keeps the exact positive interval of the selected timed event, including multi-day events. It shows elapsed seconds when the duration is not a whole number of minutes. Only an exact occurrence with matching old bounds can be excluded from owner availability or identified Yandex busy records. Google guest free/busy intervals lack event IDs. An overlapping block there remains busy even if it may belong to this meeting.

### Guests with unknown availability

Google and Yandex often do not share the schedule of a person outside your organization. Secretary can still prepare a creation or a move with such a guest. `Preparation.unchecked` lists their addresses, and the Telegram review shows them next to **Availability unknown**. The selected calendar and every other guest must be free.

The approval covers only the guests named in that review. If another guest's schedule becomes hidden before you approve, Secretary shows the updated review and waits for a new decision. If that happens after the approval, nothing is written. Timeouts, rate limits and other provider errors still stop the meeting. The paid Yandex 360 API does not tell a hidden schedule from missing access, so a denied lookup stops the meeting there.

## Provider and recovery limits

The handler refreshes identity, roles, event revision, participants and availability, then checks the live private reservation immediately before sending. Google uses a [stable insert ID](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert), [If-Match](https://developers.google.com/workspace/calendar/api/guides/version-resources) on edits and deletion, and the exact instance ID. If the final checks stop the operation before dispatch, the request can expire or be rejected. Reopen it for a fresh decision after resolving the problem. When Google rejects an If-Match precondition with HTTP 412, use **Check result**, select the updated event and prepare the change again. A new approval is required. Yandex uses [Calendar events](https://yandex.ru/dev/yandex-360/calendar/ru/api/events/post-event), the exact original `recurrence_id` for one occurrence and [participants/me](https://yandex.ru/dev/yandex-360/calendar/ru/api/participants/patch-my-participation) for responses. No Yandex atomic revision precondition is assumed for the API. [CalDAV](calendars.md#yandex-caldav) compares versions before each write. Concurrent provider changes after the last read remain possible.

Secretary checks the saved event and participant set or verifies deletion. After an acknowledged deletion it checks the entire original interval in consecutive agenda reads of at most 62 days each, then checks the exact event or occurrence. Incomplete coverage leaves the result uncertain. Confirmation concerns provider state. Email delivery is unverified.

The private review store contains contact queries, selected addresses and verification digests until resolution. A separate private per-connection HA Store retains up to 100 acknowledged request IDs with snapshot digests and event IDs for readback, including a rejection marker for Google precondition failures. Account removal erases those receipts. Protect HA storage, backups and Telegram history.

If you change settings such as the display language during a write, Secretary saves a valid acknowledgement on the original connection. After a reload, use **Check result** to verify the change with current read access.

An older calendar proposal with a meeting payload retains its built-in ownership. Receipt digests omit the later `builtin` marker and address-book routing data, preserving compatibility with earlier receipts. Existing single-zone proposals need no conversion. Missing endpoint zone pairs indicate the earlier single-zone format, and Secretary preserves its receipt digest. For events with different endpoint zones, the private snapshot includes both names. An RSVP readback must match both names and both instants. A reschedule must match the new interval in its chosen zone.

If account verification times out or returns a malformed response after dispatch, send `/secretary` and open **Pending requests** for a fresh link, then use **Check result**. Retry this check after a temporary outage. There is no need to open the agenda first. A failed lookup leaves the attempt uncertain. The owner can check a lost Google or Yandex CalDAV insert reply by deterministic ID. Readback requires authorized calendar listing and event reads, including full event and participant details for a saved event. It can succeed after the account loses edit or contact access. The [recovery screen](telegram-approvals.md#recovery-and-retention) keeps proposal details private. A hidden or incomplete copy cannot confirm a change. The connection's calendar rate limit also applies to event reads and writes. Without authoritative evidence, a lost Yandex API creation reply or other ambiguous change can remain unresolved indefinitely. No automatic retry or resend is available. Verify uncertain outcomes directly before disconnecting or changing the approval chat.

## Validation

Run `python3 -m unittest discover -s tests` without provider access. Repeat under Core with integration dependencies for the sign-in and CardDAV cases. For controlled acceptance, use only isolated accounts and synthetic recipients. Confirm one solo event, one invitation, one moved occurrence with its siblings unchanged, one cancellation, a self-only response and actual notification counts per provider. Reject another request and change availability, roles and participants during review. Verify zero sends in those cases. Interrupt a response and check recovery across restart. Live provider behavior remains unverified.
