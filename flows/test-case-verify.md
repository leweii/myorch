# test-case-verify

Test cases, round 2. Once development is finished, it checks a [test-case-plan](test-case-plan.md) run's plan against the implementation, the way qa-platform's round 2 does: a cross-check lists every inconsistency (D-n) between the plan, the requirement and the code; prosecution (the plan's side) and defense (the implementation's side) argue each one in parallel without seeing each other; a judge decides; feedback updates the plan, drafts bugs and writes questions for the PM. Every run ends with its outcome in the project's ledger. Role `qa`. No tests are run (that comes later).

**Writing to Jira is per project.** Only for a project with `jira.write: true` the flow goes on after the PM answers: the saved answers are drafted into the ticket's description and the approved bug drafts are filed as Jira sub-tasks, each after a person approves. The two write steps are scripts with the profile `ticket-write`, which carries the project's `jira-write` provider and is `scripts_only` (the runner refuses it to an agent step), so no model is in a write path. For any other project the flow is round 2 plus `outcome`, and nothing leaves the run but the ledger line.

```sh
uv run myorch run flows/test-case-verify.yaml --project cookbook -i ticket=18862 -i plan_run=test-case-plan-1a2b3c4d
```

Console: project, then **Test cases ②**, pick the round-1 run (the ticket is copied from it).

<!-- flow-graph -->

## What each step does

| Step | What it does | Artifacts |
|---|---|---|
| `wait-dev-complete` | Reads the ticket's Jira status. It passes when the status is one of `qa/config.json` `devCompleteStatuses` (Code Review, In QA, READY FOR UAT, In UAT, Done); otherwise it checks again every 2 hours for up to 14 days (`poll`), then asks you | outputs: `status` |
| `round1` | Copies the round-1 run's plan, requirement snapshot and context (mounted read-only with `observe_runs`) and checks it is the same ticket | `docs/qa/phase1/`, `docs/qa/input/requirement-r1/`, `docs/qa/context.json` |
| `requirement` | The requirement as it is now, with the same rules as round 1 | `docs/qa/input/requirement/requirement.md` |
| `replay` | Only in an evaluation replay: instead of `wait-dev-complete` and `requirement`, copies round 2 of the staged snapshot (requirement and PM comments at In QA, the S2 diff and commits) | `docs/qa/input/`, `docs/qa/replay/r2.json` |
| `prepare` | [`lib/qa-code.yaml`](lib/qa-code.yaml): the ticket's diff (PR head against where the branch was cut, as GitHub shows it) and commits; the code QA runs with the ticket (the develop merge that brought the PR in) and the round-1 code again, as plain folders; whether QA edited the round-1 plan | `docs/qa/input/implementation/`, `code/final/`, `code/pre/` |
| `briefs` | Renders the briefs of the five agent steps | outputs |
| `crosscheck`, `check-crosscheck` | `qa/prompts/implementation-crosscheck.md` | `docs/qa/phase2/crosscheck/` |
| `prosecution`, `defense` | `qa/prompts/adjudicator.md`, one role each, in parallel. Each writes only into its own `out/`, so neither can read the other while it works | step files |
| `collect` | Checks both positions and puts them in `docs/` for the judge | `docs/qa/phase2/adjudication/{prosecution,defense}/` |
| `judge`, `check-judge` | Decides each D-n (7 verdicts) after checking the cited code itself | `docs/qa/phase2/adjudication/verdicts.md` |
| `feedback`, `check-feedback` | `qa/prompts/plan-feedback.md`: the round-2 plan with its write-step table (W-n, not run in this phase), bug drafts (`## BUG-n`) and the PM question table (PQ-n). The check is upstream's own parser (`write-steps.mjs`, `feedback-docs.mjs`): what it cannot read completely fails the run | `docs/qa/phase2/feedback/plan.md`, `bugs-draft.md`, `pm-questions.md`; outputs: `bug_drafts`, `pm_questions`, `questions` (the PM questions for `pm-answers`) |
| `apply-answers` | Only after `pm-answers` sent answers back (round 2 of `feedback-loop` onward): `qa/bin/pm-answers.mjs` writes `phase2/pm-answers.md` in upstream's format and moves the last round's `phase2/feedback/` to `phase2/rerun/feedback-r<n>/`, so `feedback` writes its documents again with the answers applied | `docs/qa/phase2/pm-answers.md` |
| `pm-answers` | Only when there are PM questions and this is not a replay: waits for the PM's answers, one question at a time (see below) | `docs/qa/phase2/pm-answers.json` on a send-back |
| `writeback-base` | Only with `jira.write`, after `pm-answers`. Reads the description as it is now (ADF, Jira REST v3, read only) and renders `qa/prompts/jira-writeback.md` with the answers `pm-answers` saved (`docs/qa/phase2/pm-answers.json`, written when it is approved). No saved answer: `answered` 0, and the write-back steps are skipped | `docs/qa/writeback/base.json` |
| `writeback-draft` | An agent with no tool but Write drafts `{additions, strike}`: each conclusion and where it goes, and the original text that no longer holds. The check: every anchor and struck text occurs exactly once in the description | `docs/qa/writeback/draft.json` |
| `writeback-preview`, `writeback-approval` | The before and after of every paragraph the draft changes, then the approval of that draft | `docs/qa/writeback/preview.md` |
| `jira-write-description` | Profile `ticket-write`. Re-reads the description: changed since the draft = stale, nothing written. Changes only the affected ADF nodes (struck text keeps its text, each addition is a new paragraph marked `[AI, <time>]`, a closing note), writes, reads back and compares word for word. A timeout or 5xx is recorded as unconfirmed and never sent again | `docs/qa/writeback/result.json`; outputs: `status` |
| `bug-translate` (loop: `bugs-brief`, `bugs-translate`, `bugs-preview`) | Only with `jira.write`, and when there are bug drafts. An agent with no tool but Write translates each draft into English with upstream's `jira-bug-translate.md` and proposes Backend / Frontend; the check refuses missing drafts and Chinese. After change requests the loop runs again with the approvers' words and the previous translation | `docs/qa/bugs/translation.json`, `docs/qa/bugs/preview.md` |
| `bugs-approval` | Approve the bugs, or request changes (back into `bug-translate`, up to 3 times) | |
| `jira-create-bugs` | Profile `ticket-write`. Per bug: re-reads the ticket, creates the sub-task `[bug]-AI …` under it (under its parent with a Relates link when the ticket is a sub-task), labels `AI_GENERATED`, `myorch-<run id>`, Backend / Frontend, priority from the severity (高 High, 中 Medium, 低 Low), assigned to the ticket's assignee, then reads it back. The same summary already there = duplicate, not created. A create that may have happened is looked up, else recorded as unconfirmed and never created again | `docs/qa/bugs/filed.json` |
| `outcome` | Every run, no Jira access: ticket, run and round-1 run, scenario and bug-draft counts, filed bug keys, drafts left out with the approvers' words, the PM questions and whether they were answered, whether the description was written back. Appended to the project's shared dir `qa` (`ledger.jsonl`, under `flock`); a replay writes only the file | `docs/qa/outcome.json`, `shared/qa/ledger.jsonl` |

