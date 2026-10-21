"""Roles: plan -> research -> verify -> synth.

research is the only role that talks to a model. verify and synth are
deterministic: the verifier recomputes every claim from the snapshot, and the
synthesizer assembles the brief from *recomputed* values of verified cells only.
A model's number or label never flows downstream; only its verdict that a claim
matched does. That is what keeps an LLM swarm inside an advisory-only boundary.
"""
from __future__ import annotations

import json
import math
import threading
from dataclasses import dataclass, field
from typing import Any

from .agent import AgentError, run_agent
from .brief import build_brief
from .guards import LoopGuard
from .llm import GuardedLLM
from .rules import LABELERS, LABELS, TOPIC_METRICS, TOPIC_TOOL, TOPICS, rules_text
from .snapshot import Snapshot, trading_symbols
from .store import Claim, Store
from .tools import ToolBox, ToolError, compute_cell


class TaskFailure(Exception):
    def __init__(self, msg: str, retryable: bool = True):
        super().__init__(msg)
        self.retryable = retryable


@dataclass
class Outcome:
    result: dict
    children: list = field(default_factory=list)


@dataclass
class Ctx:
    store: Store
    claim: Claim
    worker: str
    llm: GuardedLLM
    snap: Snapshot
    universe: dict
    cancel: threading.Event
    ledger: object = None
    llm_pool: list = None


def cell_key(sym: str, topic: str) -> str:
    return f"{sym}:{topic}"


# ---------------------------------------------------------------- plan
def rkey(sym: str, topic: str, stage: int) -> str:
    return f"research:{cell_key(sym, topic)}:a{stage}"


def vkey(sym: str, topic: str, stage: int) -> str:
    return f"verify:{cell_key(sym, topic)}:a{stage}"


def plan(claim: Claim, ctx: Ctx) -> Outcome:
    """Per cell: research a1 -> verify a1 -> (escalation) research a2 -> verify a2.
    Stage 2 only does real work if stage 1 was refuted or lost; otherwise both stage-2 tasks no-op.
    The synthesizer depends on every verify task and runs when all are terminal."""
    symbols, topics = claim.payload["symbols"], claim.payload["topics"]
    trading = set(trading_symbols(ctx.universe))
    bad = [s for s in symbols if s not in trading]
    if bad:
        raise TaskFailure(f"symbols not in trading universe: {bad}", retryable=False)
    if not set(topics) <= set(TOPICS):
        raise TaskFailure(f"unknown topics: {sorted(set(topics) - set(TOPICS))}", retryable=False)
    children, vkeys = [], []
    extra = claim.payload.get("prompt_extra") or []
    for s in symbols:
        for t in topics:
            if t in ctx.snap.unavailable_topics:
                continue
            p = {"symbol": s, "topic": t, **({"prompt_extra": extra} if extra else {})}
            children += [
                {"idem_key": rkey(s, t, 1), "role": "research", "payload": {**p, "stage": 1}},
                {"idem_key": vkey(s, t, 1), "role": "verify", "payload": {**p, "stage": 1},
                 "deps": [rkey(s, t, 1)], "priority": 1},
                {"idem_key": rkey(s, t, 2), "role": "research", "payload": {**p, "stage": 2},
                 "deps": [vkey(s, t, 1)], "dep_policy": "all_terminal", "priority": 1},
                {"idem_key": vkey(s, t, 2), "role": "verify", "payload": {**p, "stage": 2},
                 "deps": [rkey(s, t, 2)], "priority": 1},
            ]
            vkeys += [vkey(s, t, 1), vkey(s, t, 2)]
    cells = [[s, t] for s in symbols for t in topics]
    children.append({"idem_key": "synth", "role": "synth", "payload": {"cells": cells}, "deps": vkeys,
                     "dep_policy": "all_terminal", "priority": 2})
    stab_keys = []
    if claim.payload.get("stability", False):
        from .stability import plan_children as stability_children
        stab = stability_children(symbols)
        children += stab
        stab_keys = [c["idem_key"] for c in stab]
    if claim.payload.get("allocate", True):
        from .alloc_roles import plan_children
        children += plan_children(stab_keys)
    if claim.payload.get("forecast", False):
        from .forecast_roles import plan_children as forecast_children
        children += forecast_children(symbols, claim.payload.get("qtypes"))
    if claim.payload.get("sceptic", False):
        children.append({"idem_key": "sceptic", "role": "sceptic", "payload": {"symbols": symbols}, "deps": ["synth"],
                         "dep_policy": "all_terminal", "priority": 3})
    if claim.payload.get("ledger", False):
        from .defense import plan_children as defense_children
        children += defense_children(claim.payload.get("allocate", True), claim.payload.get("forecast", False), stab_keys,
                                     sceptic=claim.payload.get("sceptic", False), hcs10=claim.payload.get("hcs10", False))
    return Outcome({"cells": len(cells)}, children)


