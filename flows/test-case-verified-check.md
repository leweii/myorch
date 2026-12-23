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

Read `docs/qa/verification.json`, not just the workflow completion status. It records the static assessment separately from each case's execution status and evidence. All cases are required. No records means **NOT_RUN** per case. A changed requirement, missing proof or only mismatched records blocks acceptance. Any matching **FAIL** wins; **PASS** requires matching passes for every case and a clear static assessment. Otherwise the verdict is **BLOCKED**. Approval and code inspection cannot replace execution evidence.
