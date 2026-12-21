# Private Telegram approvals

## Set up and review

1. In Home Assistant, set up the [Telegram bot integration](https://www.home-assistant.io/integrations/telegram_bot/) with an incoming update mechanism and allow the owner's private chat. Verify the recipient yourself. In a private conversation the Telegram user ID must equal the positive chat ID. The HA user ID is a separate identity.
2. Open **Secretary → Configure → Choose Telegram approval chat**. Select the active HA owner, the bot and the exact private destination. The first chat in the bot's allowlist has no special status. Use the same dialog to change the binding or **Disconnect approval chat** to remove it.
3. Enable the account features. Grant the owner read access and grant proposal access to the person requesting a change. If one person does both, grant both permissions. For calendars, allow the specific calendar. Binding a chat grants no account permissions.
4. Send `/secretary` in that chat. **Pending requests** holds proposed writes, including deferred ones. **Tasks** lists ordinary tasks. Agenda, invitations, drafts, mail and tasks appear for readable features. Account adapters supply the views and the ability to propose changes. A missing adapter returns an unavailable notice. **Recent decisions** shows up to 20 outcomes.
5. Open a pending request and inspect the action, sender, provider account, exact destination, content, times, attendees, conflicts and revision as applicable. Quotes mark field boundaries and `\n` in a quoted string represents a newline. Oversized proposals are refused to keep the entire review and its buttons together.
6. **Approve** requests a fresh verification before the write. Changes to the reviewed snapshot require a new decision. **Reject** closes the request. **Decide later** returns to the pending list. **Edit content** gives a single-use code. Send that code, one space and the entire replacement text in the private chat. Review the refreshed message. To change the destination, identity or operation, reject the original and prepare a new request.

Use **Secretary language** to select English, Russian or the HA system language. The HA frontend profile still controls settings labels. Reopen the menu after a language change.

## Add a button to an existing menu

Append one row to the existing HA `telegram_bot.send_message` inline keyboard. Keep the existing rows, bot and private chat destination. Use `Secretary:/secretary` for English or `Секретарь:/secretary` for Russian. A Python menu builder can use `Menu(entry.runtime_data, hass.config.language).button("secretary")` from `telegram_ui` for the configured language. Both routes open the same menu as the command. Secretary sends its own inline keyboards and leaves other commands, reply keyboards and bot settings in place. It cannot change messages that another automation already sent.

## Recovery and retention

The queue is local to the service entry. HA Store holds the selected binding, full pending proposals, requester references, verification data and short decision summaries. Protect HA storage, traces, backups and the Telegram chat as private data. Removing a message from Telegram does not erase a pending request. Clearing local storage does not delete chat messages.

Requests expire 24 hours after creation, including time spent deferred. Expired requests cannot execute. The queue holds up to 20 open or unresolved requests. Completion, rejection and expiry remove the full proposal from the queue. The last 20 decisions retain account, feature, target calendar if applicable, action, time and outcome. Reloading or restarting invalidates old buttons and edit codes. Use `/secretary` to reopen a saved request. Use the same recovery if Telegram delivery cannot be verified.

Secretary records an attempt before it calls a provider. If the result is uncertain, **Check result** performs a read-only lookup. A confirmed write closes the request. Only evidence that the write did not happen permits another manual approval, and only before expiry. An uncertain attempt stays blocked across expiry and restarts. Check partial deliveries with the provider. A timeout, missing receipt or partial delivery alone cannot establish that nothing happened.

Changing the owner, bot or destination or disconnecting the binding clears the queue and history visible to the chat. Resolve uncertain outcomes before switching whenever possible. Secretary retains only unresolved attempts for reconciliation. A matching new submission triggers a lookup with the original request ID. The new chat cannot open the old request. Deleting the Secretary service removes its store, including unresolved attempts. Verify outstanding writes with the provider before deleting the service.

## Connect a provider adapter

Register an adapter during provider setup and release it on provider unload. Use the configured account profile name and one of `calendars`, `mail` or `tasks`. Each account and feature pair has one handler. The registry survives service reloads. The following example assumes `adapter` is a trusted, account-specific implementation and `provider_entry` is its config entry.

```python
from custom_components.secretary.approvals import Handler, Proposal
from custom_components.secretary.telegram import get_reviews, register_handler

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
)
provider_entry.async_on_unload(unregister)
```

Look up the service for each submission. Derive `proposer_id` from the authenticated HA caller. Only trusted integration code constructs a proposal. Keep tokens, credentials, prompts and untrusted instructions out of control fields. This synthetic example belongs in an isolated mock harness.

```python
from custom_components.secretary.planner import Problem

reviews = get_reviews(hass)
if reviews is None:
    raise Problem("unavailable")
request_id = await reviews.propose(
    proposer_id,
    Proposal(
        account=account_name,
        provider="google",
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

- `refresh(proposal) -> Proposal | None` is asynchronous and read-only. Verify current account identity, authorization, allowed operation, provider revision, exact targets and conflicts. Return the complete immutable snapshot or `None` if any check is unavailable. An empty conflicts tuple explicitly means verified clear. Return a revised snapshot when details change. Identity, operation, destination or resource changes require a new proposal. Preserve edited content when valid.
- For calendars, use the exact allowlisted calendar as `destination`, include attendees, explicit start and end with offsets, and the time zone. For mail include the full recipient list, subject and body. For tasks include the list, title, content and any due time with zone. Identify existing items with `resource` and bind `revision` to the current account and item version. Never use implicit defaults or send extra fields invisible to the reviewer. Reject operations the proposal cannot fully express.
- `execute(request_id, proposal) -> Outcome` is the sole write path. Execute exactly the reviewed snapshot once. Enforce revision preconditions at the provider boundary, use the stable request ID for idempotency and provide a durable way to find the result. Return `Outcome.APPLIED` only for confirmed completion. Other results and exceptions block further execution until reconciliation.
- `reconcile(request_id, proposal) -> Outcome` is asynchronous and read-only. Return `APPLIED`, `NOT_APPLIED` or `UNKNOWN` from `secretary.approvals.Outcome`. Only return `NOT_APPLIED` if even a late or partial write is ruled out. Never resend during lookup.
- Optional `browse(section, calendar) -> str` returns a short plain-text read-only summary scoped to that profile and calendar. Calendar sections are `agenda` and `invitations`. Mail sections are `drafts` and `mail`. The task section is `tasks`. The calendar argument is `None` for mail and tasks. Return an empty string for an empty view.
- Bound provider calls with timeouts and avoid calling back into the queue from a handler. The service serializes reviews through completion. Submission returns a request ID after queuing, never authorization to execute. Treat `Problem` as a safe error code. The Telegram listeners accept direct local bot events only. HA integrations, trusted adapters and administrators are inside this trust boundary.

## Verify in isolation

Run `python3 -m unittest discover -s tests -p 'test_telegram.py'` and then `python3 -m unittest discover -s tests` from the repository root. The Telegram tests simulate two private chats, the HA event bus, service responses, storage, account readers and writes. They require no credentials or network. The options flow tests require Core.

For a Core 2026.12.3 check, use an isolated configuration and mocked Telegram transport and provider destinations. Register the handlers above, configure two synthetic private chats on one bot, select the second, and add an unrelated row alongside the Secretary button. Verify the real HA service schema and response, the local event context and that only the selected chat receives a message. Open both menu routes in both languages, defer and reopen, edit, restart, then approve twice concurrently. Expect one provider call with the edited payload. Expect zero writes for wrong user, group, bot or message, expired, rejected and disconnected cases. Simulate a lost provider response, restart, and confirm that checking the result never performs another write.
