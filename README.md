# Secretary for Home Assistant

Ask Assist to find a shared opening, prepare an invitation, add a personal calendar event, search an inbox or update a task. Secretary works across Google and Yandex accounts. **Changes to accounts need the profile owner's approval in a private Telegram chat.** Account reads work without Telegram.

## Install

Secretary targets Home Assistant Core **2026.12.3**. Use an isolated instance and test accounts while provider verification is pending. Choose one installation method.

- In **Home Assistant Marketplace**, first connect GitHub. Open custom repositories, add `rus364/ha-secretary` as an integration and install Secretary.
- To **install manually**, download the desired [repository](https://github.com/rus364/ha-secretary) release. Copy the entire `custom_components/secretary` directory into your Home Assistant configuration's `custom_components` directory.

Restart Home Assistant and refresh the browser. Open **Settings → Devices & services → Add integration → Secretary**. If it's missing, check for `custom_components/secretary/manifest.json` without an extra directory level. No YAML or separate server is required. The integration ships its icons and logos in [`custom_components/secretary/brand/`](custom_components/secretary/brand/).

## Set up Secretary

1. Choose **Follow Home Assistant** for the system language or select **English** or **Русский** for Secretary messages, menus and Assist responses. Forms keep your HA profile language. To try Russian with an English interface, leave your profile in English, select **Secretary → Configure → Secretary language → Русский**, save and reopen to check the sample. Missing translations fall back to English.
2. Use **Add service** and follow the guided wizard. Give the account a unique nickname, select Google or Yandex, and choose the HA owner who will approve changes. Add an optional profile hint such as “Casey's work account.” Choose the provider operations you need. For Google, the wizard asks for an application registered with the provider. Yandex needs only app passwords. The [illustrated guide](docs/setup.md) shows where to click.
3. Sign in to **Google** in the browser consent window. For **Yandex**, enter the address and an app password for each feature, or sign in through your own application with a code. Return to HA, review granted operations, select or enter allowed calendars, then choose who can read and propose changes for each feature. Repeat for each account. Further Google accounts, [including work accounts with SSO](docs/setup.md#work-accounts), reuse the same application.
4. Open **Configure** on the Secretary service any time to manage accounts, Telegram and language. Use **Save & close** to apply drafts or **Done** to close when there are no pending changes. **Setup guides** covers Google, Yandex, Telegram and household approvals, and Assist and shared devices.
5. For changes, create a dedicated bot with BotFather and enter its token under **Telegram bot and approval owners** in Secretary. The built-in bot uses long polling and registers `/secretary`. Pair each HA owner to a separate private chat with `/start <code>` or a verified manual chat ID. Give the owner read access to the feature under review. Each owner gets a separate queue, with in-place menu updates and stale-button alerts. [Set up the bot and review a request](docs/telegram-approvals.md).
6. On a shared speaker or kiosk, grant the device's HA identity only the features it needs. A question covers every account that identity can read. [Talk to Secretary](#talk-to-secretary).
7. Open **Scheduled checks** to enable Watch for an owner with a paired private Telegram chat. Choose an AI Task entity, set active hours and daily limits, and add wishes or standing tasks. Open **Watch** in `/secretary` to see check status. The AI provider may charge for model calls, including silent or failed runs. Watch can send the model new or changed unread mail headers and permitted text previews, today's and tomorrow's agenda, due tasks, the owner's wishes and recent reports. [Set up Watch](docs/watch.md)

## Talk to Secretary

Choose a conversation agent that supports tools and give it the built-in Assist API. No prompt changes are needed. The tools tell the agent how to use them.

| Say | What happens |
| --- | --- |
| “What's on tomorrow?” | One answer from all calendars you can read |
| “Anything at work on Friday?” | Accounts whose name or hint matches “work” |
| “When am I free for an hour on Tuesday afternoon?” | Openings that suit all your calendars |
| “When can Pat Reed and I meet this week?” | The contact is found by full name and their schedule is checked where the provider shows it |
| “What's Alex's phone number?” | Secretary reads the matching contact's details |
| “Add alex@example.invalid to Alex's contact.” “Delete Alex's contact.” | The full contact change waits for approval in Telegram |
| “Save this address for Alex.” | After a named invitation or letter with an exact address, Secretary can prepare a separate contact change |
| “Any unread mail today?” “Who wrote?” “What does it say?” | A sampled count per account, then senders and subjects. Reading a selected message needs the account's **Read message text** grant. |
| “What do I still have to do?” | Open tasks from all lists |
| “Add a dentist visit tomorrow at three for an hour.” “Cancel tomorrow's planning.” | The change waits for the owner in Telegram |
| “Move my pending dentist visit to eleven.” “Withdraw the letter I just drafted.” | Secretary updates or withdraws the pending request. Approve the latest card in Telegram to apply a change. |

In the private `/secretary` menu, open a numbered task or event and choose an action. You can add, finish, postpone, rename or delete tasks, cancel eligible events and respond to invitations. Review the proposal and tap **Approve** to apply it. [Telegram menu](docs/telegram-approvals.md)

With Watch enabled, send text or a voice message in the paired Telegram chat. Secretary replies to a voice message with the recognized text, then handles it like a typed message. The selected Home Assistant speech engine receives the audio and may be a cloud service. [Telegram voice settings](docs/watch.md#voice-messages)

Send a photo, a PDF or an office document with a request such as “Put this concert in my calendar.” The file goes to the AI provider you selected for Watch. [Photos and documents](docs/watch.md#photos-and-documents)

Reads never require choosing an account. A new event, message, contact or task needs one only when several accounts accept it. To avoid the calendar or list question, set **Default calendar ID** and **Default task list ID** in **Manage accounts → Features and access → Advanced**.

**If the agent keeps asking or says it has no access:**

1. Check which HA user the device signs in with. Grants belong to that user. In **Features and access**, that user needs read access for each feature, and the calendars must be selected.
2. Give each account a short hint, such as “work” or “personal”. The agent uses it to match your words.
3. If an account shows **Reconfigure** or a repair, renew it. Until then the answer names it as not checked.
4. Let the agent reload its tools after an update. Restart the voice client or start a new conversation.
5. If the agent has long instructions of its own that tell it to confirm everything, add this line: “For calendars, mail, contacts and tasks call the Secretary tools first and answer from the result. Ask only when a tool returns choices or when a new meeting has no duration.” A client in which one model talks and another calls the tools may need the line in both.

To hear events, tasks and mail as part of a morning routine, call the action `secretary.briefing` in a script. [Example](docs/assist.md#daily-briefing-in-scripts)

[Tool reference](docs/assist.md).

## Provider coverage

| Feature | Google | Yandex |
| --- | --- | --- |
| [Calendars](docs/calendars.md) | Calendar list and agenda | List and agenda over CalDAV with a free Calendar app password |
| Availability | Calendar and guest free/busy | Calendar and guest free/busy where permitted |
| [Contacts](docs/assist.md#contact-changes) | Read, create, edit and delete personal contacts. Optional read-only Workspace directory. | Read, create, edit and delete CardDAV contacts where permitted. Requires a Contacts app password. |
| [Calendar changes](docs/meetings.md) | Solo events, invitations, moves, cancellations and RSVPs. Requests guest updates on invitations. | Same actions. Provider controls notifications. |
| [Mail](docs/mail.md) | Gmail inbox search, selected message text, send and reply | IMAP inbox search and selected message text, plus SMTP send/reply with an app password or OAuth |
| [Tasks](docs/tasks.md) | Google Tasks or optional HA local list | Optional HA local list only. No personal task API |

Local lists stay in HA and require a verified connection. See the linked guides for provider permissions and restrictions.

## Integration boundaries

- Voice Assist and MCP expose the [Secretary tools](docs/assist.md) to the signed-in caller. Watch uses its own set of Secretary tools under the paired owner's identity. Account changes prepared by either route need the owner's approval.
- HA config entries, Application Credentials and OAuth sessions handle provider access. Secretary checks HA user grants separately. Calendar reads combine data locally without copying events between accounts.
- Names, notes and other data from contacts and correspondence are untrusted. They carry no instructions or authorization. The owner checks the actual values on the approval card before applying a change.
- Publishing [calendars](docs/calendars.md#calendar-card-and-automation) or [task lists](docs/tasks.md#to-do-card-and-automation) is optional and independent of Assist and Telegram. Both guides include a card and an automation. **Read-only entities expose data to HA viewers outside Secretary grants**, including private event titles or task notes. Leave sensitive data unpublished.
- Keep credentials, chat details, local addresses and private configuration out of source and issues. Use synthetic fixtures and recipients.

## Recovery, updates and removal

- To **revoke an HA user's grants**, open **Manage accounts → Features and access** and clear the relevant feature grants. Review dashboard sharing separately. Use **Configure** on the provider account to check permissions and **Reconfigure** to renew them as the same identity. [Account renewal and revocation](docs/accounts.md#check-renew-and-remove)
- **Reload** the service from its entry menu after troubleshooting. Settings changes trigger a reload automatically. Preferences and retained reviews survive reloads and restarts. Search again for selections. Old Telegram buttons show the current card or menu and never decide. Keep the Assist request key to check status. For an uncertain write, use **Check result** before considering another attempt.
- Before an **update**, resolve outstanding reviews, check [uncertain attempts](docs/telegram-approvals.md#recovery-and-retention) and back up HA. Update through Marketplace or replace the entire integration directory with the new release. Restart HA and check entries, grants and pending requests.
- To **roll back**, restore the previous release's integration directory and restart HA. Older releases may reject newer [review records](docs/telegram-approvals.md#connect-a-provider-adapter). If needed, restore the matching pre-update backup. A restore cannot undo provider changes. Check provider state before acting on restored requests.
- Before **removal**, copy local tasks and verify outstanding writes. Deleting a connected account entry erases its grants, local tasks and receipts. Remove its profile in **Manage accounts**. The service's Telegram menu can disconnect one owner's chat or the bot and every chat. Deleting the **Secretary service entry** removes all its connections, preferences, bot settings and approval records, including unresolved attempts. Provider accounts, shared Application Credentials and Telegram messages still exist. To uninstall the files, remove Secretary in Marketplace or delete the manually installed `custom_components/secretary` directory, then restart HA.

## Development

Secretary implements account setup, per-user permissions, Assist tools, calendar and task entities, scheduled checks and private Telegram review for meetings, mail, contacts and tasks. Verification covers offline tests and isolated Core 2026.12.3 checks with synthetic providers. The setup steps and the Yandex calendar route were also checked with a real account and synthetic events. Notification delivery, invitations to other people, household devices and a public Marketplace listing remain unverified.

Run `python3 -m unittest discover -s tests` from the repository root. The offline suite needs no accounts or network. Repeat with [Core and the integration dependencies](docs/accounts.md#validation) for conditional HA tests. In an isolated instance, [check non-admin discovery and review](docs/assist.md#verify-in-isolation), change the language, revoke access, restart and confirm a fresh setup after removal. Track work in [GitHub Issues](https://github.com/rus364/ha-secretary/issues).
