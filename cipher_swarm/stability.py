"""Label stability by resampling: how often does a cell keep its label on plausible alternative data?

The last `window_h` hours of each series are rebuilt from a stationary bootstrap (random blocks of
geometric length, mean `mean_block_h`), older history is left alone. For candles, each resampled hour
carries its own close-to-close return, opening gap and wick sizes, so OHLC stays internally consistent.
Funding, Hyperliquid funding and the premium are resampled the same way.

Labels that compare a recent stretch with what came before (trend over the last week, last-day vs
last-week volatility) would be destroyed by mixing the two stretches, so for those topics the candle
window is split into segments (rules.STABILITY['segments']) and each is bootstrapped only from its own
hours: the question becomes "would a different ordering and draw of these same kinds of hours still
give this label?", which is the bootstrap of the statistic itself. The share of resamples that
reproduce the original label is the cell's stability: 1.0 means the label is robust to the exact
sequence of recent events, around the label count's reciprocal means it is close to a coin flip.

Deterministic: every resample is seeded from (snapshot id, symbol, resample index).
"""
from __future__ import annotations

import math
import random
from functools import lru_cache

from . import quant as q
from .rules import LABELERS, STABILITY
from .tools import ToolError, compute_cell


class ResampledSnapshot:
    def __init__(self, base, symbol: str, seed: str, window_h: int, mean_block_h: float, segments=None):
        self.base, self.sym, self.seed = base, symbol, seed
        self.window_h, self.block = window_h, mean_block_h
        self.segments = tuple(segments or (window_h,))  # candle segments, newest first, resampled separately
        self.id, self.as_of, self.cutoff = f"{base.id}#rs", base.as_of, getattr(base, "cutoff", None)
        self._cache = {}

    def _rng(self, what):
        return random.Random(f"{self.seed}:{what}")

    def candles(self, symbol, n):
        if symbol != self.sym:
            return self.base.candles(symbol, n)
        if "c" not in self._cache:
            rows = self.base.candles(symbol, 10**7)
            w = min(sum(self.segments), len(rows) - 1)
            head, tail = rows[:len(rows) - w], rows[len(rows) - w:]
            pieces = []
            for k, (ts, o, h, l, c, v) in enumerate(tail):
                pc = rows[len(rows) - w + k - 1][4]
                pieces.append((math.log(o / pc), math.log(c / o), math.log(h / max(o, c)), math.log(min(o, c) / l), v))
            # each segment (oldest first here) is bootstrapped only from its own hours, so labels that contrast
            # a recent stretch with an older one keep that contrast; blocks shrink for short segments
            idx, start, rng = [], 0, self._rng("c")
            sizes = [x for x in reversed(self.segments)]
            sizes[0] -= sum(self.segments) - w  # short history: trim the oldest segment
            for size in sizes:
                size = max(0, min(size, len(pieces) - start))
                blk = min(self.block, max(1.0, size / 6))
                idx += [start + j for j in q.stationary_bootstrap(size, blk, rng)]
                start += size
            out, prev = list(head), head[-1][4]
            for (ts, *_), j in zip(tail, idx):
                g, oc, hu, ld, v = pieces[j]
                o = prev * math.exp(g)
                c = o * math.exp(oc)
                out.append((ts, o, max(o, c) * math.exp(hu), min(o, c) * math.exp(-ld), c, v))
                prev = c
            self._cache["c"] = out
        rows = self._cache["c"]
        return rows[-n:] if n < len(rows) else list(rows)

    def _values(self, name, symbol, n, getter, block):
        if symbol != self.sym:
            return getter(symbol, n)
        if name not in self._cache:
            rows = getter(symbol, 10**7)
            if rows:
                t_end = rows[-1][0]
                tail_i = [i for i, r in enumerate(rows) if r[0] > t_end - self.window_h * 3600]
                vals = [rows[i][1] for i in tail_i]
                idx = q.stationary_bootstrap(len(vals), block, self._rng(name))
                rows = rows[:tail_i[0]] + [(rows[i][0], vals[j]) + tuple(rows[i][2:]) for i, j in zip(tail_i, idx)] if tail_i else rows
            self._cache[name] = rows
        rows = self._cache[name]
        return rows[-n:] if n < len(rows) else list(rows)

    def funding(self, symbol, n):
        return self._values("f", symbol, n, self.base.funding, 6)

    def funding_hl(self, symbol, n):
        return self._values("fh", symbol, n, self.base.funding_hl, self.block)

    def premium(self, symbol, n):
        return self._values("p", symbol, n, self.base.premium, self.block)

    def oi(self, symbol, n):
        return self.base.oi(symbol, n)

    def predicted_funding(self, symbol, n):
        return self.base.predicted_funding(symbol, n)

    def taker(self, symbol, n):
        return self.base.taker(symbol, n)

    def hours_available(self, symbol):
        return self.base.hours_available(symbol)


def stability(snap, trading: list, symbol: str, topics=None, resamples: int = None) -> dict:
    topics = list(topics or STABILITY["topics"])
    B = resamples or STABILITY["resamples"]
    base_labels = {}
    for t in topics:
        try:
            base_labels[t] = LABELERS[t](compute_cell(snap, trading, t, symbol))
        except ToolError:
            pass
    hits = {t: 0 for t in base_labels}
    groups: dict = {}
    for t in base_labels:
        groups.setdefault(tuple(STABILITY["segments"].get(t, (STABILITY["window_h"],))), []).append(t)
    for segs, ts in groups.items():
        for b in range(B):
            rs = ResampledSnapshot(snap, symbol, f"{snap.id}:{symbol}:{b}:{segs}", STABILITY["window_h"],
                                   STABILITY["mean_block_h"], segs)
            for t in ts:
                try:
                    hits[t] += LABELERS[t](compute_cell(rs, trading, t, symbol)) == base_labels[t]
                except ToolError:
                    pass
    return {t: {"label": base_labels[t], "stability": round(hits[t] / B, 4)} for t in base_labels}


# ---------------------------------------------------------------- swarm role
def plan_children(symbols) -> list:
    return [{"idem_key": f"stability:{s}", "role": "stability", "payload": {"symbol": s}, "deps": ["synth"],
             "dep_policy": "all_terminal", "priority": 3} for s in symbols]


def stability_task(claim, ctx):
    from . import roles
    from .rules import LABEL_MARGIN, TOPICS
    from .snapshot import trading_symbols
    sym = claim.payload["symbol"]
    trading = trading_symbols(ctx.universe)
    cells = stability(ctx.snap, trading, sym)
    for t in TOPICS:
        try:
            m = compute_cell(ctx.snap, trading, t, sym)
        except ToolError:
            continue
        cells.setdefault(t, {"label": LABELERS[t](m), "stability": None})
        cells[t]["margin"] = round(LABEL_MARGIN[t](m), 4)
    return roles.Outcome({"symbol": sym, "cells": cells})


def collect(deps: dict) -> dict:
    """{symbol: {topic: {label, stability, margin}}} from finished stability tasks."""
    return {d["result"]["symbol"]: d["result"]["cells"] for k, d in deps.items()
            if k.startswith("stability:") and d["status"] == "done"}


HANDLERS = {"stability": stability_task}
