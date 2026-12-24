<!-- BEGIN AGENT-BOX workflow sha256=b75efb7dd63a2e456de452af02c26a8661c855076f8837b75484bda3935af139 -->
Read the tracked task before work; .agent-box.json binds this repository to its tracker project.
Coordinators: before engineering recommendations, planning, implementation or opening a review round, read `agent-box workflow behavior --role coordinator` and follow its instructions and startup guidance notice. Delegates follow their own role's behavior supplied in the assignment; never load coordinator behavior.
Use agent-box tracker for task state, progress and dependencies; read related history when context is missing.
Use ab-interview, ab-plan, ab-work, ab-sync, ab-review, ab-pr, and ab-land as needed. ab-setup maintains this binding and ab-adopt brings an existing project in line with the workflow; ab-normalize processes unmarked tasks in a bound project.
The coordinator owns branches, commits, lifecycle, dependencies, and GitHub actions. Follow `workflow inspect` for worker and scout routes. Run one implementation worker at a time in each checkout; workers in separate checkouts may run at the same time. Scouts may run in parallel. On `self` (empty list or delegation off), the coordinator does the work in its own session, or delegates it by the task's `execution.worker.parallel` route, if it has one, while implementing another task.
With `workflow.worktrees` off, run tasks one at a time. With it on, work in parallel by default: within the work the user requested, start each unblocked task with `workflow begin ID --worktree` until `configuration.parallel_tasks` from `workflow inspect` are in progress, not counting tasks that wait for their own subtasks, and start the next when one finishes. While a task waits for validation, review or a worker, continue or start another. The limit is advice; exceed it when the user asks. Use the checkout from `workflow inspect` for direct edits and Git commands. Workflow validation, review, delegation, plan sync, finish, PR and landing find the task's checkout. If a moved parent blocks finish, merge it in the task worktree, handle conflicts via ab-work step 2, then inspect, validate the new head and review only when required. Preserve dirty or diverged target checkouts.
A worker changes project files and answers; scouts and a fresh reviewer only read. The sync agent reads the repository and updates tracker descriptions and comments through agent-box tracker. It never changes project files, Git or lifecycle. The coordinator verifies answers and findings and commits what it accepts.
Tracker comments are a human journal. Branch, base branch, and pull request come from Git and GitHub; lifecycle comes from the tracker's own fields, never from comment text.
Use the user's language for every message to them, even after context compaction. This includes progress updates, review status, summaries, questions, option explanations, labels and final answers.

Agent-to-agent handoffs and reports stay English, as do agent briefs and agent-box CLI output, errors and help.
Literal project labels may stay quoted in the project language. Write tracker text in the `language` from `agent-box tracker status`. When null, use the user's language for new tasks and preserve existing tasks' language. Write code comments, docstrings, documentation, commits, PRs and review replies in `configuration.engineering_language` from `agent-box workflow inspect`. Report conflicts with repository language requirements before editing and preserve user-owned instructions.
Complete subtasks only after validation and integration into the parent branch; complete parents only after merge into the base branch.
<!-- END AGENT-BOX workflow -->


# Secretary

Keep repository text in English. Provide English and Russian UI translations and preserve the integration language override. Use the Home Assistant public interfaces described in README.md. Keep provider credentials, chat IDs, personal correspondence, deployment paths and private configuration out of source, fixtures and tracker evidence.

Use isolated test accounts and synthetic fixtures for provider writes. Never use real recipients as test targets. Keep authorization and approval checks in the integration, independent of the model. Run the offline checks in README.md before submitting changes and record any additional live checks separately.
