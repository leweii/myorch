# CK1 RA Verify

Use this after product has written the requirement. The project needs the verified QA pack (`qa/bin/verified.py` and `qa/steps/verify-ra.md`) and the usual QA ticket and code snapshot tools.

```sh
uv run myorch run flows/test-case-ra-verify.yaml --project demo -i ticket=7
```

<!-- flow-graph -->

The reviewer compares the product snapshot with the code before this change. `docs/qa/conclusion.json` records the source run, ticket, requirement version (including linked documents), pre-change commit, scope and exclusions, numbered acceptance criteria with sources, technical facts with file and line references, gaps and questions.

**PASS** permits [CK3](test-case-verified-plan.md). **RETURN** lists specific product questions; **BLOCKED** lists missing technical information. Neither sends anything to product. Resolve open items and start CK1 again. A finished run alone is not approval.

**CK2** is the existing [Development](development.md) entry, including its existing review and delivery settings. Start it separately; it need not wait for the case plan.
