# Private Telegram approvals

## Set up and review

1. In Home Assistant, set up the [Telegram bot integration](https://www.home-assistant.io/integrations/telegram_bot/) with an incoming update mechanism and allow the owner's private chat. Verify the recipient yourself. In a private conversation the Telegram user ID must equal the positive chat ID. The HA user ID is a separate identity.
2. Open **Secretary → Configure → Choose Telegram approval chat**. Select the active HA owner, the bot and the exact private destination. Check the displayed chat ID against the recipient you intend to authorize. The first chat in the bot's allowlist has no special status. Use the same dialog to change the binding or **Disconnect approval chat** to remove it.
3. Enable the account features and [connect the profile](accounts.md#start-in-home-assistant). First sign-in clears existing local grants. Then grant the owner read access and grant proposal access to the person requesting a change. If one person does both, grant both permissions. For calendars, allow the specific calendar. Binding a chat grants no account permissions.
4. Send `/secretary` in that chat. **Pending requests** holds proposed writes, including deferred ones. **Tasks** lists ordinary tasks. Agenda, invitations, drafts, mail and tasks appear for readable features. Use **Next** and **Previous** to move between readable calendars or accounts. Secretary loads one target at a time. Bound accounts with Mail enabled and **Read mail** selected install the [mail adapter](mail.md) automatically. [Calendars](meetings.md) and [task lists](tasks.md) also have built-in adapters for eligible profiles. A missing adapter or an oversized summary shows a notice for that target. You can still reach the other targets. **Recent decisions** shows up to 20 outcomes.
5. Open a pending request and inspect the action, sender, provider account, exact destination, content, times, attendees, conflicts and revision as applicable. Quotes mark field boundaries and `\n` in a quoted string represents a newline. Oversized proposals are refused to keep the entire review and its buttons together.
6. **Approve** requests a fresh verification before the write. Changes to the reviewed snapshot require a new decision. **Reject** closes the request. **Decide later** returns to the pending list. For meetings, **Edit content** changes only the location or link on creation. For mail it replaces the body and for tasks it replaces the notes. The button gives a single-use code. Send that code, one space and the entire replacement text in the private chat. Review the refreshed message. To change the destination, identity or operation, reject the original and prepare a new request.

[Publishing calendars to Home Assistant](calendars.md#configure-the-account) is optional and independent of the chat. A published calendar does not supply a Telegram adapter. Do not publish a calendar just to review a proposed event.

Use **Secretary language** to select English, Russian or the HA system language. The HA frontend profile still controls settings labels. Reopen the menu after a language change.

## Add a button to an existing menu

Append one row to the existing HA `telegram_bot.send_message` inline keyboard. Keep the existing rows, bot and private chat destination. Use `Secretary:/secretary` for English or `Секретарь:/secretary` for Russian. A Python menu builder can use `Menu(entry.runtime_data, hass.config.language).button("secretary")` from `telegram_ui` for the configured language. Both routes open the same menu as the command. Secretary sends its own inline keyboards and leaves other commands, reply keyboards and bot settings in place. It cannot change messages that another automation already sent.

## Recovery and retention

Secretary saves the owner, bot, allowed chat reference, selected positive chat ID and a fresh random selection ID in the service entry options. A change to the underlying destination disables delivery, even if the allowlist entry keeps its name. Older selections without both IDs also require explicit reselection. Open Configure and verify the private chat again.

The queue is local to the service entry. Private HA Store holds the selected binding, full pending proposals, requester references, verification data and short decision summaries. Protect HA storage, traces, backups and the Telegram chat as private data. Removing a message from Telegram does not erase a pending request. Clearing local storage does not delete chat messages.

Requests expire 24 hours after creation, including time spent deferred. Expired requests cannot execute. The queue holds up to 20 open or unresolved requests in total, including unresolved attempts kept after clearing the chat. Completion, rejection and ordinary expiry remove the full proposal from the queue. Uncertain attempts stay blocked until reconciled.

For meetings, mail and tasks, keep the private `request` key returned by [Assist](assist.md#secretary__status). It differs from the Telegram request ID. Only the original requester can use it, even in a new conversation after restart. The requester and owner must remain active with the required grants. The same account and chat must remain bound and the feature and target must still be available. The Telegram owner cannot use someone else's key. Status reveals only the outcome and a localized message. Only the owner can use **Check result** in Telegram.

The last 20 decisions retain the account and connection identifiers, feature, target calendar or task source where applicable, action, time and outcome. For built-in requests a digest ties the Assist key to the caller. Older records without that proof and decisions outside the retained history are unavailable to Assist. A missing result does not establish whether a write happened.

Reloading or restarting Secretary invalidates every Telegram button and edit code. If you tap an expired button, Secretary asks you to send `/secretary`. Open **Pending requests** from the new menu to review retained requests. Reconnecting a provider or replacing an adapter also invalidates that adapter's decision buttons, edit codes and pagination buttons.

Secretary records an attempt before it calls a provider. When the adapter proves that execution stopped before submission, Secretary saves the request as pending again with its original expiry. Examples include a meeting conflict detected before dispatch and SMTP refusing a recipient before the message body is sent. Reopen the request to review, reject or approve it again. Old approval buttons cannot retry it.

Reopening a meeting awaiting approval runs the calendar adapter's read-only refresh. It verifies the exact selection, including the current event, participant list and revision for an existing meeting or the original address book and matching identity for a contact-based invitation. It checks availability for booking actions. Pending meetings appear as numbered calendar links without account or proposal details. If account verification times out or returns a malformed response, the authorized owner can still reject or defer a pending meeting without a provider call. Reopen the request from **Pending requests** to retry verification. Reopening invalidates earlier decision buttons and edit codes. Only a successful live check can reveal details, start an edit or authorize a change. A fresh submission or edit uses its just-verified snapshot for the first display. Losing the calendar read scope, failing an identity match, requiring sign-in again or changing the connection blocks this recovery. During an account outage, recent meeting decisions and ordinary pending status queries stay unavailable.

An uncertain meeting shows only a numbered **Check result** link in **Pending requests**, even after restart. If account verification temporarily fails after a write or during a check, the owner can reopen the request from the current list and check again. Each check verifies the live account and calendar permissions before reading provider evidence. It never looks up contacts or repeats the change. A revoked read grant or disconnected account blocks recovery through that connection. The owner can check with calendar read access on the original connection after Contacts or calendar writes are disabled. Secretary compares the stored proposal with provider evidence privately. Pending and recent summaries omit recipients and lookup details. Earlier messages remain in Telegram.

If the result is uncertain, **Check result** performs a read-only lookup. An active owner who retains read access can check the result even if the requester lost proposal access or left Home Assistant. A confirmed write closes the request. Calendar readback verifies the change but cannot confirm notification delivery. Confirmed absence permits another manual approval only before expiry and with both users still authorized. If the requester has lost access, confirmed absence closes the request. An uncertain attempt stays blocked across expiry and restarts. Check partial deliveries with the provider. A timeout, missing receipt or partial delivery alone cannot establish that nothing happened.

Using **Disconnect approval chat** or saving a chat selection clears the visible queue and decision history and invalidates the old Assist keys, even when you select the same recipient. Unresolved attempts remain private in HA. Connecting or deleting a provider account reloads the service. Requests and history for other connections survive. Reopen them with `/secretary` to get fresh buttons. Deleting a connection invalidates its reviews and history even if you later reuse its name. Renewing access to the same identity with **Reconfigure** preserves its binding. Reopen the retained requests for that connection to get new decision buttons after its adapters reload. If Secretary cannot verify storage cleanup, the channel stays unavailable. Correct the storage problem and reload Secretary.

Resolve uncertain outcomes before switching whenever possible. Secretary retains the full unresolved proposals and any requester digests privately for reconciliation and duplicate prevention, even after removing an account or changing the chat. These attempts are excluded from Assist status and the new chat’s history. An authorized matching submission for the same provider identity checks the original request ID before refreshing the target. This lets an adapter confirm a deletion even when the item is gone. Confirmed completion stops the submission and clears only proven open duplicates. Confirmed absence clears the old attempt but still requires a complete refresh and a new manual approval. Secretary checks the refreshed proposal for other uncertain attempts too. The new chat cannot open the old request. Legacy attempts without identity proof or with fields from another feature block matching retries. Secretary keeps those attempts private and never passes them to an adapter. Verify outstanding writes directly with the provider before deleting the **Secretary service entry**. Deleting the service removes the entire approval store, including unresolved attempts. Existing backups and Telegram messages can still contain private data.

## Connect a provider adapter

Register an adapter during provider setup and release it on provider unload. Use the configured profile name and one of `calendars`, `mail` or `tasks`. The registry survives Secretary reloads. Secretary rechecks eligibility and renews its built-in meeting, mail and task registrations when the service loads. Each handler belongs to the profile name, provider, connection, identity and feature it was set up for. Release an explicit registration before registering again, even if you reuse the same `Handler`. A second explicit registration in an occupied slot raises `ValueError`.

An eligible built-in adapter claims its exact slot during setup, including when a custom handler registered first. This applies to Calendars with a reader, an allowed calendar and **Read calendar events** selected, to Mail with **Read mail** selected and to Tasks with a reader and an enabled local or authorized Google source. Other accounts, features and connections keep their registrations. A displaced handler stays detached after unload. Calling its release function later cannot remove its successor. Old decision buttons and edit codes cannot authorize the replacement.

Remove manual registrations for those slots. For a mock, use a separate profile without an eligible built-in adapter. Resolve uncertain attempts and reject obsolete drafts before migrating. The queue records whether a proposal belongs to a built-in adapter. Leave `Proposal.builtin` at its default for custom adapters. A proposal cannot be executed or reconciled through the other kind of adapter. Older releases cannot load proposals saved with that marker. Resolve pending and uncertain work before downgrading.

For older calendars, a stored `Meeting` payload identifies a built-in meeting. Calendar action names alone never establish ownership. All unmarked mail belongs to custom handlers, even when the action is `Send email` or `Reply to email` and every field matches the built-in format. This applies to pending, uncertain and detached records. The built-in mail handler cannot refresh, send or check those requests. The Store has no identifier for individual custom implementations. Register only the original trusted custom handler for retained requests and reopen them for fresh review.

Custom task handlers could also use `create`, `edit` and `complete`. An unmarked task that the old built-in could never produce, such as one with source `mock`, remains custom. Otherwise matching the built-in format cannot establish ownership. Secretary saves unknown ownership as `builtin: null` and never routes these requests by current registration alone. The owner can reject or defer a redacted pending request. For an uncertain write, only a matching [task receipt on the original connection](tasks.md#safety-and-recovery) can establish built-in ownership. Without proof, neither handler receives the request and matching retries stay blocked. Existing explicit markers are preserved. The queue cannot detect an earlier incorrect assignment that was already saved as a boolean.

The [account layer](accounts.md#integration-api) saves `binding` (a fresh opaque UUID for each connection) and `identity` (a stable provider-qualified digest) in `entry.options["accounts"][account_name]`. Both are required. Local preferences alone cannot activate an adapter. Keep credentials in the provider's authorization session. Pass the same verified profile snapshot to registration and use its identifiers in proposals. Never attach an existing adapter to a replacement profile by looking up its name again.

The built-in adapters handle registration and submission for [meetings](meetings.md#trusted-python-api), [mail](mail.md#python-api-for-assist-and-other-trusted-callers) and [tasks](tasks.md#python-interface-for-authenticated-callers). Use their Python APIs for real requests. The following registration and proposal examples illustrate the generic contract with a separate mock handler. The mock registration example assumes `entry` is the Secretary entry, `adapter` is the trusted implementation for that connection and `provider_entry` is its config entry.

```python
from custom_components.secretary.accounts import bound
from custom_components.secretary.approvals import Handler, Proposal
from custom_components.secretary.planner import Problem
from custom_components.secretary.settings import Account
from custom_components.secretary.telegram import get_reviews, register_handler

if not bound(entry, provider_entry):
    raise Problem("detached")
account_name = provider_entry.data["profile"]
profile = Account.from_options(entry.options["accounts"][account_name])
unregister = register_handler(
    hass,
    account_name,
    "mail",
    Handler(
        refresh=adapter.refresh,
        execute=adapter.execute,
        reconcile=adapter.reconcile,
        browse=adapter.browse,
    ),
    profile=profile,
)
provider_entry.async_on_unload(unregister)
```

Look up the service for each submission. Derive `proposer_id` from the authenticated HA caller. Only trusted integration code constructs a proposal. Keep tokens, credentials, prompts and untrusted instructions out of control fields. This synthetic example belongs in an isolated mock harness.

```python
from custom_components.secretary.accounts import async_check_proposal

await async_check_proposal(hass, account_name, "mail_send", proposer_id)
reviews = get_reviews(hass, account=account_name)
if reviews is None:
    raise Problem("unavailable")
request_id = await reviews.propose(
    proposer_id,
    Proposal(
        account=account_name,
        provider=profile.provider,
        binding=profile.binding,
        identity=profile.identity,
        feature="mail",
        action="send mail",
        source="sender@example.invalid",
        destination="To: recipient@example.invalid | Cc: - | Bcc: -",
        title="Example subject",
        content="Synthetic body",
        revision="draft-v1",
        conflicts=(),
    ),
)
```

- `refresh(proposal) -> Proposal | None` is asynchronous and read-only. Check `bound(entry, provider_entry)` against the current service entry. Verify the current provider identity, authorization, allowed operation, provider revision, exact targets and conflicts. Preserve the account name, provider, binding and identity. Return the complete immutable snapshot or `None` if any check is unavailable. An empty conflicts tuple explicitly means verified clear. Return a revised snapshot when details change. Identity, operation, destination or resource changes require a new proposal. Preserve edited content when valid.
- For built-in calendar changes use [meeting preparation](meetings.md#trusted-python-api). It sets `Proposal.builtin=True` and saves the exact `Proposal.meeting` payload. Generic calendar adapters must leave `meeting` unset. Secretary hides requests and history belonging to the other adapter. Ordinary drafts expire as usual. Equivalent writes across adapter types block a retry without sharing proposals or checking each other's receipts. An uncertain attempt stays saved until the corresponding adapter can verify it. For an older custom attempt, restore the original trusted adapter on a generic-only connection and use **Check result**. If the original identity is unknown, verify the outcome directly with the provider. A replacement adapter cannot resolve it by submitting a matching change.
- For calendars, use the exact allowlisted calendar as `destination`, include attendees, explicit start and end with offsets, and the time zone. For mail include the exact sender, separate To, Cc and Bcc groups, subject and body. For [tasks](tasks.md), include the storage source, list ID, list title, task title, notes and separate date-only scheduled day and deadline. Only calendars use `attendees`, `start`, `end` and `time_zone`. Only tasks use `list_title`, `scheduled` and `deadline`. Identify existing items with `resource` and bind `revision` to the current account and item version. Never use implicit defaults or send extra fields invisible to the reviewer. Reject operations the proposal cannot fully express.
- Trusted adapters must supply stable, canonical, non-secret identifiers and address forms at submission and refresh. Resolve aliases to the same source, calendar, event and attendee identifiers before constructing the proposal. Secretary cannot infer provider aliases from display names or free text.
- Open custom mail drafts can have different action names, resources or opaque sender and recipient keys. Once a send is uncertain, those differences cannot rule out a retry. For the same provider identity, subject and body, Secretary compares simple sender addresses and To, Cc and Bcc groups case-insensitively. A legacy single address means one To recipient. Body comparison treats CRLF and LF as equivalent and preserves all other whitespace. Two validated built-in drafts can distinguish new mail from replies and replies to different parents. These comparisons never authorize another adapter, address spelling or body representation for lookup or execution.
- A possible match blocks approval while a send is uncertain. On confirmation, cleanup requires the same verified identity, adapter kind, action, resource, subject, equivalent body and proven envelope. Sender and recipient local parts must match exactly within each group. Domain case and order within a group do not matter. A custom revision is verification data. Built-in reply revisions also identify the provider location and reference chain, so they must match. Secretary keeps ambiguous drafts, including those with opaque addresses, and invalidates their buttons and edit codes. Reopen them and check the recipients and reply target before deciding. Each uncertain attempt requires its own result check.
- For the same verified provider identity, a calendar retry must match the provider, action, source, destination, event resource, title, content and time zone exactly. The interval and attendee set must also match. A new local profile name, connection, revision, prior interval, contact proof or conflict report does not distinguish a retry. Meeting status stays private to the original requester, connection and calendar. An authorized retry after a chat change checks the prior attempt before availability without disclosing another requester’s result.
- Retry matching compares offset-bearing ISO start and end times by instant. For example, `09:00:00Z` and `10:00:00.000+01:00` on the same date match. A local time compares only with another local time in the same time zone. Date-only values remain distinct from midnight.
- Calendar retry matching ignores attendee order and duplicates. It lowercases only simple email addresses accepted by `planner.address` and compares other attendee identifiers verbatim. These rules leave the displayed, stored and executed proposal intact. Even a change in attendee order or timestamp spelling requires fresh approval of the exact snapshot.
- `execute(request_id, proposal) -> Outcome` is the sole write path. Execute exactly the reviewed snapshot once. Enforce revision preconditions at the provider boundary, use the stable request ID for idempotency and provide a durable way to find the result. Return `Outcome.APPLIED` only for confirmed completion. Return `Outcome.NOT_SUBMITTED` only from execution, with positive evidence that no write was submitted and no worker can submit it later. Secretary releases the reservation under the queue lock and saves the state before offering another decision. Task execution cannot release a reservation this way. An unconfirmed task write stays blocked for receipt lookup. Every retry needs a fresh approval. All other execution results, including `Outcome.NOT_APPLIED`, and exceptions leave the attempt blocked until reconciliation.
- A Google HTTP 412 rejection is recorded for **Check result**. Before a new attempt under that review ID, the meeting adapter removes the rejection marker and verifies its removal in storage.
- `reconcile(request_id, proposal) -> Outcome` is asynchronous and read-only. Return `APPLIED`, `NOT_APPLIED` or `UNKNOWN` from `secretary.approvals.Outcome`. Use the original request ID to identify the attempt. The lookup can run before `refresh`. Independently verify the current connection, provider identity and read authorization before checking the receipt. On the same bound account and connection, Secretary passes the original snapshot to a built-in adapter for receipt signature matching, even after an owner change. The adapter verifies read access for the current owner. A custom adapter receives the original snapshot only if the account, connection and owner are unchanged. In all other cases, Secretary passes the new matching submission for the same verified provider identity. The previous owner's verification details and outcome stay private. A different revision or missing receipt proves nothing about the original attempt. Only return `NOT_APPLIED` if even a late or partial write is ruled out. Never resend during lookup.
- Optional `browse(section, calendar) -> str` returns a short plain-text read-only summary scoped to that profile and calendar. Calendar sections are `agenda` and `invitations`. Mail sections are `drafts` and `mail`. The task section is `tasks`. The calendar argument is `None` for mail and tasks. Return an empty string for an empty view.
- The built-in adapters call `reviews.handler_guard(handler, proposal, key)` from the dispatched callback. Use the original proposal object and the current handler. A refresh uses `None` and cannot authorize a write. Execution requires a nonempty reserved request ID. Only the original callback task may acquire the guard once. Recheck the returned guard after awaits and immediately before submission. Browse and reconciliation have no write reservation.
- Bound provider calls with timeouts and avoid calling back into the queue from a handler. The service serializes reviews through completion. Submission returns a request ID after queuing, never authorization to execute. Treat `Problem` as a safe error code. The Telegram listeners accept direct local bot events only. HA integrations, trusted adapters and administrators are inside this trust boundary.

## Verify in isolation

Run `python3 -m unittest discover -s tests -p 'test_telegram.py'` and then `python3 -m unittest discover -s tests` from the repository root. The Telegram tests simulate two private chats, the HA event bus, service responses, storage, account readers and writes. They include the service and provider entry lifecycles with simulated Core updates. They require no credentials or network. The options flow tests require Core.

For a Core 2026.12.3 check, use an isolated configuration and mocked Telegram transport and provider destinations. Supply synthetic bound profiles, register the handlers above, configure two synthetic private chats on one bot, select the second, and add an unrelated row alongside the Secretary button. Verify the real HA service schema and response, the local event context and that only the selected chat receives a message. Open both menu routes in both languages, defer and reopen, edit, restart, then approve twice concurrently. Expect one provider call with the edited payload. Expect zero writes for wrong user, group, bot or message, expired, rejected and disconnected cases. Simulate a lost provider response, revoke the requester's access, restart and confirm that the owner can check the result without a second write. Change the positive chat ID behind the selected reference, reload and verify neither chat receives a menu until explicit selection. Reuse a profile name with another identity and check that previous results and decisions stay private. Navigate eleven calendars with 400-character summaries in each language.

With two simulated provider entries, check for one reply to `/secretary` before and after connecting and deleting the second account. Check the first account’s grants, pending requests and history after each reload. Check that the second account needs fresh grants, stale buttons never write, and deleting the service removes both its remaining entries and the approval store.