# ---------------------------------------------------------------- research
SYSTEM_RESEARCH = (
    "You are a read-only market analyst inside an advisory research swarm. You have no authority over "
    "orders. Call the provided tool exactly once for the given symbol, then answer with ONLY a JSON object: "
    '{{"findings":[{{"symbol","topic","metric","value","label","evidence":[source_id],"claim"}}]}} '
    "with one finding per metric in {metrics}. Copy values and source_id from the tool result; do not "
    "estimate. Every finding carries the same label: the single label for the whole cell, even though each "
    "finding is a different metric. Use only the listed metrics. Label rules: {rules}"
)


def parse_findings(text: str) -> list:
    try:
        obj = json.loads(text)
        findings = obj["findings"]
        if not isinstance(findings, list) or not findings or not all(isinstance(f, dict) for f in findings):
            raise ValueError("findings must be a non-empty list of objects")
        return findings
    except (ValueError, KeyError, TypeError) as e:
        raise TaskFailure(f"malformed model output: {e}", retryable=True)


def research(claim: Claim, ctx: Ctx) -> Outcome:
    symbol, topic = claim.payload["symbol"], claim.payload["topic"]
    if claim.payload["stage"] == 2:
        first = claim.deps[vkey(symbol, topic, 1)]
        if first["status"] == "done" and first["result"]["ok"]:
            return Outcome({"noop": True})  # stage 1 was verified: no second opinion needed
    box = ToolBox(ctx.snap, trading_symbols(ctx.universe), {TOPIC_TOOL[topic]})  # least privilege: one tool
    system = SYSTEM_RESEARCH.format(metrics=list(TOPIC_METRICS[topic]), rules=rules_text(topic))
    extra = claim.payload.get("prompt_extra") or []
    if extra:  # instructions found by prompt evolution (evolve.py); recorded in the payload, so replay sees them
        system += " Additional instructions: " + " ".join(extra)
    user = json.dumps({"task": "research", "symbol": symbol, "topic": topic, "snapshot_id": ctx.snap.id})
    tool_errors: list = []

    def on_tool(d):
        ctx.store.log(claim.run_id, "tool_call", claim.task_id, ctx.worker, d)
        if d["source_id"] is None:
            tool_errors.append(d)

    try:
        text = run_agent(ctx.llm, box, system, user, loop_guard=LoopGuard(), on_tool=on_tool)
    except AgentError as e:
        raise TaskFailure(str(e), retryable=True)
    try:
        findings = parse_findings(text)
    except TaskFailure as e:
        if tool_errors:  # tools are deterministic over a frozen snapshot: a retry hits the same error
            raise TaskFailure(f"tool error, no data: {e}", retryable=False)
        raise
    return Outcome({"findings": findings, "calls": ctx.llm.calls, "tokens": ctx.llm.tokens})


# ---------------------------------------------------------------- verify
def _num_ok(v: Any, ref: float) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            and math.isclose(v, ref, rel_tol=1e-3, abs_tol=1e-4))


def verify_findings(findings: list, symbol: str, topic: str, snap: Snapshot, universe: dict) -> dict:
    trading = trading_symbols(universe)
    try:
        truth = compute_cell(snap, trading, topic, symbol)
    except ToolError as e:
        raise TaskFailure(f"cannot recompute {cell_key(symbol, topic)}: {e}", retryable=False)
    label = LABELERS[topic](truth)
    sid = ToolBox(snap, trading, {TOPIC_TOOL[topic]}).source_id(TOPIC_TOOL[topic], symbol)
    verified: set = set()
    refuted: list = []
    for f in findings:
        reasons = []
        if f.get("symbol") != symbol:
            reasons.append("symbol_mismatch")
        if f.get("symbol") not in trading:
            reasons.append("symbol_not_in_trading_universe")
        if f.get("topic") != topic:
            reasons.append("topic_mismatch")
        metric = f.get("metric")
        if metric not in TOPIC_METRICS[topic]:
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
    missing = [m for m in TOPIC_METRICS[topic] if m not in verified]
    ok = not refuted and not missing
    out = {"cell": cell_key(symbol, topic), "ok": ok, "refuted": refuted, "missing": [] if ok else missing}
    if ok:  # recomputed values, never the model's
        out["metrics"] = {m: truth[m] for m in TOPIC_METRICS[topic]}
        out["label"] = label
    return out


