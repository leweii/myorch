"""Questions at an approval gate: answered one by one, then sent back into the loop or approved."""

import pytest

from myorch.core.events import derive_events
from myorch.core.flow import load_flow
from myorch.core.manifest import Manifest
from myorch.core.run import RunState, StartInstance, gate_questions
from myorch.storage.events import LoggedEvent
from myorch.ui import runview

FLOW = """
flow: qa
inputs: {replay: {type: string, default: ""}}
steps:
  - loop: feedback-loop
    max_rounds: 1
    until: "true"
    steps:
      - {id: apply, harness: script, profile: p, when: "loop.round > 1"}
      - {id: feedback, harness: script, profile: p, needs: [apply]}
  - id: pm
    needs: [feedback-loop]
    approval:
      when: "inputs.replay == '' and steps.feedback.outputs.pm_questions > 0"
      questions: {from: steps.feedback.outputs.questions, answers: docs/qa/phase2/pm-answers.json}
      changes: {loop: feedback-loop, rounds: 3}
"""

QUESTIONS = [
    {"id": "PQ-1", "text": "Save lead time?", "blocking": True, "refs": {"相关场景": "6.8"}, "detail": "## PQ-1\nwhy", "answer": ""},
    {"id": "PQ-2", "text": "Warn the user?", "blocking": False, "refs": {}, "answer": "yes, a dialog"},
]


def started(actions):
    return [a.instance_id for a in actions if isinstance(a, StartInstance)]


def finish(state, iid, **outputs):
    inst = state.instances[iid]
    inst.status = "succeeded"
    inst.manifest = Manifest(step_id=iid, outputs=outputs)


def at_gate(questions=QUESTIONS) -> RunState:
    s = RunState.create("r1", FLOW, {})
    assert started(s.plan()) == ["feedback.r1"]  # apply is skipped in round 1
    assert s.instances["apply.r1"].status == "skipped"
    finish(s, "feedback.r1", pm_questions=len(questions), questions=questions)
    assert started(s.plan()) == ["pm"]
    s.open_questions("pm")  # what the engine does when the gate opens
    s.instances["pm"].status, s.instances["pm"].approvals_needed = "waiting_approval", 1
    return s


def test_questions_need_a_loop_to_go_back_to_and_a_relative_answers_path():
    with pytest.raises(ValueError, match="approval.questions needs approval.changes"):
        load_flow(FLOW.replace("      changes: {loop: feedback-loop, rounds: 3}\n", ""))
    with pytest.raises(ValueError):
        load_flow(FLOW.replace("docs/qa/phase2/pm-answers.json", "../out.json"))
    with pytest.raises(ValueError):
        load_flow(FLOW.replace("from: steps.feedback.outputs.questions", "from: \"steps.feedback.outputs.(\""))


def test_gate_questions_normalizes_what_the_step_gave():
    qs = gate_questions([{"id": " PQ-1 ", "text": "a"}, {"text": "no id"}, "junk", {"id": "PQ-1", "text": "again"},
                         {"id": "PQ-2", "refs": {"相关裁决": "", "相关场景": "1.1"}}])
    assert [(q.id, q.text) for q in qs] == [("PQ-1", "a"), ("PQ-2", "")]
    assert qs[1].refs == {"相关场景": "1.1"}
    assert gate_questions("not a list") == [] and gate_questions(None) == []


def test_answers_are_saved_one_by_one_with_history():
    s = at_gate()
    assert [q.id for q in s.questions["pm"]] == ["PQ-1", "PQ-2"]
    assert s.questions["pm"][0].blocking and s.questions["pm"][1].answer == "yes, a dialog"

    r = s.record_answer("pm", "PQ-1", "  no, keep it  ", "ann", "2026-12-02T10:00:00")
    assert (r.answer, r.by, r.version, r.history) == ("no, keep it", "ann", 1, [])
    assert s.record_answer("pm", "PQ-1", "no, keep it", "bob", "later").version == 1  # same text: nothing changes
    r = s.record_answer("pm", "PQ-1", "yes, save it", "bob", "2026-12-02T11:00:00")
    assert (r.answer, r.by, r.version) == ("yes, save it", "bob", 2)
    assert [(h.answer, h.by) for h in r.history] == [("no, keep it", "ann")]

    assert s.answer_problem("pm", "PQ-9", "x") == "pm has no question PQ-9"
    assert s.answer_problem("pm", "PQ-1", "   ") == "the answer is empty"
    assert "longer than" in s.answer_problem("pm", "PQ-1", "x" * 5000)
    assert "asks no questions" in s.answer_problem("feedback.r1", "PQ-1", "x")
    with pytest.raises(ValueError, match="no question"):
        s.record_answer("pm", "PQ-9", "x", "ann", "t")


