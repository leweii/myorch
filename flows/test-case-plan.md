# test-case-plan

Test cases, round 1. From a ticket's requirement and the code QA runs without the ticket, an agent designs the test cases (scope, scenarios with steps and expectations, open questions for the PM) as if no implementation existed. Round 2, [test-case-verify](test-case-verify.md), later checks this plan against the implementation; because round 1 never saw the implementation, the two are independent. Role `qa`.

It is a port of the cookbook team's qa-platform (`qa-platform/` in the project repository), its first phase: no tests are run, no QA site, cluster or database is touched, nothing is written to Jira. The flow holds only the structure. The content is in the project pack's `qa/` (mounted at `project/qa/` in the sandbox): the prompts, the step briefs, the output schemas, the checks and the code steps' scripts, kept close to upstream so its changes can be synced. A project without `qa/` cannot run it; currently only cookbook has one.

```sh
uv run myorch run flows/test-case-plan.yaml --project cookbook -i ticket=18862
uv run myorch run flows/test-case-plan.yaml --project cookbook -i plan_run=test-case-plan-1a2b3c4d   # answer that run's questions
```

Console: project, then **Test cases ①**, the ticket number. The first message can stay empty. A plan with blocking questions waits for their answers at `plan-answers` (below) before the run ends.

<!-- flow-graph -->

## What each step does

