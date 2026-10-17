"""Challenge and defense: agents must defend the research the money depends on, citing ledger-anchored steps.

Graph (when a ledger is on), after the allocation report:

  anchor:research    (anchor worker only) commits every step so far to the ledger
  defense_plan       picks the cells the allocation actually relies on
  per cell:
    challenge        LLM challenger picks one parameter change from an allowlist and says why
    defend           LLM defender (the researcher's side) cites its anchored steps and runs the
                     same sensitivity check, then defends or concedes
    judge            plain code: every citation must resolve to an anchored step of the task that
                     produced the cell; every sensitivity claim and the challenge are recomputed
  defense_report     research-only summary
  anchor:final       commits the rest, plus digests of brief, allocation and defense reports

Verdicts:
  upheld    citations verified, label survives the challenge, defender defended
  conceded  citations verified, label survives, but the defender conceded (under-claim, harmless)
  fragile   citations verified, but the label flips under the challenge
            (overclaim=true if the defender still argued it holds)
  unproven  citations missing, invalid or not on the ledger, or a sensitivity claim was false
Only `fragile` and `unproven` change how much the research should be trusted; nothing here
changes a number in the brief.
"""
from __future__ import annotations

import json
import math
from typing import Optional

from . import ledger as L
from .agent import AgentError, run_agent
from .guards import LoopGuard
from .rules import LABELERS, PERTURBATIONS, TOPIC_METRICS
from .snapshot import trading_symbols
from .tools import ToolError, compute_cell_params

A_TOPICS = ("carry", "liq", "oi_check")
B_TOPICS = ("trend", "regime", "volfc", "oi_check")
MAX_CELLS = 16


def _r():
    from . import roles
    return roles


def ck(cell: str, what: str) -> str:
    return f"{what}:{cell}"


def plan_children(allocate: bool, forecast: bool = False, stability_keys=(), sceptic: bool = False,
                  hcs10: bool = False) -> list:
    deps = ["synth"] + (["alloc_report"] if allocate else [])
    return [
        {"idem_key": "anchor:research", "role": "anchor", "payload": {"kind": "research"}, "deps": deps,
         "dep_policy": "all_terminal", "priority": 6},
        {"idem_key": "defense_plan", "role": "defense_plan", "payload": {"forecast": forecast, "sceptic": sceptic,
                                                                           "hcs10": hcs10},
         "deps": deps + ["anchor:research", *stability_keys],
         "dep_policy": "all_terminal", "priority": 6},
    ]


# ---------------------------------------------------------------- selection
def rank_cells(brief: dict, report, stability: Optional[dict] = None, budget: Optional[int] = None) -> list[dict]:
    """Candidate cells (those the funded coins' eligibility relied on), each with a priority:
    money at stake x (closeness to a label threshold + instability). The top `budget` get challenged:
    spend the defense round where a label is most likely to be wrong and matters most."""
    from .rules import DEFENSE, LABEL_MARGIN
    if not report:
        return []
    budget = budget if budget is not None else DEFENSE["budget"]
    funded, weight = {}, {}
    for p in report["proposals"].values():
        for sym, w in p["weights"].items():
            funded[sym] = w["sleeve"]
            weight[sym] = max(weight.get(sym, 0.0), w["weight"])
    rows = []
    for sym in sorted(funded):
        for t in (A_TOPICS if funded[sym] == "A" else B_TOPICS):
            cell = brief["symbols"].get(sym, {}).get(t)
            if not cell:
                continue
            margin = round(LABEL_MARGIN[t](cell["metrics"]), 4)
            stab = ((stability or {}).get(sym, {}).get(t) or {}).get("stability")
            risk = math.exp(-margin) + (1 - stab if stab is not None else 0.0)
            rows.append({"cell": f"{sym}:{t}", "weight": weight[sym], "margin": margin, "stability": stab,
                         "priority": round(weight[sym] * risk, 6)})
    rows.sort(key=lambda r: (-r["priority"], r["cell"]))
    for i, r in enumerate(rows):
        r["selected"] = i < min(budget, MAX_CELLS)
    return rows


