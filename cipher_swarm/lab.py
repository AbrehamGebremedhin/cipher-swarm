"""The lab: every experimental mechanism run once on synthetic data, with one results table.

Synthetic data has known structure (persistent funding, near-random-walk prices, volatility bursts with
an order-flow ramp before them), so these runs show whether each mechanism WORKS (no lookahead, the
loop closes, the checks catch what they should). They do not show that any of it helps on real markets.
"""
from __future__ import annotations

import json
import os
import statistics
import time

from . import forecasting as F
from . import walkforward as W
from .rules import LABEL_MARGIN, TOPICS
from .scoreboard import Scoreboard
from .snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from .tools import ToolError, compute_cell

AS_OF = 1_800_000_000.0


def _wf(path, out, name, syms, **kw):
    f = os.path.join(out, f"wf-{name}.db")
    if os.path.exists(f):
        os.remove(f)
    b = Scoreboard(f)
    try:
        res = W.run(path, b, syms, step_h=48, **kw)
    finally:
        b.close()
    rep = res["report"]
    return {"forecasts": res["forecasts"], "asked_ai": res["asked_ai"], "meta_used": res.get("meta_used", 0),
            "brier": {qt: rep["by_qtype"][qt]["brier"] for qt in F.QTYPES},
            "climatology": {qt: rep["by_qtype"][qt]["climatology_brier"] for qt in F.QTYPES},
            "ensemble": rep["agents"]["ensemble"]["brier"], "coverage_vol24": rep["coverage"]["vol24"]["coverage"],
            "agents": {a: v["brier"] for a, v in rep["agents"].items()}}


def run_lab(out: str, days: int = 150, quick: bool = False) -> dict:
    os.makedirs(out, exist_ok=True)
    t0 = time.time()
    uni = DEFAULT_UNIVERSE
    all_syms = trading_symbols(uni)
    syms = all_syms[:6] if quick else all_syms[:12]
    days = min(days, 90) if quick else days
    long_path = os.path.join(out, f"synthetic-{days}d.db")
    if not os.path.exists(long_path):
        build_snapshot(long_path, uni, hours=24 * days, as_of=AS_OF)
    res: dict = {"days": days, "coins": len(syms), "details": {}}

    # 1. forecasting experiments (walk-forward, no lookahead)
    personas = [{"name": "mock:optimist", "bias": 0.08, "noise": 0.10}, {"name": "mock:sharp", "bias": 0.0, "noise": 0.05}]
    wf = {
        "baseline": _wf(long_path, out, "baseline", syms, personas=[], route="none", use_predicted=False),
        "predicted_funding": _wf(long_path, out, "predicted", syms, personas=[], route="none"),
        "meta_labeling": _wf(long_path, out, "meta", syms, personas=[], route="none", meta=True),
        "ai_equal_weights": _wf(long_path, out, "equal", syms, personas=personas, route="uncertain", weighted=False),
        "ai_track_record_weights": _wf(long_path, out, "weighted", syms, personas=personas, route="uncertain"),
    }
    res["details"]["walkforward"] = wf

    # 2. label stability vs distance to threshold
    from .stability import stability
    snap60 = os.path.join(out, "synthetic-60d.db")
    if not os.path.exists(snap60):
        build_snapshot(snap60, uni, hours=1440, as_of=AS_OF)
    s60 = Snapshot(snap60)
    near, far = [], []
    for s in syms[:6]:
        st = stability(s60, all_syms, s, resamples=12 if quick else 24)
        for t, v in st.items():
            m = LABEL_MARGIN[t](compute_cell(s60, all_syms, t, s))
            if m < 0.25:
                near.append(v["stability"])
            elif m > 0.75:
                far.append(v["stability"])
    res["details"]["stability"] = {"near_threshold": {"n": len(near), "mean": round(statistics.fmean(near), 3) if near else None},
                                   "far_from_threshold": {"n": len(far), "mean": round(statistics.fmean(far), 3) if far else None}}

    # 3. prompt evolution (mock student that responds to rigor cues)
    from . import evolve as E
    from .llm import parse_model
    train, val, test = E.split_cells(s60, uni, syms, list(TOPICS), seed=0)
    ev = E.evolve(s60, uni, lambda: parse_model("mock:student?h=0.3&m=0.15&l=0.08&c=1"), parse_model("mock:reflector"),
                  train, val, rounds=6 if quick else 12, minibatch=8, seed=0, test=test)
    res["details"]["evolve"] = {"test": ev["test"], "best": ev["best"], "rollouts": ev["rollouts"],
                                "accepted": sum(1 for h in ev["history"] if h.get("result") == "accepted"),
                                "rejected": sum(1 for h in ev["history"] if h.get("result") == "rejected")}
    with open(os.path.join(out, "evolved_prompt.json"), "w") as f:
        json.dump(ev, f, indent=1)

    # 4. sceptic
    from .sceptic import assess
    res["details"]["sceptic"] = assess(Snapshot(long_path), all_syms)
    res["details"]["sceptic"].pop("sharpe_ann_by_variant", None)

    # 5. one swarm run with every coordination mechanism switched on, audited
    from . import ledger as L
    from .hcs10 import verify_conversations
    from .runtime import get_defense, get_hcs10, get_sceptic, get_stability, submit_run
    from .store import Store
    from .supervisor import run_swarm
    db, lp = os.path.join(out, "lab-run.db"), os.path.join(out, "lab-ledger.db")
    for p in (db, db + "-wal", db + "-shm", lp, lp + "-wal", lp + "-shm"):
        if os.path.exists(p):
            os.remove(p)
    st = Store(db)
    run_syms = all_syms[:4] if quick else all_syms[:8]
    submit_run(st, "lab", run_syms, TOPICS, ledger=True, forecast=True, stability=True, sceptic=True, hcs10=True,
               prompt_extra=ev["best"]["extra"])
    env = {"SWARM_MOCK": json.dumps({"latency_s": 0.0, "hallucinate_p": 0.2, "seed": 4}),
           "SWARM_MODELS": "mock:a,mock:b?h=0.3", "SWARM_ROUTE": "uncertain"}
    stats = run_swarm(db, "lab", 4, snap60, env_extra=env, timeout_s=900, ledger_spec="local:" + lp)
    led = L.LocalLedger(lp, read_only=True)
    audit = L.verify_run(st, "lab", led)
    hc = get_hcs10(st, "lab")
    df = get_defense(st, "lab")
    res["details"]["swarm"] = {
        "timed_out": stats["timed_out"], "ledger_ok": audit["ok"], "anchors": audit["anchors"],
        "defense": df["summary"] if df else None, "defended_cells": len(df["cells"]) if df else 0,
        "stability_coins": len(get_stability(st, "lab")), "sceptic_label": (get_sceptic(st, "lab") or {}).get("label"),
        "hcs10_conversations": len(hc["conversations"]) if hc else 0,
        "hcs10_problems": verify_conversations(st, "lab", led, hc) if hc else ["not published"],
        "sceptic_committed": bool(audit.get("final", {}).get("sceptic_digest")),
    }
    res["seconds"] = round(time.time() - t0, 1)
    res["summary"] = _summary(res)
    with open(os.path.join(out, "results.json"), "w") as f:
        json.dump(res, f, indent=1)
    with open(os.path.join(out, "results.md"), "w") as f:
        f.write(_markdown(res))
    return res


