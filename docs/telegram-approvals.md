# Private Telegram approvals

## Set up and review

1. In Home Assistant, set up the [Telegram bot integration](https://www.home-assistant.io/integrations/telegram_bot/) with an incoming update mechanism and allow the owner's private chat. Verify the recipient yourself. In a private conversation the Telegram user ID must equal the positive chat ID. The HA user ID is a separate identity.
2. Open **Secretary → Configure → Choose Telegram approval chat**. Select the active HA owner, the bot and the exact private destination. Check the displayed chat ID against the recipient you intend to authorize. The first chat in the bot's allowlist has no special status. Use the same dialog to change the binding or **Disconnect approval chat** to remove it.
3. Enable the account features and [connect the profile](accounts.md#start-in-home-assistant). First sign-in clears existing local grants. Then grant the owner read access and grant proposal access to the person requesting a change. If one person does both, grant both permissions. For calendars, allow the specific calendar. Binding a chat grants no account permissions.
4. Send `/secretary` in that chat. **Pending requests** holds proposed writes, including deferred ones. **Tasks** lists ordinary tasks. Agenda, invitations, drafts, mail and tasks appear for readable features. Use **Next** and **Previous** to move between readable calendars or accounts. Secretary loads one target at a time. [Calendars](meetings.md) and [task lists](tasks.md) have built-in adapters for eligible profiles. Other features need their own adapters. A missing adapter or an oversized summary shows a notice for that target. You can still reach the other targets. **Recent decisions** shows up to 20 outcomes.
5. Open a pending request and inspect the action, sender, provider account, exact destination, content, times, attendees, conflicts and revision as applicable. Quotes mark field boundaries and `\n` in a quoted string represents a newline. Oversized proposals are refused to keep the entire review and its buttons together.
6. **Approve** requests a fresh verification before the write. Changes to the reviewed snapshot require a new decision. **Reject** closes the request. **Decide later** returns to the pending list. **Edit content** gives a single-use code. Send that code, one space and the entire replacement text in the private chat. Review the refreshed message. To change the destination, identity or operation, reject the original and prepare a new request.

[Publishing calendars to Home Assistant](calendars.md#configure-the-account) is optional and independent of the chat. A published calendar does not supply a Telegram adapter. Do not publish a calendar just to review a proposed event.

Use **Secretary language** to select English, Russian or the HA system language. The HA frontend profile still controls settings labels. Reopen the menu after a language change.

## Add a button to an existing menu

Append one row to the existing HA `telegram_bot.send_message` inline keyboard. Keep the existing rows, bot and private chat destination. Use `Secretary:/secretary` for English or `Секретарь:/secretary` for Russian. A Python menu builder can use `Menu(entry.runtime_data, hass.config.language).button("secretary")` from `telegram_ui` for the configured language. Both routes open the same menu as the command. Secretary sends its own inline keyboards and leaves other commands, reply keyboards and bot settings in place. It cannot change messages that another automation already sent.

## Recovery and retention

Secretary saves the owner, bot, allowed chat reference, selected positive chat ID and a fresh random selection ID in the service entry options. A change to the underlying destination disables delivery, even if the allowlist entry keeps its name. Older selections without both IDs also require explicit reselection. Open Configure and verify the private chat again.

The queue is local to the service entry. Private HA Store holds the selected binding, full pending proposals, requester references, verification data and short decision summaries. Protect HA storage, traces, backups and the Telegram chat as private data. Removing a message from Telegram does not erase a pending request. Clearing local storage does not delete chat messages.

Requests expire 24 hours after creation, including time spent deferred. Expired requests cannot execute. The queue holds up to 20 open or unresolved requests. Completion, rejection and expiry remove the full proposal from the queue. Meeting decisions include an opaque digest of the request ID and requester for authorized status queries. A detached uncertain meeting retains that digest until resolution to keep the result private. The last 20 decisions retain the account and its connection identifiers, feature, target calendar if applicable, action, time and outcome. Reloading or restarting Secretary invalidates decision buttons, pagination tokens and edit codes. Reconnecting a provider or replacing an adapter also invalidates that adapter's decision buttons and edit codes. Reopen retained requests before deciding. An authorized owner can still open a retained request from an earlier **Pending requests** list. Its stable `VIEW` ID opens a fresh review and grants no permission to execute. Use `/secretary` to reopen the list if Telegram delivery could not be verified.

Secretary records an attempt before it calls a provider. If the result is uncertain, **Check result** performs a read-only lookup. An active owner who retains read access can check the result even if the requester lost proposal access or left Home Assistant. A confirmed write closes the request. Confirmed absence permits another manual approval only before expiry and with both users still authorized. If the requester has lost access, confirmed absence closes the request. An uncertain attempt stays blocked across expiry and restarts. Check partial deliveries with the provider. A timeout, missing receipt or partial delivery alone cannot establish that nothing happened. [Meeting reviews](meetings.md) offer location edits only on creation. Other meeting changes require a new proposal. A successful readback confirms the calendar change. Mail delivery remains unconfirmed.

Reopening a meeting awaiting approval runs the calendar adapter's read-only refresh. It verifies the exact selection, including the current event, participant list and revision for an existing meeting or the original address book and matching identity for a contact-based invitation. It checks availability for booking actions. Pending meetings appear as numbered calendar links without account or proposal details. If account verification times out or returns a malformed response, the authorized owner can still reject or defer a pending meeting without a provider call. Reopen the link to retry verification, including after reloading Secretary. Reopening invalidates earlier decision buttons and edit codes. Only a successful live check can reveal details, start an edit or authorize a change. A fresh submission or edit uses its just-verified snapshot for the first display. Losing the calendar read scope, failing an identity match, requiring sign-in again or changing the connection blocks this recovery. During an account outage, recent meeting decisions and ordinary pending status queries stay unavailable.

An uncertain meeting shows only a numbered **Check result** link in **Pending requests**, even after restart. If account verification temporarily fails after a write or during a check, the owner can reopen this link or a saved request link and check again. Each check verifies the live account and calendar permissions before reading provider evidence. It never looks up contacts or repeats the change. A revoked read grant or disconnected account blocks recovery through that connection. The owner can check with calendar read access on the original connection after Contacts or calendar writes are disabled. Secretary compares the stored proposal with provider evidence privately. Pending and recent summaries omit recipients and lookup details. Earlier messages remain in Telegram.

Disconnecting or saving a chat selection invalidates all pending decisions and visible history, even when you select the same recipient. Connecting or deleting a provider account reloads the service. Requests and history for other connections survive. Reopen them with `/secretary` to get fresh buttons. Deleting a connection invalidates its reviews and history even if you later reuse its name. Renewing access to the same identity with **Reconfigure** preserves its binding. If Secretary cannot verify storage cleanup, the channel stays unavailable. Correct the storage problem and reload Secretary.

Resolve uncertain outcomes before switching whenever possible. Secretary retains unresolved attempts privately for reconciliation. An authorized matching submission for the same provider identity checks the original request ID before refreshing the target. This lets an adapter confirm a deletion even when the item is gone. Confirmed completion stops the submission and clears any open duplicate review. Confirmed absence clears the old attempt but still requires a complete refresh and a new manual approval. Secretary checks the refreshed proposal for other uncertain attempts too. The new chat cannot open the old request. Legacy attempts without identity proof block matching retries and cannot be passed to an adapter. Verify outstanding writes directly with the provider before deleting the Secretary service, which removes its store including unresolved attempts.

## Connect a provider adapter

Register an adapter during provider setup and release it on provider unload. Use the configured profile name and one of `calendars`, `mail` or `tasks`. The registry survives Secretary reloads. Each handler belongs to the profile name, provider, connection, identity and feature it was set up for. Secretary rebuilds its built-in task and calendar handlers from the current settings on reload.

Each calendar connection has one active handler. A loaded provider with Calendars enabled, a reader, an allowed calendar and the Read events operation installs the built-in meeting handler. It replaces a generic calendar registration made before setup, including one made during a service reload. Other duplicate registrations fail. The displaced handler cannot unregister its replacement or resume automatically. For a generic-only connection, register the custom handler again after releasing the built-in slot. Other profiles and features keep their own registrations.

The [account layer](accounts.md#integration-api) saves `binding` (a fresh opaque UUID for each connection) and `identity` (a stable provider-qualified digest) in `entry.options["accounts"][account_name]`. Both are required. Local preferences alone cannot activate an adapter. Keep credentials in the provider's authorization session. Pass the same verified profile snapshot to registration and use its identifiers in proposals. Never attach an existing adapter to a replacement profile by looking up its name again.

The following example assumes `entry` is the Secretary entry, `adapter` is the trusted implementation for that connection and `provider_entry` is its config entry.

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
reviews = get_reviews(hass)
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
        destination="recipient@example.invalid",
        title="Example subject",
        content="Synthetic body",
        revision="draft-v1",
        conflicts=(),
    ),
)
```

- `refresh(proposal) -> Proposal | None` is asynchronous and read-only. Check `bound(entry, provider_entry)` against the current service entry. Verify the current provider identity, authorization, allowed operation, provider revision, exact targets and conflicts. Preserve the account name, provider, binding and identity. Return the complete immutable snapshot or `None` if any check is unavailable. An empty conflicts tuple explicitly means verified clear. Return a revised snapshot when details change. Identity, operation, destination or resource changes require a new proposal. Preserve edited content when valid.
- For built-in calendar changes use [meeting preparation](meetings.md#trusted-python-api). Its concrete `Proposal.meeting` payload distinguishes these requests in storage. Generic calendar adapters must leave `meeting` unset. Secretary hides requests and history belonging to the other adapter. Ordinary drafts expire as usual. Equivalent writes across adapter types block a retry without sharing proposals or checking each other's receipts. An uncertain attempt stays saved until the corresponding adapter can verify it. For an older custom attempt, restore the original trusted adapter on a generic-only connection and use **Check result**. If the original identity is unknown, verify the outcome directly with the provider. A replacement adapter cannot resolve it by submitting a matching change.
- For calendars, use the exact allowlisted calendar as `destination`, include attendees, explicit start and end with offsets, and the time zone. For mail include the full recipient list, subject and body. For [tasks](tasks.md), include the storage source, list ID, list title, task title, notes and separate date-only scheduled day and deadline. Only calendars use `attendees`, `start`, `end` and `time_zone`. Only tasks use `list_title`, `scheduled` and `deadline`. Identify existing items with `resource` and bind `revision` to the current account and item version. Never use implicit defaults or send extra fields invisible to the reviewer. Reject operations the proposal cannot fully express.
- Trusted adapters must supply stable, canonical, non-secret identifiers and address forms at submission and refresh. Resolve aliases to the same source, calendar, event and attendee identifiers before constructing the proposal. Secretary cannot infer provider aliases from display names or free text.
- For the same verified provider identity, a calendar retry must match the provider, action, source, destination, event resource, title, content and time zone exactly. The interval and attendee set must also match. A new local profile name, connection, revision or conflict report does not distinguish a retry.
- Retry matching compares offset-bearing ISO start and end times by instant. For example, `09:00:00Z` and `10:00:00.000+01:00` on the same date match. A local time compares only with another local time in the same time zone. Date-only values remain distinct from midnight.
- Calendar retry matching ignores attendee order and duplicates. It lowercases only simple email addresses accepted by `planner.address` and compares other attendee identifiers verbatim. These rules leave the displayed, stored and executed proposal intact. Even a change in attendee order or timestamp spelling requires fresh approval of the exact snapshot.
- `execute(request_id, proposal) -> Outcome` is the sole write path. Execute exactly the reviewed snapshot once. Enforce revision preconditions at the provider boundary, use the stable request ID for idempotency and provide a durable way to find the result. Return `Outcome.APPLIED` only for confirmed completion. The meeting adapter can return `Outcome.NOT_DISPATCHED` when its final checks stop a reserved action before any mutation request. This consumes the button and requires a fresh decision. All other results and exceptions block execution until reconciliation. A Google HTTP 412 rejection is recorded for **Check result**. Before a new attempt under that review ID, the adapter removes the rejection marker and verifies its removal in storage.
- `reconcile(request_id, proposal) -> Outcome` is asynchronous and read-only. Return `APPLIED`, `NOT_APPLIED` or `UNKNOWN` from `secretary.approvals.Outcome`. Use the original request ID to identify the attempt. The lookup can run before `refresh`. Independently verify the current connection, provider identity and read authorization before checking the receipt. On the same connection the adapter receives the original proposal. On a new connection to the same verified provider identity, it receives the matching submission so that the previous connection's verification details stay private. A different revision or missing receipt proves nothing about the original attempt. Only return `NOT_APPLIED` if even a late or partial write is ruled out. Never resend during lookup.
- Optional `browse(section, calendar) -> str` returns a short plain-text read-only summary scoped to that profile and calendar. Calendar sections are `agenda` and `invitations`. Mail sections are `drafts` and `mail`. The task section is `tasks`. The calendar argument is `None` for mail and tasks. Return an empty string for an empty view.
- Bound provider calls with timeouts and avoid calling back into the queue from a handler. The service serializes reviews through completion. Submission returns a request ID after queuing, never authorization to execute. Treat `Problem` as a safe error code. The Telegram listeners accept direct local bot events only. HA integrations, trusted adapters and administrators are inside this trust boundary.

## Verify in isolation

Run `python3 -m unittest discover -s tests -p 'test_telegram.py'` and then `python3 -m unittest discover -s tests` from the repository root. The Telegram tests simulate two private chats, the HA event bus, service responses, storage, account readers and writes. They include the service and provider entry lifecycles with simulated Core updates. They require no credentials or network. The options flow tests require Core.

For a Core 2026.12.3 check, use an isolated configuration and mocked Telegram transport and provider destinations. Supply synthetic bound profiles, register the handlers above, configure two synthetic private chats on one bot, select the second, and add an unrelated row alongside the Secretary button. Verify the real HA service schema and response, the local event context and that only the selected chat receives a message. Open both menu routes in both languages, defer and reopen, edit, restart, then approve twice concurrently. Expect one provider call with the edited payload. Expect zero writes for wrong user, group, bot or message, expired, rejected and disconnected cases. Simulate a lost provider response, revoke the requester's access, restart and confirm that the owner can check the result without a second write. Change the positive chat ID behind the selected reference, reload and verify neither chat receives a menu until explicit selection. Reuse a profile name with another identity and check that previous results and decisions stay private. Navigate eleven calendars with 400-character summaries in each language.

With two simulated provider entries, check for one reply to `/secretary` before and after connecting and deleting the second account. Check the first account’s grants, pending requests and history after each reload. Check that the second account needs fresh grants, stale buttons never write, and deleting the service removes both its remaining entries and the approval store.
