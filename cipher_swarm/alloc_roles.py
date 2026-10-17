"""Allocation and risk agents, in the same swarm and task store as the market research.

Graph (added by `plan` when allocation is on), after the market brief:

  synth -> allocate:<method>                     deterministic sizing proposal (no LLM)
        -> riskres:<method>:<topic>:a1 -> riskver:..:a1 -> riskres:..:a2 -> riskver:..:a2
                                                 LLM risk analyst, method-scoped tools, verified
        -> alloc_report                          research-only report from verified risk cells

The same rules as market research apply: the model's numbers never flow downstream, only its
verdict that a claim matched an independent recomputation.
"""
from __future__ import annotations

import json
import math
from typing import Any

from . import allocation as al
from .agent import AgentError, run_agent
from .guards import LoopGuard
from .rules import ALLOC_METHODS, RISK_LABELERS, RISK_TOPIC_METRICS, RISK_TOPIC_TOOL, RISK_TOPICS, rules_text
from .snapshot import Snapshot
from .tools import ToolError

TOOL_TOPIC = {v: k for k, v in RISK_TOPIC_TOOL.items()}


def akey(m: str) -> str:
    return f"allocate:{m}"


def rrkey(m: str, t: str, stage: int) -> str:
    return f"riskres:{m}:{t}:a{stage}"


def rvkey(m: str, t: str, stage: int) -> str:
    return f"riskver:{m}:{t}:a{stage}"


def plan_children(stability_keys=()) -> list[dict]:
    kids, deps_report = [], ["synth"]
    for m in ALLOC_METHODS:
        kids.append({"idem_key": akey(m), "role": "allocate", "payload": {"method": m},
                     "deps": ["synth", *stability_keys], "dep_policy": "all_terminal" if stability_keys else "all_done",
                     "priority": 3})
        deps_report.append(akey(m))
        for t in RISK_TOPICS:
            p = {"method": m, "topic": t}
            kids += [
                {"idem_key": rrkey(m, t, 1), "role": "riskres", "payload": {**p, "stage": 1}, "deps": [akey(m)], "priority": 3},
                {"idem_key": rvkey(m, t, 1), "role": "riskver", "payload": {**p, "stage": 1},
                 "deps": [rrkey(m, t, 1), akey(m)], "priority": 4},
                {"idem_key": rrkey(m, t, 2), "role": "riskres", "payload": {**p, "stage": 2},
                 "deps": [rvkey(m, t, 1), akey(m)], "dep_policy": "all_terminal", "priority": 3},
                {"idem_key": rvkey(m, t, 2), "role": "riskver", "payload": {**p, "stage": 2},
                 "deps": [rrkey(m, t, 2), akey(m)], "priority": 4},
            ]
            deps_report += [rvkey(m, t, 1), rvkey(m, t, 2)]
    kids.append({"idem_key": "alloc_report", "role": "alloc_report", "payload": {}, "deps": deps_report,
                 "dep_policy": "all_terminal", "priority": 5})
    return kids


class RiskToolBox:
    """Same contract as ToolBox, scoped to one method's proposal. Read-only and deterministic."""

    def __init__(self, snap: Snapshot, proposals: dict, allowed: set):
        unknown = allowed - set(TOOL_TOPIC)
        if unknown:
            raise ValueError(f"unknown risk tools {unknown}")
        self.snap, self.proposals, self.allowed = snap, proposals, set(allowed)

    def source_id(self, name: str, method: str) -> str:
        return f"{name}:{method}@{self.snap.id}"

    def specs(self) -> list[dict]:
        return [{"type": "function", "function": {
            "name": n, "description": f"Risk metrics ({TOOL_TOPIC[n]}) for one allocation proposal.",
            "parameters": {"type": "object", "properties": {"method": {"type": "string", "enum": sorted(self.proposals)}},
                           "required": ["method"]}}} for n in sorted(self.allowed)]

    def call(self, name: str, args: dict) -> dict:
        if name not in self.allowed:
            raise ToolError(f"tool {name!r} is not permitted here")
        if not isinstance(args, dict) or set(args) != {"method"} or args["method"] not in self.proposals:
            raise ToolError("args must be exactly {'method': <a proposal this task may see>}")
        m = args["method"]
        return {"source_id": self.source_id(name, m), "data": al.RISK_FUNCS[TOOL_TOPIC[name]](self.proposals[m], self.snap)}


def _roles():
    from . import roles  # late import: roles registers these handlers
    return roles


def _proposal(claim, m: str):
    dep = claim.deps.get(akey(m))
    if not dep or dep["status"] != "done":
        raise _roles().TaskFailure(f"no proposal for {m}", retryable=False)
    return dep["result"]["proposal"]


# ---------------------------------------------------------------- handlers
def allocate(claim, ctx):
    r = _roles()
    synth = claim.deps["synth"]
    if synth["status"] != "done" or not synth["result"].get("brief"):
        raise r.TaskFailure("no verified brief to allocate from", retryable=False)
    from .stability import collect
    try:
        prop = al.propose(claim.payload["method"], synth["result"]["brief"], ctx.snap, stability=collect(claim.deps) or None)
    except al.AllocationError as e:
        raise r.TaskFailure(str(e), retryable=False)
    return r.Outcome({"proposal": prop})


