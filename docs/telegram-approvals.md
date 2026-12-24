# Private Telegram approvals

## Set up and review

1. Open [@BotFather](https://t.me/BotFather) and send `/newbot`. Dedicate that bot to Secretary. Another polling client or webhook can interrupt approval updates.
2. Open **Secretary → Configure → Telegram bot and approval owners → Configure Telegram bot**. Enter the BotFather token. Secretary validates it with `getMe`. Check the displayed bot username and use **Save & close** before pairing. Secretary uses built-in long polling for updates and registers `/secretary` with `setMyCommands`.
3. Reopen the Telegram settings and choose **Add or update an approval owner**. Select the same active HA user assigned as the profile owner. For one-time pairing, ask the owner to open the private pairing link or send `/start <code>` to the bot within ten minutes. Submit to check the reply. For manual pairing, ask the owner to start the bot and enter their verified positive Telegram user ID as the private chat ID. Confirm both identities and save. Each owner needs a separate private chat.
4. In **Manage accounts → Features and access**, grant that owner read access for each feature they review. Grant the requester the read and proposal access they need. Calendar proposals also require an allowed calendar. [Account setup](accounts.md#start-in-home-assistant)
5. Open `/secretary` in the paired chat. **Pending requests** holds proposals for profiles that owner reviews, including deferred requests. **Recent decisions** shows up to 20 outcomes. Agenda and invitations group events by day in the Home Assistant time zone. Mail lists senders and subjects and marks unread messages with 🔵. Drafts show the subject and day. Tasks are grouped by list with their dates and done marks. A long list ends with the number of entries not shown. Choose an account or calendar by name. A check mark indicates the current choice. **Next** and **Previous** appear when the names span more than one page. Calendars without a known name use their account and a number. Tap a number beside a task or event to open its details and available actions. **Add** under Tasks starts a new task. Each action opens a proposal for your review. Open a proposal to review the exact action and details before deciding. The card shows names, addresses, texts and times in full. A time zone is named only if it differs from the Home Assistant one. A meeting card names the calendar above its ID. A single-line value with invisible characters or extra spaces appears in quotes with those characters spelled out. A mail body or notes keep their lines and spaces as they are, and only invisible characters are spelled out.
6. **Approve** runs fresh verification before writing. **Reject** closes the request. **Decide later** returns to the queue. Reply to the card to correct a request, or use **Edit** on supported cards when Telegram conversation is off. The field menu covers the title, time and duration, location or guests on a new meeting, the title or notes on a task creation or edit, or the subject or body of a new outgoing message. On mail replies, **Edit content** opens the body prompt directly. When prompted, reply once in the paired chat. New task titles and custom postponement dates use the same reply mechanism. Secretary verifies the edit and shows the updated card for a fresh approval.

Secretary updates its menu and review message in place when Telegram accepts the edit. If editing fails, Secretary can send a fresh message in the same private chat. Old buttons show a localized stale alert when used in an active paired chat. Send `/secretary` to reopen the menu. **Secretary language** controls menus and alerts, and the HA frontend profile controls setup form labels.

With **Watch** enabled, an ordinary message starts a private conversation. Secretary can prepare account changes during a conversation and sends each proposal through the usual approval queue. Watch checks and conversation turns run independently of approvals. [Watch reports and controls](watch.md)

When [Telegram conversation](watch.md#reports-and-conversation) is enabled, reply to a pending card with the correction. Try “Move it to eleven” or paste the full new mail body. Secretary checks the revision and sends one fresh card for the same request and expiry. Use its **Approve** button. The old buttons expire. You can also name a pending request in chat or Assist. Say “Withdraw that request” to reject it. After a restart, name the request so Secretary can find it in the pending list.

If Telegram does not confirm delivery of the revised card, reopen the saved request from **Pending requests**.

If a provider check fails during a revision, the saved request stays pending. Ask for the correction again to retry the check when the provider is back.

Current **Edit** prompts apply supported formats directly, and Telegram conversation handles plain-language time and guest replies and replies to older prompts for pending requests.

## Contact cards

Contact requests show the account, address book and name. Create and edit requests show the full change, including the old and new values for each changed field. Approval is unavailable if the full change cannot fit. Delete requests show the data that will be lost and list attachments by type. Long delete cards prioritize the contact name, email addresses and phone numbers, then report how many fields did not fit. Unreadable fields are labeled when they fit. You can still approve the deletion.

The requester needs **Read contacts** and **Propose contact changes**. If there is no saved choice for **Propose contact changes**, the profile owner gets it by default with **Read contacts**. The owner needs **Read contacts**, a paired private chat and a connection with **Edit contacts** selected and authorized. On **Approve**, Secretary reads the provider again. If the contact has changed, review the new values and approve again. If the change is already in place, Secretary closes the request without another write.

Use **Edit** to change the given, family or display name, nickname, organization, job title or note. Reply with the new value, or `/clear` to clear the field. Add or remove one email address or phone number at a time. When Telegram conversation is enabled, use the reply hint on the card. A confirmed result shows any fields the address book stored differently and their stored values.

An unknown result survives a restart. **Check result** only reads provider evidence. If Secretary interrupted the write before it could save a receipt, or Google did not return the ID of an uncertain new contact, the request stays blocked. Google contact deletion uses a fresh revision check before submission. The [Google delete endpoint](https://developers.google.com/people/api/rest/v1/people/deleteContact) accepts only the contact resource name, so another client can still change the contact between that check and deletion.

## Recovery and retention

Secretary stores the bot configuration and each owner's confirmed private binding in the service options. Each owner has an independent private HA Store for full pending proposals, requester references, verification data and recent decision summaries. Protect HA storage, backups, traces and Telegram history. Removing a message from Telegram leaves the local review intact.

Requests expire 24 hours after creation, including time spent deferred. Each owner queue holds up to 20 open or unresolved requests, including retained attempts after a chat change. Completion, rejection and ordinary expiry remove the full proposal from the queue. Uncertain attempts remain blocked until reconciled.

For built-in changes, keep the private `request` key returned by [Assist](assist.md#secretary__status). It differs from the Telegram request ID. The original requester and the profile owner can use a pending key to revise or withdraw the request. Only the original requester can use the exact key to check the outcome, even in a new conversation after restart. That status check returns the outcome and a localized message. The requester and owner must remain active with the required grants. The same account and chat must remain bound and the feature and target must still be available. Only the owner can use **Check result** in Telegram.

The last 20 decisions retain the account and connection identifiers, feature, target calendar or task source where applicable, action, time and outcome. For built-in requests a digest ties the Assist key to the caller. Older records without that proof and decisions outside the retained history are unavailable to Assist. A missing result does not establish whether a write happened.

Reloading or restarting Secretary invalidates approval and menu buttons and reply prompts. Tap a stale button in an active private chat for a localized alert, then open `/secretary` and **Pending requests** to get fresh controls. Reconnecting a provider or replacing an adapter invalidates its decisions, reply prompts and pagination buttons. Watch action buttons for the last 50 reports survive a restart in the current pairing.

Secretary records an attempt before it calls a provider. When the adapter proves that execution stopped before submission, Secretary saves the request as pending again with its original expiry. Examples include a meeting conflict detected before dispatch and SMTP refusing a recipient before the message body is sent. Reopen the request to review, reject or approve it again. Old approval buttons cannot retry it.

Reopening a meeting awaiting approval runs the calendar adapter's read-only refresh. It verifies the exact selection, including the current event, participant list and revision for an existing meeting or the original address book and matching identity for a contact-based invitation. It checks availability for booking actions. The Telegram pending menu shows numbered meeting links. If account verification times out or returns a malformed response, the authorized owner can still reject or defer a pending meeting without a provider call. Reopen the request from **Pending requests** to retry verification. Reopening invalidates earlier decision buttons and reply prompts. A successful live check is required to display the meeting card or apply a change to its draft. Assist lists the saved proposal using current and last verified grants. A fresh submission or edit uses its just-verified snapshot for the first display. Losing the calendar read scope, failing an identity match, requiring sign-in again or changing the connection blocks this recovery. During an account outage, recent meeting decisions and ordinary pending status queries stay unavailable.

An uncertain meeting shows only the kind of change and a numbered **Check result** button in **Pending requests**, even after restart. If account verification temporarily fails after a write or during a check, the owner can reopen the request from the current list and check again. Each check verifies the live account and calendar permissions before reading provider evidence. It never looks up contacts or repeats the change. A revoked read grant or disconnected account blocks recovery through that connection. The owner can check with calendar read access on the original connection after Contacts or calendar writes are disabled. Secretary compares the stored proposal with provider evidence privately. Pending and recent summaries omit recipients and lookup details. Earlier messages remain in Telegram.

If the result is uncertain, **Check result** performs a read-only lookup. An active owner who retains read access can check the result even if the requester lost proposal access or left Home Assistant. A confirmed write closes the request. Calendar readback verifies the change but cannot confirm notification delivery. Confirmed absence permits another manual approval only before expiry and with both users still authorized. If the requester has lost access, confirmed absence closes the request. An uncertain attempt stays blocked across expiry and restarts. Check partial deliveries with the provider. A timeout, missing receipt or partial delivery alone cannot establish that nothing happened.

**Disconnect one owner’s chat** clears that owner's visible queue and decisions and invalidates their Assist keys. **Disconnect bot and all chats** clears the bindings for every owner. Changing to a different bot also clears all bindings. Saving the same chat for the same bot preserves that binding and its records. Deleting an account clears its visible reviews and decisions. **Reconfigure** preserves the connection when renewing the same provider identity. Reopen retained requests after a reload to get fresh buttons.

Resolve uncertain outcomes before switching chats or account owners. Secretary retains unresolved attempts privately and checks matching submissions across owner stores before a new approval. When a detached attempt is confirmed, `confirmed_digests()` stores write signatures that block duplicates across owner queues without disclosing another owner's outcome. Confirmed absence still requires a fresh proposal and approval. Attempts without enough proof continue to block matching retries. Verify outstanding writes before deleting the service, which removes the approval stores, including unresolved attempts. Backups and Telegram messages can still contain private data.

Scheduled checks keep wishes and standing tasks in a separate private Store for each owner. Reloading, restarting and turning checks off preserve the notebook and its undo history. Removing the HA user, disconnecting their private chat, disconnecting the bot or removing the Secretary service deletes the affected notebook. [Set up scheduled checks](assist.md#secretary__watch).

## Connect a provider adapter

Register an adapter during provider setup and release it on provider unload. Use the configured profile name and one of `calendars`, `mail` or `tasks`. The registry survives Secretary reloads. Secretary rechecks eligibility and renews its built-in meeting, mail, task and contact registrations when the service loads. The contacts feature is reserved for the built-in adapter. Each handler belongs to the profile name, provider, connection, identity and feature it was set up for. Release an explicit registration before registering again, even if you reuse the same `Handler`. A second explicit registration in an occupied slot raises `ValueError`.

An eligible built-in adapter claims its exact slot during setup, including when a custom handler registered first. This applies to Calendars with a reader, an allowed calendar and **Read calendar events** selected, to Mail with **Read mail** selected and to Tasks with a reader and an enabled local or authorized Google source, and to Contacts with a reader and an authorized contact write operation. Other accounts, features and connections keep their registrations. A displaced handler stays detached after unload. Calling its release function later cannot remove its successor. Old decision buttons and reply prompts cannot authorize the replacement.

Remove manual registrations for those slots. For a mock, use a separate profile without an eligible built-in adapter. Resolve uncertain attempts and reject obsolete drafts before migrating. The queue records whether a proposal belongs to a built-in adapter. Leave `Proposal.builtin` at its default for custom adapters. A proposal cannot be executed or reconciled through the other kind of adapter. Older releases cannot load proposals saved with that marker. Resolve pending and uncertain work before downgrading.

For older calendars, a stored `Meeting` payload identifies a built-in meeting. Calendar action names alone never establish ownership. All unmarked mail belongs to custom handlers, even when the action is `Send email` or `Reply to email` and every field matches the built-in format. This applies to pending, uncertain and detached records. The built-in mail handler cannot refresh, send or check those requests. The Store has no identifier for individual custom implementations. Register only the original trusted custom handler for retained requests and reopen them for fresh review.

Custom task handlers could also use `create`, `edit` and `complete`. An unmarked task that the old built-in could never produce, such as one with source `mock`, remains custom. Otherwise matching the built-in format cannot establish ownership. Secretary saves unknown ownership as `builtin: null` and never routes these requests by current registration alone. The owner can reject or defer a redacted pending request. For an uncertain write, only a matching [task receipt on the original connection](tasks.md#safety-and-recovery) can establish built-in ownership. Without proof, neither handler receives the request and matching retries stay blocked. Existing explicit markers are preserved. The queue cannot detect an earlier incorrect assignment that was already saved as a boolean.

The [account layer](accounts.md#integration-api) saves `binding` (a fresh opaque UUID for each connection) and `identity` (a stable provider-qualified digest) in `entry.options["accounts"][account_name]`. Both are required. Local preferences alone cannot activate an adapter. Keep credentials in the provider's authorization session. Pass the same verified profile snapshot to registration and use its identifiers in proposals. Never attach an existing adapter to a replacement profile by looking up its name again.

The built-in adapters handle registration and submission for [meetings](meetings.md#trusted-python-api), [mail](mail.md#python-api-for-assist-and-other-trusted-callers) and [tasks](tasks.md#python-interface-for-authenticated-callers). Contact requests use `contacts.async_propose_contact` with a book key for creation or a contact key and its revision for edits and deletion. Use these Python APIs for real requests. The following registration and proposal examples illustrate the generic contract with a separate mock handler. The mock registration example assumes `entry` is the Secretary entry, `adapter` is the trusted implementation for that connection and `provider_entry` is its config entry.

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
- A possible match blocks approval while a send is uncertain. On confirmation, cleanup requires the same verified identity, adapter kind, action, resource, subject, equivalent body and proven envelope. Sender and recipient local parts must match exactly within each group. Domain case and order within a group do not matter. A custom revision is verification data. Built-in reply revisions also identify the provider location and reference chain, so they must match. Secretary keeps ambiguous drafts, including those with opaque addresses, and invalidates their buttons and reply prompts. Reopen them and check the recipients and reply target before deciding. Each uncertain attempt requires its own result check.
- For the same verified provider identity, a calendar retry must match the provider, action, source, destination, event resource, title, content and time zone exactly. The interval and attendee set must also match. A new local profile name, connection, revision, prior interval, contact proof or conflict report does not distinguish a retry. Meeting status stays private to the original requester, connection and calendar. An authorized retry after a chat change checks the prior attempt before availability without disclosing another requester’s result.
- Retry matching compares offset-bearing ISO start and end times by instant. For example, `09:00:00Z` and `10:00:00.000+01:00` on the same date match. A local time compares only with another local time in the same time zone. Date-only values remain distinct from midnight.
- Calendar retry matching ignores attendee order and duplicates. It lowercases only simple email addresses accepted by `planner.address` and compares other attendee identifiers verbatim. These rules leave the displayed, stored and executed proposal intact. Even a change in attendee order or timestamp spelling requires fresh approval of the exact snapshot.
- `execute(request_id, proposal) -> Outcome` is the sole write path. Execute exactly the reviewed snapshot once. Enforce revision preconditions at the provider boundary, use the stable request ID for idempotency and provide a durable way to find the result. Return `Outcome.APPLIED` only for confirmed completion. Return `Outcome.NOT_SUBMITTED` only from execution, with positive evidence that no write was submitted and no worker can submit it later. Secretary releases the reservation under the queue lock and saves the state before offering another decision. Task execution cannot release a reservation this way. An unconfirmed task write stays blocked for receipt lookup. Every retry needs a fresh approval. All other execution results, including `Outcome.NOT_APPLIED`, and exceptions leave the attempt blocked until reconciliation.
- The built-in meeting and task adapters record a Google HTTP 412 rejection for **Check result**. Before a new attempt under that review ID, the adapter removes the rejection marker and verifies its removal in storage.
- `reconcile(request_id, proposal) -> Outcome` is asynchronous and read-only. Return `APPLIED`, `NOT_APPLIED` or `UNKNOWN` from `secretary.approvals.Outcome`. Use the original request ID to identify the attempt. The lookup can run before `refresh`. Independently verify the current connection, provider identity and read authorization before checking the receipt. On the same bound account and connection, Secretary passes the original snapshot to a built-in adapter for receipt signature matching, even after an owner change. The adapter verifies read access for the current owner. A custom adapter receives the original snapshot only if the account, connection and owner are unchanged. In all other cases, Secretary passes the new matching submission for the same verified provider identity. The previous owner's verification details and outcome stay private. A different revision or missing receipt proves nothing about the original attempt. Only return `NOT_APPLIED` if even a late or partial write is ruled out. Never resend during lookup.
- Optional `browse(section, calendar) -> str | Listing` returns a short read-only summary scoped to that profile and calendar. Plain text is shown line by line without formatting or links. `telegram_ui.Listing` holds `Row` entries that the bot groups by day or list. The bot escapes all of their text. Calendar sections are `agenda` and `invitations`. Mail sections are `drafts` and `mail`. The task section is `tasks`. The calendar argument is `None` for mail and tasks. Return an empty string or `Listing()` for an empty view. Secretary's task and meeting adapters attach private selections to their rows. Number buttons use opaque callback data. An item selection stays bound to the delivered message and adapter registration.
- The built-in adapters call `reviews.handler_guard(handler, proposal, key)` from the dispatched callback. Use the original proposal object and the current handler. A refresh uses `None` and cannot authorize a write. Execution requires a nonempty reserved request ID. Only the original callback task may acquire the guard once. Recheck the returned guard after awaits and immediately before submission. Browse and reconciliation have no write reservation.
- Bound provider calls with timeouts and avoid calling back into the queue from a handler. Each owner queue serializes reviews through completion. Submission returns a queued request ID. Secretary receives updates through its dedicated bot and checks the paired private recipient. HA integrations, trusted adapters and administrators are inside this trust boundary.

## Verify in isolation

Run `python3 -m unittest discover -s tests -p 'test_telegram.py'` and `python3 -m unittest discover -s tests`. The Telegram tests use synthetic private chats, mocked bot API calls, local storage and mock provider writes. Run the options flow tests in an isolated Core 2026.12.3 environment.

Pair two synthetic owners with the same bot and test `/secretary`, navigation and in-place editing in both languages. In a private synthetic chat, add a task from the menu, tap its row, and open a delete proposal. Check the details and confirm that the task changes only on approval. Reply to an older prompt and verify that it expires with no change. Force an edit failure and check that Secretary sends a fresh message to the same chat. Submit requests to both profiles from a shared caller and verify each owner receives only their own queue. Restart and check stale buttons, caller-only status and a fresh approval. Simulate a lost write response, revoke the requester's grants and verify **Check result** reads without another write. Switch the account owner and verify the duplicate stays blocked while the earlier result remains private.

Disconnect one owner and verify the other owner's queue survives. Disconnect the bot and verify both chats stop receiving approvals. Delete the service and check that its account entries and private stores are removed.
