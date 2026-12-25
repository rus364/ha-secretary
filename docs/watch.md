# Watch and talk to Secretary

## Set up Watch

1. [Pair a private Telegram chat](telegram-approvals.md#set-up-and-review) for the active Home Assistant owner. Grant the owner access to the accounts and features to check. Grant **Read message text** separately for inbox text previews. [Message text grants and limits](mail.md#read-a-selected-message)
2. Add an AI Task provider that supports generated data, structured results and tools. In **Secretary → Configure → Scheduled checks → Check settings**, select that entity or the Home Assistant preferred entity. Select a model and provider you trust with the account data involved.
3. Enable scheduled checks, choose active hours and daily limits, and select **Save & close**. Reopen **Scheduled checks** to edit wishes and standing tasks. For example, add “Tell me the first event on tomorrow's agenda” with `0 18 * * *`.
4. In Telegram, send `/secretary` and open **Watch**. Check the wishes preview, task schedules, next runs and today's model and message counts. **Pause checks** pauses the built-in account check. **Check now** requests a general check even outside active hours or while paused. Daily limits still apply. **Secretary** returns to the main menu.

## What runs and when

The built-in check starts with a 30-minute interval. It reads the unread inbox sample, today's and tomorrow's agenda, and tasks due today or earlier using the owner's existing Assist grants. The inbox sample covers up to ten candidates per account. The task read uses the Assist list and per-list bounds. Secretary remembers item digests and removes them from the comparison window when the items disappear. It skips the model when it finds no changes and no follow-up is due.

The scheduled built-in account check always respects active hours, including when it uses cron. It skips cron occurrences outside those hours and can catch up on an in-hours occurrence after downtime. Reports ready after active hours wait for the next active period. **Check now** can run at any hour. Intervals wait for active hours and run once after downtime. Follow-ups from general checks and interval tasks, including older follow-ups saved without an active-hours flag, also wait for active hours. Standing tasks with a cron or one-time schedule and their follow-ups can run outside active hours. Pausing, removing or rescheduling a task clears its pending follow-ups. These schedules use the Home Assistant time zone. A cron run over three hours late is skipped. A one-time run remains due when late, including after resuming a paused task that has yet to run. A completed one-time task runs again only if you change its scheduled time. Standing tasks can ask for a short report or ask Secretary to stay silent under specified conditions.

The selected model receives new or changed material, the owner's separate wishes and up to 20 recent reports. When allowed by the mail grant, the material can include a bounded preview of each sampled unread message. If a preview exceeds the size limit, the check can still use the message headers. Account text is marked as untrusted. The model can search and check availability with the owner's grants. Those tools apply the same read limits as Assist. A guest availability outage stops the scheduled report.

The provider may charge for model calls, including calls that return silence or fail. Limits restart at midnight in the Home Assistant time zone. The message limit applies to general checks and their follow-ups. Standing tasks and their follow-ups, **Later** reminders and direct replies are exempt. The model call limit applies to checks, standing tasks and feedback. Direct replies are exempt. The Watch screen shows when the call limit is reached. After a check or standing task fails, Secretary waits for its next run. Each task reports three consecutive failures once and clears its warning when it succeeds. Warnings from scheduled built-in checks wait for active hours.

If Telegram explicitly rejects delivery, Secretary keeps up to 20 pending reports across restarts and retries sending without another model call. Pending reports stay out of recent reports and model history. Before retrying, Secretary checks that the required account connections and read grants still hold. This includes access to message text, account profile features the check read, and address books used for guest availability through another account. Secretary discards a pending report when that access or its authorization information is missing. Turning Watch off discards pending reports. A send that times out can still appear in recent reports. Secretary avoids retrying uncertain delivery to prevent a duplicate.

## Reports and conversation

- **Why?** shows the saved reason and source categories.
- **Later** offers one hour, this evening or tomorrow morning. Evening is 18:00 local time and morning is 08:00. If evening has started, the reminder is due on the next tick. Secretary resends the report without calling the model and keeps the reminder until Telegram confirms delivery.
- **Not interesting** can propose one preference. Secretary shows the exact rule with **Save** and **Cancel**. Both buttons work after a restart while the proposal and report are still retained. **Save** appends the preference to the current wishes and sends a change notice with **Undo**. Only the latest notebook edit can be undone.

Report buttons survive restarts for the last 50 reports in the current pairing. If a restart interrupts a send before Telegram's response can be recorded, the report's buttons still work if the message arrived. That report appears in recent reports after Telegram confirms a **Later** resend. The owner can also ask Assist what Secretary found recently. [Assist notebook tool](assist.md#secretary__watch)

Write a normal message in the paired chat to ask a question, set a standing task or correct a preference. A forward uses read-only tools. Secretary shows the exact proposed notebook edit with **Save** and **Cancel** when the turn includes quoted Telegram text, recent conversation that saw untrusted content, or a call in the same turn that searches accounts, checks availability, prepares a request, checks request status or reads recent reports. Listing wishes and standing tasks keeps an owner-only conversation eligible for immediate edits with **Undo**. Up to three confirmation cards can be sent per turn. Buttons survive a restart for up to 24 hours while the draft is among the last 20. When the full preview exceeds Telegram's message limit, make the edit in Settings.

To invite someone, give their name or type their exact email address, along with the meeting time and duration. Leave out the calendar to use the account where the guest was found. When there is a choice, Secretary uses the guests' shared address books and organization domains, then asks about any remaining choices and missing details together. It names the account, calendar and guest addresses on the approval card. You can specify an account or calendar, such as your work calendar. [Invitation choice rules](assist.md#meetings-and-invitation-replies)

Ask for a contact's details, add a personal contact, change its fields or delete it in the paired chat. For example, say “Add alex@example.invalid to Alex's contact” or “Clear Alex's job title.” With several eligible accounts, Secretary asks which one to use. For a read-only contact, it explains why and offers to create a personal copy. Each change has one approval card with the full values.

After preparing an invitation or letter with an address you typed for a named person, Secretary offers once to save it. Reply “Save this address for Alex” to prepare a separate contact card. This also works when Alex's existing contact has no email address. [Contact changes](assist.md#contact-changes)

Reply to a pending approval card with a correction or the full replacement mail text. For a new meeting, try “Move it to my work calendar.” You can also name the pending request in a new message. Secretary checks the change and sends a fresh card for the same request. Use **Approve** on that card to apply it. A message can withdraw a pending request. Forwarded text can only be discussed. Conversation also handles plain-language time and guest replies to **Edit** prompts, and replies to older prompts still refer to the pending request.

You can answer a question about a linked request in your next message without replying to the card again.

Secretary sends its own notice when the notebook changes through Telegram, Assist or another manager's Settings edit. It keeps up to ten undelivered notices and retries them in edit order on the next tick or when you open `/secretary`, even with Watch off. The notice for the latest undoable change includes an **Undo** button, which still works with Watch off. The Watch screen shows the undelivered change while it can be undone. The owner's own Settings edits appear in Settings.

Reports, wishes and check progress are stored privately in Home Assistant. A restart clears conversational context and keeps reports, counters, schedules and reminders. Keep the HA Store, backups, Telegram history and any provider traces private.

### Voice messages

Send a voice message in the paired chat while Watch is enabled. Secretary replies with what it recognized, then handles the request in order with your typed messages. A forwarded voice message uses read-only tools, just like forwarded text. A voice reply to an approval card goes to the assistant with the original message as context. A voice reply to an edit prompt follows the same rules as a typed reply to that prompt. Use the approval button to apply a change.

In **Secretary → Configure → Scheduled checks → Check settings**, set **Speech-to-text for Telegram voice messages** to **Automatic**, **Off** or a specific speech-to-text entity. Automatic uses the preferred Assist pipeline if its speech engine is usable, then tries the Home Assistant default engine. Secretary uses its language override or follows the Home Assistant language. If the engine requires PCM, enable Home Assistant's FFmpeg integration to convert Telegram's OGG with Opus audio.

The speech engine receives the audio and may be a cloud service. Telegram shows the transcript reply. Secretary keeps audio in memory and excludes audio and transcripts from its logs and diagnostics. Messages can be up to 10 minutes and 20 MB, with up to 16,000 recognized characters. The Telegram preview may show an ellipsis. When a turn uses the chat model, Secretary sends it the full text within that limit.

## Verify in isolation

Run the offline suite from the repository root with `python3 -m unittest discover -s tests`. To run the Watch AI Task cases, repeat with Core 2026.12.3, the Secretary manifest requirements and the requirements from Core's Conversation manifest installed. The Watch cases use a synthetic AI Task entity and mocked Telegram and provider connections.