def verify(claim: Claim, ctx: Ctx) -> Outcome:
    symbol, topic, stage = claim.payload["symbol"], claim.payload["topic"], claim.payload["stage"]
    dep = claim.deps[rkey(symbol, topic, stage)]["result"]
    if dep.get("noop"):
        return Outcome({"noop": True})
    return Outcome(verify_findings(dep["findings"], symbol, topic, ctx.snap, ctx.universe))


# ---------------------------------------------------------------- synth
def synth(claim: Claim, ctx: Ctx) -> Outcome:
    expected = [tuple(c) for c in claim.payload["cells"]]
    cells: dict = {}
    refuted: dict = {}
    escalated = 0
    for s, t in expected:
        if t in ctx.snap.unavailable_topics:
            continue
        v1, v2 = claim.deps.get(vkey(s, t, 1)), claim.deps.get(vkey(s, t, 2))
        r1 = v1["result"] if v1 and v1["status"] == "done" else None
        r2 = v2["result"] if v2 and v2["status"] == "done" and not (v2["result"] or {}).get("noop") else None
        if not (r1 and r1["ok"]):
            escalated += 1  # stage 1 was refuted or lost, so stage 2 was needed
        for r in (r1, r2):
            if r and r["ok"]:
                cells[(s, t)] = {"metrics": r["metrics"], "label": r["label"]}
                break
        else:
            reasons = [x for r in (r1, r2) if r for x in (r["refuted"] or [{"metric": None, "reasons": ["missing:" + ",".join(r["missing"])]}])]
            refuted[cell_key(s, t)] = reasons or [{"metric": None, "reasons": ["research_lost"]}]
    brief = build_brief(ctx.snap.id, ctx.snap.as_of, ctx.universe, cells, expected,
                        venue=ctx.snap.meta.get("venue"), unavailable=ctx.snap.unavailable_topics)
    return Outcome({"brief": brief, "refuted": refuted, "escalated_cells": escalated})


HANDLERS = {"plan": plan, "research": research, "verify": verify, "synth": synth}
from .alloc_roles import HANDLERS as _ALLOC_HANDLERS  # noqa: E402  (allocation agents, same swarm)
HANDLERS.update(_ALLOC_HANDLERS)
from .defense import HANDLERS as _DEFENSE_HANDLERS  # noqa: E402  (ledger anchoring, challenge and defense)
HANDLERS.update(_DEFENSE_HANDLERS)
from .forecast_roles import HANDLERS as _FORECAST_HANDLERS  # noqa: E402  (scored forecasts)
HANDLERS.update(_FORECAST_HANDLERS)
from .stability import HANDLERS as _STABILITY_HANDLERS  # noqa: E402  (label stability by resampling)
HANDLERS.update(_STABILITY_HANDLERS)
from .sceptic import HANDLERS as _SCEPTIC_HANDLERS  # noqa: E402  (overfitting checks)
HANDLERS.update(_SCEPTIC_HANDLERS)
from .hcs10 import HANDLERS as _HCS10_HANDLERS  # noqa: E402  (agent conversations on the ledger)
HANDLERS.update(_HCS10_HANDLERS)
LEDGER_WRITE_ROLES = ("anchor", "hcs10")  # only the anchor worker, which holds the ledger key, may claim these
# Ordinary workers never claim `anchor`: only the dedicated anchor worker holds ledger write access.
WORKER_ROLES = [r for r in HANDLERS if r not in LEDGER_WRITE_ROLES]  # noqa: E305


def handle(claim: Claim, ctx: Ctx) -> Outcome:
    if claim.role not in HANDLERS:
        raise TaskFailure(f"no handler for role {claim.role!r}", retryable=False)
    return HANDLERS[claim.role](claim, ctx)


def reference_brief(snap: Snapshot, universe: dict, symbols: list, topics: list) -> dict:
    """Ground truth: the brief a perfect, fault-free swarm would produce. No swarm involved."""
    trading = trading_symbols(universe)
    cells = {}
    for s in symbols:
        for t in topics:
            try:
                truth = compute_cell(snap, trading, t, s)
            except ToolError:
                continue  # no data for this cell (e.g. not listed on a venue): it is missing, not wrong
            cells[(s, t)] = {"metrics": {m: truth[m] for m in TOPIC_METRICS[t]}, "label": LABELERS[t](truth)}
    return build_brief(snap.id, snap.as_of, universe, cells, [(s, t) for s in symbols for t in topics],
                       venue=snap.meta.get("venue"), unavailable=snap.unavailable_topics)