def test_the_sheet_has_recorded_answers_then_the_documents_answers_in_question_order():
    s = at_gate()
    s.record_answer("pm", "PQ-1", "yes", "ann", "t1")
    assert s.answer_sheet("pm") == [
        {"id": "PQ-1", "question": "Save lead time?", "answer": "yes", "by": "ann", "at": "t1"},
        {"id": "PQ-2", "question": "Warn the user?", "answer": "yes, a dialog", "by": None, "at": None},
    ]


def test_events_carry_the_questions_and_each_answer_version():
    s = at_gate()
    s.record_answer("pm", "PQ-1", "no", "ann", "t1")
    s.record_answer("pm", "PQ-1", "yes", "bob", "t2")
    evs = derive_events(s, detail=True)
    (gate,) = [e for e in evs if e.kind == "approval"]
    assert gate.data["actions"][0] == "answer" and "changes" in gate.data["actions"]
    assert [q["id"] for q in gate.data["questions"]] == ["PQ-1", "PQ-2"]
    answered = [e for e in evs if e.kind == "answered"]
    assert [e.key for e in answered] == ["answer:pm:PQ-1:2"]  # version 1 was published when it was saved
    assert answered[0].data == {"question": "PQ-1", "text": "yes", "by": "bob", "at": "t2", "version": 2}


def test_sending_the_answers_back_reruns_the_loop_and_asks_again():
    s = at_gate()
    s.record_answer("pm", "PQ-1", "yes", "ann", "t1")
    assert s.request_changes("pm", "ann", "Apply the answers to PQ-1", "t2") == 2
    assert s.instances["pm"].status == "pending"
    assert started(s.plan()) == ["apply.r2"]  # round 2: the answers are applied first
    finish(s, "apply.r2")
    assert started(s.plan()) == ["feedback.r2"]
    finish(s, "feedback.r2", pm_questions=1, questions=[{"id": "PQ-1", "text": "Save lead time? (reworded)", "answer": "yes"}])
    assert started(s.plan()) == ["pm"]
    s.open_questions("pm")
    s.instances["pm"].status = "waiting_approval"
    assert [q.text for q in s.questions["pm"]] == ["Save lead time? (reworded)"]
    assert s.answers["pm"]["PQ-1"].answer == "yes"  # kept across the visits
    assert [e.key for e in derive_events(s) if e.kind == "approval"] == ["approve:pm:1"]


def test_no_questions_or_a_replay_skips_the_gate():
    s = RunState.create("r1", FLOW, {})
    started(s.plan())
    finish(s, "feedback.r1", pm_questions=0, questions=[])
    s.plan()
    assert s.approvals_required("pm") == 0
    s = RunState.create("r1", FLOW, {"replay": "MD-1"})
    started(s.plan())
    finish(s, "feedback.r1", pm_questions=2, questions=QUESTIONS)
    s.plan()
    assert s.approvals_required("pm") == 0


def fold_events(*items):
    return [LoggedEvent(seq=n, run_id="r1", key=f"k{n}", kind=k, step=st, at=0.0, data=d)
            for n, (k, st, d) in enumerate(items, 1)]


def test_the_console_keeps_the_latest_answer_and_reopens_after_a_send_back():
    f = load_flow(FLOW)
    gate = ("approval", "pm", {"needed": 1, "missing": "", "questions": QUESTIONS, "actions": ["answer", "approve"]})
    v = runview.fold(f, fold_events(
        gate,
        ("answered", "pm", {"question": "PQ-1", "text": "yes", "by": "bob", "at": "t2", "version": 2}),
        ("answered", "pm", {"question": "PQ-1", "text": "no", "by": "ann", "at": "t1", "version": 1}),
    ), "RUNNING")
    pm = v["tree"][-1]["instances"][0]
    assert pm["status"] == "waiting_approval" and len(pm["questions"]) == 2
    assert pm["answers"] == {"PQ-1": {"text": "yes", "by": "bob", "at": "t2", "version": 2}}
    assert v["waiting"][0]["questions"] == 2

    v = runview.fold(f, fold_events(gate, ("changes_requested", "pm", {"by": "ann", "text": "Apply", "at": "t3"})), "RUNNING")
    assert v["tree"][-1]["instances"][0]["status"] == "pending" and v["waiting"] == []