| Step | What it does | Artifacts |
|---|---|---|
| `requirement` | Reads the ticket through the Jira REST API (`ticket-read`): the description, the description of every sub-task whose title starts with "UI", and only the comments the PM wrote (`qa/config.json` `team.pm`). Developer and QA comments are left out: they can describe the implementation. Confluence pages the description links to are read too, as upstream's snapshots do | `docs/qa/input/requirement/requirement.md`, `linked-docs/` |
| `replay` | Only in an evaluation replay (below): instead of `requirement`, copies round 1 of the staged snapshot | `docs/qa/input/requirement/`, `docs/qa/replay/r1.json` |
| `snapshot` | [`lib/qa-code.yaml`](lib/qa-code.yaml): finds the ticket's PR or branch and exports develop just before the ticket's first merge (the current develop tip when it is not merged yet) as a plain folder, without `.git`, `.claude/` or `CLAUDE.md`. It works on a throwaway clone in its own sandbox and empties `repo/`, so no later step can read a history that holds the implementation | `code/pre/`, `docs/qa/context.json` |
| `take-over` | Only with `plan_run` (below), instead of `requirement`, `snapshot` and `plan`: copies that run's requirement snapshot, context, `phase1/` documents and round-1 code (its workspace is mounted read-only with `observe_runs`), checks it is a round-1 run of the same ticket, and empties `repo/` | `docs/qa/input/`, `docs/qa/context.json`, `docs/qa/phase1/`, `code/pre/` |
| `handoff` | Only with hand-over documents (`flows.handoff`, below) and not in a replay: [`lib/handoff-read.yaml`](lib/handoff-read.yaml) copies the ticket's `01-ra-review.md` from `<dir>/<KEY>-<n>/` on `flows.handoff.read_from` (default: the base branch). When there is none yet the summary says so in one line and the run goes on without it | `docs/handoff/01-ra-review.md` |
| `briefs` | Renders the briefs of `plan`, `replan` and `revise` (`qa/steps/plan.md`, `replan.md`, `revise.md`) with the run's paths and values | outputs |
| `plan` | The agent: reads `qa/prompts/requirement-planner.md`, writes the scope first, then the plan, then a JSON summary that must fit `qa/schemas/plan.json`, with file tools only; the platform checks the outputs after it and gives one format repair turn when needed. Round 1 of `plan-loop` only | `docs/qa/phase1/scope.md`, `plan.md`, `plan.json` |
| `apply-answers` | Only after `plan-answers` sent answers back (round 2 of `plan-loop` onward): `qa/bin/pm-answers.mjs … plan` writes the answers as the sheet `replan` reads, with what a short answer means for its question (`A` is the question's reading A; `采用 plan 默认` is the default expectation the plan already uses, or a note that the plan has none), and copies the documents as they were to `phase1/rerun/plan-r<n>/`. After `cases-review` sent change requests back instead, `pm-answers.mjs … review` writes those as the sheet `revise` reads (output `kind`: `answers` or `review`) | `docs/qa/phase1/answers.md` or `review.md`, `docs/qa/phase1/rerun/` |
| `replan` | Only after answers: the planner again, in a new session that first reads the planner's rules, the requirement and its plan. It edits the documents in place and keeps the question and scenario ids. A settled question becomes `否（已答复）` in the scope's question table with the answer verbatim, its scenarios keep the branch that matches the answer, and the plan's last section `按答复更新` says what changed. A question the answer does not settle stays blocking, with the reason. The check after it also fails when an answer is not settled in the documents this way | `docs/qa/phase1/scope.md`, `plan.md`, `plan.json` |
| `revise` | Only after change requests from `cases-review`: the planner again, in a new session, with QA's change requests (`qa/steps/revise.md`). It edits the documents in place as `replan` does and says what changed in the plan's last section `按评审意见更新`; the check after it fails without that section | `docs/qa/phase1/scope.md`, `plan.md`, `plan.json` |
| `check-plan` | Runs the same check again (files written, the JSON fits the schema; after answers also that each one is settled) and fails the run when it does not pass; keeps the planner's version in `docs/qa/phase1/.agent/` so round 2 can tell what QA changed (it copies the current `scope.md` and `plan.md` there every time it runs, see the note under the next table); reads the blocking questions for `plan-answers` from the question table of `scope.md` (`qa/bin/check.mjs plan-questions`): the rows marked 是, and whatever else `plan.json` lists as blocking | outputs: `scenarios`, `blocking_questions`, `questions` |
| `plan-answers` | Only when a question blocks and this is not a replay: waits for the answers, one question at a time (see below) | `docs/qa/phase1/answers.json` |
| `cases-doc` | Only with hand-over documents and not in a replay: `qa/bin/handoff.mjs cases` writes the test cases as one document for people: the ticket, the run and the code it was planned on, the default expectations still unconfirmed, the questions with their answers, then the scope and the plan | `docs/handoff/out/02-test-cases.md` |
| `cases-redact` | The platform's [`takeaway-redact`](../docs/08-flow-syntax.md#host-actions) on that document: lines that look like a secret are replaced by a note. Output `digest` is the document's sha256 after it, the subject `cases-review` approves | outputs: `files`, `redacted`, `digest` |
| `cases-review` | Waits for QA to read the document (below). **Approve** delivers it; **Request changes** goes back to `plan-loop` (`revise`), up to 5 times | |
| `deliver-cases` | [`lib/handoff-deliver.yaml`](lib/handoff-deliver.yaml): only the approved document (its sha256 must be the approved subject) goes to `<dir>/<KEY>-<n>/02-test-cases.md` on the branch `<dir>-docs/<n>-02-test-cases`, made from the merge base of the base branch and `flows.handoff.merge_into`, so it carries nothing else into either. It is merged into `merge_into` first, then offered to the base branch in a PR that a person merges; a failed merge leaves no branch and no PR, unless `merge_into` turns out to have it after all (the answer got lost), and then the step carries on. The branch, the commit and the PR title carry the number without the key, so test-case-verify never takes the document's PR for the ticket's implementation | output `pr_url`, `handoff` |

## Where you step in

| When | What |
|---|---|
| The plan has blocking questions (`plan-answers`) | The run shows one card per blocking question: the question with its readings (A / B), where it is in `scope.md` (`来源 scope.md:<line>`), the readings to choose from, the plan's default and the scenarios it affects; **Background** has the default in full and why the requirement and the code do not answer it. Ask whoever owns the question (the PM, the developer), then save each answer under its question; you can edit a saved answer, and who saved it and when is kept. An answer is `A` or `B` (that reading), `采用 plan 默认` (keep what the plan already uses), or your own words. **Update the cases with these answers** sends every saved answer back: `replan` updates the scope, the plan and `plan.json` once, and only the questions that still block come back here, each with the reason. Each send-back is one update, and there is no limit on how many times you send answers back. **Done, continue without updating** ends the run with the plan as it is; the open questions stay in `scope.md`. **Reject** fails the run: nothing is updated, and the documents stay in `docs/qa/phase1/` as they are |
| No blocking question | Nothing: the run ends after `check-plan`, as before (with hand-over documents: it goes on to `cases-review`) |
| The test cases are ready (`cases-review`, only with hand-over documents) | Read `docs/handoff/out/02-test-cases.md` in the **Docs** tab. **Approve** delivers exactly this document (the gate's subject is its sha256): it is merged into `flows.handoff.merge_into` at once, and the run links the PR to the base branch, which a person merges. **Request changes** with what to change: `revise` updates the scope and the plan, the document is written again and comes back here. To change the cases, request changes here rather than editing the document: it is rewritten from the plan. **Reject** fails the run and delivers nothing |
| After the run | Read `docs/qa/phase1/scope.md` and `plan.md` in the **Docs** tab; after an update, `docs/qa/phase1/rerun/plan-r<n>/` holds the documents before it. When development is finished, start **Test cases ②** on this run. Until `plan-answers` is settled the run is not finished, and Test cases ② cannot start on it |

Without hand-over documents the flow writes nothing to Jira or GitHub and posts nowhere: the answers stay in the run (`docs/qa/phase1/answers.json`, and the run's record of who answered what and when). With them, the only write is `deliver-cases` after the approval: one file on its own branch in the project repository, the merge into `merge_into` and the PR. Nothing is written to Jira either way. The only message is the platform's usual notice to the run's initiator that it waits, as at any approval.

### Hand-over documents

A project turns them on in its pack, `project.yaml`: `flows.handoff` with `dir` (the repository's top-level folder for them, e.g. `myorch`), `read_from` (where the read step looks; default the base branch), `merge_into` (merged into at once after the approval; never the base branch) and `open_pr` (default yes: the PR to the base branch). Without `dir` none of the steps above exist. A document is one file per flow and ticket, `<dir>/<KEY>-<n>/<NN>-<name>.md`; the flows that read one get it as `docs/handoff/<NN>-<name>.md`. The snapshot of the code QA plans on never contains `<dir>/` (the pack's `qa/bin/code.mjs` leaves it out), so the planner does not read the documents of other tickets as code.

Turning it off (removing `flows.handoff` and syncing) does not stop runs that started while it was on: they keep their flow, with `cases-review` and `deliver-cases`. Reject their `cases-review`, or cancel them, and close their document PRs: [7. Projects · Hand-over documents](../docs/07-projects.md#hand-over-documents-flowshandoff).

`check-plan` copies the current `scope.md` and `plan.md` over `docs/qa/phase1/.agent/` every time it runs, so after `take-over` and after every `replan` they count as the planner's original. What QA edited by hand before that (in the earlier run that `plan_run` takes over, or in this run while it waited at `plan-answers`) stays in the documents, but Test cases ② no longer reports it as a QA edit.

### Answering the questions of an earlier run

A Test cases ① run that finished before `plan-answers` existed, or that was finished with open questions, cannot be answered any more. Start a new run with `plan_run` set to it (console: **More options → Plan to take over**; the ticket comes from that run). It does not plan again: `take-over` copies that run's plan, `check-plan` reads its blocking questions, and `plan-answers` asks them. From there it is the same as above, and the updated plan is this run's: start Test cases ② on it.

## Differences from upstream

- The requirement is read by a script, not by an agent with Jira tools. Wiki markup and Confluence pages are converted with the same rules as upstream's eval snapshots.
- QA Mongo is not available: the brief says so, and the planner describes the data a scenario needs instead of querying it.
- Agents get upstream's tools: file tools only (`tools`), no Bash. The platform runs the pack's check after the agent and, when it fails, gives the same session one turn to fix the format (`check`), as upstream does.
- Upstream leaves round 1's blocking questions in `scope.md` for people to read. Here they are also asked at the answers gate, and the plan is updated with the answers before round 2 (`replan`, in a new session).

## Evaluation replay

With the hidden input `replay` set (by whoever runs the evaluation, not on the form), the ticket is one of upstream's evaluation snapshots instead of the live ticket, as upstream's `eval-setup`: `requirement` is skipped, `replay` copies the snapshot's round-1 requirement, and `snapshot` exports the snapshot's S1 commit. Nothing is read from Jira. The snapshots are staged on the host by the pack's `qa/eval/stage.mjs` into the project's shared dir `qa-eval`. It stages only what the generator may see, after upstream's build and leak checks. The answers (`scorer/`) never enter a sandbox, and only the `replay` script step mounts `qa-eval`.

```sh
uv run myorch run flows/test-case-plan.yaml --project cookbook -i ticket=MD-18862 -i replay=1
```
