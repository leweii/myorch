# CK1 RA Verify

Use this after product has written the requirement. The project needs the verified QA pack (`qa/bin/verified.py` and `qa/steps/verify-ra.md`) and the usual QA ticket and code snapshot tools.

```sh
uv run myorch run flows/ck1-ra-verify.yaml --project demo -i ticket=7
```

<!-- flow-graph -->

The reviewer compares the product snapshot with the code before this change. `docs/qa/conclusion.json` records the source run, ticket, requirement version (including linked documents), pre-change commit, scope and exclusions, numbered acceptance criteria with sources, technical facts with file and line references, gaps and questions.

An initial **PASS** with validated criteria and code evidence is automatically approved. **RETURN** lists product questions and **BLOCKED** lists technical gaps. In the console, save each answer separately. Saving the last answer only unlocks **Approve and continue**. This approves that revision of the answers for another verification, not a release. Even a new PASS then needs explicit approval of the revised conclusion. **Return** stops the run without releasing anything. No question is sent to product.

CK1 checks the ticket and linked documents again before release. Changes, missing evidence or a failed check require fresh verification. Start [CK3](ck3-test-case-plan.md) separately after **Released**. Historical reviews are read-only. An existing PASS with a matching final manifest and unchanged requirement remains usable; start a new CK1 run to answer questions from an older RETURN.

**CK2** is the existing [Development](ck2-development.md) entry, including its existing review and delivery settings. Start it separately; it need not wait for the case plan.
