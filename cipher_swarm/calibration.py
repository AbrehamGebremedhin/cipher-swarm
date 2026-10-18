"""Calibration report for a scoreboard: is the forecaster better than predicting the base rate?

The benchmark is causal: at each cut-off the base rate uses only outcomes whose horizon had already ended.
Comparing against the whole-sample base rate would use the outcomes being scored, which no real forecaster has.

Per question type, over the forecasts that have at least `min_n` known outcomes:
  - paired Brier difference (ensemble minus causal base rate; negative = the forecaster is better),
  - a moving-block bootstrap interval for it, resampling cut-offs (forecasts at one cut-off share the market,
    and long horizons overlap across neighbouring cut-offs, so forecasts are not independent trials),
  - a table of predicted probability against observed frequency.
"""
from __future__ import annotations

import collections
import random
import statistics
from typing import Optional

from .scoreboard import Scoreboard, causal_base_rates

BINS = (0.0, 0.05, 0.2, 0.5, 1.0000001)


def block_bootstrap_ci(xs: list, block: int, boot: int, seed: int) -> Optional[tuple]:
    """95% interval for the mean of xs (ordered in time), resampling moving blocks of `block` values."""
    n = len(xs)
    if n < 2 * block:
        return None
    rng, means = random.Random(seed), []
    for _ in range(boot):
        s: list = []
        while len(s) < n:
            i = rng.randrange(n - block + 1)
            s += xs[i:i + block]
        means.append(statistics.fmean(s[:n]))
    means.sort()
    return means[int(0.025 * boot)], means[min(boot - 1, int(0.975 * boot))]


def buckets(pairs: list, bins: tuple = BINS) -> list:
    out = []
    for lo, hi in zip(bins, bins[1:]):
        b = [(p, y) for p, y in pairs if lo <= p < hi]
        if b:
            out.append({"lo": lo, "hi": min(hi, 1.0), "n": len(b), "mean_p": round(statistics.fmean(p for p, _ in b), 4),
                        "freq": round(statistics.fmean(y for _, y in b), 4)})
    return out


def report(scores_path: str, min_n: int = 100, block: int = 3, boot: int = 5000, seed: int = 7) -> dict:
    board = Scoreboard(scores_path)
    try:
        qtypes = [r[0] for r in board.db.execute("SELECT DISTINCT qtype FROM forecasts WHERE resolved=1 ORDER BY qtype")]
        out = {"min_n": min_n, "block": block, "boot": boot, "qtypes": {}}
        for qt in qtypes:
            rows = board.db.execute("SELECT t0, horizon_h, y, p_final FROM forecasts WHERE resolved=1 AND qtype=?"
                                    " ORDER BY t0", (qt,)).fetchall()
            base = causal_base_rates([r[:3] for r in rows], min_n)
            per_cut, pairs = collections.defaultdict(list), []
            for (t0, _, y, p), pb in zip(rows, base):
                if pb is not None:
                    per_cut[t0].append(((p - y) ** 2, (pb - y) ** 2))
                    pairs.append((p, y))
            if not pairs:
                out["qtypes"][qt] = {"n": 0, "note": f"fewer than {min_n} resolved outcomes at every cut-off"}
                continue
            cuts = sorted(per_cut)
            diffs = [statistics.fmean(m - c for m, c in per_cut[t]) for t in cuts]
            ci = block_bootstrap_ci(diffs, block, boot, seed)
            out["qtypes"][qt] = {
                "n": len(pairs), "cutoffs": len(cuts), "positives": sum(y for _, y in pairs),
                "model_brier": round(statistics.fmean(statistics.fmean(m for m, _ in per_cut[t]) for t in cuts), 4),
                "causal_base_rate_brier": round(statistics.fmean(statistics.fmean(c for _, c in per_cut[t]) for t in cuts), 4),
                "diff": round(statistics.fmean(diffs), 4),
                "ci95": None if ci is None else [round(ci[0], 4), round(ci[1], 4)],
                "verdict": _verdict(ci),
                "buckets": buckets(pairs),
            }
        return out
    finally:
        board.close()


def _verdict(ci: Optional[tuple]) -> str:
    if ci is None:
        return "too few cut-offs for an interval"
    if ci[0] > 0:
        return "worse than the base rate"
    if ci[1] < 0:
        return "better than the base rate"
    return "cannot tell"
