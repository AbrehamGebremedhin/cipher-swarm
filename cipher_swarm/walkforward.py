"""Walk-forward harness: forecast at a series of past cut-offs, score on what came next.

At each cut-off c (in time order):
  1. resolve every earlier forecast whose horizon has passed by c, using only data knowable at c;
     this updates track records and the conformal offset *before* they are used again;
  2. make forecasts for every coin and question from the point-in-time view at c;
  3. record them in the scoreboard as one pseudo-run.
At the end, everything resolvable against the full snapshot is resolved.

No swarm, ledger or model calls here: this is the fast loop for testing scoring, calibration,
routing, reputation weighting, meta-labeling and the sceptic. Optional `personas` simulate AI
forecasters (baseline + bias + noise), standing in for real models until live forecasts resolve.
"""
from __future__ import annotations

import hashlib
import json
import random
from typing import Optional

from . import forecasting as F
from . import quant as q
from .scoreboard import Scoreboard
from .snapshot import Snapshot

H = 3600


def persona_forecast(name: str, bias: float, noise: float, p_quant: float, key: str) -> float:
    rng = random.Random(f"{name}:{key}")
    return min(0.99, max(0.01, p_quant + bias + rng.gauss(0, noise)))


def cutoffs(snapshot_path: str, start_day: int = 60, step_h: int = 72, end_margin_h: int = 168) -> list[float]:
    full = Snapshot(snapshot_path)
    try:
        sym = full._db.execute("SELECT symbol FROM candles LIMIT 1").fetchone()[0]
        first = full._db.execute("SELECT MIN(ts) FROM candles WHERE symbol=?", (sym,)).fetchone()[0]
        t, out = first + start_day * 24 * H, []
        t = (int(t) // H) * H
        while t <= full.as_of - end_margin_h * H:
            out.append(float(t))
            t += step_h * H
        return out
    finally:
        full.close()


def run(snapshot_path: str, board: Scoreboard, symbols: list, qtypes: Optional[list] = None, start_day: int = 60,
        step_h: int = 72, personas: Optional[list] = None, route: str = "uncertain", route_band: float = 0.2,
        weighted: bool = True, extremize: float = 1.0, max_cutoffs: Optional[int] = None,
        use_predicted: bool = True, meta: bool = False) -> dict:
    qtypes = list(qtypes or F.QTYPES)
    cuts = cutoffs(snapshot_path, start_day, step_h)
    if max_cutoffs:
        cuts = cuts[:max_cutoffs]
    from . import metalabel as ML
    stats = {"cutoffs": len(cuts), "forecasts": 0, "asked_ai": 0, "skipped": 0, "meta_used": 0}
    for c in cuts:
        view = Snapshot(snapshot_path, cutoff=c)
        try:
            board.resolve_all(view)
            models = {}
            if meta:  # retrained at every cut-off on what has resolved so far
                ML.train_all(board, qtypes)
                models = {qt: ML.model_for(board, qt) for qt in qtypes}
            fs = []
            for s in symbols:
                for qt in qtypes:
                    try:
                        rec = F.quant_forecast(view, s, qt, rm_offset=board.rm_offset(), use_predicted=use_predicted)
                    except (F.NotEnoughData, ValueError):
                        stats["skipped"] += 1
                        continue
                    members = [{"agent": "quant", "p": rec["p_quant"]},
                               {"agent": "base_rate", "p": round(board.base_rate(qt, rec["t0"]), 6)}]
                    if models.get(qt):
                        members.append({"agent": "meta", "p": round(ML.predict(models[qt], rec), 6)})
                        stats["meta_used"] += 1
                    ask = route == "all" or (route == "uncertain" and abs(rec["p_quant"] - 0.5) < route_band)
                    if ask and personas:
                        for p in personas:
                            members.append({"agent": p["name"], "p": round(persona_forecast(
                                p["name"], p["bias"], p["noise"], rec["p_quant"], f"{c}:{rec['qid']}"), 6)})
                        stats["asked_ai"] += 1
                    w = [board.weight(m["agent"], qt) if weighted else 1.0 for m in members]
                    rec.update(members=members, weights=[round(x, 4) for x in w], routed_to_ai=ask,
                               p_final=round(q.aggregate_logodds([m["p"] for m in members], w, extremize), 6))
                    fs.append(rec)
            doc = {"run_id": f"wf-{int(c)}", "venue": view.venue, "forecasts": fs}
            doc["digest"] = hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()
            board.record_run(doc)
            stats["forecasts"] += len(fs)
        finally:
            view.close()
    full = Snapshot(snapshot_path)
    try:
        board.resolve_all(full)
    finally:
        full.close()
    return {**stats, "report": board.report()}
