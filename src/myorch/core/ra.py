"""CK1 decisions. The pack validates the code; a decision never changes its verdict."""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

if TYPE_CHECKING:
    from myorch.core.run import RunState


FLOW = "ck1-ra-verify"
GATE = "ra-release"
Text = Annotated[str, StringConstraints(pattern=r"\S")]
Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]


class Criterion(BaseModel):
    id: str = Field(pattern=r"^AC-[1-9]\d*$")
    source: Text
    expected: Text


class Fact(BaseModel):
    file: Text
    line: int = Field(strict=True, gt=0)
    fact: Text


class Review(BaseModel):
    verdict: Literal["PASS", "RETURN", "BLOCKED"]
    scope: list[Text]
    excluded: list[Text]
    acceptance: list[Criterion]
    technical: list[Fact]
    questions: list[Text]
    gaps: list[Text]


class Conclusion(BaseModel):
    run: Text
    ticket: str = Field(pattern=r"^[A-Z][A-Z0-9_]*-\d+$")
    requirement: Digest
    preBase: str = Field(pattern=r"^[a-f0-9]{40}$")
    review: Review


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    run: str
    ticket: str
    requirement: Digest
    version: Digest
    round: int
    resume: int
    revision: int


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    binding: Binding
    action: Literal["answer", "approve", "reject"]
    question: str = ""
    text: str = ""
    by: Text


class SavedAnswer(BaseModel, frozen=True):
    question_id: str
    question: str
    answer: str
    by: str
    at: str
    version: int


class Decision(BaseModel):
    model_config = ConfigDict(frozen=True)
    binding: Binding
    kind: Literal["auto", "recheck", "approved", "rejected"]
    by: str
    at: str
    answers: tuple[SavedAnswer, ...]


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(data.encode()).hexdigest()


def assess(state: RunState, iid: str) -> None:
    from myorch.core.run import QUESTION_CHARS, QUESTIONS_MAX

    inst = state.instances[iid]
    if not inst.manifest or inst.manifest.status != "ok":
        raise ValueError("Missing RA evidence")
    out = inst.manifest.outputs
    raw = out.get("value")
    value = Conclusion.model_validate(raw)
    review = value.review
    if digest(raw) != out.get("version") or value.run != state.run_id:
        raise ValueError("Wrong run or changed RA evidence")
    steps = state.context()["steps"]
    # The pack publishes an 11-character pre_base in the snapshot manifest, a full SHA in the conclusion.
    if (value.ticket != steps["requirement"]["outputs"].get("key")
            or str(state.inputs["ticket"]) not in (value.ticket, value.ticket.split("-")[-1])
            or value.preBase[:11] != steps["snapshot"]["outputs"].get("pre_base")):
        raise ValueError("Wrong ticket or code snapshot")
    if value.requirement != steps["requirement"]["outputs"].get("requirement"):
        raise ValueError("Requirement changed: repeat CK1")
    expected = "RETURN" if review.questions else "BLOCKED" if review.gaps else "PASS"
    ids = [ac.id for ac in review.acceptance]
    if review.verdict != expected or len(set(ids)) != len(ids) or (
            expected == "PASS" and not (review.scope and ids and review.technical)):
        raise ValueError("Conflicting verdict or missing RA evidence")
    questions = []
    for kind, texts in (("Q", review.questions), ("G", review.gaps)):
        for text in texts:
            qid = kind + "-" + digest(text.strip())[7:19]
            questions.append({"id": qid, "text": text, "blocking": True})
    if (len(questions) > QUESTIONS_MAX or any(len(q["text"]) > QUESTION_CHARS for q in questions)
            or len({q["id"] for q in questions}) != len(questions)):
        raise ValueError("Duplicate or oversized RA questions")
    out.update(questions=questions, auto=inst.round == 1 and expected == "PASS")


def binding(state: RunState) -> Binding:
    rnd = state.loops["ra-review"].round
    inst = state.instances[f"assess.r{rnd}"]
    if inst.status != "succeeded" or not inst.manifest:
        raise ValueError("No validated RA conclusion")
    out = inst.manifest.outputs
    value = out["value"]
    return Binding(run=state.run_id, ticket=value["ticket"], requirement=value["requirement"],
                   version=out["version"], round=rnd, resume=state.resumes,
                   revision=sum(a.version for a in state.answers.get(GATE, {}).values()))


