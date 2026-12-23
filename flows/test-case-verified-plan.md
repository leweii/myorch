# CK3 Test Case Plan

Select a passing [CK1](test-case-ra-verify.md) run of the same project. The ticket is carried from the run if omitted. This can run in parallel with [CK2 Development](development.md).

```sh
uv run myorch run flows/test-case-verified-plan.yaml --project demo -i ra_run=test-case-ra-verify-12345678
```

<!-- flow-graph -->

The baseline step checks the original conclusion against its recorded fingerprint and the current product snapshot. A changed requirement needs another CK1. A handover document, a legacy plan or a finished run with unresolved questions cannot substitute for it.

The project's `qa/steps/verified-plan.md` uses only the verified scope and acceptance criteria. The checker requires unique case IDs and coverage of every AC, with no unknown ACs. Read `docs/qa/phase1/scope.md` and `plan.md`; `docs/qa/verified-plan.json` is the versioned source, including the CK1 baseline. The `check-plan` outputs `version` and `requirement` identify this plan and its requirement. Use them in execution records for [CK4](test-case-verified-check.md). Editing a rendered document does not change the source plan.
