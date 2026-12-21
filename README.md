# Secretary for Home Assistant

Secretary is a Home Assistant integration in development. The goal is to check schedules and prepare meetings, email and tasks across Google and Yandex accounts. Home Assistant manages access, voice assistants can request work, and the account owner reviews proposed actions in a private Telegram chat.

**Development status** — The integration targets Home Assistant Core 2026.12.3 and includes local settings, guided account sign-in, [calendar reads and availability checks](docs/calendars.md) and a private Telegram review queue for [people and meeting invitations](docs/meetings.md), [Gmail and Yandex Mail](docs/mail.md) and [Google Tasks and optional local task lists](docs/tasks.md). Calendars and task lists have separate read-only dashboard options. Provider acceptance is pending. Natural-language Assist operations are pending in task #9. Keep credentials out of the checkout and issues.

## User experience

In the planned Assist workflow, ask for a shared 45-minute opening, choose a time and ask Secretary to invite someone. If multiple people have the same name, Secretary asks which person to invite. If availability cannot be read, the assistant reports the gap in coverage. The owner sees the organizer account, recipients, meeting details and any conflicts before choosing whether to proceed.

### Set up Secretary

1. For a development installation, copy the entire `custom_components/secretary` directory into the `custom_components` directory of an isolated Home Assistant configuration. Restart Home Assistant. If Secretary is missing, check that `custom_components/secretary/manifest.json` is present and refresh the browser.
2. Open **Settings → Devices & services → Add integration**, search for **Secretary**, choose a language and submit. An empty setup is ready to use. No accounts, Telegram bot, separate server or YAML settings are required.
3. Open **Configure** on the **Secretary** service entry to add account profiles. Use **Add entry** on the integration to sign in to each profile. Home Assistant saves each connection as a separate entry.
4. Return to **Secretary → Configure** to select calendars, grant user access and optionally choose dashboard sharing and a private approval chat. Each proposed change requires a decision in that chat. The service reloads automatically when its settings change. **Configure** on a connected account checks only that account.

### Russian output with an English interface

Keep **Language** set to **English** in your Home Assistant profile. In **Secretary → Configure → Secretary language**, select **Русский** and submit. Reopen the same setting to see a sample in the saved language. The sample should be in Russian while the form remains in English.

The choice applies to Secretary messages, voice responses and menus. **Follow Home Assistant** uses the system language at response time. **English** and **Русский** override it. Unsupported languages and missing translations fall back to English. Home Assistant uses the frontend profile language for setup and settings forms, including the Configure menu. Home Assistant controls navigation, standard buttons such as Submit and Cancel, selector prompts and generic validation errors. Secretary cannot override those labels.

### Account profiles and access

Choose **Add account profile**, give it a unique local name and select Google or Yandex. This stores preferences without connecting to the provider. Enable the features you need. Enter allowed calendar IDs one per line or discover them after sign-in. An empty calendar list blocks calendar reads until you select calendars. To fix an invalid default, add its ID to the list or clear the default. You can also set a default task list ID. Leave either target blank to choose later.

Use **Add entry** on the integration to connect a configured profile. Follow [Google and Yandex sign-in](docs/accounts.md) for registration, permissions, troubleshooting and removal. First sign-in clears any previously assigned local grants. Use **Configure** on an account to check status or **Reconfigure** in the account menu to renew access.

Nobody has access initially. Select active Home Assistant users separately for reading data and for proposing changes. Each permission applies only to enabled features on this profile. Proposing a change gives no read or execution rights. A write still needs independent approval. To revoke access, open **Edit features and access**, clear the relevant selections and submit. If a user is missing, check the user's status in Home Assistant and reopen Configure. Delete the connected entry before using **Remove account profile** to remove its local preferences.

### Calendars and availability

Enable **Calendars** on each profile. At sign-in choose **List calendars** for discovery, **Read calendar events** for the agenda and **Check availability** for verified addresses. Use **Secretary → Configure → Discover and select calendars** after connecting a profile. **Publish calendars to Home Assistant** is a separate, optional setting. Published calendars can expose private titles through HA entities and history independently of Secretary user grants. See [calendar setup, trusted reads and availability](docs/calendars.md) before enabling publication.

### People and invitations

