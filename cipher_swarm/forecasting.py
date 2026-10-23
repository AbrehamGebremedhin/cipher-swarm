"""Scored forecasts: the feedback loop the swarm was missing.

Each run makes probability forecasts with fixed horizons. They are committed to the ledger before
anything is known (pre-registration), and a resolver scores them later against what actually
happened. Every question is defined so that both the forecast baseline and the outcome are pure
functions of snapshot data, so they are recomputable and cannot be argued with.

Questions (per symbol):
  fund_hi       Will Binance funding over the next 72h average at least the carry's cost-break-even APR?
  up_7d         Will the close 168h from now be above the close now?
  vol_up_24h    Will realized volatility over the next 24h exceed the last 7 days' realized volatility?
  liq_touch_7d  Will an hourly high touch the short leg's estimated liquidation level within 168h? A barrier-touch
                target on traded highs against a level fixed at t0, not a margin breach: Hyperliquid liquidates
                on mark price, account equity and margin mode, none of which this label models.

Interval forecast (conformal):
  vol24         An 80% range for next-24h realized volatility, split-conformal on this coin's own
                recent forecast errors, plus a Robbins-Monro offset learned from past coverage (TCP-RM).
"""
from __future__ import annotations

import math
import statistics
from typing import Optional

from . import quant as q
from .rules import COSTS, LIQ
from .snapshot import Snapshot

H = 3600
QTYPES = {
    "fund_hi": {"horizon_h": 72, "text": "Will {venue} funding on {sym} over the next 72h average at least {thr:.2f}% APR "
                                         "(the carry's break-even after costs)?"},
    "up_7d": {"horizon_h": 168, "text": "Will {sym}'s close 168 hours from now be above its close now?"},
    "vol_up_24h": {"horizon_h": 24, "text": "Will {sym}'s realized volatility over the next 24h exceed its last-7-day realized volatility?"},
    "liq_touch_7d": {"horizon_h": 168, "text": "Will {sym}'s hourly high reach {lvl:.6g} within 168 hours? This is a barrier touch "
                                              "at the 3x short leg's estimated liquidation level, not a margin-breach check."},
}
VOL_ALPHA = 0.2  # 80% intervals
VOL_ORIGINS = 30
ANN_DAYS = 365


class NotEnoughData(Exception):
    pass


def _closes(snap: Snapshot, sym: str, n: int) -> list[tuple]:
    rows = snap.candles(sym, n)
    if len(rows) < min(n, 200):
        raise NotEnoughData(f"{sym}: only {len(rows)} candles")
    return rows


def _norm_sf(x: float) -> float:
    return 1.0 - q.norm_cdf(x)


# ---------------------------------------------------------------- baselines
def predicted_next(snap: Snapshot, sym: str, venue: Optional[str] = None) -> Optional[tuple]:
    """Latest predicted rate for a settlement that has not happened yet: (rate, next_ts, observed_ts)."""
    rows = [r for r in snap.predicted_funding(sym, 48) if r[1] == (venue or snap.venue.lower())]
    if not rows:
        return None
    ts, _, rate, _, next_ts = rows[-1]
    return (rate, next_ts, ts) if next_ts > snap.as_of else None


def fund_hi(snap: Snapshot, sym: str, use_predicted: bool = True) -> dict:
    rows = snap.funding(sym, 1442)
    if len(rows) < 30:
        raise NotEnoughData(f"{sym}: funding history too short")
    interval = q.infer_interval_h([t for t, _ in rows])
    rates = [r for _, r in rows]
    mu, b, sd = q.ar1_fit(rates)
    k = max(1, round(72 / interval))
    pred = predicted_next(snap, sym) if use_predicted else None
    if pred and k > 1 and pred[1] <= snap.as_of + 72 * H:
        # The first settlement in the window is mostly known: the venue's running estimate converges to it as the
        # interval elapses, so its uncertainty is the AR innovation scaled by the share of the interval still to go.
        x1 = pred[0]
        frac = min(1.0, max(0.0, (pred[1] - snap.as_of) / (interval * H)))
        m_rest, s_rest = q.ar1_mean_forecast(x1, mu, b, sd, k - 1)
        prop = 1 + (b * (1 - b ** (k - 1)) / (1 - b) if abs(b) < 1 else k - 1)  # how x1's error carries forward
        m = (x1 + (k - 1) * m_rest) / k
        s = math.sqrt(((k - 1) * s_rest) ** 2 + (sd * frac * prop) ** 2) / k
        src = "predicted+ar1"
    else:
        m, s = q.ar1_mean_forecast(rates[-1], mu, b, sd, k)
        src = "ar1"
    thr_apr = q.amortized_cost_apr_pct(COSTS["round_trip_bps"], COSTS["hold_days"])
    thr_rate = thr_apr / 100 / (24 * ANN_DAYS / interval)
    p = (1.0 if m >= thr_rate else 0.0) if s <= 0 else _norm_sf((thr_rate - m) / s)
    ctx = {"ar1_b": round(b, 4), "forecast_apr_pct": round(m * 24 * ANN_DAYS / interval * 100, 4), "source": src}
    if pred:
        ctx["predicted_next_apr_pct"] = round(pred[0] * 24 * ANN_DAYS / interval * 100, 4)
    return {"p": p, "params": {"interval_h": interval, "thr_apr_pct": round(thr_apr, 6)},
            "context": ctx, "text_args": {"thr": thr_apr}}


