"""Paired Brier difference: its spread, and the smallest effect a test of a given length could detect.

Input: a scoreboard (scores.db or a walk-forward scoreboard) with resolved forecasts. For every resolved forecast the
paired difference is d = Brier(forecaster) - Brier(causal base rate), forecaster being the ensemble `p_final` (what the
daily test scores) or the quant baseline `p_quant`; d < 0 means the forecaster beat the base rate. The causal base rate
is the `base_rate` member recorded with the forecast (the Laplace rate of outcomes already known at t0); it is also
recomputed from the resolved rows as a cross-check.

Minimum detectable difference (80% power, 5% two-sided): MDE = 2.8 * SD / sqrt(n_eff), with SD the standard deviation of
the paired difference and n_eff the effective number of independent observations. n_eff here:

  * the unit of independence is the DAY: the 24-ish forecasts of one day (one per coin) share the market's moves, so they
    are averaged into one daily mean difference D_t, and SD is the SD of D_t. Counting every coin-day as independent
    would be too optimistic (shown as `naive_mde_if_coin_days_were_independent` for contrast only);
  * across days, a forecast's outcome window overlaps the next (horizon_h / 24 - 1) days' forecasts, so D_t is
    autocorrelated up to that many lags and no further: n_eff = n / (1 + 2 * sum_{k=1..L} (1 - k/n) * rho_k), L the
    horizon in days (at least 1), rho_k the sample autocorrelation of D_t in THIS window, treated as the truth for a
    test of n days; n_eff is capped at n and floored at 1. Negative rho_k are kept (they raise n_eff), then capped.
    Autocorrelation beyond lag L is assumed zero; if the sample rho at lag L is still clearly positive (volatility
    regimes persist), n_eff is overstated and the MDE understated.

Warm-up: a walk-forward starts with no resolved outcomes, so the causal base rate is 0.5 for the first days and the
forecaster looks better than it will later. Every question type is also analysed without its first WARMUP_DAYS days.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
from typing import Optional

from .scoreboard import causal_counts

DAY = 86400
LENGTHS = (14, 30, 90)
Z_POWER = 2.8  # (1.96 + 0.84): 80% power at the two-sided 5% level
WARMUP_DAYS = 30  # the base rate is 0.5 until outcomes resolve, which flatters a forecaster early: a sensitivity check drops this


def mde(sd: float, n_eff: float) -> float:
    return Z_POWER * sd / math.sqrt(n_eff)


def autocorr(x: list, k: int) -> float:
    m = statistics.fmean(x)
    den = sum((v - m) ** 2 for v in x)
    return sum((x[i] - m) * (x[i + k] - m) for i in range(len(x) - k)) / den if den > 0 else 0.0


def n_eff(rho: list, n: int) -> float:
    """rho[k-1] = autocorrelation at lag k, for the lags the overlap allows."""
    inflate = 1 + 2 * sum((1 - k / n) * r for k, r in enumerate(rho, start=1) if k < n)
    return min(float(n), max(1.0, n / inflate)) if inflate > 0 else float(n)


def paired_differences(path: str) -> dict:
    """{qtype: [(t0, symbol, horizon_h, d_ensemble, d_quant, base_brier, base_recorded - base_recomputed)]}, resolved only."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT qtype, symbol, t0, horizon_h, y, p_final, record, members FROM forecasts "
                          "WHERE resolved=1 ORDER BY t0, symbol").fetchall()
    finally:
        db.close()
    by_q: dict = {}
    for qt, sym, t0, h, y, p_final, record, members in rows:
        by_q.setdefault(qt, []).append((qt, sym, t0, h, y, p_final, json.loads(record)["p_quant"], json.loads(members)))
    out = {}
    for qt, rs in by_q.items():
        known = causal_counts([(r[2], r[3], r[4]) for r in rs], [r[2] for r in rs])
        res = []
        for (_, sym, t0, h, y, p_final, p_quant, members), (n, pos) in zip(rs, known):
            recorded = next((m["p"] for m in members if m["agent"] == "base_rate"), None)
            if recorded is None:
                continue
            recomputed = (pos + 1) / (n + 2)
            base = (recorded - y) ** 2
            res.append((t0, sym, h, (p_final - y) ** 2 - base, (p_quant - y) ** 2 - base, base, recorded - recomputed))
        out[qt] = res
    return out


def _analyse_series(rows: list, col: int, horizon_h: int) -> dict:
    d = [r[col] for r in rows]
    days: dict = {}
    for r in rows:
        days.setdefault(int(r[0] // DAY), []).append(r[col])
    series = [statistics.fmean(v) for _, v in sorted(days.items())]
    lags = max(1, math.ceil(horizon_h / 24) - 1)
    rho = [autocorr(series, k) for k in range(1, lags + 1)] if len(series) > lags + 2 else []
    sd_d, sd_day = statistics.stdev(d), statistics.stdev(series)
    base = statistics.fmean(r[5] for r in rows)
    out = {"mean_d": round(statistics.fmean(d), 6), "mean_base_rate_brier": round(base, 6),
           "sd_d_per_forecast": round(sd_d, 6), "days": len(series),
           "sd_d_daily_mean": round(sd_day, 6), "autocorr_daily_lags_1_to_L": [round(r, 4) for r in rho],
           "lags_L": lags, "windows": {}}
    for n in LENGTHS:
        ne = n_eff(rho, n)
        out["windows"][str(n)] = {"n_days": n, "n_eff": round(ne, 2), "mde": round(mde(sd_day, ne), 6),
                                  "mde_relative_to_base_rate_brier": round(mde(sd_day, ne) / base, 4),
                                  "mde_if_days_were_independent": round(mde(sd_day, n), 6),
                                  "naive_mde_if_coin_days_were_independent":
                                      round(mde(sd_d, n * (len(d) / len(series))), 6)}
    return out


def analyse(path: str, data_note: str) -> dict:
    by_q = paired_differences(path)
    rep = {"authority": "research_only", "scores": path, "data": data_note,
           "method": __doc__.strip().split("\n\n")[0:3], "by_qtype": {}}
    for qt, rows in sorted(by_q.items()):
        if len(rows) < 30:
            rep["by_qtype"][qt] = {"resolved_forecasts": len(rows), "note": "too few to estimate"}
            continue
        horizon = rows[0][2]
        late = [r for r in rows if r[0] >= rows[0][0] + WARMUP_DAYS * DAY]
        warm = len({int(r[0] // DAY) for r in late}) >= 40
        rep["by_qtype"][qt] = {
            "resolved_forecasts": len(rows), "horizon_h": horizon,
            "mean_base_rate_brier": round(statistics.fmean(r[5] for r in rows), 6),
            "base_rate_recompute_max_abs_diff": round(max(abs(r[6]) for r in rows), 9),
            "ensemble_vs_base_rate": _analyse_series(rows, 3, horizon),
            "quant_vs_base_rate": _analyse_series(rows, 4, horizon),
            f"excluding_first_{WARMUP_DAYS}_days": (
                {"resolved_forecasts": len(late), "ensemble_vs_base_rate": _analyse_series(late, 3, horizon),
                 "quant_vs_base_rate": _analyse_series(late, 4, horizon)} if warm else "too few days left")}
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cipher_swarm power", description="paired Brier SD and minimum detectable difference")
    ap.add_argument("--scores", required=True)
    ap.add_argument("--data", required=True, help="what the scores came from (venue, window, synthetic or real)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    rep = analyse(a.scores, a.data)
    text = json.dumps(rep, indent=2)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
