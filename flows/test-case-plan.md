# test-case-plan

Test cases, round 1. From a ticket's requirement and the code QA runs without the ticket, an agent designs the test cases (scope, scenarios with steps and expectations, open questions for the PM) as if no implementation existed. Round 2, [test-case-verify](test-case-verify.md), later checks this plan against the implementation; because round 1 never saw the implementation, the two are independent. Role `qa`.

It is a port of the cookbook team's qa-platform (`qa-platform/` in the project repository), its first phase: no tests are run, no QA site, cluster or database is touched, nothing is written to Jira. The flow holds only the structure. The content is in the project pack's `qa/` (mounted at `project/qa/` in the sandbox): the prompts, the step briefs, the output schemas, the checks and the code steps' scripts, kept close to upstream so its changes can be synced. A project without `qa/` cannot run it; currently only cookbook has one.

```sh
uv run myorch run flows/test-case-plan.yaml --project cookbook -i ticket=18862
```

Console: project, then **Test cases ①**, the ticket number. The first message can stay empty.

<!-- flow-graph -->

## What each step does

| Step | What it does | Artifacts |
|---|---|---|
| `requirement` | Reads the ticket through the Jira REST API (`ticket-read`): the description, the description of every sub-task whose title starts with "UI", and only the comments the PM wrote (`qa/config.json` `team.pm`). Developer and QA comments are left out: they can describe the implementation. Confluence pages the description links to are read too, as upstream's snapshots do | `docs/qa/input/requirement/requirement.md`, `linked-docs/` |
| `replay` | Only in an evaluation replay (below): instead of `requirement`, copies round 1 of the staged snapshot | `docs/qa/input/requirement/`, `docs/qa/replay/r1.json` |
| `snapshot` | [`lib/qa-code.yaml`](lib/qa-code.yaml): finds the ticket's PR or branch and exports develop just before the ticket's first merge (the current develop tip when it is not merged yet) as a plain folder, without `.git`, `.claude/` or `CLAUDE.md`. It works on a throwaway clone in its own sandbox and empties `repo/`, so no later step can read a history that holds the implementation | `code/pre/`, `docs/qa/context.json` |
| `briefs` | Renders the plan step's brief (`qa/steps/plan.md`) with the run's paths and values | outputs |
| `plan` | The agent: reads `qa/prompts/requirement-planner.md`, writes the scope first, then the plan, then a JSON summary that must fit `qa/schemas/plan.json`, with file tools only; the platform checks the outputs after it and gives one format repair turn when needed | `docs/qa/phase1/scope.md`, `plan.md`, `plan.json` |
| `check-plan` | Runs the same check again (files written, the JSON fits the schema) and fails the run when it does not pass; keeps the planner's version in `docs/qa/phase1/.agent/` so round 2 can tell what QA changed | outputs: `scenarios`, `blocking_questions` |

## Where you step in

No questions, no approvals. Read `docs/qa/phase1/scope.md` (the blocking questions are for the PM and the developer while development runs) and `plan.md` in the **Docs** tab. When development is finished, start **Test cases ②** on this run.

## Differences from upstream

- The requirement is read by a script, not by an agent with Jira tools. Wiki markup and Confluence pages are converted with the same rules as upstream's eval snapshots.
- QA Mongo is not available: the brief says so, and the planner describes the data a scenario needs instead of querying it.
- Agents get upstream's tools: file tools only (`tools`), no Bash. The platform runs the pack's check after the agent and, when it fails, gives the same session one turn to fix the format (`check`), as upstream does.

## Evaluation replay

With the hidden input `replay` set (by whoever runs the evaluation, not on the form), the ticket is one of upstream's evaluation snapshots instead of the live ticket, as upstream's `eval-setup`: `requirement` is skipped, `replay` copies the snapshot's round-1 requirement, and `snapshot` exports the snapshot's S1 commit. Nothing is read from Jira. The snapshots are staged on the host by the pack's `qa/eval/stage.mjs` into the project's shared dir `qa-eval`. It stages only what the generator may see, after upstream's build and leak checks. The answers (`scorer/`) never enter a sandbox, and only the `replay` script step mounts `qa-eval`.

```sh
uv run myorch run flows/test-case-plan.yaml --project cookbook -i ticket=MD-18862 -i replay=1
```
