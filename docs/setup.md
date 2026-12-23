# Connect Google and Yandex, step by step

This guide shows where to click in Google and Yandex when you add an account to Secretary. You register your own small app with the provider, and Home Assistant signs in through it. Nobody else gets access, and nothing here costs money.

You do the registration once per provider. After that, every further account of the same provider only needs a sign-in.

- [Before you start](#before-you-start)
- [Google](#google)
- [Yandex](#yandex)
- [Yandex app passwords](#yandex-app-passwords)
- [Finish in Home Assistant](#finish-in-home-assistant)
- [Change things later](#change-things-later)
- [If something goes wrong](#if-something-goes-wrong)

## Before you start

In Home Assistant, open **Settings → Devices & services → Secretary** and choose **Add service**. Name the account and pick the provider. Then turn on **Select all operations** (1) or tick only what Secretary may do (2), and submit (3).

![Operations in the Secretary wizard](images/setup/ha-operations.png)

The next step shows what to do and asks for a client ID and a secret (2). For Google it also shows the address you will need (1). Leave that window open and get both values from the provider in another tab.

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

Yandex gives calendars and contacts to other apps only through separate passwords. Each one opens a single kind of data, and you can delete it at any time without changing your main password. You need one for each, **Contacts** and **Calendar**.

1. Open [App passwords](https://id.yandex.ru/security/app-passwords) in the same account you just signed in to.
2. Under **Create an app password** («Создать пароль приложения»), choose **Contacts** (1) or **Calendar** (2), whichever the wizard asks for.

   ![Types of app passwords](images/setup/yandex-password-type.png)

3. Enter any name (1), for example `Secretary`, and continue (2).

   ![Name of the new password](images/setup/yandex-password-name.png)

4. Copy the 16 letters to the wizard. Yandex shows them only once.

A new password can take up to three hours to start working. If the wizard rejects a password you just created, leave the field blank to go on, and add it later with **Reconfigure**.

## Finish in Home Assistant

1. Check the list of granted permissions. If something you need is missing, start again and tick it at the provider.
2. Choose the calendars Secretary may use.
3. Choose who in your home can read and propose changes for each feature. The owner is suggested.

Reading works now. Before Secretary can change anything, connect a [Telegram bot for approvals](telegram-approvals.md#set-up-and-review).

## Change things later

- **Another account:** choose **Add service** again. The wizard offers the app you already registered, so you only sign in.
- **Other operations, a new app password or an expired sign-in:** open the account's menu and choose **Reconfigure**. Sign in to the same account. Calendars, access and saved app passwords stay. For Yandex mail, add the missing permissions to your app first.
- **Calendars, access and owner:** open **Configure** on the Secretary service, then **Manage accounts**.
- **Another app or a new secret:** in the wizard, choose **Register another application**. Home Assistant keeps one secret per client ID and can't delete an app while an account uses it. To change a secret, register a new app with the provider, move each account to it with **Reconfigure**, then delete the old one in [Application Credentials](https://my.home-assistant.io/redirect/application_credentials/).
- **Remove an account:** choose **Delete** in its menu. [What gets deleted](accounts.md#check-renew-and-remove)

## If something goes wrong

| What you see | What to do |
| --- | --- |
| Google: `redirect_uri_mismatch` | Add the exact address from the wizard to the client, without a slash at the end. A change can take a few minutes. |
| Google: access blocked, or the app is being tested | [Publish the app](#3-publish-the-app). |
| Google asks to sign in again every week | The app is still in **Testing**. Publish it, then use **Reconfigure**. |
| Nothing was granted after a Google sign-in | The boxes on the permissions page were empty. Repeat and tick **Select all**. |
| Google: an API has not been used or is disabled | Enable the API that the wizard lists, in the same project as the client. |
| Yandex rejects the requested permissions | Compare the app's permissions with the list in the wizard and add the missing ones. |
| Yandex rejects an app password | Check its type. It must match the step. A new one can take up to three hours. |
| Yandex calendars say the plan doesn't include the API | Use **Reconfigure**, leave **Use the paid Yandex 360 Calendar API** off and enter a Calendar app password. |
| The provider rejected the client ID or secret | Delete the app in **Application Credentials** and enter the values again. If an account already uses it, choose **Register another application**. |

[Permissions, limits and technical details](accounts.md)
