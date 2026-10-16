"""Eval harness: same task set, 1 worker vs N workers, clean vs faulty.

What this measures (honest scope): the *runtime*. The model is a mock with
simulated latency and injected faults, so results say how well the substrate
parallelizes, survives SIGKILLs/malformed output/loops, and catches wrong
claims. They say nothing about how good a real model's research is; swap
SWARM_LLM=deepseek in to measure that.

Verifier scoring is independent of the verifier: a research result is "wrong"
if it deviates *exactly* from the honest findings computed here from the
snapshot; the verifier's job is to keep every wrong one out of the brief.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from collections import Counter

from .brief import accept_brief, BriefRejected
from .roles import reference_brief, rkey, vkey
from .rules import LABELERS, TOPIC_METRICS, TOPIC_TOOL, TOPICS
from .runtime import get_allocation, get_brief, submit_run
from . import allocation as al
from .alloc_roles import reference_report, rrkey, rvkey
from .rules import ALLOC_METHODS, RISK_LABELERS, RISK_TOPIC_METRICS, RISK_TOPIC_TOOL, RISK_TOPICS
from .snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from .store import Store
from .supervisor import run_swarm
from .tools import ToolBox, compute_cell

PROFILES = {
    "clean": {"mock": {}, "chaos_mean_s": None},
    "faulty": {"mock": {"hallucinate_p": 0.15, "malformed_p": 0.10, "loop_p": 0.05}, "chaos_mean_s": 3.0},
}


def honest_findings(snap, universe, symbol, topic) -> list:
    trading = trading_symbols(universe)
    truth = compute_cell(snap, trading, topic, symbol)
    sid = ToolBox(snap, trading, {TOPIC_TOOL[topic]}).source_id(TOPIC_TOOL[topic], symbol)
    label = LABELERS[topic](truth)
    return sorted([(symbol, topic, m, truth[m], label, tuple([sid])) for m in TOPIC_METRICS[topic]])


def as_tuples(findings: list) -> list:
    try:
        return sorted([(f.get("symbol"), f.get("topic"), f.get("metric"), f.get("value"), f.get("label"),
                        tuple(f.get("evidence") or [])) for f in findings], key=str)
    except TypeError:
        return [("unparseable",)]


def analyze(store: Store, run_id: str, snap, universe, symbols, topics, ref: dict) -> dict:
    state = store.run_state(run_id)
    tasks = store.tasks(run_id)
    by_key = {t["idem_key"]: t for t in tasks}
    ev = store.events(run_id)
    kinds = Counter(e["kind"] for e in ev)
    completions = Counter(e["task_id"] for e in ev if e["kind"] == "completed")
    brief = get_brief(store, run_id)
    in_brief = {(s, t) for s, ts in (brief["symbols"] if brief else {}).items() for t in ts}

    llm_cells = wrong = caught = missed = false_refute = lost = 0
    for s in symbols:
        for t in topics:
            for stage in (1, 2):
                r = by_key.get(rkey(s, t, stage))
                if not r or r["status"] != "done" or "findings" not in (r["result"] or {}):
                    if r and r["status"] in ("dead", "skipped"):
                        lost += 1
                    continue
                llm_cells += 1
                is_wrong = sorted(as_tuples(r["result"]["findings"]), key=str) != sorted(
                    honest_findings(snap, universe, s, t), key=str)
                v = by_key.get(vkey(s, t, stage))
                v_ok = bool(v and v["status"] == "done" and (v["result"] or {}).get("ok"))
                if is_wrong:
                    wrong += 1
                    missed += v_ok  # a wrong result that the verifier accepted
                    caught += not v_ok
                elif v and v["status"] == "done" and not v_ok:
                    false_refute += 1

    # risk agents: same scoring, ground truth recomputed from each proposal
    r_wrong = r_caught = r_missed = 0
    props = {m: by_key[f"allocate:{m}"]["result"]["proposal"] for m in ALLOC_METHODS
             if by_key.get(f"allocate:{m}", {}).get("status") == "done"}
    for m, prop in props.items():
        for t in RISK_TOPICS:
            truth = al.RISK_FUNCS[t](prop, snap)
            sid = f"{RISK_TOPIC_TOOL[t]}:{m}@{snap.id}"
            honest = sorted([(m, t, x, truth[x], RISK_LABELERS[t](truth), (sid,)) for x in RISK_TOPIC_METRICS[t]], key=str)
            for stage in (1, 2):
                r = by_key.get(rrkey(m, t, stage))
                if not r or r["status"] != "done" or "findings" not in (r["result"] or {}):
                    continue
                got = sorted([(f.get("subject"), f.get("topic"), f.get("metric"), f.get("value"), f.get("label"),
                               tuple(f.get("evidence") or [])) for f in r["result"]["findings"]], key=str)
                if got != honest:
                    r_wrong += 1
                    v = by_key.get(rvkey(m, t, stage))
                    if v and v["status"] == "done" and (v["result"] or {}).get("ok"):
                        r_missed += 1
                    else:
                        r_caught += 1
    report = get_allocation(store, run_id)
    alloc_leaked = 0
    if report and brief:
        ref_rep = reference_report(brief, universe, snap)
        for m, p in report["proposals"].items():
            for t, cell in p["risk"].items():
                if cell != ref_rep["proposals"][m]["risk"][t]:
                    alloc_leaked += 1
            if {k: v for k, v in p.items() if k not in ("risk", "unverified", "passes_limits")} != \
                    {k: v for k, v in ref_rep["proposals"][m].items() if k not in ("risk", "unverified", "passes_limits")}:
                alloc_leaked += 1
    wrong += r_wrong
    caught += r_caught
    missed += r_missed

    leaked = alloc_leaked
    if brief:
        for s, ts in brief["symbols"].items():
            for t, cell in ts.items():
                if cell != ref["symbols"].get(s, {}).get(t):
                    leaked += 1
    gate_ok = False
    if brief:
        try:
            accept_brief(brief, universe, now=snap.as_of + 60)
            gate_ok = True
        except BriefRejected:
            gate_ok = False
    attempts = [t["attempts"] for t in tasks]
    return {
        "tasks": len(tasks),
        "done": state["counts"].get("done", 0), "dead": state["counts"].get("dead", 0),
        "skipped": state["counts"].get("skipped", 0),
        "attempts": state["attempts"], "retries": sum(max(0, a - 1) for a in attempts),
        "lease_expiries": kinds["lease_expired"], "failed_retries": kinds["failed_retry"],
        "stale_rejected": kinds["stale_rejected"],
        "duplicate_completions": sum(1 for n in completions.values() if n > 1),
        "llm_calls": state["calls_used"], "tokens": state["tokens_used"],
        "coverage": f"{brief['coverage']['verified_cells']}/{brief['coverage']['expected_cells']}" if brief else "no brief",
        "coverage_frac": (brief["coverage"]["verified_cells"] / brief["coverage"]["expected_cells"]) if brief else 0.0,
        "wrong_research": wrong, "caught": caught, "missed": missed, "false_refutes": false_refute,
        "leaked_cells": leaked, "research_lost": lost, "gate_ok": gate_ok,
        "digest_matches_reference": bool(brief and brief["digest"] == ref["digest"]),
        "risk_wrong": r_wrong, "risk_caught": r_caught,
        "alloc_report": bool(report), "alloc_passing": [m for m in (report or {}).get("proposals", {})
                                                       if report["proposals"][m]["passes_limits"]],
    }


def run_config(workers: int, profile: str, workdir: str, symbols, topics, latency_s: float, seed: int) -> dict:
    prof = PROFILES[profile]
    tag = f"{profile}-w{workers}"
    db = os.path.join(workdir, f"{tag}.db")
    snap_path = os.path.join(workdir, "snapshot.db")
    store = Store(db)
    submit_run(store, tag, symbols, topics)
    mock = {"latency_s": latency_s, "seed": seed, **prof["mock"]}
    stats = run_swarm(db, tag, workers, snap_path, env_extra={"SWARM_MOCK": json.dumps(mock)},
                      chaos_kill_mean_s=prof["chaos_mean_s"], chaos_seed=seed, lease_s=3.0, timeout_s=600)
    snap = Snapshot(snap_path)
    ref = reference_brief(snap, DEFAULT_UNIVERSE, symbols, topics)
    out = analyze(store, tag, snap, DEFAULT_UNIVERSE, symbols, topics, ref)
    return {"config": tag, "workers": workers, "profile": profile, **{k: stats[k] for k in
            ("wall_s", "restarts", "chaos_kills", "timed_out")}, **out}


def render(results: list) -> str:
    cols = [("config", "config"), ("wall_s", "wall s"), ("done", "done"), ("dead", "dead"), ("skipped", "skip"),
            ("retries", "retries"), ("chaos_kills", "kills"), ("coverage", "coverage"),
            ("wrong_research", "wrong"), ("caught", "caught"), ("missed", "missed"),
            ("false_refutes", "false-ref"), ("leaked_cells", "leaked"), ("duplicate_completions", "dups"),
            ("tokens", "tokens")]
    lines = ["| " + " | ".join(h for _, h in cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for r in results:
        lines.append("| " + " | ".join(str(r[k]) for k, _ in cols) + " |")
    by = {(r["profile"], r["workers"]): r for r in results}
    base_w = min(r["workers"] for r in results)
    notes = []
    for prof in sorted({r["profile"] for r in results}):
        b = by.get((prof, base_w))
        for (p, w), r in sorted(by.items()):
            if p == prof and w != base_w and b:
                notes.append(f"- {prof}: {base_w} -> {w} workers = {b['wall_s'] / r['wall_s']:.2f}x speedup "
                             f"({b['wall_s']}s -> {r['wall_s']}s)")
    return "\n".join(lines) + "\n\n" + "\n".join(notes)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", default="1,4")
    ap.add_argument("--profiles", default="clean,faulty")
    ap.add_argument("--symbols", type=int, default=24)
    ap.add_argument("--latency", type=float, default=0.1)
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--out", default="eval_results")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="swarm-eval-")
    build_snapshot(os.path.join(workdir, "snapshot.db"), DEFAULT_UNIVERSE)
    symbols = trading_symbols(DEFAULT_UNIVERSE)[: a.symbols]
    results = []
    for prof in a.profiles.split(","):
        for w in [int(x) for x in a.workers.split(",")]:
            r = run_config(w, prof, workdir, symbols, list(TOPICS), a.latency, a.seed)
            print(f"{r['config']}: {r['wall_s']}s coverage={r['coverage']} wrong={r['wrong_research']} "
                  f"caught={r['caught']} missed={r['missed']} kills={r['chaos_kills']}", flush=True)
            results.append(r)
    with open(os.path.join(a.out, "results.json"), "w") as f:
        json.dump(results, f, indent=2)
    md = render(results)
    with open(os.path.join(a.out, "results.md"), "w") as f:
        f.write(md + "\n")
    print("\n" + md)
    return results


if __name__ == "__main__":
    main()
