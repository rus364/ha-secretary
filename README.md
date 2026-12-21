# Secretary for Home Assistant

Ask Assist to find a shared opening, prepare an invitation, search an inbox or update a task. Secretary works across Google and Yandex accounts. **Every change needs the owner's approval in a private Telegram chat.** Reads work without Telegram.

## Install

Secretary targets Home Assistant Core **2026.12.3**. Use an isolated instance and test accounts while provider verification is pending. Choose one installation method.

- In **Home Assistant Marketplace**, first connect GitHub. Open custom repositories, add `rus364/ha-secretary` as an integration and install Secretary.
- To **install manually**, download the desired [repository](https://github.com/rus364/ha-secretary) release. Copy the entire `custom_components/secretary` directory into your Home Assistant configuration's `custom_components` directory.

Restart Home Assistant and refresh the browser. Open **Settings → Devices & services → Add integration → Secretary**. If it's missing, check for `custom_components/secretary/manifest.json` without an extra directory level. No YAML or separate server is required.

## Set up Secretary

1. Choose **Follow Home Assistant** for the system language or select **English** or **Русский** for Secretary messages, menus and Assist responses. Forms keep your HA profile language. To try Russian with an English interface, leave your profile in English, select **Secretary → Configure → Secretary language → Русский**, save and reopen to check the sample. Missing translations fall back to English.
2. Open **Configure** on the Secretary service. Choose **Add account profile**, give it a unique nickname and enable the features you need. Use **Add entry** on the integration to connect that profile and select provider operations. Follow [account registration and permissions](docs/accounts.md) to add Application Credentials in HA.
3. Sign in to **Google** through the browser consent window. For **Yandex**, scan the QR or [open the device page](https://oauth.yandex.ru/device), enter the separate temporary code, check the account and approve. Return to HA and submit. Review the granted operations before saving. Repeat for each account.
4. **Grant access after sign-in** because first connection clears earlier grants. Use **Discover and select calendars** or enter allowed IDs manually. A blank list blocks calendar reads. In **Edit features and access**, choose active HA users separately for reading and proposing changes on this profile. A proposal grant alone allows no reads.
5. For changes, set up HA's **Telegram bot** with incoming updates and allow the owner's private chat. In **Secretary → Configure → Choose Telegram approval chat**, select the HA owner, bot and private destination. Verify the recipient before saving. Give the owner read access and the requester both grants for the intended features. Send `/secretary` to open [pending requests and decisions](docs/telegram-approvals.md). Saving the chat again clears the visible queue and history, even for the same chat.

## Provider coverage

| Feature | Google | Yandex |
| --- | --- | --- |
| [Calendars](docs/calendars.md) | Calendar list and agenda | List and agenda on eligible Yandex 360 accounts |
| Availability | Calendar and guest free/busy | Calendar and guest free/busy where permitted |
| [Contacts](docs/meetings.md) | Personal contacts, optional Workspace directory | CardDAV with a Contacts app password, no directory |
| [Meetings](docs/meetings.md#existing-meetings) | Create, move, cancel and RSVP. Requests guest updates | Same actions. Provider controls notifications |
| [Mail](docs/mail.md) | Gmail inbox search, send and reply | IMAP inbox search and SMTP send/reply with OAuth |
| [Tasks](docs/tasks.md) | Google Tasks or optional HA local list | Optional HA local list only. No personal task API |

Local lists stay in HA and require a verified connection. See the linked guides for provider permissions and restrictions.

## Integration boundaries

- Use an Assist conversation agent with the built-in Assist API. The [four tools and voice walkthrough](docs/assist.md) cover search, availability, preparation and caller-only status, including MCP access. No tool can approve or execute a proposal.
- HA config entries, Application Credentials and OAuth sessions handle provider access. Secretary checks HA user grants separately. Calendar reads combine data locally without copying events between accounts.
- Publishing [calendars](docs/calendars.md#calendar-card-and-automation) or [task lists](docs/tasks.md#to-do-card-and-automation) is optional and independent of Assist and Telegram. Both guides include a card and an automation. **Read-only entities expose data to HA viewers outside Secretary grants**, including private event titles or task notes. Leave sensitive data unpublished.
- Keep credentials, chat details, local addresses and private configuration out of source and issues. Use synthetic fixtures and recipients.

## Recovery, updates and removal

- To **revoke an HA user's grants**, clear them under **Edit features and access**. Review dashboard sharing separately. For lost provider access, open **Configure** on that account to check permissions, then **Reconfigure** and sign in as the same identity. See [renewal and revocation](docs/accounts.md#check-renew-and-remove) to revoke consent or an app password at the provider.
- **Reload** the service from its entry menu after troubleshooting. Settings changes trigger a reload automatically. Preferences and retained reviews survive reloads and restarts. Search again for selections and reopen `/secretary` for fresh buttons. Keep the Assist request key to check status. For an uncertain write, use **Check result** before considering another attempt.
- Before an **update**, resolve outstanding reviews, check [uncertain attempts](docs/telegram-approvals.md#recovery-and-retention) and back up HA. Update through Marketplace or replace the entire integration directory with the new release. Restart HA and check entries, grants and pending requests.
- To **roll back**, restore the previous release's integration directory and restart HA. Older releases may reject newer [review records](docs/telegram-approvals.md#connect-a-provider-adapter). If needed, restore the matching pre-update backup. A restore cannot undo provider changes. Check provider state before acting on restored requests.
- Before **removal**, copy local tasks and verify outstanding writes. Deleting a connected account entry erases its grants, local tasks and receipts. Remove its profile separately. Deleting the **Secretary service entry** removes all connections, preferences and approval records, including unresolved attempts. Provider accounts, shared Application Credentials and Telegram bot settings remain. To uninstall the files too, remove Secretary in Marketplace or delete the manually installed `custom_components/secretary` directory, then restart HA.

## Development

Secretary implements account setup, per-user permissions, Assist tools, calendar and task entities, and private Telegram review for meetings, mail and tasks. Verification covers offline tests and isolated Core 2026.12.3 checks with synthetic providers. Real provider accounts, notification delivery, household devices and a public Marketplace listing remain unverified.

Run `python3 -m unittest discover -s tests` from the repository root. The offline suite needs no accounts or network. Repeat with [Core and the integration dependencies](docs/accounts.md#validation) for conditional HA tests. In an isolated instance, [check non-admin discovery and review](docs/assist.md#verify-in-isolation), change the language, revoke access, restart and confirm a fresh setup after removal. Track work in [GitHub Issues](https://github.com/rus364/ha-secretary/issues).
