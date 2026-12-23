"""Flow chaining: when a run ends, the runs its flow's `then:` names start, unless a chain limit stops them.

    then:
      - flow: test-case-verify
        inputs: {ticket: "{{inputs.ticket}}", plan_run: "{{run.id}}"}
        when: "run.status == 'succeeded'"      # the default

The worker starts each follow-up at the end of the run (engines/temporal/chain.py). This module decides
what to start (follow_ups) and whether a chain limit forbids it (check); both are pure.

There is no static cycle detection, on purpose: development -> test -> fix -> retest is a cycle in the
flow graph. What stops a runaway chain are the limits below, checked at run time before each start against
the follow-ups already started or reserved (storage/chain.py):

    max_depth       a follow-up's depth in its chain (the run a person started is depth 0)
    max_repeats     runs of the same (flow, ticket) within one chain, the first run included
    per_ticket_day  follow-ups started for one ticket in 24 hours, across chains

A follow-up that is not started is recorded (RunState.follow_ups) and published as chain_blocked.

Docs: https://leweii.github.io/myorch/#08-flow-syntax--follow-up-runs-then
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import BaseModel, Field

from myorch.core.expr import evaluate
from myorch.core.flow import render_template
from myorch.core.inputs import jira_keys, specs, ticket_keys
from myorch.core.run import FollowUp, Mandate, RunState

DEFAULT_WHEN = "run.status == 'succeeded'"
DAY = 86400  # seconds: the window of per_ticket_day


class ChainLimits(BaseModel, frozen=True):
    """The defaults allow test -> fix -> retest twice over on one ticket, and stop a chain that keeps going.
    The worker reads overrides from its environment (ENV); not from the project pack, which the platform's
    own flows may edit (project-apply): a flow must not be able to raise the limit that stops it."""

    max_depth: int = Field(default=5, ge=0)
    max_repeats: int = Field(default=2, ge=1)
    per_ticket_day: int = Field(default=6, ge=1)


ENV = {"max_depth": "MYORCH_CHAIN_MAX_DEPTH", "max_repeats": "MYORCH_CHAIN_MAX_REPEATS",
       "per_ticket_day": "MYORCH_CHAIN_PER_TICKET_DAY"}


def limits_from(env: Mapping[str, str]) -> ChainLimits:
    """The limits with the overrides set in `env` (empty: the default). A value that is not a whole number
    in range raises ValueError (the worker checks at start, so a typo does not go unnoticed)."""
    values: dict[str, int] = {}
    for field, name in ENV.items():
        raw = (env.get(name) or "").strip()
        if raw:
            try:
                values[field] = int(raw)
            except ValueError:
                raise ValueError(f"{name}={raw!r}: expected a whole number") from None
    try:
        return ChainLimits(**values)
    except ValueError as e:
        raise ValueError(f"chain limits from {', '.join(ENV.values())}: {e}") from None


class FollowUpRequest(BaseModel):
    """One follow-up to start, with what the worker needs to check the limits and start it."""

    index: int  # its place in `then:`
    resume: int  # RunState.resumes when the parent ended
    run_id: str  # the follow-up's id, derived from the parent's (child_run_id): a retried start finds it
    flow: str
    inputs: dict[str, str]
    project: str | None = None
    parent_run: str
    parent_flow: str
    parent_ticket: str = ""
    chain_id: str
    depth: int  # the follow-up's
    initiator: str
    initiator_aliases: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)  # the parent's: the follow-up inherits them


def chain_of(mandate: Mandate | None, run_id: str) -> str:
    """The chain a run belongs to: the id of the chain's first run (a run started by a person: its own)."""
    return (mandate.chain_id if mandate is not None else "") or run_id


def child_run_id(flow: str, parent_run: str, resume: int, index: int) -> str:
    """<flow>-<8 hex>, like every run id, but fixed by the parent and the `then:` entry."""
    return f"{flow}-{hashlib.sha256(f'{parent_run}:{resume}:{index}'.encode()).hexdigest()[:8]}"


def run_ticket(declared: dict[str, Any], inputs: Mapping[str, Any], labels: Iterable[str]) -> str:
    """The ticket the per-ticket limits count a run as: its first filled `type: ticket` input (with the
    prefix, as its label: 18700 -> MD-18700), else its first label that is a Jira key, else ""."""
    for name, s in specs(declared).items():
        if s.get("type") == "ticket" and (value := str(inputs.get(name) or "").strip()):
            return ticket_keys(value, str(s.get("prefix") or ""))[0]
    return next((str(x) for x in labels if jira_keys(str(x)) == [str(x)]), "")