def cells_to_defend(brief: dict, report, stability: Optional[dict] = None) -> list[str]:
    return [r["cell"] for r in rank_cells(brief, report, stability) if r["selected"]]


def defense_plan(claim, ctx):
    r = _r()
    synth = claim.deps["synth"]
    brief = synth["result"]["brief"] if synth["status"] == "done" else None
    rep_dep = claim.deps.get("alloc_report")
    report = rep_dep["result"]["report"] if rep_dep and rep_dep["status"] == "done" else None
    anchored = claim.deps["anchor:research"]["status"] == "done"
    from .stability import collect
    stab = collect(claim.deps) or None
    ranking = rank_cells(brief, report, stab) if (brief and anchored) else []
    cells = [r["cell"] for r in ranking if r["selected"]]
    kids, judges = [], []
    for c in cells:
        kids += [
            {"idem_key": ck(c, "challenge"), "role": "challenge", "payload": {"cell": c}, "priority": 7},
            {"idem_key": ck(c, "defend"), "role": "defend", "payload": {"cell": c}, "deps": [ck(c, "challenge")], "priority": 7},
            {"idem_key": ck(c, "judge"), "role": "judge", "payload": {"cell": c},
             "deps": [ck(c, "challenge"), ck(c, "defend")], "dep_policy": "all_terminal", "priority": 8},
        ]
        judges.append(ck(c, "judge"))
    kids.append({"idem_key": "defense_report", "role": "defense_report",
                 "payload": {"cells": cells, "selection": ranking, "skipped_reason": None if cells else
                             ("research anchor failed" if not anchored else "nothing funded to defend")},
                 "deps": judges, "dep_policy": "all_terminal", "priority": 9})
    final_deps = ["defense_report", "synth"] + (["alloc_report"] if rep_dep else []) + \
        (["forecast_report"] if claim.payload.get("forecast") else []) + (["sceptic"] if claim.payload.get("sceptic") else [])
    kids.append({"idem_key": "anchor:final", "role": "anchor", "payload": {"kind": "final"}, "deps": final_deps,
                 "dep_policy": "all_terminal", "priority": 10})
    if claim.payload.get("hcs10") and cells:
        kids.append({"idem_key": "hcs10", "role": "hcs10", "payload": {}, "deps": ["anchor:final"],
                     "dep_policy": "all_terminal", "priority": 10})
    return r.Outcome({"cells": cells}, kids)


# ---------------------------------------------------------------- shared lookups
def _brief(ctx, run_id):
    from .runtime import get_brief
    return get_brief(ctx.store, run_id)


def producing_task(store, run_id: str, cell: str):
    """The research task whose findings were verified for this cell (stage 1 or the escalation)."""
    from .roles import rkey, vkey
    sym, topic = cell.split(":")
    by_key = {t["idem_key"]: t for t in store.tasks(run_id)}
    for stage in (1, 2):
        v = by_key.get(vkey(sym, topic, stage))
        if v and v["status"] == "done" and (v["result"] or {}).get("ok"):
            return by_key[rkey(sym, topic, stage)]
    return None


def steps_for(store, run_id: str, task_id: int) -> list[dict]:
    out = []
    for e in store.raw_events(run_id):
        if e["task_id"] == task_id and e["kind"] in ("claimed", "tool_call", "llm_call", "completed"):
            a = L.find_anchor(store, run_id, e["seq"])
            out.append({"event_seq": e["seq"], "kind": e["kind"], "worker": e["worker"],
                        "anchor": L.anchor_ref(a) if a else None})
    return out


class FuncBox:
    """Minimal ToolBox-compatible wrapper: fixed argument names, read-only functions."""

    def __init__(self, tools: dict):
        self.tools = tools  # name -> (fn, [arg names], description)

    def specs(self):
        return [{"type": "function", "function": {"name": n, "description": d, "parameters": {
            "type": "object", "properties": {a: {} for a in args}, "required": list(args)}}}
            for n, (_, args, d) in sorted(self.tools.items())]

    def call(self, name, args):
        if name not in self.tools:
            raise ToolError(f"tool {name!r} is not permitted here")
        fn, names, _ = self.tools[name]
        if not isinstance(args, dict) or set(args) != set(names):
            raise ToolError(f"args must be exactly {sorted(names)}")
        out = fn(**args)
        return {"source_id": f"{name}@{json.dumps(args, sort_keys=True)}", "data": out}