After every agent step the platform runs the project's check on its outputs (`check`); when it fails, the same session gets one turn to fix the format, as upstream's format repair (commit 7a13b0e). The check step after it runs the same check again and fails the run when it still does not pass.

## Where you step in

| When | What |
|---|---|
| Development is not finished yet | While it waits, the step shows one question in **Waiting on you**. Reply **1** to check the status now, **2** to go on without waiting (you decide development is done), **3** to stop. Without a reply it checks again by itself every 2 hours |
| The PM has questions (`pm-answers`) | The run shows one card per PM question (blocking ones marked, with the related scenarios and verdicts, and the question's background). Ask the PM, then save each answer under its question as it comes in; you can edit a saved answer, and who saved it and when is kept. **Update the cases with these answers** sends every saved answer back: `feedback` runs again with them (at most 5 times), and the questions it still has come back here. **Done, continue without updating** goes on with the cases as they are; with `jira.write`, the saved answers then go to the description write-back |
| After round 2 | Read `docs/qa/phase2/feedback/` in the **Docs** tab: the bug drafts and the updated plan; the documents of each earlier feedback round are in `docs/qa/phase2/rerun/`. Without `jira.write` that is the end |
| Description update (`writeback-approval`) | Approve the before/after in `docs/qa/writeback/preview.md`. Rejecting fails the run (the outcome line is then not written) |
| Bugs (`bugs-approval`) | Read `docs/qa/bugs/preview.md`. Approve, or request changes in plain words ("drop BUG-2: the PM confirmed the order", "BUG-1: say it only happens for archived items"); a dropped draft is recorded in the outcome with your words. To file nothing, request "drop all" rather than rejecting: rejecting fails the run |
| A write step failed (`on_failed: ask`) | `failed` and `stale` wrote nothing: reply **1** to start over, or **2** to skip. `unconfirmed` does not ask: check the ticket in Jira |

## Differences from upstream

- Upstream's feedback step continues the round-1 planner's session. Here it starts a new session that first reads the planner's rules, the requirement and the round-1 plan. If evals show this loses findings, a step option to continue another step's session will be added.
- The requirement is read again at the start of round 2 (as upstream's eval does with its round-2 snapshot); the round-1 snapshot is kept beside it.
- QA Mongo is not available. Agents get upstream's tools (file tools only) and its one format repair (`check`).
- Upstream's page (answer each question, edit the drafted text, tick Backend / Frontend, confirm each bug) becomes the answers gate (one card per question), two approvals and change requests. Upstream drafts and translates with headless sessions without tools; here they are agent steps with only Write. The records are files in `docs/qa/` instead of a database; a second run of a write step skips what was written and only reads back what may have been.

## Evaluation replay

On a [test-case-plan](test-case-plan.md#evaluation-replay) replay run, with `replay` set here too, round 2 also comes from the snapshot, as upstream's `eval-advance`. `wait-dev-complete` and `requirement` are skipped. `replay` places the snapshot's round-2 requirement, the PM's comments, the implementation diff and the commits. `prepare` exports the S1 base and the S2 commit as `code/final`; where upstream built S2 as a local merge, the pack's `qa/eval/s2.mjs` rebuilds it and checks it against the snapshot's diff. There are no QA edits. The round-1 plan is the plan run's, read-only, so it cannot change once round 2 starts. A replay never writes to Jira, even with `jira.write` (the write-back and bug steps are skipped), and `outcome` writes only `docs/qa/outcome.json`, not the ledger.

```sh
uv run myorch run flows/test-case-verify.yaml --project cookbook -i ticket=MD-18862 -i plan_run=<test-case-plan run> -i replay=1
```