def up_7d(snap: Snapshot, sym: str) -> dict:
    closes = [r[4] for r in _closes(snap, sym, 24 * 60 + 1)]
    blocks = [math.log(closes[i] / closes[i - 168]) for i in range(len(closes) - 1, 167, -168)]  # newest first
    if len(blocks) < 3:
        raise NotEnoughData(f"{sym}: too few weekly blocks")
    pairs = list(zip(blocks[1:], blocks[:-1]))  # (older, newer)
    agree = sum(1 for a, b2 in pairs if (a > 0) == (b2 > 0))
    persist = (agree + 5) / (len(pairs) + 10)  # shrink toward a coin flip
    p = persist if blocks[0] > 0 else 1 - persist
    return {"p": p, "params": {"close_t0": closes[-1]},
            "context": {"last_7d_return_pct": round((math.exp(blocks[0]) - 1) * 100, 4), "persistence": round(persist, 4)},
            "text_args": {}}


def _har_errors(rets: list[float], origins: int) -> list[float]:
    """log(realized next-24h variance / HAR forecast) at past origins, oldest first; all fully known."""
    errs = []
    n = len(rets)
    for k in range(origins, 0, -1):
        cut = n - 24 * k
        if cut < 168 + 24 + 50 + 1:
            continue
        f = q.har_forecast_var(rets[:cut], 24)
        realized = sum(x * x for x in rets[cut:cut + 24])
        if f > 0 and realized > 0:
            errs.append(math.log(realized / f))
    return errs


def vol_up_24h(snap: Snapshot, sym: str, rm_offset: float = 0.0) -> dict:
    closes = [r[4] for r in _closes(snap, sym, 24 * 60 + 1)]
    rets = q.log_returns(closes)
    f = q.har_forecast_var(rets, 24)
    ref = statistics.fmean(x * x for x in rets[-168:]) * 24
    errs = _har_errors(rets, VOL_ORIGINS)
    if len(errs) < 10 or f <= 0 or ref <= 0:
        raise NotEnoughData(f"{sym}: not enough history to calibrate")
    lf, lref = math.log(f), math.log(ref)
    # probability from this coin's own recent forecast errors (empirical, shrunk toward 0.5)
    hits = sum(1 for e in errs if lf + e > lref)
    p = (hits + 1) / (len(errs) + 2)
    med = statistics.median(errs)
    width = q.conformal_quantile([abs(e - med) for e in errs], VOL_ALPHA) + rm_offset
    width = max(0.0, width)
    lo_var, hi_var = math.exp(lf + med - width), math.exp(lf + med + width)
    ann = lambda v24: math.sqrt(v24 * ANN_DAYS) * 100
    return {"p": p, "params": {"ref_vol_pct": round(ann(ref), 6)},
            "context": {"har_forecast_vol_pct": round(ann(f), 4), "ref_vol_pct": round(ann(ref), 4), "calib_n": len(errs)},
            "interval": {"kind": "vol24", "lo": round(ann(lo_var), 6), "hi": round(ann(hi_var), 6), "nominal": 1 - VOL_ALPHA,
                         "rm_offset": rm_offset},
            "text_args": {}}


def liq_touch_7d(snap: Snapshot, sym: str) -> dict:
    """Barrier-touch target: does any hourly high in (t0, t0+168h] reach close_t0 * (1 + d), d being the 3x
    isolated short's liquidation distance from rules.LIQ? It is not a margin breach: a real liquidation depends on
    mark price (not traded highs), equity after funding and fees, and margin mode.

    TODO(margin-breach): add a separate margin-breach target (mark-price path, funding-adjusted equity, the venue's
    maintenance schedule) as its own question type, scored on its own; see docs/REVIEW.md. Not built yet."""
    from .tools import liq_stats
    m = liq_stats(snap, sym)
    close = snap.candles(sym, 1)[-1][4]
    d = q.short_liq_distance(LIQ["leverage"], LIQ["maint_margin"])
    p = max(m["touch_prob_168h"], m["touch_prob_168h_fat"])
    return {"p": p, "params": {"level": close * (1 + d), "close_t0": close},
            "context": {"sigma_hourly_pct": m["sigma_hourly_pct"], "liq_distance_pct": m["liq_distance_pct"]},
            "text_args": {"lvl": close * (1 + d)}}


BASELINES = {"fund_hi": fund_hi, "up_7d": up_7d, "vol_up_24h": vol_up_24h, "liq_touch_7d": liq_touch_7d}


