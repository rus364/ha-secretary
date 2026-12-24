# Connect Google and Yandex accounts

**Connecting for the first time? Follow the [illustrated guide](setup.md).** This page covers permissions, limits and technical details.

Use an isolated Home Assistant instance and test identities until provider acceptance is complete. Configure only the providers and operations you need. Sign in on the provider's own site. Never enter an account password in Secretary.

## Start in Home Assistant

1. Add **Secretary** once and choose its language. On the integration, use **Add service** to start the guided wizard. Pick a nickname, provider, optional owner and optional profile hint. The owner must be an active HA user to approve changes. A readable profile can omit an owner.
2. Select provider operations one by one or all at once. **List calendars** enables discovery and **Read calendar events** enables agenda reads. **Check availability** supports guest lookups. Select write operations for the changes you plan to submit for approval.
3. For Yandex, choose app passwords or your own application. App passwords skip this step and the next one. Otherwise register one application per provider as described below and enter its client ID and secret in the wizard. Secretary saves them in HA's Application Credentials as `google:home` or `yandex:home`. If you add credentials there yourself, start the name with the exact lowercase prefix `google:` or `yandex:` so Secretary sends the secret to the correct service.
4. If an application is already saved, select it or choose **Register another application**. Sign in on the provider's site and review granted and missing operations.
5. Select discovered calendars or enter allowed IDs manually when discovery is unavailable. An empty allowlist blocks calendar reads. Grant active HA users read and proposal access separately for each feature before saving. Use a different nickname and provider identity for each additional connection. Each provider identity can be connected once. For Yandex this check covers one sign-in method, so don't add the same mailbox both with an application and with app passwords.

In the Secretary service's persistent **Configure** menu, open **Manage accounts** and select the profile. **Features and access** contains the owner, hint, features, per-feature grants and advanced settings for manual calendar IDs, local tasks and task list sharing. The Mail section also has a separate [message text grant](mail.md#set-up). The account menu offers calendar discovery, optional calendar publication and profile removal as applicable. Use **Save & close** from the main menu to apply changes, or **Done** when there are no changes. **Setup guides** covers Google, Yandex, Telegram and household approvals, and Assist and shared devices.

For writes, pair the profile owner's private chat using the built-in Telegram bot. Calendar publication and task list sharing have their own controls and expose data to HA viewers. [Review setup](telegram-approvals.md#set-up-and-review) · [Calendar publication](calendars.md#configure-the-account) · [Task list sharing](tasks.md#optional-dashboard-sharing)

