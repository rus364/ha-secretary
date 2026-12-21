# Connect Google and Yandex accounts

Use an isolated Home Assistant instance and test identities until provider acceptance is complete. Configure only the providers and operations you need. Sign in on the provider's own site. Never enter an account password in Secretary.

## Start in Home Assistant

1. Add **Secretary** once. The service works without accounts. In **Secretary → Configure → Add account profile**, choose a nickname and provider. Enable the desired features. An empty calendar allowlist blocks user reads. An administrator can [discover calendars](calendars.md#configure-the-account) after sign-in. Leave user access empty until after sign-in.
2. Use **Add entry** on the Secretary integration. Choose a profile and select operations. For example, **Check availability** alone can check a verified address through an allowed calendar without access to event titles. Select **List calendars** for discovery and **Read calendar events** for the agenda. Select write operations separately only if needed. Provider access never allows the assistant to execute a change.
3. Register or reuse **one application per provider** as described below. In **Settings → Devices & services → ⋮ → Application credentials**, add credentials for **Secretary**. Set the name to `google:home` or `yandex:home`, replacing `home` with any nonempty label. Copy the matching client ID and client secret there. Use the exact lowercase prefix for that provider. It determines where the secret is sent. Unlabelled credentials are ignored. Never relabel a client for another provider.
4. If no application was listed, return to the setup dialog and submit to refresh the list. If another application was already listed, reopen setup to choose the newly registered one. Select the application, sign in and check the account shown by the provider before consenting. Review granted and missing operations before saving. You can cancel to leave local entries unchanged. An approval already given on the provider site may still exist.
5. For calendar access, select allowed IDs in **Secretary → Configure → Discover and select calendars** or enter them manually. In **Edit features and access**, assign active HA users separately for reading and proposing. First connection clears any earlier grants, including grants saved before sign-in was available. Repeat with a different nickname and identity for each additional account. The same provider identity cannot be connected twice, even under another nickname or application.
6. Optionally [publish calendars](calendars.md#configure-the-account), [share task lists](tasks.md#optional-dashboard-sharing) or [choose a private approval chat](telegram-approvals.md#set-up-and-review). Each choice is independent. All writes require private owner approval.

A registration already used for the same provider can serve multiple accounts if the client type, callbacks, available permissions, consent audience and organization policy match. Register the credentials for Secretary in HA even if another integration uses the same client. A separate client limits the impact of provider-side revocation. Never reuse a Google client as a Yandex client or vice versa.

## Google

Follow [HA Google setup](https://www.home-assistant.io/integrations/google/) for project and consent basics. Create or select a [Cloud project](https://console.cloud.google.com/projectselector2/home/dashboard). Enable only the APIs in the table for selected operations. Set up [branding](https://console.cloud.google.com/auth/branding), [audience](https://console.cloud.google.com/auth/audience) and [data access](https://console.cloud.google.com/auth/scopes). Use Internal only for eligible users of the same Workspace organization. For personal Gmail or other outside accounts use External. Add each test account while in Testing. External testing sessions with these scopes can expire after seven days. Publishing to other users may require verification for sensitive or restricted scopes, especially Gmail. Workspace admins may block the client.

Create a [Web application OAuth client](https://console.cloud.google.com/auth/clients). Register the exact authorized redirect URI used by the HA browser session, without a trailing slash.

- With the HA `my` integration loaded, use `https://my.home-assistant.io/redirect/oauth`.
- Otherwise append `/auth/external/callback` to the frontend base, including the actual scheme, host and port. Google generally requires HTTPS on a registered domain except for localhost. If your LAN address is ineligible, use My Home Assistant or an eligible HTTPS origin.

Allow the popup and follow the HA redirect back to this instance. The signed state is bound to this flow and redirect. Restart after ten minutes. [Google device authorization](https://developers.google.com/identity/protocols/oauth2/limited-input-device) excludes the requested Calendar, Gmail, People and Tasks permissions. Secretary uses browser authorization with offline access and explicit consent. No Google callback or authorization URL is encoded in a QR.

Every Google connection requests `openid` for authenticated userinfo and a stable subject. Prefix each scope in this table with `https://www.googleapis.com/auth/`.

| Operation | Enable API | Scope suffix |
| --- | --- | --- |
| List calendars | [Calendar](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com) | `calendar.calendarlist.readonly` |
| Read events | Calendar | `calendar.events.readonly` |
| Availability | Calendar | `calendar.events.freebusy` |
| Change events | Calendar | `calendar.events` |
| Read contacts | [People](https://console.cloud.google.com/apis/library/people.googleapis.com) | `contacts.readonly` |
| Search Workspace directory (optional) | People | `directory.readonly` |
| Read mail | [Gmail](https://console.cloud.google.com/apis/library/gmail.googleapis.com) | `gmail.readonly` |
| Send mail | Gmail | `gmail.send` |
| Read tasks | [Tasks](https://console.cloud.google.com/apis/library/tasks.googleapis.com) | `tasks.readonly` |
| Change tasks | Tasks | `tasks` |

Google's event and task write scopes include read access. Selecting both requests the broader scope once. Secretary still requires a selected read operation and local grant for reads. If Google's initial token response omits `scope`, Secretary enables no Google service operations.

## Yandex

Register an app in [Yandex OAuth](https://oauth.yandex.ru/) for [device-code authorization](https://yandex.ru/dev/id/doc/ru/codes/screen-code-oauth). Enable the requested Yandex ID and service permissions for the application. This flow has no HA redirect URI. For [Calendar API access](https://yandex.ru/dev/yandex-360/calendar/ru/access), check eligibility with the Yandex 360 organization administrator and confirm that the account and app are allowed to request the Calendar scopes. Do not assume that a personal account, an arbitrary 360 plan or an admin token for another user qualifies. If scopes are unavailable, omit those operations. No Yandex personal task API is offered. For a [separate HA local list](tasks.md), enable Tasks and local storage. Submit with no provider operations for identity-only sign-in.

Scan the locally generated QR or [open the device page](https://oauth.yandex.ru/device) in a browser. The QR contains only that public URL. Enter the separate temporary code, verify the account, consent, return to HA and submit. Wait the displayed interval before retrying. Restart if the code expires. Closing the dialog stops checks. No polling service runs in the background.

Every connection requests `login:info`. Secretary checks the returned provider ID and client ID. Mail, Contacts and **Change calendar events** also request `login:email` for the [Yandex ID default address](https://yandex.ru/dev/id/doc/ru/user-information). This permission grants no inbox access. Calendar reads, availability and local tasks alone do not request it.

Yandex can omit `scope` from a successful [device token response](https://yandex.ru/dev/id/doc/ru/codes/screen-code-oauth) when it grants all mandatory scopes. In that case Secretary uses exactly the scopes sent for that device code. An explicit empty or invalid value grants no OAuth operations. A partial list grants only the listed permissions. CardDAV still requires its own app password, and Home Assistant user access is configured separately.

| Operation | Additional permission or setup |
| --- | --- |
| List calendars | `calendar:calendars.read` |
| Read events | `calendar:events.read` |
| Availability | `calendar:free_busy.read` |
| Change events | `calendar:events.write` and `login:email` for creating invitations |
| Read mail | `mail:imap_ro` and [mail client access](https://mail.yandex.ru/#setup/client) for IMAP over TLS |
| Send mail | `mail:smtp` and SMTP over TLS |
| Read contacts | CardDAV with a dedicated [Contacts app password](https://id.yandex.ru/security/app-passwords) |

For [meeting invitations](meetings.md), allow `login:email` in the app and select **Change calendar events** when connecting or renewing. A confirmed guest address works without Contacts. **Configure** shows whether the email scope was granted. An older grant does not expand on refresh. If it lacks the scope, use **Reconfigure** and sign in again as the same account. Creation also requires a valid `default_email` from Yandex ID. Until then, you can still read calendars, manage existing events and check earlier results with the respective calendar permissions.

Mail requires an account and application with the relevant OAuth mail permissions and XOAUTH2 support. Never enter a mail password. If Contacts is selected and a default email is returned, generate a dedicated Contacts password in Yandex ID. Enter only that generated password and confirm its origin. Secretary accepts 16 lowercase Latin letters with optional spaces and checks the authenticated principal over TLS. This check cannot independently prove how a password was generated. Leave it empty to skip Contacts or clear an old password on renewal. If app passwords are disabled, skip Contacts. A changed default address requires a fresh Contacts connection. If Contact verification is unavailable, retry later or skip Contacts. A timeout or server error does not mean the password was rejected.

## Check, renew and remove

**Before changing identities or disconnecting**, check [uncertain outcomes](telegram-approvals.md#recovery-and-retention) and copy any local tasks you want to keep. Deleting a connection permanently erases its [local tasks and write receipts](tasks.md#safety-and-recovery) and [meeting receipts](meetings.md#provider-and-recovery-limits). Deleting the service erases them for all accounts. Neither action deletes remote task lists.

- **Configure** on the account checks the provider identity and displays granted and missing operations. Diagnostics report the last local check and operation names. An unchecked entry has not been contacted yet. A partial grant leaves unrelated operations available. For both providers, a refresh that omits `scope` keeps the last grant, including a partial grant. If the refresh token is omitted, Secretary keeps the previous one. Without a refresh token, reconnect on expiry.
- **Reconfigure** on the account renews access or changes operations. After enabling a new feature in the service, request its operations here. Sign in as the original identity. A different identity requires deleting the old connection first. If HA reports that settings changed during sign-in, restart from the current settings. A failed or cancelled renewal leaves the local connection in place. Revoked credentials can trigger HA's reauthentication repair. For a missing client, fix the credential or choose another application during renewal.
- **Delete** on one account removes its HA token and optional app password and clears read and proposal grants, calendar publication and the task dashboard reader. The unconnected profile keeps its allowed calendar IDs and other preferences. Its pending reviews and decision history disappear. Other accounts keep their grants, reviews and history. Remove the local profile separately in the service settings. Delete the service to remove all its account entries. Shared Application Credentials remain until explicitly removed in HA. Protect HA storage and backups.
- To invalidate remote grants, use [Google connections](https://myaccount.google.com/connections) or [Yandex ID security](https://id.yandex.ru/security) and revoke any dedicated app password. Revoking shared authorization can affect other clients. Narrowing operations in HA immediately restricts local use. Provider consent may remain broader until revoked there.

## Integration API

The service entry has unique ID `secretary` and `runtime_data` of type `Settings`. Use `accounts.service_entry(hass)` to find it. Each connection has a provider-qualified hash of the verified subject, a fresh binding shared with its profile, an Application Credentials reference and its own `data["token"]`. Sessions refresh through HA's `OAuth2Session` under a per-entry lock. Ordinary service setup does not contact providers. Explicitly published calendars and task lists start polling after setup.

Connecting or deleting one account replaces the service options and immediately clears that profile's read and proposal grants, calendar publication and task dashboard reader. The loaded service listens for options changes and reloads through HA. Open Telegram again with `/secretary` to review retained requests. Renewing access to the same identity through **Reconfigure** keeps its binding, local grants and both dashboard selections. Provider unload releases only that connection's meeting, mail and task registrations and invalidates its cached calendar data. Setup registers the eligible adapters again once both entries are ready.

Trusted adapters call `await accounts.async_read_access(hass, name, operation, user_id, calendar=calendar_id)` immediately before each read. Use `calendar_list`, `calendar_read` or `free_busy` with one allowed calendar ID. Filter list results to that calendar. Use `contacts_read`, explicitly selected Google `directory_read`, `mail_read` or `tasks_read` without a calendar. Handle `Problem` per account. Never expose or cache the returned `ReadAccess`. Use its credential only at the fixed service endpoint for that operation. Google uses Bearer and Yandex Calendar uses OAuth. Pass Yandex `email` and `credential` to `yandex.contacts` for CardDAV. The [mail adapter](mail.md) handles IMAP in an executor. Never pass tokens to the model.

[Calendar adapters](calendars.md) enforce this policy for trusted user reads, including cache hits. Two HA-only paths use separate checks. The administrator settings picker may discover IDs on a connected profile with Calendars and List calendars enabled. Read-only HA entities require an explicit per-calendar publication plus Read events. Neither path grants voice access. Disconnecting clears publication along with the local grants.

Use `await accounts.async_check_proposal(hass, name, operation, user_id, calendar=calendar_id)` with `calendar_write`, `mail_send` or `tasks_write`. Omit the calendar for mail and tasks. This checks proposal rights and provider consent, raises `Problem` on failure and returns no credentials. The account layer has no approval executor. The [Telegram review queue](telegram-approvals.md#connect-a-provider-adapter) rechecks local grants and the current profile binding. Only a trusted adapter registered for that connection can perform a reviewed write. The adapter must verify the current provider entry, identity, operation, authorization and conflicts before execution. The [meeting adapter](meetings.md) binds calendar reviews to one selected source. The [mail handler](mail.md) registers for bound profiles with Mail enabled and **Read mail** selected. Sending requires both mail operations and independent review.

The [tasks adapter](tasks.md) registers for eligible connected profiles with Tasks enabled and a reader. Its optional local source uses `async_check_local_tasks` to check the same verified identity and local grant without requesting remote task scopes.

## Validation

Run `python3 -m unittest discover -s tests` at the repository root. For the conditional flow and session tests, install the dependencies listed in [the integration manifest](../custom_components/secretary/manifest.json) in an isolated Core 2026.12.3 environment before running the same command. They include `defusedxml` for safe CardDAV XML parsing and `segno` for local QR generation.

With owner consent, use dedicated test identities and synthetic data. Confirm both languages, the exact redirect for each HA setup, popup cancellation, the QR and fallback, provider restrictions, partial consent, scope omissions and refresh rotation. Try two accounts of each provider. Try the wrong account during renewal and a duplicate through a second profile. Revoke one connection remotely, check its status and repair, then delete it and verify the other still works after restart. Check that reusing a nickname grants nobody access. Inspect diagnostics and logs for identifiers, codes, secrets and content without copying those values into reports. Check CardDAV, mail OAuth and Calendar eligibility separately. These live checks require actual provider access and remain pending.
