# CK4 Test Case Verify

Start manually **after development**. Select the [CK3](test-case-verified-plan.md) run. This does not execute tests, wait for a ticket transition, publish changes or open bugs.

```sh
uv run myorch run flows/test-case-verified-check.yaml --project demo -i plan_run=test-case-verified-plan-12345678
```

<!-- flow-graph -->

The flow checks the saved plan fingerprint and renders the cases again from that snapshot. It uses [the original verifier](test-case-verify.md)'s code preparation, cross-check, independent arguments and judgment. `docs/qa/context.json` gives the actual final code revision (`finalCommit`), which can differ from the change's branch tip.

Paste an array of existing execution records in **Execution records** (`-i evidence='[...]'` on the CLI). Replace the illustrative values below with the exact versions, full commit, case and AC IDs. Include the observed result and an artifact reference (a path, URL or `run:record` without whitespace), not credentials or raw sensitive logs. References are recorded, not fetched or authenticated.

```json
[{"ticket":"DEMO-7","requirement":"sha256:<requirement digest>","plan":"sha256:<plan digest>","commit":"<full final commit>","ac":"AC-1","case":"1.1","status":"PASS","actual":"Saved value persisted after reload","artifact":"test-run-42/log#1.1"}]
```

Read `docs/qa/verification.json`, not just the workflow completion status. The static comparison and judgment must each have a nonempty report and valid structured output. Approval cannot skip either check or replace execution evidence.

The verifier groups records by ticket, requirement version, plan version, full commit, AC and case **before** checking proof. A matching **FAIL** with an artifact and observed result wins, regardless of order. No records or only unexecuted records means **NOT_RUN** for that case. Mixing a pass with missing proof, **NOT_RUN**, **BLOCKED** or different observed results blocks that case. Identical repeats do not change the verdict. A changed requirement or only mismatched records also blocks acceptance.

**PASS** requires a clear static assessment and matching, complete, consistent passes for every case. Otherwise, absent a proven failure, the verdict is **BLOCKED**.
