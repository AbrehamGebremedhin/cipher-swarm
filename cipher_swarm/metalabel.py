"""Meta-labeling: a second model that learns when the quant baseline tends to be right.

Following Lopez de Prado's meta-labeling, the primary model (the quant baseline) picks a side: the event
happens (p > 0.5) or not. A secondary logistic regression, trained on the scoreboard's resolved forecasts,
estimates the probability that this side is correct from the baseline's confidence and its context numbers.
That probability is turned back into a forecast of the event (p_meta = c if the side is "yes", else 1 - c)
and joins the ensemble as the member "meta", where it is scored like every other member.

It stays inactive until a question type has MIN_TRAIN resolved forecasts. It is trained only on forecasts
resolved by the time it is used, so the walk-forward harness measures it without lookahead.
"""
from __future__ import annotations

import math
import statistics
from typing import Optional

from . import quant as q

MIN_TRAIN = 50
L2 = 1.0
COVERAGE = 0.9  # a context number becomes a feature if at least this share of training rows has it


def _numeric(ctx: dict) -> dict:
    return {k: float(v) for k, v in ctx.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v)}


def _raw(rec: dict, keys: list) -> list:
    p = rec["p_quant"]
    num = _numeric(rec.get("context", {}))
    return [abs(q.logit(p))] + [num.get(k) for k in keys]


def train(rows: list[tuple[dict, int]], qtype: str) -> Optional[dict]:
    """rows: (forecast record, outcome y). Returns a model, or None if there is too little history."""
    rows = [(r, y) for r, y in rows if r["qtype"] == qtype]
    if len(rows) < MIN_TRAIN:
        return None
    counts: dict = {}
    for r, _ in rows:
        for k in _numeric(r.get("context", {})):
            counts[k] = counts.get(k, 0) + 1
    keys = sorted(k for k, c in counts.items() if c >= COVERAGE * len(rows))
    raw = [_raw(r, keys) for r, _ in rows]
    cols = list(zip(*raw))
    mu = [statistics.fmean(v for v in c if v is not None) for c in cols]
    sd = [statistics.pstdev([v for v in c if v is not None]) or 1.0 for c in cols]
    X = [[1.0] + [((v if v is not None else m) - m) / s for v, m, s in zip(x, mu, sd)] for x in raw]
    target = [int(y == int(r["p_quant"] > 0.5)) for r, y in rows]
    if len(set(target)) < 2:
        return None
    try:
        w = q.logistic_fit(X, target, l2=L2)
    except ValueError:
        return None
    return {"qtype": qtype, "n": len(rows), "keys": keys, "mu": mu, "sd": sd, "w": w,
            "base_hit_rate": round(sum(target) / len(target), 4)}


def predict(model: dict, rec: dict) -> float:
    x = _raw(rec, model["keys"])
    row = [1.0] + [((v if v is not None else m) - m) / s for v, m, s in zip(x, model["mu"], model["sd"])]
    c = q.logistic_predict(model["w"], row)
    p = c if rec["p_quant"] > 0.5 else 1 - c
    return min(0.99, max(0.01, p))


def resolved_rows(board) -> list[tuple[dict, int]]:
    import json
    return [(json.loads(r[0]), r[1]) for r in
            board.db.execute("SELECT record, y FROM forecasts WHERE resolved=1 ORDER BY t0, fid")]


def train_all(board, qtypes) -> dict:
    """Train one model per question type from the scoreboard and store them in its state."""
    rows = resolved_rows(board)
    out = {}
    for qt in qtypes:
        m = train(rows, qt)
        board.set_state(f"meta:{qt}", m)
        out[qt] = None if m is None else {"n": m["n"], "features": ["confidence", *m["keys"]],
                                          "base_hit_rate": m["base_hit_rate"]}
    return out


def model_for(board, qtype: str) -> Optional[dict]:
    return board.get_state(f"meta:{qtype}") if board else None
