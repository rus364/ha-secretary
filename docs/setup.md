# Connect Google and Yandex, step by step

This guide shows where to click in Google and Yandex when you add an account to Secretary. Nobody else gets access, and nothing here costs money.

- **Google** needs your own small app. You register it once, and then every further Google account only needs a sign-in, [including work accounts](#several-accounts-and-one-app).
- **Yandex** needs only [app passwords](#yandex-app-passwords), with no app at all. This works for personal and work accounts.

- [Before you start](#before-you-start)
- [Google](#google)
- [Yandex](#yandex)
- [Yandex app passwords](#yandex-app-passwords)
- [Several accounts and one app](#several-accounts-and-one-app)
- [Work accounts](#work-accounts)
- [Finish in Home Assistant](#finish-in-home-assistant)
- [Add a permission to a connected account](#add-a-permission-to-a-connected-account)
- [Change things later](#change-things-later)
- [If something goes wrong](#if-something-goes-wrong)

## Before you start

In Home Assistant, open **Settings → Devices & services → Secretary** and choose **Add service**. Name the account and pick the provider. Then turn on **Select all operations** (1) or tick only what Secretary may do (2), and submit (3).

![Operations in the Secretary wizard](images/setup/ha-operations.png)

For Google, the next step shows what to do and asks for a client ID and a secret (2). It also shows the address you will need (1). Leave that window open and get both values from Google in another tab.

For Yandex, the wizard first asks how to sign in. Choose **App passwords** and go to [Yandex app passwords](#yandex-app-passwords).

![The step that asks for the client ID and secret](images/setup/ha-google-app.png)

## Google

### 1. Create a project and turn on the APIs

[Create a project](https://console.cloud.google.com/projectselector2/home/dashboard) with any name, or select one you have. The wizard lists a link for each API you need. Open each link and choose **Enable**.

### 2. Fill in the app's details

Open [Google Auth Platform](https://console.cloud.google.com/auth/overview) and choose **Get started**. Enter a name and your email, and select the **External** audience.

Then open **Branding** (1). Put `https://home-assistant.io` in all three links (2) and `home-assistant.io` in **Authorised domains** (3). Save. Google does not let you publish the app while these are empty.

![Branding page with the three links and the domain](images/setup/google-branding.png)

### 3. Publish the app

Open **Audience** (1) and choose **Publish app** (2). While the app stays in **Testing**, Google ends the sign-in every 7 days. Publishing does not list your app anywhere, and you don't need to send it for verification.

![Audience page with the Publish app button](images/setup/google-publish.png)

### 4. Create the client

Open [Create OAuth client ID](https://console.cloud.google.com/auth/clients/create). Select **Web application** (1). Under **Authorised redirect URIs**, choose **Add URI** and paste the address from the wizard (2), then choose **Create** (3). Leave **Authorised JavaScript origins** and the AI agent checkbox alone.

![New web client with the redirect address](images/setup/google-client.png)

**What is my.home-assistant.io?** After sign-in, Google has to send you back to Home Assistant, but it does not accept a home network address. `my.home-assistant.io` is the Home Assistant project's own page that passes you on to your installation. It keeps your address only in your browser.

### 5. Copy the ID and secret

Copy the **Client ID** (1) and **Client secret** (2) to the wizard. Google shows the secret only once. If you closed this window too early, open the client and add a new secret.

![Client ID and secret of the new client](images/setup/google-secret.png)

### 6. Sign in

Submit the wizard. A Google window opens. Choose the account that Secretary should use.

Google warns that it hasn't verified the app. This is your own app, so choose **Go to … (unsafe)** (1). If you don't see the link, choose **Advanced** first.

![Warning about an unverified app](images/setup/google-unverified.png)

On the permissions page, tick **Select all** (1) and continue. The boxes start empty, and Secretary only gets what you tick.

![Permissions page with Select all](images/setup/google-consent.png)

The first time, `my.home-assistant.io` asks where your Home Assistant is. Enter the address you open it with (1), including the port if there is one, and choose **Save** (2). Then choose **Link account**.

![My Home Assistant asks for your address](images/setup/my-home-assistant.png)

[Finish in Home Assistant](#finish-in-home-assistant)

## Yandex

There are two ways to connect Yandex.

| | App passwords | Your own Yandex app |
| --- | --- | --- |
| What to prepare | Up to three passwords | An app, plus passwords for calendars and contacts |
| Work account with single sign-on (SSO) | Works, unless the organization turned app passwords off | Works, unless the organization blocks external apps |
| Access to mail | The password opens the whole mailbox to mail programs | Only the permissions you allow |
| Paid Yandex 360 Calendar API | No | Yes |

For most people app passwords are enough. In the wizard choose **App passwords** (1), enter the full address of the account and continue with [Yandex app passwords](#yandex-app-passwords). The steps below are only for **Your own Yandex app** (2).

![Two ways to sign in to Yandex](images/setup/ha-yandex-method.png)

The Yandex pages can open in Russian. The Russian names are in brackets.

### 1. Create the app

Open [the new app form](https://oauth.yandex.ru/client/new/id/). If Yandex asks for the type, choose **For user authorization** («Для авторизации пользователей») (1) and continue (2). The other type cannot sign users in, and the type can't be changed later.

![Choice of the app type](images/setup/yandex-type.png)

Enter any name (1) and attach any picture up to 1 MB as the icon (2). The form requires both. Continue (3).

![Name and icon of the app](images/setup/yandex-name.png)

Tick **Web services** («Веб-сервисы») (1) and enter `https://oauth.yandex.ru/verification_code` as the **Redirect URI** (2). The form requires it, although Secretary signs in with a code instead.

![Platform and redirect address](images/setup/yandex-platform.png)

### 2. Add the permissions

Tick access to the email address and to the username (1). For mail, type each remaining name from the wizard into **Permission name** («Название доступа») (2) and pick the match. The list at the bottom (3) must contain every permission the wizard shows.

![Permissions of the app](images/setup/yandex-permissions.png)

Calendars and contacts aren't in this list. They use [app passwords](#yandex-app-passwords). The only exception is the [paid Calendar API](accounts.md#yandex-calendars) for organizations: with that option on, the wizard also lists `calendar:` permissions, and you add them here too.

### 3. Copy the ID and secret

Finish the form and copy **ClientID** (1) and **Client secret** (2) to the wizard.

![ClientID and Client secret](images/setup/yandex-credentials.png)

### 4. Confirm the code

The wizard shows a code and a QR. Scan it or open the link, sign in to the account that Secretary should use, enter the code and allow access. Then return to the wizard and submit.

To read mail, also allow mail clients: open [Yandex Mail settings](https://mail.yandex.ru/#setup/client) and turn on access over IMAP with app passwords and OAuth tokens.

## Yandex app passwords

An app password opens a single kind of data, and you can delete it at any time without changing your main password. The wizard asks for them one by one: **Contacts**, **Calendar** and, if you signed in without an app, **Email address** for mail. You need only those for the operations you selected.

1. Open [App passwords](https://id.yandex.ru/security/app-passwords) in the account you are connecting.
2. Under **Create an app password** («Создать пароль приложения»), choose **Contacts** (1), **Calendar** (2) or **Email address** («Почта») (3), whichever the wizard asks for.

   ![Types of app passwords](images/setup/yandex-password-type.png)

3. Enter any name (1), for example `Secretary`, and continue (2).

   ![Name of the new password](images/setup/yandex-password-name.png)

4. Copy the 16 letters to the wizard. Yandex shows them only once.

For mail, first open [Yandex Mail settings](https://mail.yandex.ru/#setup/client) and turn on access over IMAP with app passwords.

A new password can take up to three hours to start working. If the wizard rejects a password you just created, you can leave the field blank and add the password later with **Reconfigure**. In a new account a blank field skips that feature. In **Reconfigure** it keeps the password saved earlier, unless you select **Remove the saved password**.

Without an app, at least one password has to work before the account can be saved. If none works yet, close the wizard and add the account later.

## Several accounts and one app

One Google app is enough for all your Google accounts: yours, your family's and work ones. The app belongs to the account where you registered it, but any other account can sign in through it. Each account gives its own consent and gets its own entry, calendars and access settings in Secretary.

1. Choose **Add service** in Secretary and name the next account.
2. The wizard offers the app you already registered. Submit.
3. In the Google window choose the account you want to add now, not the owner of the app.

**Do I need to add the accounts to the app?** Not after you [published it](#3-publish-the-app). While the app stays in **Testing**, only listed people can sign in: open [Audience](https://console.cloud.google.com/auth/audience) and add every address under **Test users**, including your own. Publishing is simpler, because in Testing each sign-in also ends after 7 days.

**Internal** apps work only for accounts of the organization that owns the project. For a mix of personal and work accounts choose **External**.

The same is true for your own Yandex app. It has no test users, so any Yandex account can sign in right away. App passwords don't use an app and are separate for each account.

## Work accounts

Google Workspace and Yandex 360 accounts connect the same way as personal ones, including accounts with single sign-on (SSO), for example through Keycloak. During sign-in the provider sends you to your company's page. Secretary never sees your company password.

Your organization decides whether external access is allowed, so ask the administrator if you are not sure that connecting your work account is fine.

- **Google Workspace.** Use the app from your personal project. The warning about an unverified app is the same. If Google says that the administrator blocked access, only the administrator can allow your client ID. Select **Search Workspace directory** to find colleagues by name.
- **Yandex 360.** Choose **App passwords**. Your organization can forbid external apps for all employees. Then signing in through your own app seems to work, but Yandex refuses the data. The wizard notices this and offers app passwords instead. If the page with app passwords is missing or the passwords don't work, the administrator turned them off.
- **Colleagues.** Secretary sees when they are busy if your organization shares this, usually without event details. Names are looked up in the Workspace directory or in the company address book of Yandex.
- **Shared devices.** Give a speaker or a kiosk access to a work account only if everyone at home may hear its events and mail.

## Finish in Home Assistant

1. Check the list of granted permissions. If something you need is missing, start again and tick it at the provider.
2. Choose the calendars Secretary may use.
3. Choose who in your home can read and propose changes for each feature. The owner is suggested.

Reading works now. Before Secretary can change anything, connect a [Telegram bot for approvals](telegram-approvals.md#set-up-and-review).

To chat by voice in Telegram, enable Watch and choose a speech engine under **Scheduled checks → Check settings**. The engine receives your audio and may be a cloud service. [Telegram voice settings](watch.md#voice-messages)

## Add a permission to a connected account

Do this when you want an account to do more than before, for example edit contacts. You don't need to delete the account. Its calendars, access settings and saved app passwords stay.

1. Open the menu of the account (1) and choose **Reconfigure** (2).

   ![Reconfigure in the account menu](images/setup/ha-reconfigure.png)

2. Tick the new operation, here **Edit contacts** (1), and leave the others as they are. Submit (2).

   ![Edit contacts in the list of operations](images/setup/ha-edit-contacts.png)

3. Connect the same account again.

   **Google.** Keep the saved application and submit. In the Google window choose the same account, then **Go to … (unsafe)** and **Continue**. Google shows only what is new (1). For contacts it always mentions deleting, because it has no narrower permission for changes. Choose **Continue** (2), then **Link account**. If the wizard lists an API you haven't used before, [enable it](#1-create-a-project-and-turn-on-the-apis) first. Contacts use the People API for both reading and changes.

   ![Google asks for access to contacts](images/setup/google-contacts.png)

   **Yandex.** Editing contacts uses the same **Contacts** app password as reading them, so leave the password fields blank to keep the saved ones. If you use your own Yandex app and the saved sign-in already covers the selected operations, choose **Keep the current sign-in** to skip the code. Choose **Sign in again** if you want a new code, or follow the [first sign-in steps](#4-confirm-the-code) if a new permission requires one.

4. Check the list of granted permissions and submit. The wizard ends with **Account reconnected**.

If there is no saved choice for **Propose contact changes** in **Features and access**, the profile owner gets it by default with **Read contacts**.

Your organization can refuse a new permission for a work account. The account then keeps working with the permissions it has.

## Change things later

- **Another account:** choose **Add service** again. The wizard offers the app you already registered, so you only sign in. [More about several accounts](#several-accounts-and-one-app)
- **Another way to sign in to Yandex:** an account keeps the way it was added with. To switch between an app and app passwords, delete the account and its profile, then add it again. Copy its local tasks first.
- **Other operations, a new app password or an expired sign-in:** open the account's menu and choose **Reconfigure**. Sign in to the same account. Calendars, access and saved app passwords stay. If Yandex mail uses your own app, add the missing permissions to the app first. [Steps with screenshots](#add-a-permission-to-a-connected-account)
- **Calendars, access and owner:** open **Configure** on the Secretary service, then **Manage accounts**.
- **Another app or a new secret:** in the wizard, choose **Register another application**. Home Assistant keeps one secret per client ID and can't delete an app while an account uses it. To change a secret, register a new app with the provider, move each account to it with **Reconfigure**, then delete the old one in [Application Credentials](https://my.home-assistant.io/redirect/application_credentials/).
- **Remove an account:** choose **Delete** in its menu. [What gets deleted](accounts.md#check-renew-and-remove)

## If something goes wrong

| What you see | What to do |
| --- | --- |
| Google: `redirect_uri_mismatch` | Add the exact address from the wizard to the client, without a slash at the end. A change can take a few minutes. |
| Google: access blocked, or the app is being tested | [Publish the app](#3-publish-the-app), or [add the account as a test user](#several-accounts-and-one-app). |
| Google: your administrator or organization blocked access | Ask the administrator of the Workspace to allow your client ID. |
| Yandex refused this app | The organization probably forbids external apps. Add the account with [app passwords](#work-accounts). |
| Google asks to sign in again every week | The app is still in **Testing**. Publish it, then use **Reconfigure**. |
| Nothing was granted after a Google sign-in | The boxes on the permissions page were empty. Repeat and tick **Select all**. |
| Google: an API has not been used or is disabled | Enable the API that the wizard lists, in the same project as the client. |
| Yandex rejects the requested permissions | Compare the app's permissions with the list in the wizard and add the missing ones. |
| Yandex rejects an app password | Check its type. It must match the step. A new one can take up to three hours. After several wrong attempts Yandex refuses even correct passwords for a while. Wait before you try again. |
| Yandex calendars say the plan doesn't include the API | Use **Reconfigure**, leave **Use the paid Yandex 360 Calendar API** off and enter a Calendar app password. |
| The provider rejected the client ID or secret | Delete the app in **Application Credentials** and enter the values again. If an account already uses it, choose **Register another application**. |

[Permissions, limits and technical details](accounts.md)
