# Task lists and reviewed changes

## Choose a source

| Source | Coverage | Limits |
| --- | --- | --- |
| Google Tasks | Discover lists, search tasks, propose a new task, edit or complete an open task, and permanently delete an open or completed task. | Requires a connected Google account with **Read tasks**. Proposals also need **Change tasks**. Assigned tasks are read-only. |
| Yandex personal tasks | Remote lists unavailable. | The public [Yandex 360 Calendar API](https://yandex.ru/dev/yandex-360/calendar/ru/) covers calendars, events and availability. No supported personal task-list CRUD interface was established. Yandex Tracker is a separate product. |
| HA local list | One optional list per verified connection with the same review process. | Stored in Home Assistant. No synchronization with Yandex or Google. Identity verification still requires provider connectivity. A Yandex account with [app passwords](accounts.md#app-passwords-without-an-application) has no such check, so its list depends only on access in Home Assistant, even after the passwords are revoked. |

Use **Add service** to connect the account and choose task operations or **HA local list without sync**. To enable local storage later, open **Secretary → Configure → Manage accounts**, select the profile, enable **Tasks** under **Features and access** and enable the local list in the advanced settings. A local-only profile can sign in with no provider service operations. It uses Google `openid` or Yandex `login:info` for identity. That requires a Google account or your own Yandex app, because app passwords need at least one provider operation when you add the account. Use **Reconfigure** for new Google operations. Assist adds new tasks to the default list unless the request names another one. The [Python interface](#python-interface-for-authenticated-callers) always needs an explicit list. [Account setup](accounts.md)

Grant task read and proposal access separately. Reviews go to the profile owner's paired private Telegram chat, and the owner needs task read access. [Telegram approvals](telegram-approvals.md) Open **Tasks** in `/secretary` for a summary ordered by open status and date, with up to 20 items from the first ten lists per source. **Pending requests** is the decision queue. Tap a task's number to see its full title, list, dates and available actions. An open task can be finished, renamed or postponed. Postponing changes the scheduled day. A task with only a deadline moves that deadline. Choose tomorrow, seven days from today, or reply with a specific date. Open or completed tasks can be deleted. To add a task, choose **Add**, select a list if needed and reply with its title. Review the account, storage source, list, action, title, notes, scheduled day and deadline. Lists of the same name carry a short tag, such as `Inbox #3fa2`. Reply to the card to correct a task proposal, or use **Edit** to change **Title** or **Notes** when Telegram conversation is off. A delete proposal shows the permanent operation and the original details, with approve, reject and defer controls. With conversation off, reject and prepare a fresh proposal to change a field outside the menu.

**Tomorrow** and **Next week** use the Home Assistant date when you tap the button. If the shortcut selects the task's existing scheduled day or deadline, no proposal is created.

### Optional dashboard sharing

Under **Features and access → Advanced settings**, select an active reader in **Share lists in HA using this reader** and keep their task read grant. Leave this field empty to keep sharing off. This opt-in publishes **all readable task lists, titles, notes, dates and completion states for this profile** to HA. Dashboard, automation and HA to-do service reads have no Secretary caller identity. Anyone with corresponding HA access can see the shared data without a Secretary grant. Protect HA history, traces and backups. Clearing the selection stops publishing on reload. HA may retain previously published names and history.

The read-only `todo` entities have no write features. Use the proposal API for changes. Secretary refreshes after startup and once a minute, skipping any tick while a refresh is running. It reads one list at a time. Each source has 45 seconds for discovery, and each list has its own 45 seconds to load. A timeout skips that read and lets the refresh continue with other lists and accounts. Allow one full refresh for changes, lost access or unavailable lists. A disabled or revoked reader cannot refresh data. Entity identity includes the connection binding, source and real list ID. Reusing a nickname creates a separate set of entities.

#### To-do card and automation

Find the published list in **Settings → Devices & services → Entities** and replace `todo.secretary_example` in both examples. Paste this YAML into a manual dashboard card. The entity is read-only. HA to-do actions cannot add, update, complete or remove items. Use [Assist](assist.md) to propose a change.

```yaml
type: todo-list
entity: todo.secretary_example
hide_create: true
```

The entity state counts incomplete items. In a new automation, choose **Edit in YAML**. This example posts a local notification when the count drops from a positive number to zero. It ignores recovery from an unknown or unavailable state.

```yaml
alias: Notify when the shared list has no open tasks
triggers:
  - trigger: state
    entity_id: todo.secretary_example
    to: "0"
conditions:
  - condition: template
    value_template: >-
      {{ trigger.from_state is not none and (trigger.from_state.state | int(0)) > 0 }}
actions:
  - action: persistent_notification.create
    data:
      message: The shared list has no open tasks.
```

## Dates and provider limits

The [Google task resource](https://developers.google.com/workspace/tasks/reference/rest/v1/tasks) represents a scheduled day in `due`. Secretary reads the supplied calendar date without converting it to another time zone and sends midnight UTC for a selected day. Google discards time of day. The distinct completion deadline is `deadline.date` with integer year, month and day. `completed` is the actual completion timestamp. HA has one due field, so it uses the deadline when present and otherwise the scheduled day. Both dates are labeled in the description alongside the notes. Due and overdue searches use this same precedence and exclude completed tasks.

Google discovery uses [tasklists.list](https://developers.google.com/workspace/tasks/reference/rest/v1/tasklists/list) and [tasks.list](https://developers.google.com/workspace/tasks/reference/rest/v1/tasks/list) with completed and hidden tasks requested. Each inventory is limited to 100 pages of 100 results. A repeated page token, duplicate ID or incomplete inventory fails the read. This adapter does not manage lists, move tasks, reopen completed tasks, or edit assignments, recurrence, subtasks' hierarchy or reminders. Provider eligibility and enforcement of conditional writes still need isolated live validation.

Each HA local list holds up to 10,000 tasks, including completed tasks. When the list is full, you can still edit and complete open tasks. Secretary checks for space when you propose a new task, when the owner approves it and again before writing. Pending requests do not reserve space. If another task takes the last slot, approval shows **Unavailable**. Reopen the request under **Pending requests** and choose **Reject** to free its queue slot.

## Python interface for authenticated callers

Use `custom_components.secretary.tasks` inside the trusted integration. Take `user_id` from the authenticated HA context and reject missing or system callers. Never take that value from model arguments. Require an explicit account nickname, source (`"google"` or `"local"`) and canonical list ID. Keep the returned `TaskList` reference in trusted code, including its binding. Match the chosen ID exactly. Ask for clarification if only a title is known. Never use an alias such as `@default`. Keep credentials, connection metadata and provider text out of logs.

```python
from custom_components.secretary import tasks
from custom_components.secretary.planner import Problem

lists = await tasks.async_lists(hass, user_id, account, source="google")
target = next((item for item in lists if item.list_id == selected_list_id), None)
if target is None:
    raise Problem("invalid_task")

matches = await tasks.async_search(
    hass, user_id, target, query="window", view="overdue", on="2026-03-05"
)
request_id = await tasks.async_propose(
    hass, user_id, target, action="create", title="Check window",
    notes="Use the checklist", scheduled="2026-03-06", deadline="2026-03-08",
)
```

- Lists and searches accept `offset` from 0 to 10000 and `limit` from 1 to 20, default 20. Advance by the page size until a short page. Results are live and may move between pages. List references include `account`, `binding`, `source`, `list_id` and `label`.
- Search accepts up to 200 characters, matching title or notes case-insensitively. Choose `open` (default), `done`, `all`, `due` (equal) or `overdue` (earlier). Only the latter two take a required `on` day in `YYYY-MM-DD`. Derive today in the intended HA time zone. Results include `task_id`, `revision`, `title`, `notes_preview`, `scheduled`, `deadline`, `done` and `assigned`. Title and notes previews are capped at 160 characters. Never use a preview to reconstruct an edit.
- For `action="edit"`, pass the selected `task_id`, `revision` and only the fields to replace. Omitted fields retain their full values. An empty string clears notes or either date. Titles must be nonblank and at most 1,024 characters for create, edit and complete. Notes allow 8,192 characters. A complete review must fit one Telegram message in both languages. For `action="complete"` or `action="delete"`, pass just the task ID and revision alongside the target and action. Deletion also accepts completed tasks and preserves an existing blank title. A task with an empty title appears as **Untitled task**. Assigned tasks are read-only.
- Readers cannot propose without a proposal grant. Proposal-only callers can use a known explicit target supplied by trusted code. They cannot discover lists or search. The adapter verifies the item for the owner and sends the full review only to the bound private chat. The returned request ID means queued. Handle `Problem` per account, including unavailable sources, stale revisions and uncertain attempts. Do not automatically retry a change.

## Safety and recovery

The adapter rechecks the profile binding, live identity, active users and selected operations. Only the queue's reserved execution may mutate a task. Edits use a conditional Google PATCH. Deletions use DELETE and expect HTTP 204. Both send the reviewed version in `If-Match`. A local deletion removes the item and saves its receipt in one atomic update. A stale task requires fresh selection and review. Google receives only changed fields on PATCH. A successful response must confirm the intended item, fields, status and new version. No hidden marker is added to notes.

A private atomic HA Store per connection holds local tasks and confirmed request receipts. After verifying a successful Google response, Secretary records the request ID, source, list ID and reviewed item ID (empty for a new task) under the original connection. It then rechecks access before reporting success. If access changed during the write, the owner can use **Check result** with current read access on that connection, even if the requester is now inactive. A replacement connection cannot use the receipt.

**Upgrading from a queue without handler markers** — Resolve outstanding work before upgrading. Custom handlers could prepare the same tasks as the built-in adapter. If ownership is ambiguous, the owner can use **Reject** or **Decide later** on a redacted pending request. Reject it and prepare a new one to proceed. An uncertain request cannot be rejected. **Check result** requires a saved receipt matching the request ID, source, list, item, identity and binding before the built-in adapter can verify the result with current read access. The same rule applies to a matching submission after a chat change. Missing evidence leaves the attempt blocked. See [adapter migration](telegram-approvals.md#connect-a-provider-adapter).

**Check result** confirms a task write from its saved receipt on the original connection, including an acknowledged deletion after the item is gone. When Google rejects a conditional write with HTTP 412, Secretary saves a marker for the reviewed attempt. **Check result** confirms that Google refused that attempt. If the task has changed, select it again and prepare a fresh proposal. Each new attempt requires approval and clears any earlier rejection marker under the same request ID before submission.

A lost response or missing receipt can leave the request uncertain across restarts. A missing item or a Google deletion record alone cannot identify the attempt that removed it. Google inserts have no reliable client request ID lookup here. Reconciliation is read-only. Check uncertain outcomes directly with the provider before disconnecting. Disabling local storage hides its items. Deleting the connection or service removes that connection's local tasks, receipts and rejection markers. Remote lists remain untouched.

Run `python3 -m unittest discover -s tests` for synthetic coverage. The sign-in and real HA entity checks require Core 2026.12.3. For isolated verification use mocked Google and Telegram transports. Try equal list names and IDs with different contents on two accounts. Time out the first list and check that later lists still update. With one local slot left, propose two new tasks. Approve one, try to approve the other and verify that you can still reject it. Change both date fields, restart before approval, reject a proposal, replay an approval, simulate a lost response and revoke the selected dashboard reader. Verify that direct HA writes are unavailable, the other account stays separate and deleting a profile leaves no accessible local items.