def lock(state: RunState, kind: Literal["auto", "approved", "recheck", "rejected"], by: str, at: str) -> Decision:
    decision = Decision(binding=binding(state), kind=kind, by=by, at=at,
                        answers=tuple(SavedAnswer.model_validate(a, from_attributes=True)
                                      for a in state.answers.get(GATE, {}).values()))
    state.ra_decisions.append(decision)
    return decision


def apply(state: RunState, cmd: Command, at: str) -> None:
    gate = state.instances.get(GATE)
    if (state.flow.flow != FLOW or not gate or state.status != "running" or gate.status != "waiting_approval"
            or not state.may_decide(cmd.by) or cmd.binding != binding(state)
            or (state.ra_decisions and state.ra_decisions[-1].binding == cmd.binding)):
        raise ValueError("Stale or unauthorized RA decision. Reload the run.")
    if cmd.action == "answer":
        state.record_answer(GATE, cmd.question, cmd.text, cmd.by, at)
    elif cmd.action == "reject":
        lock(state, "rejected", cmd.by, at)
    else:
        questions = state.questions[GATE]
        if any(q.id not in state.answers.get(GATE, {}) for q in questions):
            raise ValueError("Save every required answer before approving")
        lock(state, "recheck" if questions else "approved", cmd.by, at)
    state.ra_receipts.append(digest(cmd.model_dump()))


def check_final(state: RunState) -> None:
    final = state.instances["conclusion"].manifest
    if not state.ra_decisions or not final or final.status != "ok":
        raise ValueError("Missing CK1 release")
    decision = state.ra_decisions[-1]
    bound = decision.binding
    # A retry of the final script keeps a completed gate, but cannot change its approved content.
    current = binding(state).model_copy(update={"resume": bound.resume})
    assessed = state.instances[f"assess.r{current.round}"].manifest
    refresh = state.instances["refresh"].manifest
    if (decision.kind not in ("approved", "auto") or bound != current
            or not assessed or assessed.outputs["value"]["review"]["verdict"] != "PASS"
            or digest(assessed.outputs["value"]) != bound.version
            or not refresh or refresh.status != "ok" or refresh.outputs.get("requirement") != bound.requirement
            or final.outputs.get("version") != bound.version or final.outputs.get("requirement") != bound.requirement
            or final.outputs.get("proceed") is not True or final.outputs.get("verdict") != "PASS"):
        raise ValueError("Missing or stale CK1 release")


def released(state: RunState, project: str, ticket: str, version: str) -> bool:
    if (state.flow.flow != FLOW or state.status != "succeeded" or not state.ra_decisions
            or (state.project or {}).get("name", "") != project):
        return False
    try:
        check_final(state)
    except ValueError:
        return False
    bound = state.ra_decisions[-1].binding
    return (bound.ticket == ticket and bound.version == version
            and state.instances[GATE].status == "succeeded" and state.instances["conclusion"].status == "succeeded")


def detail(state: RunState) -> dict:
    if GATE not in state.instances:
        return {"phase": "legacy"}
    rnd = state.loops["ra-review"].round
    assessment = state.instances.get(f"assess.r{rnd}")
    if not assessment or assessment.status != "succeeded" or not assessment.manifest:
        return {"phase": "checking" if state.status == "running" else "invalid"}
    bound = binding(state)
    decision = state.ra_decisions[-1] if state.ra_decisions else None
    gate = state.instances[GATE]
    questions = assessment.manifest.outputs["questions"]
    answers = {k: {"text": a.answer, "by": a.by, "at": a.at, "version": a.version}
               for k, a in state.answers.get(GATE, {}).items()}
    if decision and decision.kind == "rejected":
        phase = "rejected"
    elif released(state, (state.project or {}).get("name", ""), bound.ticket, bound.version):
        phase = "released"
    elif state.status != "running":
        phase = "invalid"
    elif gate.status != "waiting_approval" or (decision and decision.binding == bound):
        phase = "checking"
    else:
        phase = "questions" if any(q["id"] not in answers for q in questions) else "approval"
    return {"step": GATE, "binding": bound.model_dump(), "phase": phase, "questions": questions,
            "answers": answers, "value": assessment.manifest.outputs["value"],
            "decisions": [d.model_dump(mode="json") for d in state.ra_decisions]}
