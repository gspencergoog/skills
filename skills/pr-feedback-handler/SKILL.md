---
name: pr-feedback-handler
description: >-
  Works through review feedback on the user's own GitHub pull request: fetches
  the unresolved threads, verifies each comment against the code, drafts a fix
  or reply per thread, collects the user's decisions through a local dashboard
  or a triage report, then implements the approved fixes with regression tests,
  pushes, replies, and resolves the threads. Supports --auto and --auto-approve.
  Use when the user asks to address, respond to, or resolve review comments on
  their PR, or to handle PR feedback. Don't use for reviewing someone else's PR
  (use pr-review).
---

# PR Feedback Handler Skill

> [!CAUTION]
> **MANDATORY REVIEW WORKFLOW & TOOL RESTRICTIONS**
>
> - You MUST NOT modify repository code files (`replace_file_content`, `write_to_file`, etc.) during the analysis phase.
> - During Phase 1, you may ONLY use read/view tools to inspect code and `scaffold_proposals.py` / `write_to_file` to write your proposed fixes to `<scratch>/proposals.json`.
> - In interactive mode (default), you MUST execute `launch_dashboard.py` (or generate an artifact report in artifact mode) and wait for user approval before making any code modifications.
> - In auto-approve mode (`--auto-approve` / `--auto`), you execute `launch_dashboard.py --auto-approve` to synthesize approved decisions directly, and the user's explicit invocation serves as pre-approval to implement, commit, push, and resolve review threads.

This skill guides the process of retrieving, analyzing, empirically verifying, implementing, and resolving PR review comments.

> [!IMPORTANT]
> **WRITING GUIDELINES**
> When drafting replies, explanations, or any prose, refer to the [write-prose](../write-prose/SKILL.md) skill to ensure clarity, accuracy, and tone.

> [!IMPORTANT]
> **USER APPROVAL & AUTO-APPROVE MODE**
>
> 1. **Interactive Mode (Default)**: Before modifying remote state (pushing code, replying to threads, or resolving threads), you **MUST** obtain explicit user approval. Present your draft replies and request confirmation before running `git push` or `update_thread.py`.
> 2. **Auto-Approve Mode (`--auto-approve` / `--auto`)**: When the user explicitly invokes `/pr-feedback-handler --auto-approve` (or `--auto`), the interactive dashboard is bypassed, proposals are automatically synthesized as approved decisions, fixes are committed, and the branch and resolved threads are pushed directly to GitHub.
> 3. **No Promising Future Work**: Never promise future work (e.g. follow-up PRs, future issues, later refactors) in review replies posted as the user. Reply strictly about what was actually implemented in the active PR.

______________________________________________________________________

## Workflow

Follow these steps when tasked with addressing PR review feedback:

> [!WARNING]
> **DO NOT IMPLEMENT CHANGES PREMATURELY**
> Do **NOT** modify any files in the workspace (source code, tests, etc.) during Phase 1. Only write proposed fixes and draft replies to `<scratch>/proposals.json` and launch the dashboard. Modifying files before the user approves them defeats the purpose of interactive reviews and causes git tree status issues on the dashboard.

______________________________________________________________________

### Step 0: Pre-Flight Workspace, Branch & CI Check

Before analyzing PR feedback or launching the dashboard:

1. **Verify Workspace State & Branch Sync**: Run `git status` in the target project directory. Verify active branch matches the PR HEAD branch and there are no uncommitted changes.
2. **Check for Active/Pending CI Runs**:
   - Inspect the `pendingChecks` list from `analyze_comments.py`.
   - If active checks are running, prompt the user (using your interactive question tool if available, or by asking in chat and waiting for their reply, listing your recommended option first with `(Recommended)`) to determine whether to proceed immediately with triage or wait for CI completion.

______________________________________________________________________

### Step 1: Analyze Comments, Empirical Verification & Proposals

#### Phase 1: Analysis & Empirical Verification (Read-Only Workspace Access)