def follow_ups(state: RunState) -> list[FollowUpRequest | FollowUp]:
    """The flow's `then:` entries now that the run has ended: a request to start each one whose `when` holds,
    or a FollowUp already blocked when its inputs do not render. Nothing for a cancelled run.
    Expressions and templates see the run's values (RunState.context) plus run.status."""
    if state.status not in ("succeeded", "failed") or not state.flow.then:
        return []
    ctx = state.context()
    ctx["run"] = {**ctx["run"], "status": state.status}
    m = state.mandate
    chain, depth = chain_of(m, state.run_id), (m.depth if m is not None else 0) + 1
    labels = list(m.labels) if m is not None else []
    out: list[FollowUpRequest | FollowUp] = []
    for n, then in enumerate(state.flow.then):
        if not evaluate(then.when or DEFAULT_WHEN, ctx):
            continue
        base = {"index": n, "resume": state.resumes, "flow": then.flow, "depth": depth, "chain_id": chain}
        try:
            inputs = {k: render_template(v, ctx) for k, v in then.inputs.items()}
        except ValueError as e:
            out.append(FollowUp(**base, status="blocked", reason=f"its inputs do not render: {e}"))
            continue
        out.append(FollowUpRequest(
            **base, run_id=child_run_id(then.flow, state.run_id, state.resumes, n), inputs=inputs,
            project=(state.project or {}).get("name"), parent_run=state.run_id, parent_flow=state.flow.flow,
            parent_ticket=run_ticket(state.flow.inputs, state.inputs, labels),
            initiator=m.initiator if m is not None else "unknown",
            initiator_aliases=list(m.initiator_aliases) if m is not None else [], labels=labels))
    return out


def check(limits: ChainLimits, req: FollowUpRequest, ticket: str,
          started: Iterable[tuple[str, float, Mapping[str, Any]]], now: float) -> tuple[str, list[str]]:
    """Why the follow-up must not start ("" when it may), and the runs of its chain so far, oldest first.
    `ticket`: the follow-up's (run_ticket). `started`: relevant starts and reservations (at now):
    (the parent run, when, data with chain_id, next_run, flow, ticket, parent_flow, parent_ticket)."""
    started = list(started)
    runs: dict[str, tuple[str, str]] = {}  # every run of this chain -> (flow, ticket)
    for parent, _, d in started:
        if d.get("chain_id") == req.chain_id:
            runs.setdefault(parent, ("", ""))
            if not runs[parent][0] and d.get("parent_flow") and d.get("parent_ticket") is not None:
                runs[parent] = (str(d["parent_flow"]), str(d["parent_ticket"]))
            # A child's own frozen identity outranks a reference from a later hop, in either import order.
            runs[str(d.get("next_run") or "")] = (str(d.get("flow") or ""), str(d.get("ticket") or ""))
    runs.setdefault(req.parent_run, (req.parent_flow, req.parent_ticket))  # the first hop: the parent is the chain
    chain = list(runs)
    if req.chain_id not in runs or any(not flow for flow, _ in runs.values()):
        return "incomplete chain history: cannot verify the root or an ancestor", chain
    if req.depth > limits.max_depth:
        return (f"the follow-up would be run {req.depth + 1} of its chain (depth {req.depth}); "
                f"the limit is depth {limits.max_depth} ({ENV['max_depth']})"), chain
    same = sum(1 for v in runs.values() if v == (req.flow, ticket))
    if same >= limits.max_repeats:
        return (f"{req.flow} already ran {same} time(s) on {ticket or 'no ticket'} in this chain; "
                f"the limit is {limits.max_repeats} ({ENV['max_repeats']})"), chain
    if ticket:
        recent = sum(1 for _, at, d in started if d.get("ticket") == ticket and at > now - DAY)
        if recent >= limits.per_ticket_day:
            return (f"{recent} follow-up run(s) were started for {ticket} in the last 24 hours; "
                    f"the limit is {limits.per_ticket_day} ({ENV['per_ticket_day']})"), chain
    return "", chain