A registration already used for the same provider can serve multiple accounts, [including work accounts](setup.md#several-accounts-and-one-app), if the client type, callbacks, available permissions, consent audience and organization policy match. Register the credentials for Secretary in HA even if another integration uses the same client. A separate client limits the impact of provider-side revocation. Never reuse a Google client as a Yandex client or vice versa.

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
| Edit contacts | People | `contacts` |
| Search Workspace directory (optional) | People | `directory.readonly` |
| Read mail | [Gmail](https://console.cloud.google.com/apis/library/gmail.googleapis.com) | `gmail.readonly` |
| Send mail | Gmail | `gmail.send` |
| Read tasks | [Tasks](https://console.cloud.google.com/apis/library/tasks.googleapis.com) | `tasks.readonly` |
| Change tasks | Tasks | `tasks` |

Google's event, contact and task write scopes include read access. Selecting both requests the broader scope once. Secretary still requires a selected read operation and local grant for reads. If Google's initial token response omits `scope`, Secretary enables no Google service operations.

## Yandex

### App passwords without an application

Enter the full address of the account and a dedicated [app password](https://id.yandex.ru/security/app-passwords) for each selected feature: Calendar for CalDAV, Contacts for CardDAV and Email address for IMAP and SMTP. At least one password has to be verified before the account is saved. Secretary asks nothing from Yandex ID in this mode. Each password proves the address when it is used.

- An app password for mail opens the mailbox to any mail protocol. An application gets only the permissions you allow. Secretary still separates reading and sending, asks for approval before each message and never deletes mail.
- Secretary keeps the address and the passwords in the account's HA entry. They never appear in diagnostics, entry titles or service options.
- A password that is missing or that Yandex rejects turns off only its feature. In **Reconfigure**, a blank field keeps the saved password. **Configure** on the account checks all saved passwords. HA starts no repair for a rejected password. Enter a new one through **Reconfigure**.
- The entry keeps this mode and its address. To change either, delete the account and add it again. Addresses of one personal mailbox, such as `name@yandex.ru` and `name@ya.ru`, count as one account.
- An organization can [forbid external OAuth services](https://yandex.ru/dev/api360/doc/ru/ref/OauthAccessRestrictionsService/OauthAccessRestrictionsService_Enable) for its employees. We saw this with a Yandex 360 account that uses SSO. Yandex issued a token with every requested permission, then answered `login.yandex.ru/info` with HTTP 403 and rejected the token for mail, while app passwords worked. When a new sign-in gets this answer, the wizard continues with app passwords. An existing account asks to reconnect.

### Your own application

Register an app in [Yandex OAuth](https://oauth.yandex.ru/) for [device-code authorization](https://yandex.ru/dev/id/doc/ru/codes/screen-code-oauth). Enable the requested Yandex ID and service permissions for the application. This flow has no HA redirect URI. Calendars and contacts use separate app passwords, which the wizard asks for after sign-in. No Yandex personal task API is offered. For a [separate HA local list](tasks.md), enable Tasks and local storage. Submit with no provider operations for identity-only sign-in.

Scan the locally generated QR or [open the device page](https://oauth.yandex.ru/device) in a browser. The QR contains only that public URL. Enter the separate temporary code, verify the account, consent, return to HA and submit. Wait the displayed interval before retrying. Restart if the code expires. Closing the dialog stops checks. No polling service runs in the background.

Every connection requests `login:info`. Secretary checks the returned provider ID and client ID. Secretary requests `login:email` for Mail, Contacts and Calendars. This permission gives Secretary access to the [Yandex ID default address](https://yandex.ru/dev/id/doc/ru/user-information).

Yandex can omit `scope` from a successful [device token response](https://yandex.ru/dev/id/doc/ru/codes/screen-code-oauth) when it grants all mandatory scopes. In that case Secretary uses exactly the scopes sent for that device code. An explicit empty or invalid value grants no OAuth operations. A partial list grants only the listed permissions. CardDAV still requires its own app password, and Home Assistant user access is configured separately.

In **Reconfigure**, choose **Keep the current sign-in** when the saved token covers the selected OAuth scopes, or choose **Sign in again** for a new device code. Secretary verifies a kept token with Yandex before continuing to the app password steps and consent review.

| Operation | Additional permission or setup |
| --- | --- |
| List calendars, read events, availability, change events | CalDAV with a dedicated [Calendar app password](https://id.yandex.ru/security/app-passwords) |
| Read mail | `mail:imap_ro` and [mail client access](https://mail.yandex.ru/#setup/client) for IMAP over TLS |
| Send mail | `mail:smtp` and SMTP over TLS |
| Read contacts, edit contacts | CardDAV with a dedicated [Contacts app password](https://id.yandex.ru/security/app-passwords) |

### Yandex calendars

CalDAV is free and works for personal accounts. Create an app password of the **Calendar** type. A Contacts or Mail password doesn't work for calendars. A new password can take up to three hours to start working. Secretary checks it at once, stores it in the account's HA entry and uses it only with the verified default address. [What CalDAV supports](calendars.md#yandex-caldav)

Organizations whose Yandex 360 plan includes the [Calendar API](https://yandex.ru/dev/yandex-360/calendar/ru/access) can turn on **Use the paid Yandex 360 Calendar API** instead. The app then needs `calendar:calendars.read`, `calendar:events.read`, `calendar:free_busy.read` and `calendar:events.write` for the selected operations. Other plans, including personal accounts, get HTTP 402 even with every permission granted. Connections made before CalDAV support keep using the API. To switch, choose **Reconfigure**, leave the option off and enter a Calendar password. Calendar IDs differ between the two, so select the calendars again.

For invitations through the paid API, allow `login:email` in the app and select both **Change calendar events** and **Check availability** when connecting or renewing. CalDAV connections always request this permission. Yandex ID must return a valid `default_email`. A confirmed guest address works without Contacts. If an older grant lacks the scope, use **Reconfigure** and sign in as the same account. For a solo setup on the paid API, select **List calendars**, **Read calendar events** and **Change calendar events**. These three operations work without `login:email`, including when changing existing solo events or checking results. [Calendar changes and invitations](meetings.md)

With an application, mail requires the relevant OAuth mail permissions and XOAUTH2 support, and the wizard never asks for a mail password. If Contacts is selected and a default email is returned, generate a dedicated Contacts password in Yandex ID. Enter only that generated password. Secretary accepts 16 lowercase Latin letters with optional spaces and checks the authenticated principal over TLS. This check cannot independently prove how a password was generated. Leave it empty to skip Contacts. On **Reconfigure**, an empty field keeps the saved password, and **Remove the saved password** deletes it. The Calendar password works the same way. If app passwords are disabled, skip Contacts. Each saved password works only with the address it was entered for. After the default address changes, enter new passwords or remove the old ones. If Contact verification is unavailable, retry later or skip Contacts. A timeout or server error does not mean the password was rejected.

### Yandex contacts

Yandex CardDAV rejects search requests (`addressbook-query`), so Secretary lists the cards of each address book and reads them with `addressbook-multiget`. It compares names in HA. The cards stay in memory on that connection until HA restarts or the entry reloads. The next lookup reads only new and changed ones. A lookup in a company book of several thousand people takes a few seconds the first time.

A Yandex 360 account also has the company address book, so colleagues can be found by name. Give the full name, a nickname, or the first or last name if it is unique. The order of two names, letter case and the Russian ё and е make no difference. Only an exact match counts. If the name on any card can't be read, or the address on a matching card, the lookup stops rather than guess.

## Edit contacts

Select **Read contacts** and **Edit contacts** during setup or under **Reconfigure**. Edit contacts is optional. Existing read-only connections keep working. Google asks for the wider `contacts` scope in place of `contacts.readonly`. Yandex uses the same Contacts app password.

You can create and delete contacts or change display names, given and family names, nicknames, email addresses, phone numbers, organization, job title and notes. Other fields stay as stored by the provider. Google directory profiles and other contacts outside your saved contacts are read-only. Yandex can grant separate privileges for creating, editing and deleting contacts in a shared or company address book. If Yandex does not report privileges for an address book, Secretary treats it as read-only. Secretary refuses to change fields it cannot interpret safely.

## Check, renew and remove

**Before changing identities or disconnecting**, check [uncertain outcomes](telegram-approvals.md#recovery-and-retention) and copy any local tasks you want to keep. Deleting a connection permanently erases its [local tasks and write receipts](tasks.md#safety-and-recovery) and [meeting receipts](meetings.md#provider-and-recovery-limits). Deleting the service erases them for all accounts. Neither action deletes remote task lists.

- **Configure** on the account checks the provider identity and displays granted and missing operations. Diagnostics report the last local check and operation names. An unchecked entry has not been contacted yet. A partial grant leaves unrelated operations available. For both providers, a refresh that omits `scope` keeps the last grant, including a partial grant. If the refresh token is omitted, Secretary keeps the previous one. Without a refresh token, reconnect on expiry.
- **Reconfigure** on the account renews access or changes operations. After enabling a new feature in the service, request its operations here. Sign in as the original identity. A different identity requires deleting the old connection first. If HA reports that settings changed during sign-in, restart from the current settings. A failed or cancelled renewal leaves the local connection in place. Revoked credentials can trigger HA's reauthentication repair. For a missing client, fix the credential or register another application during renewal. HA refuses to delete credentials while an account uses them.
- **Delete** on one account removes its HA token and optional app passwords and clears read, proposal and message text grants, calendar publication and the task dashboard reader. The unconnected profile keeps its allowed calendar IDs and other preferences. Its pending reviews and decision history disappear. Other accounts keep their grants, reviews and history. Remove the local profile separately in the service settings. Delete the service to remove all its account entries. Shared Application Credentials remain until explicitly removed in HA. Protect HA storage and backups.
- To invalidate remote grants, use [Google connections](https://myaccount.google.com/connections) or [Yandex ID security](https://id.yandex.ru/security) and revoke any dedicated app password. Revoking shared authorization can affect other clients. Narrowing operations in HA immediately restricts local use. Provider consent may remain broader until revoked there.

## Integration API

The service entry has unique ID `secretary` and `runtime_data` of type `Settings`. Use `accounts.service_entry(hass)` to find it. Each connection has a provider-qualified hash of the verified subject, a fresh binding shared with its profile, an Application Credentials reference and its own `data["token"]`. A Yandex entry with `sign_in: "passwords"` has a hash of its address instead, no application and no OAuth session. Sessions refresh through HA's `OAuth2Session` under a per-entry lock. Ordinary service setup does not contact providers. Explicitly published calendars and task lists start polling after setup.

The guided wizard saves the reviewed grants for a new connection. The service listens for options changes and reloads through HA. Open `/secretary` again to review retained requests. Renewing access to the same identity through **Reconfigure** keeps its binding, grants and dashboard selections. Provider unload releases that connection's meeting, mail and task registrations and invalidates its cached calendar data. Setup registers the eligible adapters again once both entries are ready.

Trusted adapters call `await accounts.async_read_access(hass, name, operation, user_id, calendar=calendar_id)` immediately before each read. Use `calendar_list`, `calendar_read` or `free_busy` with one allowed calendar ID. Filter list results to that calendar. Use `contacts_read`, explicitly selected Google `directory_read`, `mail_read` or `tasks_read` without a calendar. Handle `Problem` per account. Never expose or cache the returned `ReadAccess`. Use its credential only at the fixed service endpoint for that operation. Google uses Bearer and Yandex Calendar uses OAuth. Pass Yandex `email` and `credential` to `yandex.contacts` for CardDAV. The [mail adapter](mail.md) handles IMAP in an executor. Never pass tokens to the model.

[Calendar adapters](calendars.md) enforce this policy for trusted user reads, including cache hits. Two HA-only paths use separate checks. The administrator settings picker may discover IDs on a connected profile with Calendars and List calendars enabled. Read-only HA entities require an explicit per-calendar publication plus Read events. Neither path grants voice access. Disconnecting clears publication along with the local grants.

Use `await accounts.async_check_proposal(hass, name, operation, user_id, calendar=calendar_id)` with `calendar_write`, `mail_send` or `tasks_write`. Omit the calendar for mail and tasks. This checks proposal rights and provider consent, raises `Problem` on failure and returns no credentials. The account layer has no approval executor. The [Telegram review queue](telegram-approvals.md#connect-a-provider-adapter) rechecks local grants and the current profile binding. Only a trusted adapter registered for that connection can perform a reviewed write. The adapter must verify the current provider entry, identity, operation, authorization and conflicts before execution. The [meeting adapter](meetings.md) binds calendar reviews to one selected source. The [mail handler](mail.md) registers for bound profiles with Mail enabled and **Read mail** selected. Sending requires both mail operations and independent review.

The [tasks adapter](tasks.md) registers for eligible connected profiles with Tasks enabled and a reader. Its optional local source uses `async_check_local_tasks` to check the same verified identity and local grant without requesting remote task scopes.

## Validation

Run `python3 -m unittest discover -s tests` at the repository root. For the conditional flow and session tests, install the dependencies listed in [the integration manifest](../custom_components/secretary/manifest.json) in an isolated Core 2026.12.3 environment before running the same command. They include `defusedxml` for safe CardDAV and CalDAV XML parsing, `icalendar` and `recurring-ical-events` for events, and `segno` for local QR generation.

With owner consent, use dedicated test identities and synthetic data. Confirm both languages, the exact redirect for each HA setup, popup cancellation, the QR and fallback, provider restrictions, partial consent, scope omissions and refresh rotation. Try two accounts of each provider. Try the wrong account during renewal and a duplicate through a second profile. Revoke one connection remotely, check its status and repair, then delete it and verify the other still works after restart. Check that reusing a nickname grants nobody access. Inspect diagnostics and logs for identifiers, codes, secrets and content without copying those values into reports. Check CardDAV, mail OAuth and Calendar eligibility separately. These live checks require actual provider access and remain pending.