1. **Fetch and Save Comments**: Run `analyze_comments.py` with `--output` to save the full PR metadata report to `pr_comments.json` in your scratch directory. Always use `env -u GITHUB_TOKEN` to prevent environment token overrides:

   ```bash
   env -u GITHUB_TOKEN python3 ../analyze-github-pr/scripts/analyze_comments.py --output <conversation-scratch-directory>/pr_comments.json --dir <path-to-target-workspace-directory>
   ```

   *Note*: When working in a fork or cloned checkout where git remotes may default to the fork, pass `--pr <pr-number-or-url>` explicitly to query the upstream PR:

   ```bash
   env -u GITHUB_TOKEN python3 ../analyze-github-pr/scripts/analyze_comments.py --pr <pr-number-or-url> --output <conversation-scratch-directory>/pr_comments.json --dir <path-to-target-workspace-directory>
   ```

2. **Empirical Verification Gate**:

   - **Do NOT blindly trust reviewer comments**: Automated bots and reviewers may propose changes based on incorrect assumptions, hallucinations, or obsolete code context.
   - For every comment/suggestion:
     - View the code context in the current local repository.
     - If the comment reports a bug or test failure, verify if the behavior actually reproduces.
     - Evaluate if the suggested modification could introduce regressions or break invariants.
   - **Categorize Each Feedback Item**:
     - `🔥 Urgent`: Critical bug, security issue, or broken test.
     - `👍 Solid`: Valid improvement, correct fix, or helpful refactor.
     - `🤷 Meh`: Minor stylistic nit or preference with neutral impact.
     - `👎 Disagree`: Factually incorrect, based on a hallucination, or introduces a bug.

3. **Scaffold Proposals Template**: Run `scaffold_proposals.py` to generate a pre-populated `proposals.json` template with all unresolved thread IDs (GraphQL `PRRT_...` node IDs) and review snippets:

   ```bash
   python3 scripts/scaffold_proposals.py --data-dir <conversation-scratch-directory>
   ```

   The script prints a compact summary table of unresolved threads to `stdout` and writes `<conversation-scratch-directory>/proposals.json`.

4. **Populate Proposals File**: Edit `<conversation-scratch-directory>/proposals.json` to formulate a concrete technical fix (`proposedFix`) and draft reply (`draftReply` or sparse `draftReplies`), adjusting `action` (`accept`, `reply`, `clarify`, `decline`) and `assessment` (`urgent`, `solid`, `meh`, `disagree`) as appropriate. The dashboard pre-selects the DECISION radio from `action` and shows `assessment` as a read-only tag on each thread, so set both deliberately:
   - `accept` (**Fix & Reply**): edit code, post reply, default `resolve: true`.
   - `reply` (**Reply Only**): no code changes, post reply, default `resolve: true`. Use for "already fixed in a later commit", answering reviewer questions, or explaining design without changing code.
   - `clarify` (**Ask Clarification**): no code changes, post reply, default `resolve: false`. Reserve strictly for comments where you need a response from the reviewer before acting.
   - `decline` (**Decline**): no code changes, post pushback reply, default `resolve: true`. Normally pairs with `assessment: "disagree"`.
   - Populate `draftReply` (or `draftReplies[action]`) for the recommended action. On borderline threads (such as `meh` nits or close `decline` calls), you may optionally add 1 plausible alternate entry in `draftReplies` instead of drafting all 4 actions on every thread.

   ```json
   {
     "PRRT_kwDOP2Xf8s6oM9J4": {
       "path": "docs/public/concepts/glossary.md",
       "line": 161,
       "author": "reviewer",
       "summary": "Clarify function call context",
       "proposedFix": "Clarify each function call context to specify who initiates the call and where execution takes place.",
       "draftReply": "Clarified each function call context as requested.",
       "draftReplies": {
         "accept": "Clarified each function call context as requested.",
         "decline": "Keeping the current wording to stay consistent with the surrounding glossary entries."
       },
       "action": "accept",
       "assessment": "solid"
     }
   }
   ```

#### Phase 2: Launch Dashboard & Interactive Review (or Auto-Approve)

