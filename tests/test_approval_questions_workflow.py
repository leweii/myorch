"""FlowWorkflow end to end with a gate that asks questions (approval.questions), on a throwaway Temporal dev server
(see test_retry_session_workflow.py for when it is skipped): answers are saved one by one while the gate waits, a
send-back writes every answer to approval.questions.answers and runs the loop again, the gate opens again with the
loop's new questions, approving writes the sheet
again for the steps after the gate, and the recorded history replays."""
from __future__ import annotations

import json

from myorch.core.manifest import Manifest
from myorch.engines.temporal.models import AnswerInput, ApproveInput, ChangesInput
from myorch.engines.temporal.workflow import FlowWorkflow
from test_retry_session_workflow import Runner, Store, client, replay, run_flow, wait_for  # noqa: F401

FLOW = """
flow: qa
inputs: {replay: {type: string, default: ""}}
steps:
  - loop: feedback-loop
    max_rounds: 1
    until: "true"
    steps:
      - {id: apply, harness: script, profile: p, prompt: a, when: "loop.round > 1"}
      - {id: feedback, harness: script, profile: p, prompt: f, needs: [apply]}
  - id: pm
    needs: [feedback-loop]
    approval:
      when: "inputs.replay == '' and steps.feedback.outputs.pm_questions > 0"
      questions: {from: steps.feedback.outputs.questions, answers: docs/qa/phase2/pm-answers.json}
      changes: {loop: feedback-loop, rounds: 3}
"""

ROUND1 = [{"id": "PQ-1", "text": "Save lead time?", "blocking": True, "answer": ""},
          {"id": "PQ-2", "text": "Warn the user?", "answer": "yes, a dialog"}]
ROUND2 = [{"id": "PQ-1", "text": "Save lead time?", "answer": "only for new items"},
          {"id": "PQ-3", "text": "Which roles?", "answer": ""}]


class QAStore(Store):
    def __init__(self):
        super().__init__()
        self.files: dict[str, str] = {}
        self.feedback_runs = 0

    def write_run_file(self, run_id, rel_path, text):
        self.files[rel_path] = text

    def read_manifest(self, run_id, iid):
        if iid.startswith("feedback"):
            self.feedback_runs += 1
            qs = ROUND1 if self.feedback_runs == 1 else ROUND2
            return Manifest(step_id=iid, outputs={"pm_questions": len(qs), "questions": qs})
        return Manifest(step_id=iid)


async def test_answers_are_saved_sent_back_and_asked_again(client):
    store = QAStore()

    async def drive(h):
        await wait_for(h, lambda s: s.instances["pm"].status == "waiting_approval" and s.questions.get("pm"))
        await h.signal(FlowWorkflow.answer, AnswerInput(step_id="pm", question_id="PQ-1", approver="ann", text="all items"))
        await h.signal(FlowWorkflow.answer, AnswerInput(step_id="pm", question_id="PQ-1", approver="bob", text="only new items"))
        await h.signal(FlowWorkflow.answer, AnswerInput(step_id="pm", question_id="PQ-9", approver="ann", text="no such"))
        await wait_for(h, lambda s: s.answers.get("pm", {}).get("PQ-1") is not None and s.answers["pm"]["PQ-1"].version == 2)
        await h.signal(FlowWorkflow.request_changes, ChangesInput(step_id="pm", approver="ann", text=""))
        state = await wait_for(h, lambda s: s.instances["pm"].status == "waiting_approval"
                               and [q.id for q in s.questions.get("pm", [])] == ["PQ-1", "PQ-3"])
        assert state.approvals["pm"].changes[0].text.startswith("Apply the answers to PQ-1, PQ-2")
        sent_back = store.files["docs/qa/phase2/pm-answers.json"]
        await h.signal(FlowWorkflow.answer, AnswerInput(step_id="pm", question_id="PQ-3", approver="ann", text="admins"))
        await wait_for(h, lambda s: "PQ-3" in s.answers.get("pm", {}))
        await h.signal(FlowWorkflow.approve, ApproveInput(step_id="pm", approver="ann"))
        store.sent_back = sent_back

    state, history = await run_flow(client, Runner(), FLOW, store=store, drive=drive)
    assert state.status == "succeeded"
    sheet = json.loads(store.sent_back)
    # the saved answer (its latest version), then the answer the document already held; the unknown id was refused
    assert [(a["id"], a["answer"], a["by"]) for a in sheet] == [("PQ-1", "only new items", "bob"), ("PQ-2", "yes, a dialog", None)]
    assert state.answers["pm"]["PQ-1"].history[0].answer == "all items"
    # approving ("done") writes the sheet again, with the answers given since: the steps after the gate read it
    final = json.loads(store.files["docs/qa/phase2/pm-answers.json"])
    assert [(a["id"], a["answer"]) for a in final] == [("PQ-1", "only new items"), ("PQ-3", "admins")]
    assert "PQ-9" not in state.answers["pm"]
    assert store.feedback_runs == 2  # the loop ran again, with apply in its second round
    applies = {i.round: i.status for i in state.instances.values() if i.step_id == "apply"}
    assert applies == {1: "skipped", 2: "succeeded"}
    await replay(history)


async def test_a_replay_never_opens_the_gate(client):
    flow = FLOW.replace('default: ""', 'default: "1"')
    state, _ = await run_flow(client, Runner(), flow, store=QAStore())
    assert state.status == "succeeded" and state.instances["pm"].status in ("skipped", "succeeded")
    assert "pm" not in state.questions