For scheduling, also select **Change calendar events**. Yandex requests `login:email` to verify the organizer. No inbox access is needed. Give the requester read and proposal access and the owner read access. See [People and meeting invitations](docs/meetings.md) for contact permissions, explicit email confirmation, conflicts, provider limits and the trusted Python API. The selected private Telegram chat can show the agenda and invitations. Only the owner can approve a queued calendar change. Assist conversation commands are still pending.

### Task lists

See [Task lists and reviewed changes](docs/tasks.md) to enable Google Tasks or a separate HA local list. Yandex personal tasks are unavailable. Dashboard sharing is opt-in and exposes the lists to HA viewers without checking individual Secretary grants. Use Telegram approval for all task changes.

### Optional approval chat

In Home Assistant's **Telegram bot** integration, configure the bot and allow the intended owner's private chat. In **Secretary → Configure → Choose Telegram approval chat**, select the responsible Home Assistant user, the bot and then the private chat. Verify the recipient and chat ID yourself. Saving the selection sends no message. Every save starts a new queue, even if you select the same chat. After connecting an account, grant the owner read access for each feature they review. The person requesting a change needs proposal access.

If a chat is unavailable, check that the bot is loaded, the chat is allowed and private, and the selected user is active. Groups cannot be selected. If you changed the destination in the bot's allowlist or configured the chat before Secretary saved the exact destination, select it again in Configure. **Disconnect approval chat** clears the binding even if the bot has been removed.

Use `/secretary` in the selected chat to open pending requests, enabled views and recent decisions. See [Private Telegram approvals](docs/telegram-approvals.md) for adding a button to an existing menu, editing a request, checking uncertain outcomes and connecting account adapters. Reusing an account name does not transfer pending decisions, history or adapter access to the replacement profile.

### Mail

Select **Read mail** for inbox search. For new messages and replies, select both mail operations and configure the approval chat. Review the exact sender, recipients, subject and body under **Pending requests**. See [Mail search and reviewed replies](docs/mail.md) for access rules, the Python API and uncertain submissions.

### Reload or remove

Use the Secretary entry menu in **Devices & services** to **Reload** after troubleshooting. Preferences survive reloads and restarts.

**Before you disconnect an account or delete Secretary**, copy any local tasks you want to keep and check [meeting changes](docs/meetings.md#provider-and-recovery-limits), [uncertain mail submissions](docs/mail.md#review-and-recovery) and [task changes](docs/tasks.md#safety-and-recovery) with the provider. Changing identities requires deleting the old connection. Deleting a connection permanently erases its local tasks and write receipts. Deleting the service erases them for all accounts. Remote task lists stay intact.

**Delete** on the service also removes all connected account entries, local preferences and the approval store, including unresolved attempts. Telegram bot settings and provider accounts are unaffected. To start over, add the integration again.

## Integration boundaries

- Use Home Assistant config entries, Application Credentials and OAuth sessions. Keep provider authorization separate from permission to expose data to a voice assistant.
- Combine calendar views locally without copying events between accounts. Publish only explicitly selected calendars to Home Assistant. Sharing task lists requires a separate reader selection. Both dashboards are read-only and can be enabled on the same profile.
- Calendar reads and availability checks work without Telegram. Selecting an approval chat grants no account access and publishes no calendars. Connected calendars can supply Telegram browsing and privately approved changes without publishing any entity.
- Task #9 will expose four Assist operations for search, availability, preparation and status. Only a separate approval handler may execute a pending external action.
- Keep Telegram bindings, provider accounts, local addresses and installation details out of the repository. Use synthetic data in fixtures and bug reports.

## Development

The initial target is Home Assistant Core 2026.12.3. The Python modules under `custom_components/secretary/` are prototypes for calendar calculations, authentication and Yandex access. Their contracts still need to be verified with the providers.

Run the offline planner, calendar, contact, meeting, account, settings, Telegram, mail, task and translation checks from the repository root with `python3 -m unittest discover -s tests`. The offline checks need no accounts or network access. Tests for HA flows and sessions run only with [Core and the integration dependencies](docs/accounts.md#validation) installed. For a Core check, use an isolated instance with two synthetic users. Set up an empty entry, check duplicate prevention, change the language, add a test profile, grant one user read access and the other proposal access, then reload and restart. Check the sample and grants again, revoke access, delete the entry and confirm a fresh setup starts empty. Track work in [GitHub Issues](https://github.com/rus364/ha-secretary/issues).