5. **Launch Dashboard or Auto-Approve**:

   - **Interactive Pane Mode (Preferred when `review-dashboards` MCP tools are available)**: Call `open_pr_feedback_dashboard` (native tool or via `call_mcp_tool` on `review-dashboards_mcp`, always trying `call_mcp_tool` or `list_resources` once even when not listed as eager tools while `~/.gemini/jetski/mcp/review-dashboards_mcp/*.json` schemas regenerate) with `data_dir` (`<conversation-scratch-directory>`), `project_dir` (`<path-to-target-workspace-directory>`), `proposals_file` (`<conversation-scratch-directory>/proposals.json`), and `allow_dirty: true` only when the user explicitly asked for it (the tool refuses a dirty workspace otherwise, matching the launcher's pre-flight check). Fall back to Interactive Web Mode below only on an actual tool error or `hosted: false`.

   - **Interactive Web Mode (Fallback when MCP tools are unavailable or `hosted: false`)**: Start the standalone dashboard app as a background task, pointing it to the target workspace directory and conversation scratch directory:

     ```bash
     env -u GITHUB_TOKEN python3 scripts/launch_dashboard.py \
       --project-dir <path-to-target-workspace-directory> \
       --data-dir <conversation-scratch-directory> \
       --proposals-file <conversation-scratch-directory>/proposals.json \
       --mode auto
     ```

     The server writes its bound URL to `<conversation-scratch-directory>/dashboard_url.txt` (mode `0600`, or the path passed to `--url-file`) and prints `DASHBOARD_URL=<url>` (plus any `Alternate URL:` lines when bound to a wildcard address) on `stdout`. Read `dashboard_url.txt` or `DASHBOARD_URL=` from `stdout` and print the exact URL as a clickable link in chat when running over LAN or in a remote/headless session (preserving any `?token=` query parameter used for one-click LAN capability-URL authentication).

     By default the server binds `127.0.0.1` on an ephemeral port. Users who want LAN access without repeating flags can pass `--host 0.0.0.0` (with optional `--port`, `--advertise-host`, `--advertise-mode hostname|ip`, `--no-auth`, or `--browser` / `--no-browser`), set `REVIEW_DASHBOARD_*` environment variables (`REVIEW_DASHBOARD_HOST`, `REVIEW_DASHBOARD_PORT`, `REVIEW_DASHBOARD_ADVERTISE_HOST`, `REVIEW_DASHBOARD_ADVERTISE_MODE`, `REVIEW_DASHBOARD_AUTH`, `REVIEW_DASHBOARD_BROWSER`, `REVIEW_DASHBOARD_CONFIG`), or persist defaults in `~/.config/review-dashboards/config.json` (`{"version": 1, "host": "0.0.0.0", "port": 0}`). Non-loopback bindings require capability-URL cookie auth by default (`--no-auth` disables it with a stderr warning while keeping host, origin, and token header checks active).

   - **Auto-Approve Mode (Headless)**: When invoked with `--auto` or `--auto-approve` (e.g. `/pr-feedback-handler --auto`), bypass the web server and browser completely:

     ```bash
     env -u GITHUB_TOKEN python3 scripts/launch_dashboard.py \
       --project-dir <path-to-target-workspace-directory> \
       --data-dir <conversation-scratch-directory> \
       --proposals-file <conversation-scratch-directory>/proposals.json \
       --auto
     ```

     This automatically synthesizes approved decisions from `proposals.json`, writes `<conversation-scratch-directory>/feedback_state.json`, and exits immediately with status `0`.

   - *Artifact Mode & A2UI Fallback*: In headless or remote cloud environments without browser display, you may specify `--mode artifact` to generate a markdown triage report artifact directly into `data-dir` (`pr_triage_report.md`). When the dashboard is unavailable and the `sideshow` plugin is installed, read the `sideshow` skill and render thread dispositions using `decision_batch`, passing per-thread `options` (for example Fix, Reply, and Skip) in each item so the user can review and confirm each thread's disposition.

6. **Wait for Completion (Interactive Mode Only)**: In interactive mode, stop calling tools and go idle.
   - In **Interactive Pane Mode**, tell the user the dashboard is open in the side pane and wait for a message starting with `Review dashboard submitted` or `Review dashboard aborted`.
   - In **Interactive Web Mode**, the launcher automatically merges `proposals.json` into the review UI, opens the browser for the user (when local), and blocks until they click "Save & Apply Plan" or "Abort". Once submitted, you will receive a notification with the command's exit status.
   - In auto-approve mode, this step is skipped.

______________________________________________________________________

### Step 2: Implement Approved Fixes & Add Regression Tests

Once the dashboard review completes (or auto-approved):

1. **Verify Status**:

   - In **Interactive Pane Mode**, call `dashboard_status` with the `session` ID: if `status` is `"saved"` (equivalent to exit status `0`), proceed to implement the fixes; if `status` is `"aborted"` (equivalent to exit status `1`), stop and ask the user for further instructions; if `status` is `"superseded"`, a newer dashboard replaced this session, so do not apply this session's decisions and continue with the newer session.
   - In **Interactive Web Mode**, if the task exited with status `0` (success), proceed to implement the fixes; if the task exited with a non-zero status (e.g., `1` for Abort), stop and ask the user for further instructions.

2. **Read the Plan**: Read `feedback_state.json` from your conversation-specific scratch directory (`<conversation-scratch-directory>/feedback_state.json`).

3. **Execute Approved Fixes**: For each item in `decisions` where `approved: true` and `action: "accept"`:

   - Apply the suggestion or implement the fix in the target file.
   - If `agentInstructions` is populated, prioritize those instructions over your original `proposedFix`.
   - When refactoring code in response to readability, maintainability, or "simplify this" feedback, run the [cognitive-complexity](../cognitive-complexity/SKILL.md) skill before and after edits to confirm cognitive complexity was reduced.
   - If `action` is `"reply"`, `"clarify"`, or `"decline"`, skip code changes for that thread.

4. **Add Regression Tests**: When fixing any reviewer-reported bug or logic flaw, add targeted unit tests to verify the fix and prevent future regressions.

5. **Verify and Commit**: Delegate local verification and committing to the `commit-changes` skill. Format, lint, run tests, and commit the changes locally.

______________________________________________________________________

### Step 3: Respond, Resolve on GitHub & Completion

Once the approved code changes are verified and committed:

- **When `--auto` or `--auto-approve` was requested**:
  The user's explicit `--auto` / `--auto-approve` command serves as pre-authorization. Skip the interactive menu and execute the remote updates directly:
  1. Push the local branch to GitHub:
     ```bash
     git push origin <branch>
     ```
  2. Post replies and resolve review threads in bulk:
     ```bash
     python3 scripts/update_thread.py --file <conversation-scratch-directory>/feedback_state.json
     ```
  3. Report a clear completion summary to the user with the commit hash, pushed branch, and links to the resolved threads.

- **In Interactive Mode (Default)**:
  1. **Interactive Next Steps Menu**: Prompt the user for how to proceed (using an inline `confirm_gate` or choice surface via `sideshow` when available, your interactive question tool, or a numbered prompt in chat, then waiting for their reply):
     - **Option 1**: "(Recommended) Push changes and update/resolve review threads on GitHub."
     - **Option 2**: "Push changes to remote only (do not resolve threads yet)."
     - **Option 3**: "Keep changes local for manual review."

  2. **Submit Replies and Resolve Threads in Bulk**:
     - If approved to resolve on GitHub, run the bulk thread updater:
       ```bash
       python3 scripts/update_thread.py --file <conversation-scratch-directory>/feedback_state.json
       ```
     - `update_thread.py` automatically appends `<sub><!-- agent-generated --><kbd>🤖 Agent-generated</kbd></sub>` to each posted reply; do not manually add this badge to `draftReply`.
     - If any thread updates fail, review the printed failure report, make adjustments, and re-run if needed.

______________________________________________________________________

## Bundled Resources

- **`scripts/scaffold_proposals.py`**: Generates pre-populated `proposals.json` templates from `pr_comments.json` with terminal summary output.
- **`scripts/update_thread.py`**: Bulk posts replies to and resolves approved PR review threads on GitHub.
- **`scripts/launch_dashboard.py`**: Standalone review dashboard launcher supporting local web mode, `--dump-json` and `--git-state-json` JSON modes for the MCP App host, remote SSH/Cloud detection, URL file emission, and markdown artifact export.
- **`assets/pr_feedback.html`**: Interactive dark-themed web dashboard with tabs for inline comments, top-level reviews, conversation comments, CI failures (with check annotations), and active checks, plus offline GFM Markdown rendering (pipe tables, Mermaid diagrams, LaTeX math, and `<details>` folds) and Write/Preview reply tabs.