SYSTEM_RISK = (
    "You are a read-only risk analyst inside an advisory research swarm. You size nothing and place nothing. "
    "Call the provided tool exactly once for the given allocation method, then answer with ONLY a JSON object: "
    '{{"findings":[{{"subject","topic","metric","value","label","evidence":[source_id],"claim"}}]}} '
    "with one finding per metric in {metrics}; subject is the method name. Copy values and source_id from the "
    "tool result; do not estimate. Label rules: {rules}"
)


def riskres(claim, ctx):
    r = _roles()
    m, t, stage = claim.payload["method"], claim.payload["topic"], claim.payload["stage"]
    if stage == 2:
        first = claim.deps[rvkey(m, t, 1)]
        if first["status"] == "done" and first["result"]["ok"]:
            return r.Outcome({"noop": True})
    box = RiskToolBox(ctx.snap, {m: _proposal(claim, m)}, {RISK_TOPIC_TOOL[t]})
    system = SYSTEM_RISK.format(metrics=list(RISK_TOPIC_METRICS[t]), rules=rules_text(t))
    user = json.dumps({"task": "risk", "subject": m, "topic": t, "args": {"method": m}, "snapshot_id": ctx.snap.id})
    try:
        text = run_agent(ctx.llm, box, system, user, loop_guard=LoopGuard(),
                         on_tool=lambda d: ctx.store.log(claim.run_id, "tool_call", claim.task_id, ctx.worker, d))
    except AgentError as e:
        raise r.TaskFailure(str(e), retryable=True)
    return r.Outcome({"findings": r.parse_findings(text), "calls": ctx.llm.calls, "tokens": ctx.llm.tokens})


def _num_ok(v: Any, ref: float) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            and math.isclose(v, ref, rel_tol=1e-3, abs_tol=1e-4))


def verify_risk_findings(findings: list, m: str, t: str, proposal: dict, snap: Snapshot) -> dict:
    truth = al.RISK_FUNCS[t](proposal, snap)
    label = RISK_LABELERS[t](truth)
    sid = f"{RISK_TOPIC_TOOL[t]}:{m}@{snap.id}"
    verified, refuted = set(), []
    for f in findings:
        reasons = []
        if f.get("subject") != m:
            reasons.append("subject_mismatch")
        if f.get("topic") != t:
            reasons.append("topic_mismatch")
        metric = f.get("metric")
        if metric not in RISK_TOPIC_METRICS[t]:
            reasons.append("unknown_metric")
        elif not _num_ok(f.get("value"), truth[metric]):
            reasons.append("value_mismatch")
        if f.get("evidence") != [sid]:
            reasons.append("evidence_mismatch")
        if f.get("label") != label:
            reasons.append("label_mismatch")
        if reasons:
            refuted.append({"metric": metric if isinstance(metric, str) else None, "reasons": reasons})
        elif metric in verified:
            refuted.append({"metric": metric, "reasons": ["duplicate_metric"]})
        else:
            verified.add(metric)
    missing = [x for x in RISK_TOPIC_METRICS[t] if x not in verified]
    ok = not refuted and not missing
    out = {"cell": f"{m}:{t}", "ok": ok, "refuted": refuted, "missing": [] if ok else missing}
    if ok:
        out["metrics"] = {x: truth[x] for x in RISK_TOPIC_METRICS[t]}
        out["label"] = label
    return out


def riskver(claim, ctx):
    r = _roles()
    m, t, stage = claim.payload["method"], claim.payload["topic"], claim.payload["stage"]
    dep = claim.deps[rrkey(m, t, stage)]["result"]
    if dep.get("noop"):
        return r.Outcome({"noop": True})
    return r.Outcome(verify_risk_findings(dep["findings"], m, t, _proposal(claim, m), ctx.snap))


def collect_risk(deps: dict) -> dict:
    risk: dict = {}
    for m in ALLOC_METHODS:
        for t in RISK_TOPICS:
            for stage in (1, 2):
                d = deps.get(rvkey(m, t, stage))
                if d and d["status"] == "done" and (d["result"] or {}).get("ok"):
                    risk.setdefault(m, {})[t] = {"metrics": d["result"]["metrics"], "label": d["result"]["label"]}
                    break
    return risk


def alloc_report(claim, ctx):
    r = _roles()
    synth = claim.deps["synth"]
    if synth["status"] != "done" or not synth["result"].get("brief"):
        raise r.TaskFailure("no brief", retryable=False)
    proposals = {m: claim.deps[akey(m)]["result"]["proposal"] for m in ALLOC_METHODS
                 if claim.deps.get(akey(m), {}).get("status") == "done"}
    doc = al.build_report(synth["result"]["brief"], ctx.universe, proposals, collect_risk(claim.deps))
    return r.Outcome({"report": doc})


HANDLERS = {"allocate": allocate, "riskres": riskres, "riskver": riskver, "alloc_report": alloc_report}


def reference_report(brief: dict, universe: dict, snap: Snapshot, stability=None) -> dict:
    """Ground truth: the report a perfect swarm would produce from this brief."""
    props = {m: al.propose(m, brief, snap, stability=stability) for m in ALLOC_METHODS}
    risk = {m: {t: {"metrics": (x := al.RISK_FUNCS[t](p, snap)), "label": RISK_LABELERS[t](x)} for t in RISK_TOPICS}
            for m, p in props.items()}
    return al.build_report(brief, universe, props, risk)