def _parse_json(text: str) -> dict:
    try:
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError("not an object")
        return obj
    except (ValueError, TypeError) as e:
        raise _r().TaskFailure(f"malformed model output: {e}", retryable=True)


def _cell_tools(ctx, run_id, cell):
    sym, topic = cell.split(":")
    trading = trading_symbols(ctx.universe)
    brief = _brief(ctx, run_id)
    original = brief["symbols"][sym][topic]

    def perturbations(cell):
        if cell != f"{sym}:{topic}":
            raise ToolError("this task may only look at its own cell")
        return {"cell": cell, "label": original["label"], "metrics": original["metrics"],
                "allowed": {k: list(v) for k, v in PERTURBATIONS[topic].items()}}

    def sensitivity(cell, param, value):
        if cell != f"{sym}:{topic}":
            raise ToolError("this task may only look at its own cell")
        m = compute_cell_params(ctx.snap, trading, topic, sym, {param: value})
        return {"cell": cell, "param": param, "value": value, "label": LABELERS[topic](m),
                "metrics": {k: m[k] for k in TOPIC_METRICS[topic]}}

    def cite_steps(cell):
        if cell != f"{sym}:{topic}":
            raise ToolError("this task may only look at its own cell")
        t = producing_task(ctx.store, run_id, cell)
        if t is None:
            raise ToolError("no verified research task for this cell")
        return {"cell": cell, "label": original["label"], "task": t["idem_key"],
                "steps": steps_for(ctx.store, run_id, t["id"])}

    return sym, topic, original, perturbations, sensitivity, cite_steps


# ---------------------------------------------------------------- agents
SYSTEM_CHALLENGE = (
    "You are an adversarial reviewer in a research swarm. You have no authority over orders. Pick the ONE "
    "parameter change from the allowed list that is most likely to break the cell's label, and say why. Call "
    "`perturbations` once, then answer ONLY with JSON: {\"cell\",\"param\",\"value\",\"reason\"}."
)
SYSTEM_DEFEND = (
    "You defend a research result that was challenged. Call `cite_steps` to get the anchored steps that produced "
    "it and `sensitivity` with the challenger's exact parameter. Then answer ONLY with JSON: {\"cell\",\"position\": "
    "\"defend\"|\"concede\",\"citations\":[{\"event_seq\",\"topic_id\",\"hcs_sequence\"}],\"sensitivity\":"
    "[{\"param\",\"value\",\"label\"}],\"argument\"}. Cite at least the tool_call and completed steps. "
    "Concede if the label changes under the challenge."
)


def _agent(ctx, claim, system, task, box):
    try:
        return run_agent(ctx.llm, box, system, json.dumps(task), loop_guard=LoopGuard(max_total=6),
                         on_tool=lambda d: ctx.store.log(claim.run_id, "tool_call", claim.task_id, ctx.worker, d))
    except AgentError as e:
        raise _r().TaskFailure(str(e), retryable=True)


def challenge(claim, ctx):
    r = _r()
    cell = claim.payload["cell"]
    sym, topic, _, perturbations, _, _ = _cell_tools(ctx, claim.run_id, cell)
    box = FuncBox({"perturbations": (perturbations, ["cell"], "The cell's current result and the allowed parameter changes.")})
    out = _parse_json(_agent(ctx, claim, SYSTEM_CHALLENGE, {"task": "challenge", "cell": cell}, box))
    allowed = PERTURBATIONS[topic]
    if out.get("cell") != cell or out.get("param") not in allowed or out.get("value") not in allowed[out["param"]]:
        raise r.TaskFailure(f"challenge outside the allowlist: {out.get('param')}={out.get('value')!r}", retryable=True)
    return r.Outcome({"cell": cell, "param": out["param"], "value": out["value"], "reason": str(out.get("reason", ""))[:500]})