def _summary(res: dict) -> list[dict]:
    d = res["details"]
    wf = d["walkforward"]
    ev, sc, sw, stab = d["evolve"], d["sceptic"], d["swarm"], d["stability"]
    rows = [
        {"mechanism": "predicted funding (fund_hi)", "result": f"Brier {wf['baseline']['brier']['fund_hi']} -> {wf['predicted_funding']['brier']['fund_hi']}"},
        {"mechanism": "meta-labeling (all questions)", "result": f"Brier {wf['predicted_funding']['ensemble']} -> {wf['meta_labeling']['ensemble']}"},
        {"mechanism": "track-record weights for AI forecasters", "result": f"Brier {wf['ai_equal_weights']['ensemble']} (equal) -> {wf['ai_track_record_weights']['ensemble']} (weighted)"},
        {"mechanism": "conformal vol24 range (80% nominal)", "result": f"coverage {wf['predicted_funding']['coverage_vol24']}"},
        {"mechanism": "label stability", "result": f"near threshold {stab['near_threshold']['mean']} vs far {stab['far_from_threshold']['mean']}"},
        {"mechanism": "prompt evolution (mock student)", "result": f"held-out pass rate {ev['test']['base']} -> {ev['test']['best']} ({ev['accepted']} accepted, {ev['rejected']} rejected)"},
        {"mechanism": "sceptic (carry rule)", "result": f"{sc['label']}: default DSR {sc['default']['dsr']}, best DSR {sc['best']['dsr']}, PBO {sc['pbo']['pbo']}"},
        {"mechanism": "swarm with everything on", "result": f"ledger {'OK' if sw['ledger_ok'] else 'PROBLEMS'}, defense {sw['defense']}, "
                                                             f"HCS-10 {sw['hcs10_conversations']} conversations, {len(sw['hcs10_problems'])} problems"},
    ]
    return rows


def _markdown(res: dict) -> str:
    lines = [f"# Lab results ({res['days']} synthetic days, {res['coins']} coins, {res['seconds']} s)", "",
             "Synthetic data: these show each mechanism works without lookahead, not that it helps on real markets.", "",
             "| Mechanism | Result |", "|---|---|"]
    lines += [f"| {r['mechanism']} | {r['result']} |" for r in res["summary"]]
    wf = res["details"]["walkforward"]
    lines += ["", "## Walk-forward Brier scores (lower is better)", "",
              "| Setup | " + " | ".join(F.QTYPES) + " | all |", "|---|" + "---|" * (len(F.QTYPES) + 1)]
    for name, r in wf.items():
        lines.append(f"| {name} | " + " | ".join(str(r["brier"][qt]) for qt in F.QTYPES) + f" | {r['ensemble']} |")
    lines.append("| always the base rate | " + " | ".join(str(wf["baseline"]["climatology"][qt]) for qt in F.QTYPES) + " | |")
    lines += ["", "## Details", "", "```json", json.dumps(res["details"], indent=1)[:20000], "```", ""]
    return "\n".join(lines)
