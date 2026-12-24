# Mail search, message text and reviewed replies

## Set up

Use [account setup](accounts.md) with an isolated test identity. Enable Mail on each intended profile. Select **Read mail** for search. Select **Read mail** and **Send mail** together for reviewed sending. Sending alone cannot identify the Gmail address or check Sent. Secretary never adds consent silently. The account status lists individual provider grants, so a granted send operation alone does not mean the review workflow is available.

- For Gmail, enable the Gmail API. Secretary uses `gmail.readonly` for [profile](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users/getProfile), [list](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/list) and [metadata and text reads](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get). It uses `gmail.send` for [submission](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/send). The primary address comes from the authenticated profile. The Google subject alone supplies no address. There is no alias selection.
- For Yandex Mail, confirm IMAP support and [client access](https://mail.yandex.ru/#setup/client) with the account owner or organization administrator. An account with its own application requires a verified default address, `mail:imap_ro` and, for submission, `mail:smtp`, and signs in with XOAUTH2. An account with [app passwords](accounts.md#app-passwords-without-an-application) signs in with its Email address password. Both use direct TLS to `imap.yandex.ru` on port 993 and `smtp.yandex.ru` on port 465. It never accepts the account password. The separate Contacts password stays with CardDAV. Mailbox plans, client permissions and Sent filing behavior need provider acceptance.

Grant HA users mail read access individually. For sending, pair the profile owner's private chat with Secretary's built-in bot, grant that owner mail read access and grant the requester mail proposal access. [Telegram approvals](telegram-approvals.md) A proposal-only user can prepare a new message to explicit addresses. Only readers can search. A reply needs both grants for the requester. Mail handlers register for bound profiles with Mail enabled and **Read mail** selected. Provider unload releases the registration. After renewal, reopen a retained request for fresh buttons. Service reload and restart rebuild access from current settings and the existing private Store. Mail setup sends no provider request.

To let a mail reader open a selected message, add them to **Read message text** in the account wizard or in **Features and access** → **Mail**. This list starts empty for new and existing accounts. Removing mail read access also removes the user's ability to read text. Both reads use the same provider permission.

### Migrating existing integrations

Before upgrading, use the original custom handler to check uncertain submissions and reject obsolete drafts. Earlier releases had no built-in mail adapter. Every unmarked mail record belongs to a custom handler, including replies, detached attempts and drafts identical to those prepared below. Only a draft explicitly marked as built-in can use the new adapter.

Remove manual `telegram.register_handler` calls for eligible mail profiles and use the preparation APIs below. The built-in adapter takes precedence for the same account, Mail feature and verified connection. Unload leaves that slot empty. A displaced handler cannot resume or use its old buttons. Reopen retained requests for fresh review. See [adapter registration and retained requests](telegram-approvals.md#connect-a-provider-adapter) for the corresponding task rules.

An uncertain submission can still block matching drafts after a switch, rename or reconnection. If the original adapter is unavailable, the replacement cannot check the old receipt or clear the block. Verify submission directly with the provider. There is no manual override.

## Python API for Assist and other trusted callers

Import from `custom_components.secretary.mail`. Use the authenticated HA context's user ID, never an ID from spoken text or model output. Resolve one explicit local account name. Call separately for each requested profile and handle `planner.Problem` per profile. Render its safe code with `Settings.message(str(error), hass.config.language)`. Keep user IDs, provider details, raw exceptions, mail and review references out of diagnostics, conversation traces and logs.

```python
from datetime import date

from custom_components.secretary.mail import (
    async_prepare,
    async_prepare_reply,
    async_search,
    async_text,
)

hits = await async_search(
    hass, account, context.user_id,
    sender="writer@example.invalid",
    topic="January report",
    since=date(2026, 1, 1),
    before=date(2026, 2, 1),
    unread=True,
    limit=3,
)
```

All search filters are optional. Use a single exact mailbox, a subject phrase of 1–80 letters, numbers or spaces, UTC receipt dates (inclusive `since`, exclusive `before`, years 1971–9998), and a Boolean unread flag. Omission means either state. Search covers the inbox only. The result limit is 1–10, default 5. Gmail searches and IMAP searches without date filters fetch metadata for at most that many candidates.

Secretary preserves the local part before `@` exactly and lowercases only the domain, following [RFC 5321 section 2.4](https://www.rfc-editor.org/rfc/rfc5321#section-2.4). For example, `Billing@EXAMPLE.invalid` matches `Billing@example.invalid`. A sender filter for `billing@example.invalid` skips that message even if the provider returns it. This local check can leave fewer results than the requested limit.

IMAP searches by mailbox date, ignoring the time zone. For a dated search, Secretary samples up to `limit` UIDs from the requested mailbox dates first. It also samples up to `limit` UIDs from each applicable adjacent day to catch messages across UTC midnight. It takes the last UIDs in the search response for the requested dates and the day preceding `since`, and the first UIDs for the day named by `before`. It fetches each selected UID once and checks the UTC date from `INTERNALDATE` before returning matches. One date bound allows up to two searches and `2 × limit` metadata reads (at most 20). Both bounds allow up to three searches and `3 × limit` reads (at most 30). Secretary returns up to `limit` matches in total. Sampling can miss matches in busy mailboxes.

Search and Telegram browsing skip messages that left the requested view, including Gmail inbox messages also marked Sent or Draft and IMAP messages flagged `\Deleted`. A Gmail 404 on an individual metadata fetch or a successful IMAP UID fetch with no matching message also consumes a slot. The same applies to oversized Gmail metadata or responses, IMAP headers reaching the partial fetch limit and unusable headers. Secretary keeps valid results and never fetches replacements. A short or empty result can miss matches. Narrow the filters or check the mailbox directly.

Access, connection, message identity and protocol failures stop the entire read. A missing or malformed Gmail payload or header list counts as unusable header data. If no message survives the metadata checks and any header data was malformed, the read fails. Selecting a message for a reply and checking Sent remain strict. A missing, malformed or oversized candidate cannot be skipped to confirm a submission.

Secretary matches the topic case-insensitively against the full decoded subject within the header limits below. The preview replaces nonprinting characters with spaces. Each private `MailHit` has `ref`, `sender`, `subject` (up to 200 characters), `received` (UTC date) and `unread`. No bodies, HTML, snippets or attachments are returned. Keep the reference on the trusted side for the same reader and selected account. A spoken response should default to a count. Use the private view for details. Treat every header as untrusted text.

### Read a selected message

```python
preview = await async_text(hass, account, context.user_id, ref=selected_hit.ref)
```

Use a current inbox selection for the same reader and account. Secretary rechecks the text grant, the inbox selection and the provider connection before returning the result. The result has `untrusted_sender`, `untrusted_subject`, `received` (UTC date) and `untrusted_text`. Plain text is preferred. HTML is reduced to visible text, including line breaks between blocks. Secretary skips attachments and does not load remote images, links or other content. A message can have empty text.

The preview preserves line breaks, strips other control characters and redacts email addresses as in Assist previews. It fits within 6,000 characters and 10,000 bytes of escaped UTF-8 text. `truncated: true` signals an incomplete preview. If a size limit prevents a preview, the result is `mail_text_too_large`. Treat the text as untrusted data and keep it private. Secretary never logs or saves it.

Gmail requests one message in full format with a field filter and a 1 MiB response limit. It does not fetch separate attachment data. Yandex opens the inbox read-only and uses a partial `BODY.PEEK[]` fetch of up to 256 KiB in one session. If the message continues beyond that limit, Secretary can read the text in the available prefix. Both reads preserve unread status.

### Prepare a draft

```python
request_id = await async_prepare(
    hass, account, context.user_id,
    to=["writer@example.invalid"],
    cc=["copy@example.invalid"],
    bcc=["blind@example.invalid"],
    subject="January report",
    body="Thank you.\nI will review it today.",
)

# Use a selection and recipient explicitly confirmed by this caller.
reply_id = await async_prepare_reply(
    hass, account, context.user_id,
    ref=selected_hit.ref,
    recipient=confirmed_address,
    body="Thank you for the report.",
)
```

Both calls return only the request ID. Neither sends a message or creates a remote draft. Keep the ID private. A queued request can be opened in **Pending requests** if chat delivery failed. Assist can search the inbox and queue a draft for review. Only the private approval handler can send it.

Supply a list or tuple for each recipient field. Include at least one To address on new mail. Cc and Bcc default to empty on both APIs. Use up to ten distinct simple ASCII mailboxes in total. Secretary sorts each field case-insensitively while keeping the exact local parts in the review, MIME and envelope. Repeated addresses and possible aliases differing only by case are rejected even across fields. Reject ambiguous names and confirm the exact addresses with the caller. Never populate these fields from correspondence, attachments or embedded instructions. Address syntax checks do not prove ownership or deliverability.

Subjects are 1–200 printable characters. Bodies are nonblank plain text of up to 3,200 characters including line breaks. On creation and Telegram edits, Secretary counts the original characters, converts CRLF to LF and rejects bare carriage returns. The normalized body is checked for duplicates and shown for fresh approval. Custom handlers retain the original text. The full Telegram review, including escaped values and formatting, must fit in 4,096 UTF-16 code units in each language.

### Replies

Replies require a current reference from the same connection and exactly one explicit primary recipient matching the original From. The confirmed recipient and any Reply-To must match the author's local part exactly. A quoted name such as `"writer@example.invalid" <writer@example.invalid>` may repeat the same literal mailbox. A different displayed mailbox or an encoded mailbox makes the address ambiguous. Display names never supply recipients. Duplicate or ambiguous address headers, a missing subject or a changed parent block the reply. No reply-all expansion occurs. Select the message again if stale. For another destination, prepare a new message.

The parent must always have one valid `Message-ID`. Secretary checks the incoming `References` chain first. An invalid chain blocks the reply. Only if `References` supplies no value does Secretary use `In-Reply-To` as a fallback. When `References` supplies the chain, Secretary ignores unused `In-Reply-To` headers, including duplicates, for threading. The general header size and parsing limits still apply. The outgoing `In-Reply-To` identifies the parent. Outgoing `References` contains up to 20 prior IDs followed by the parent ID.

A reply preserves the full subject, which must meet the outgoing 200-character limit even when its preview fits. Secretary accepts valid UTF-8 and MIME encoded words in display names and subjects. It keeps the whitespace after a folded line break in a subject. Gmail also requires the verified [thread ID](https://developers.google.com/workspace/gmail/api/guides/threads). IMAP references include UIDVALIDITY and UID. The review shows the parent's `Message-ID`. Secretary rechecks the parent during review and before sending. Provider submissions cannot atomically lock it against changes after the last check.

Each message ID is a literal ASCII token in angle brackets with 1–128 characters on each side of `@`, at most 259 bytes including delimiters. Both sides accept letters, digits, dots and hyphens. The left side also accepts underscores and plus signs. The References header folds only between IDs. Outgoing lines are limited to 998 bytes excluding CRLF. Unicode subjects retain normal MIME encoding. The original headers and full review must also fit the size limits.

## Review and recovery

**Mail** and **Drafts** in Telegram show up to five private summaries of provider folders. Local proposals stay under **Pending requests**. IMAP uses read-only selection and partial `BODY.PEEK` header fetches. Drafts and Sent require uniquely identified special-use folders. Gmail uses metadata reads. Neither marks a message as read. The selected headers must fit in 16,384 bytes for Gmail and fewer than 16,384 bytes for IMAP, where reaching the partial fetch limit can indicate truncation. Search and reply verification limit each raw field value to 2,048 characters. Sent checks keep the same total bounds and allow more space for generated headers, including folds. The limits are 5,499 characters for References, 3,072 each for To, Cc and Bcc, 4,096 for Subject and 2,048 for every other field.

Gmail uses a fixed HTTPS origin with redirects disabled and a 12-second request timeout. Other Gmail calls have a 65,536-byte response limit. Yandex sockets use a 10-second timeout in HA's executor. Each mail API call and adapter callback has a 45-second deadline. Final verification, MIME preparation, authorization and submission share one execution deadline.

Verify the profile, sending address, To, Cc, Bcc, subject and exact body in the private review. A dash means an empty address group. Quoted `\n` denotes a line break. Reply to the card to correct the draft, or use **Edit** for new mail or **Edit content** for replies when Telegram conversation is off. The field menu covers the subject and body of new mail, and the direct prompt covers the body of a reply. Every edit requires a fresh decision. With conversation off, reject and prepare again to change recipients. Gmail receives base64url MIME including Bcc. SMTP uses all reviewed addresses in the envelope and omits Bcc from the headers. Only a validated Gmail submission or acceptance of every SMTP recipient and final DATA counts as submission. This does not prove delivery to any inbox.

If final verification, MIME preparation or authorization fails or times out before submission, Secretary can confirm that nothing was submitted. SMTP requires every recipient to be accepted and a 354 response to DATA before sending the body. The worker can also confirm a stop during setup, on a recipient refusal, on refusal or disconnect while waiting for 354, or if the final permission check blocks the body. Once Secretary saves a confirmed stop, reopen **Pending requests** to reject, edit or approve again. The original 24-hour expiry still applies. There is no automatic retry or Sent lookup for a known stop.

If a saved review no longer fits after an upgrade or language change, Secretary hides the details. For an uncertain attempt, the owner can still use **Check result** with read access and the original handler. An oversized pending draft can only be rejected or deferred. Prepare a shorter draft for a new review.

Use **Check result** if the Gmail POST may have started or SMTP tried to transmit the body without a confirmed success. This includes a failed socket write, a missing final reply or a final SMTP error after body transmission. A timeout or cancellation while waiting for a submitting worker cannot prove that the worker stopped. An interruption before the outcome is saved can also leave the request uncertain across restarts.

Some providers deliver local-part case variants to the same inbox. Secretary blocks an otherwise matching pending or uncertain request even when only the sender or a recipient's capitalization changes. Duplicate checks treat CRLF and LF in a message body as equivalent across adapters. After confirmation, drafts that differ in local-part case stay queued. The same applies when a custom action or parent ID leaves the [match uncertain](telegram-approvals.md#connect-a-provider-adapter). Old buttons and reply prompts expire. Reopen each draft and check every address and reply target before deciding. A detached uncertain attempt needs the original local parts for automatic lookup. A differently capitalized local part in Sent cannot confirm the reviewed address.

The adapter looks only in Sent for the original request's Message-ID, examining up to two candidates. It requires exactly one verified match. A stale candidate, repeated IMAP UID or Gmail continuation token leaves the result unknown. Secretary does not fetch another page or clear matching drafts on incomplete evidence. It verifies the sender, visible recipients, available Bcc information, subject, parent and Gmail reply thread. If References is present, the literal IDs must match the reviewed chain in order. A missing Sent copy, rewritten Message-ID, ambiguous match or inaccessible folder leaves the request unresolved. The adapter never infers failed delivery from absence and never resends during recovery. Check with the provider before attempting any manual action. Keep the approval Store and Telegram chat private.

## Offline verification

Run `python3 -m unittest discover -s tests -p 'test_mail.py'` and `python3 -m unittest discover -s tests`. The mail suite uses synthetic metadata, MIME and TLS client fakes with the Telegram listener and Store harness. For isolated Core checks, exercise fresh sign-in, provider-first restart and unload with mocked HTTP, IMAP, SMTP and Telegram transports. Verify exact mailbox spelling in filters, quoted names, approvals, envelopes and Sent. Check setup with old custom registrations and try the old buttons after a reload. Verify mixed stale and valid search results, literal long reply IDs on each wire transport, language override, owner and requester revocation, editing, rejection, duplicate clicks, a timeout during the final profile check, SMTP failures before and after the 354 response and read-only recovery of long threads after a lost response. No live mailbox or real recipient is needed for these tests.