def defend(claim, ctx):
    r = _r()
    cell = claim.payload["cell"]
    ch = claim.deps[ck(cell, "challenge")]["result"]
    _, _, _, _, sensitivity, cite_steps = _cell_tools(ctx, claim.run_id, cell)
    box = FuncBox({
        "cite_steps": (cite_steps, ["cell"], "The ledger-anchored steps of the research task that produced this cell."),
        "sensitivity": (sensitivity, ["cell", "param", "value"], "Recompute this cell with one allowed parameter change."),
    })
    task = {"task": "defend", "cell": cell, "challenge": {"param": ch["param"], "value": ch["value"], "reason": ch["reason"]}}
    out = _parse_json(_agent(ctx, claim, SYSTEM_DEFEND, task, box))
    if out.get("position") not in ("defend", "concede") or not isinstance(out.get("citations"), list) \
            or not isinstance(out.get("sensitivity"), list):
        raise r.TaskFailure("defense missing position, citations or sensitivity", retryable=True)
    return r.Outcome({"cell": cell, "position": out["position"], "citations": out["citations"][:50],
                      "sensitivity": out["sensitivity"][:10], "argument": str(out.get("argument", ""))[:1000]})


# ---------------------------------------------------------------- judge (code)
def check_citations(store, run_id, cell, citations, ledger) -> tuple[bool, list[str], int]:
    problems = []
    t = producing_task(store, run_id, cell)
    if t is None:
        return False, ["no verified research task for this cell"], 0
    own = {s["event_seq"]: s for s in steps_for(store, run_id, t["id"])}
    cited_kinds = set()
    valid = 0
    for c in citations:
        try:
            seq = int(c["event_seq"])
            topic_id, hcs = str(c["topic_id"]), int(c["hcs_sequence"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"malformed citation {c!r}"[:200])
            continue
        if seq not in own:
            problems.append(f"event {seq} is not a step of {t['idem_key']}")
            continue
        try:
            proof = L.prove(store, run_id, seq)
        except L.LedgerError as e:
            problems.append(f"event {seq}: {e}")
            continue
        if (proof["anchor"]["topic_id"], proof["anchor"]["hcs_sequence"]) != (topic_id, hcs):
            problems.append(f"event {seq}: cited {topic_id}#{hcs} but it is anchored in "
                            f"{proof['anchor']['topic_id']}#{proof['anchor']['hcs_sequence']}")
            continue
        p = L.verify_proof(proof, ledger)
        if p:
            problems += [f"event {seq}: {x}" for x in p]
            continue
        valid += 1
        cited_kinds.add(own[seq]["kind"])
    for need in ("tool_call", "completed"):
        if need not in cited_kinds:
            problems.append(f"no valid citation of the {need} step")
    return not problems, problems, valid


def judge(claim, ctx):
    r = _r()
    cell = claim.payload["cell"]
    sym, topic = cell.split(":")
    ch_dep, df_dep = claim.deps[ck(cell, "challenge")], claim.deps[ck(cell, "defend")]
    if ch_dep["status"] != "done":
        return r.Outcome({"cell": cell, "verdict": "no_challenge"})
    ch = ch_dep["result"]
    trading = trading_symbols(ctx.universe)
    brief = _brief(ctx, claim.run_id)
    original = brief["symbols"][sym][topic]["label"]
    perturbed = LABELERS[topic](compute_cell_params(ctx.snap, trading, topic, sym, {ch["param"]: ch["value"]}))
    robust = perturbed == original
    base = {"cell": cell, "challenge": {k: ch[k] for k in ("param", "value", "reason")},
            "original_label": original, "perturbed_label": perturbed, "robust": robust}
    if df_dep["status"] != "done":
        return r.Outcome({**base, "verdict": "unproven", "overclaim": False, "citations_valid": 0,
                          "problems": ["no defense was produced"]})
    df = df_dep["result"]
    if ctx.ledger is None:
        raise r.TaskFailure("judge needs ledger read access", retryable=False)
    ok, problems, n_valid = check_citations(ctx.store, claim.run_id, cell, df["citations"], ctx.ledger)
    for s in df["sensitivity"]:
        try:
            got = LABELERS[topic](compute_cell_params(ctx.snap, trading, topic, sym, {s["param"]: s["value"]}))
            if got != s.get("label"):
                problems.append(f"false sensitivity claim: {s['param']}={s['value']} gives {got}, not {s.get('label')}")
        except (KeyError, TypeError, ToolError) as e:
            problems.append(f"invalid sensitivity entry: {e}")
    if problems:
        verdict = "unproven"
    elif not robust:
        verdict = "fragile"
    else:
        verdict = "conceded" if df["position"] == "concede" else "upheld"
    return r.Outcome({**base, "verdict": verdict, "overclaim": df["position"] == "defend" and not robust,
                      "position": df["position"], "citations_valid": n_valid, "problems": problems[:20]})


# ---------------------------------------------------------------- report + final anchor
def defense_report(claim, ctx):
    r = _r()
    from .runtime import get_allocation
    cells = {}
    for c in claim.payload["cells"]:
        d = claim.deps.get(ck(c, "judge"))
        cells[c] = d["result"] if d and d["status"] == "done" else {"cell": c, "verdict": "unproven",
                                                                     "problems": ["judge did not finish"]}
    summary: dict = {}
    for v in cells.values():
        summary[v["verdict"]] = summary.get(v["verdict"], 0) + 1
    brief, alloc = _brief(ctx, claim.run_id), get_allocation(ctx.store, claim.run_id)
    research_anchor = [a for a in ctx.store.anchors(claim.run_id) if a["kind"] == "research"]
    doc = {"schema_version": 1, "authority": "research_only", "run_id": claim.run_id,
           "brief_digest": brief["digest"] if brief else None, "alloc_digest": alloc["digest"] if alloc else None,
           "research_anchor": L.anchor_ref(research_anchor[0]) if research_anchor else None,
           "skipped_reason": claim.payload.get("skipped_reason"), "summary": summary, "cells": cells,
           "selection": claim.payload.get("selection", [])}
    doc["digest"] = L.hashlib.sha256(L.canonical(doc)).hexdigest()
    return r.Outcome({"report": doc})


def anchor(claim, ctx):
    r = _r()
    if ctx.ledger is None or getattr(ctx.ledger, "read_only", True):
        raise r.TaskFailure("this worker has no write access to the ledger", retryable=False)
    import os
    prior = ctx.store.anchors(claim.run_id)
    topic = prior[0]["topic_id"] if prior else (os.environ.get("SWARM_LEDGER_TOPIC")
                                                 or ctx.ledger.create_topic(f"cipher_swarm run {claim.run_id}"))
    extra = {}
    if claim.payload["kind"] == "final":
        from .runtime import get_allocation
        brief, alloc = _brief(ctx, claim.run_id), get_allocation(ctx.store, claim.run_id)
        d = claim.deps.get("defense_report")
        fr = claim.deps.get("forecast_report")
        extra = {"brief_digest": brief["digest"] if brief else None, "alloc_digest": alloc["digest"] if alloc else None,
                 "defense_digest": d["result"]["report"]["digest"] if d and d["status"] == "done" else None}
        if fr is not None:
            extra["forecast_digest"] = fr["result"]["report"]["digest"] if fr["status"] == "done" else None
        sc = claim.deps.get("sceptic")
        if sc is not None:
            extra["sceptic_digest"] = sc["result"]["report"]["digest"] if sc["status"] == "done" else None
    try:
        rec = L.anchor_run(ctx.store, claim.run_id, ctx.ledger, topic, claim.payload["kind"], extra)
    except L.LedgerError as e:
        raise r.TaskFailure(f"anchor failed: {e}", retryable=True)
    return r.Outcome({"anchor": L.anchor_ref(rec) if rec else None, "topic_id": topic})


HANDLERS = {"defense_plan": defense_plan, "challenge": challenge, "defend": defend, "judge": judge,
            "defense_report": defense_report, "anchor": anchor}