def quant_forecast(snap: Snapshot, sym: str, qtype: str, rm_offset: float = 0.0, use_predicted: bool = True) -> dict:
    fn = BASELINES[qtype]
    out = (fn(snap, sym, rm_offset) if qtype == "vol_up_24h" else fn(snap, sym, use_predicted) if qtype == "fund_hi"
           else fn(snap, sym))
    p = min(0.99, max(0.01, out["p"]))
    rec = {"qid": f"{sym}:{qtype}", "symbol": sym, "qtype": qtype, "t0": snap.as_of,
           "horizon_h": QTYPES[qtype]["horizon_h"], "params": out["params"], "p_quant": round(p, 6),
           "context": out["context"], "venue": snap.venue,
           "text": QTYPES[qtype]["text"].format(sym=sym, venue=snap.venue, **out["text_args"])}
    if "interval" in out:
        rec["interval"] = out["interval"]
    return rec


# ---------------------------------------------------------------- resolution
RESOLVE_GRACE_H = 72  # how long past the horizon a window whose last rows are missing is retried before it is censored


def _gap(full: Snapshot, end: float, tail_missing: bool, why: str) -> dict:
    """No label. Rows missing at the end of the window may still arrive in a later snapshot: retry until the
    grace period has passed. Rows missing anywhere else will not: censored (stored as unresolvable)."""
    if tail_missing and full.as_of - end < RESOLVE_GRACE_H * H:
        return {"retry": why}
    return {"unresolvable": why, "censored": True}


def _bar_gap(full: Snapshot, rows: list, start: float, end: float) -> Optional[dict]:
    """Hourly bars stamped with their open time covering (start, end]: one bar per hour, the first opening at
    start and the last closing at end. None if complete, else the retry or censored outcome."""
    first, last = math.ceil(start / H) * H, math.floor(end / H) * H - H
    need = int((last - first) // H) + 1
    if rows and rows[0][0] == first and rows[-1][0] == last and len(rows) == need:
        return None
    return _gap(full, end, not rows or rows[-1][0] < last, f"{len(rows)} of {need} hourly bars in the window")


def _funding_gap(full: Snapshot, rows: list, start: float, end: float, interval_h: float) -> Optional[dict]:
    """Settlements covering (start, end]: none further than one interval from either end or from each other."""
    step = interval_h * H
    if rows and rows[0][0] - start <= step and end - rows[-1][0] < step and \
            all(b[0] - a[0] <= step for a, b in zip(rows, rows[1:])):
        return None
    return _gap(full, end, not rows or end - rows[-1][0] >= step,
                f"{len(rows)} funding settlements in the window, expected one every {interval_h:g}h")


def resolve(full: Snapshot, f: dict) -> Optional[dict]:
    """Outcome of one forecast from a later (or full) snapshot; None if the horizon has not passed yet.

    A label needs a complete window with the right endpoints. Otherwise the outcome is {"retry": why} (the last
    rows may still arrive; see RESOLVE_GRACE_H) or {"unresolvable": why, "censored": True}, never a label."""
    t0, end = f["t0"], f["t0"] + f["horizon_h"] * H
    if end > full.as_of:
        return None
    sym, qt, prm = f["symbol"], f["qtype"], f["params"]
    if qt == "fund_hi":
        rows = full.window("funding", "ts, rate", sym, t0, end)
        gap = _funding_gap(full, rows, t0, end, prm["interval_h"])
        if gap:
            return gap
        apr = statistics.fmean(r for _, r in rows) * (24 * ANN_DAYS / prm["interval_h"]) * 100
        return {"y": int(apr >= prm["thr_apr_pct"]), "realized": {"funding_apr_pct": round(apr, 6), "n": len(rows)}}
    if qt == "up_7d":
        rows = full.window("candles", "ts, c", sym, t0, end)
        gap = _bar_gap(full, rows, t0, end)
        if gap:
            return gap
        return {"y": int(rows[-1][1] > prm["close_t0"]), "realized": {"close_end": rows[-1][1]}}
    if qt == "vol_up_24h":
        rows = full.window("candles", "ts, c", sym, t0 - H, end)  # include the bar ending at t0 for the first return
        gap = _bar_gap(full, rows, t0 - H, end)
        if gap:
            return gap
        closes = [c for _, c in rows]
        rets = q.log_returns(closes)[-24:]
        v24 = sum(x * x for x in rets) * 24 / len(rets)
        vol = math.sqrt(v24 * ANN_DAYS) * 100
        out = {"y": int(vol > prm["ref_vol_pct"]), "realized": {"vol24_pct": round(vol, 6)}}
        if "interval" in f:
            out["covered"] = int(f["interval"]["lo"] <= vol <= f["interval"]["hi"])
        return out
    if qt == "liq_touch_7d":
        rows = full.window("candles", "ts, h", sym, t0, end)
        gap = _bar_gap(full, rows, t0, end)
        if gap:
            return gap
        hi = max(h for _, h in rows)
        return {"y": int(hi >= prm["level"]), "realized": {"max_high": hi}}
    raise ValueError(qt)
