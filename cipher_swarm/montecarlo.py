"""Path-based stress: filtered historical simulation (FHS) with GARCH(1,1) volatility.

For the coins in a proposal: fit GARCH(1,1) to each coin's last 720 hourly returns, standardize the
residuals, then simulate 7-day hourly paths by drawing whole *rows* of residuals (all coins at the same
historical hour). Drawing rows keeps the coins' joint behaviour, fat tails included; the GARCH
recursion lets volatility cluster along the path. Liquidation is checked on the path's maximum, so a
spike that later reverses still liquidates the short leg (the case fixed shocks only approximate).

Position model (same as allocation.py):
  carry leg, notional n: hedged unless the path touches the liquidation level; then the perp loses its
  margin plus a penalty and the spot leg keeps the move from start to end.
  trend leg, weight w, direction s: w * s * (P_end / P_0 - 1).
Deterministic: the random stream is seeded from the proposal and the snapshot id, so the verifier and
replay recompute identical numbers. Funding and basis are ignored over the 7 days (small next to tails).
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from functools import lru_cache

from . import quant as q
from .rules import ALLOC, LIQ, STRESS

STEPS = 168
FIT_HOURS = 720


@lru_cache(maxsize=256)
def _fit(snapshot_key: tuple, sym: str, rets: tuple):
    fit = q.garch11_fit(list(rets))
    mu = sum(rets) / len(rets)
    h, z = fit["uncond_var"], []
    for x in rets:
        e = x - mu
        z.append(e / math.sqrt(h))
        h = fit["omega"] + fit["alpha"] * e * e + fit["beta"] * h
    return fit, tuple(z)


def simulate(proposal: dict, snap, n_paths: int = None) -> dict:
    w = proposal["weights"]
    n_paths = n_paths or ALLOC["mc_paths"]
    if not w:
        return {"mc_var99_7d_pct": 0.0, "mc_es99_7d_pct": 0.0, "mc_liq_prob": 0.0, "mc_paths": n_paths}
    syms = sorted(w)
    series = {}
    for s in syms:
        closes = [r[4] for r in snap.candles(s, FIT_HOURS + 1)]
        series[s] = tuple(q.log_returns(closes))
    T = min(len(v) for v in series.values())
    fits, Z = {}, {}
    for s in syms:
        r = series[s][-T:]
        fits[s], Z[s] = _fit((snap.id, T), s, r)
    k = 1.0 / (1.0 + 1.0 / LIQ["leverage"])
    d = q.short_liq_distance(LIQ["leverage"], LIQ["maint_margin"])
    barrier = math.log1p(d)
    seed = hashlib.sha256(json.dumps([snap.id, w, n_paths], sort_keys=True).encode()).hexdigest()
    rng = random.Random(seed)
    losses, liq_paths = [], 0
    for _ in range(n_paths):
        h = {s: fits[s]["next_var"] for s in syms}
        logp = {s: 0.0 for s in syms}
        peak = {s: 0.0 for s in syms}
        for _step in range(STEPS):
            t = rng.randrange(T)  # one historical hour for all coins: keeps their joint moves
            for s in syms:
                eps = math.sqrt(h[s]) * Z[s][t]
                logp[s] += eps
                if logp[s] > peak[s]:
                    peak[s] = logp[s]
                f = fits[s]
                h[s] = f["omega"] + f["alpha"] * eps * eps + f["beta"] * h[s]
        pnl, any_liq = 0.0, False
        for s in syms:
            v = w[s]
            move = math.exp(logp[s]) - 1
            if v["sleeve"] == "A":
                n = v["weight"] * k
                if peak[s] >= barrier:
                    any_liq = True
                    pnl += n * move - n / LIQ["leverage"] - n * STRESS["liq_penalty"]
            else:
                pnl += v["weight"] * (1 if v["direction"] == "long" else -1) * move
        losses.append(-pnl)
        liq_paths += any_liq
    losses.sort(reverse=True)
    k99 = max(1, math.ceil(round(0.01 * n_paths, 9)))
    return {"mc_var99_7d_pct": round(max(0.0, losses[k99 - 1]) * 100, 6),
            "mc_es99_7d_pct": round(max(0.0, sum(losses[:k99]) / k99) * 100, 6),
            "mc_liq_prob": round(liq_paths / n_paths, 6), "mc_paths": n_paths}
