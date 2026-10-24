"""Read-only, allowlisted, deterministic data tools.

Least privilege is enforced here, not in the prompt:
  * a ToolBox only exposes the tools it was constructed with (per role/topic),
  * symbols outside the *trading* universe are refused (training-only symbols
    are exactly Cipher-1's symbol-mismatch failure mode),
  * tools are pure functions of the snapshot, so the verifier can re-run them
    and replay is exact.
Every result carries a source_id that findings must cite.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Callable

from . import quant as q
from .rules import COSTS, INTERVAL_H, LIQ, TOPIC_TOOL
from .snapshot import Snapshot

HOURS_PER_YEAR = 24 * 365


class ToolError(Exception):
    pass


def _logrets(closes: list[float]) -> list[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:])]


def _funding_window(snap: Snapshot, symbol: str, hours: float, history_h: float = 0) -> tuple:
    """Rates in the last `hours` (and optionally a longer history), with the symbol's own interval."""
    rows = snap.funding(symbol, int(max(hours, history_h)) + 2)  # interval >= 1h, so this always covers it
    if len(rows) < 3:
        raise ToolError("insufficient funding data")
    interval = q.infer_interval_h([t for t, _ in rows])
    last = rows[-1][0]
    recent = [r for t, r in rows if t > last - hours * 3600]
    history = [r for t, r in rows if t > last - history_h * 3600] if history_h else recent
    return recent, history, interval


def funding_stats(snap: Snapshot, symbol: str, hours: int = 168) -> dict:
    rates, _, interval = _funding_window(snap, symbol, hours)
    if len(rates) < max(3, hours / interval / 2):
        raise ToolError("insufficient funding data")
    mean = sum(rates) / len(rates)
    return {
        "periods": len(rates),
        "interval_h": interval,
        "annualized_pct": round(q.annualize_funding_pct(mean, interval), 6),
        "positive_frac": round(sum(1 for x in rates if x > 0) / len(rates), 6),
    }


def trend_stats(snap: Snapshot, symbol: str, bars: int = 168) -> dict:
    closes = [r[4] for r in snap.candles(symbol, bars + 1)]
    if len(closes) < bars // 2:
        raise ToolError("insufficient candle data")
    lr = _logrets(closes)
    s = statistics.pstdev(lr)
    window_vol = s * math.sqrt(len(lr))
    total = math.log(closes[-1] / closes[0])
    return {
        "bars": len(lr),
        "return_pct": round((closes[-1] / closes[0] - 1) * 100, 6),
        "z": round(total / window_vol, 6) if window_vol > 0 else 0.0,
    }


def vol_stats(snap: Snapshot, symbol: str, short: int = 24) -> dict:
    closes = [r[4] for r in snap.candles(symbol, 169)]
    if len(closes) < 100:
        raise ToolError("insufficient candle data")
    lr = _logrets(closes)
    s24, s168 = statistics.pstdev(lr[-short:]), statistics.pstdev(lr)
    ann = math.sqrt(HOURS_PER_YEAR) * 100
    return {
        "rv24_pct": round(s24 * ann, 6),
        "rv168_pct": round(s168 * ann, 6),
        "vol_ratio": round(s24 / s168, 6) if s168 > 0 else 0.0,
    }


def _r(x: float) -> float:
    return round(x, 6)


def _closes(snap: Snapshot, symbol: str, n: int, need: int) -> list[float]:
    closes = [r[4] for r in snap.candles(symbol, n)]
    if len(closes) < need:
        raise ToolError("insufficient candle data")
    return closes


def carry_stats(snap: Snapshot, symbol: str, hours: int = 168, hold_days: float = COSTS["hold_days"]) -> dict:
    """Sleeve A: is the funding carry worth it after costs, and how long does it tend to last?
    Uses the symbol's own funding interval (Binance runs 8h, 4h or 1h depending on the symbol)."""
    recent, history, interval = _funding_window(snap, symbol, hours, history_h=1440)
    if len(history) < 20 or len(recent) < 3:
        raise ToolError("insufficient funding data")
    mean = sum(recent) / len(recent)
    fund_apr = q.annualize_funding_pct(mean, interval)
    prem = [r[1] for r in snap.premium(symbol, 24)]
    if len(prem) < 12:
        raise ToolError("insufficient premium data")
    hl = q.half_life_periods(history)
    be = q.breakeven_periods(COSTS["round_trip_bps"], mean)
    return {
        "net_apr_pct": _r(fund_apr - q.amortized_cost_apr_pct(COSTS["round_trip_bps"], hold_days)),
        "funding_apr_pct": _r(fund_apr),
        "breakeven_h": _r(min(q.CAP, be * interval)),
        "half_life_h": _r(min(q.CAP, hl * interval)),
        "basis_pct": _r(sum(prem) / len(prem) * 100),
    }


def xvenue_stats(snap: Snapshot, symbol: str, hours: int = 168) -> dict:
    """Sleeve A: Hyperliquid vs Binance funding over the same recent window, both annualized."""
    hl = [r[1] for r in snap.funding_hl(symbol, hours)]
    if len(hl) < max(24, int(hours * 0.6)):
        raise ToolError("no Hyperliquid funding for this symbol (not listed or no data)")
    bn, _, bn_interval = _funding_window(snap, symbol, hours)
    if len(bn) < 3:
        raise ToolError("insufficient Binance funding data")
    hl_apr = q.annualize_funding_pct(sum(hl) / len(hl), INTERVAL_H["hyperliquid"])
    bn_apr = q.annualize_funding_pct(sum(bn) / len(bn), bn_interval)
    return {"hl_apr_pct": _r(hl_apr), "binance_apr_pct": _r(bn_apr), "spread_apr_pct": _r(hl_apr - bn_apr)}


def liq_stats(snap: Snapshot, symbol: str, vol_window: int = 168) -> dict:
    """Sleeve A risk: chance the short perp leg touches its liquidation price (driftless model)."""
    bars = [r[1:5] for r in snap.candles(symbol, vol_window + 1)]
    if len(bars) < min(100, vol_window):
        raise ToolError("insufficient candle data")
    cc = statistics.variance(q.log_returns([b[3] for b in bars]))
    sigma = max(q.yang_zhang_var(bars), cc) ** 0.5  # risk tool: take the more pessimistic estimator
    d = q.short_liq_distance(LIQ["leverage"], LIQ["maint_margin"])
    return {
        "liq_distance_pct": _r(d * 100),
        "sigma_hourly_pct": _r(sigma * 100),
        "touch_prob_24h": _r(q.touch_probability(d, sigma, 24)),
        "touch_prob_168h": _r(q.touch_probability(d, sigma, 168)),
        "touch_prob_168h_fat": _r(q.touch_probability_fat(d, sigma, 168)),
    }


def volfc_stats(snap: Snapshot, symbol: str, garch_window: int = 720) -> dict:
    """Sleeve B sizing: realized vol (Yang-Zhang, 7d) vs next-24h forecasts from GARCH(1,1) and HAR."""
    bars = [r[1:5] for r in snap.candles(symbol, 169)]
    closes = _closes(snap, symbol, 1441, 500)
    r = q.log_returns(closes)
    yz = q.annualized_vol_pct(q.yang_zhang_var(bars))
    cc = q.annualized_vol_pct(statistics.variance(r[-168:]))
    g = q.annualized_vol_pct(q.garch_horizon_var(q.garch11_fit(r[-garch_window:]), 24) / 24)
    h = q.annualized_vol_pct(q.har_forecast_var(r, 24) / 24)
    # Forecasts are close-to-close models, so compare them with close-to-close realized vol;
    # mixing in the range-based estimator would bake its bias into the label.
    return {
        "yz_vol_pct": _r(yz), "cc_vol_pct": _r(cc), "garch_vol_pct": _r(g), "har_vol_pct": _r(h),
        "forecast_ratio": _r(((g + h) / 2) / cc) if cc > 0 else 0.0,
    }


def regime_stats(snap: Snapshot, symbol: str, q_: int = 24) -> dict:
    """Sleeve B gate: are 30 days of hourly returns trending, mean-reverting or a random walk?
    q_ is the variance-ratio horizon; the metric keeps its name vr_24 for schema stability."""
    r = q.log_returns(_closes(snap, symbol, 721, 400))
    vr, z = q.variance_ratio(r, q_)
    return {"vr_24": _r(vr), "vr_z": _r(z), "hurst": _r(q.hurst_rs(r))}


def oi_check(snap: Snapshot, symbol: str, window: int = 168) -> dict:
    """Data integrity: open interest may not change by more than the volume traded (default 7 days, hourly)."""
    rows = snap.oi(symbol, window + 1)
    if len(rows) < 48:
        raise ToolError("insufficient open-interest data")
    oi, vol = [x[1] for x in rows], [x[2] for x in rows]
    out = q.oi_volume_violations(oi, vol)
    return {
        "violation_frac": _r(out["violation_frac"]),
        "max_excess_ratio": _r(out["max_excess_ratio"]),
        "oi_change_7d_pct": _r((oi[-1] / oi[0] - 1) * 100),
    }


def changepoint_stats(snap: Snapshot, symbol: str, hazard_h: float = 250.0, span: int = 336) -> dict:
    """Context: has hourly volatility changed recently? Bayesian online change-point detection
    (Adams-MacKay) on the last 14 days of returns; prior expected run between changes = hazard_h hours."""
    r = q.log_returns(_closes(snap, symbol, span + 1, span // 2))
    post = q.bocpd_var(r, hazard_h)
    rl_map = max(range(len(post)), key=post.__getitem__)
    return {
        "cp_prob_24h": _r(min(1.0, sum(post[:25]))),  # run length <= 24: the change happened within the last 24h
        "run_length_map": float(rl_map),
        "run_length_mean": _r(sum(i * p for i, p in enumerate(post))),
    }


def flow_stats(snap: Snapshot, symbol: str, window: int = 48, span: int = 336, step: int = 6) -> dict:
    """Context: early-warning signs in taker order flow. Imbalance = (buy - sell) / (buy + sell) per hour.
    Over rolling `window`-hour windows (every `step` hours, last 14 days), rising variance and rising lag-1
    autocorrelation ("critical slowing down") are measured by Kendall's tau against time."""
    rows = snap.taker(symbol, span)
    if len(rows) < span // 2:
        raise ToolError("insufficient taker-flow data")
    x = [(b - s_) / (b + s_) if b + s_ > 0 else 0.0 for _, b, s_ in rows]
    vs, acs = [], []
    for end in range(window, len(x) + 1, step):
        w = x[end - window:end]
        vs.append(statistics.pvariance(w))
        acs.append(q.lag1_autocorr(w))
    if len(vs) < 8:
        raise ToolError("insufficient taker-flow data")
    t = list(range(len(vs)))
    tv, ta = q.kendall_tau(t, vs), q.kendall_tau(t, acs)
    return {
        "tau_var": _r(tv),
        "tau_ac1": _r(ta),
        "ews_score": _r((tv + ta) / 2),
        "imbalance_24h": _r(statistics.fmean(x[-24:])),
    }


def events_since(snap: Snapshot, symbol: str, hours: int = 24) -> dict:
    """Collector log for the symbol over the last `hours`: rows fetched in (as_of - hours, as_of] only, so a replay
    sees exactly what a live run at the same as_of saw. Gaps (failed, missed or skipped fetches) are counted, never
    hidden. Row ids are returned so a finding can cite the row it relies on."""
    if not snap.has_log():
        raise ToolError("no collector log in this snapshot")
    since = snap.as_of - hours * 3600
    ctx = snap.log("log_asset_ctx", symbol, since)
    pred = snap.log("log_predicted", symbol, since)
    gaps = snap.log("log_no_data", symbol, since)
    if not (ctx or pred or gaps):
        raise ToolError(f"no collector rows for {symbol} in the last {hours}h")
    oi = [r[4] for r in ctx if r[4] is not None]
    out = {
        "window_h": hours,
        "observations": len(ctx),
        "predicted_observations": len(pred),
        "no_data_rows": len(gaps),
        "no_data_reasons": sorted({r[5].split(":")[0] for r in gaps}),
        "expected_slots": int(hours * 2),  # the collector runs every 30 minutes
        "oi_change_pct": _r((oi[-1] / oi[0] - 1) * 100) if len(oi) > 1 and oi[0] else None,
        "last_fetched_at": max([r[3] for r in ctx] + [r[3] for r in pred] + [r[4] for r in gaps]),
        "rows": [f"log_asset_ctx:{r[0]}" for r in ctx[-10:]] + [f"log_predicted:{r[0]}" for r in pred[-5:]]
                + [f"log_no_data:{r[0]}" for r in gaps[-10:]],
    }
    if ctx:
        last = ctx[-1]
        out.update(funding_last=last[5], premium_last=last[6], mark_px_last=last[7])
    if pred:
        out.update(predicted_rate_last=pred[-1][5], predicted_next_ts=pred[-1][7])
    return out


def calendar_ahead(snap: Snapshot, symbol: str, hours: int = 168) -> dict:
    """Scheduled events that apply to the symbol and fall in the next `hours`, counting only rows already known at
    as_of (known_since <= as_of). `sourced` events come from a page that lists dates; `sourced_by_rule` events are dates
    derived from a rule a page states (basis "rule"). Unsourced rows are skipped and counted. If the snapshot was built
    with a lead-time assumption the result says so (`assumption`) and says that it is an assumption."""
    from .econ_calendar import applies
    if not snap.has_calendar():
        raise ToolError("no calendar in this snapshot")
    rows = [r for r in snap.calendar(snap.as_of, snap.as_of + hours * 3600) if applies(r[2], symbol)]
    ok = [r for r in rows if r[6] in ("sourced", "sourced_by_rule")]
    out = {"window_h": hours,
           "events": [{"id": r[0], "kind": r[1], "event_ts": r[3], "precision": r[4], "status": r[6],
                       "basis": "rule" if r[6] == "sourced_by_rule" else "page",
                       "hours_ahead": _r(max(0.0, (r[3] - snap.as_of) / 3600)), "date_changed": bool(r[10])} for r in ok],
           "n": len(ok), "unsourced_skipped": len(rows) - len(ok), "assumption": snap.meta.get("calendar_assumption")}
    if out["assumption"]:
        out["assumption_note"] = ("ASSUMPTION: these events' known_since was set to their date minus the lead time, "
                                  "not to a publication date; events whose date changed between retrievals are excluded: "
                                  + snap.meta.get("calendar_excluded_date_changed", "[]"))
    return out


@dataclass(frozen=True)
class ToolSpec:
    fn: Callable
    description: str


REGISTRY = {
    "funding_stats": ToolSpec(funding_stats, "Annualized mean funding rate (percent) and share of positive periods over the last 21 funding periods."),
    "trend_stats": ToolSpec(trend_stats, "Return (percent) and z-score of the move over the last 168 hourly bars."),
    "vol_stats": ToolSpec(vol_stats, "24h vs 7d realized volatility and their ratio."),
    "carry_stats": ToolSpec(carry_stats, "Funding carry net of round-trip costs, break-even hours, funding half-life and basis."),
    "xvenue_stats": ToolSpec(xvenue_stats, "Hyperliquid vs Binance funding, annualized, and their spread."),
    "liq_stats": ToolSpec(liq_stats, "Probability the short perp leg touches its liquidation price within 24h and 7d (normal and fat-tailed)."),
    "volfc_stats": ToolSpec(volfc_stats, "Realized vol (Yang-Zhang and close-to-close, 7d) vs GARCH(1,1) and HAR next-24h forecasts."),
    "regime_stats": ToolSpec(regime_stats, "Variance ratio test and Hurst exponent on 30 days of hourly returns."),
    "oi_check": ToolSpec(oi_check, "Checks open interest against traded volume for misreporting."),
    "changepoint_stats": ToolSpec(changepoint_stats, "Bayesian change-point detection on 14 days of hourly returns: "
                                                     "probability volatility changed in the last 24h, most likely hours since the last change."),
    "flow_stats": ToolSpec(flow_stats, "Early-warning trend in taker order-flow imbalance: Kendall tau of rolling variance "
                                       "and lag-1 autocorrelation over 14 days."),
    "events_since": ToolSpec(events_since, "Collector log for the last 24h: open interest change, funding, premium, "
                                           "predicted funding, and every no-data gap, with row ids to cite."),
    "calendar_ahead": ToolSpec(calendar_ahead, "Sourced scheduled events (FOMC, CPI, options expiry) in the next 168h "
                                               "that were already known at the snapshot time."),
}


class ToolBox:
    def __init__(self, snap: Snapshot, trading_symbols: list[str], allowed: set[str]):
        unknown = allowed - set(REGISTRY)
        if unknown:
            raise ValueError(f"unknown tools {unknown}")
        self.snap = snap
        self.trading = set(trading_symbols)
        self.allowed = set(allowed)

    def source_id(self, name: str, symbol: str) -> str:
        return f"{name}:{symbol}@{self.snap.id}"

    def specs(self) -> list[dict]:
        return [
            {"type": "function", "function": {
                "name": n, "description": REGISTRY[n].description,
                "parameters": {"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]},
            }}
            for n in sorted(self.allowed)
        ]

    def call(self, name: str, args: dict) -> dict:
        if name not in self.allowed:
            raise ToolError(f"tool {name!r} is not permitted here")
        if not isinstance(args, dict) or set(args) != {"symbol"} or not isinstance(args["symbol"], str):
            raise ToolError("args must be exactly {'symbol': str}")
        sym = args["symbol"]
        if sym not in self.trading:
            raise ToolError(f"symbol {sym!r} is not in the trading universe")
        return {"source_id": self.source_id(name, sym), "data": REGISTRY[name].fn(self.snap, sym)}


def compute_cell(snap: Snapshot, trading: list[str], topic: str, symbol: str) -> dict:
    """Independent recomputation used by the verifier and the reference brief."""
    box = ToolBox(snap, trading, set(REGISTRY))
    return box.call(TOPIC_TOOL[topic], {"symbol": symbol})["data"]


def compute_cell_params(snap: Snapshot, trading: list[str], topic: str, symbol: str, params: dict) -> dict:
    """Recompute a cell with challenger-chosen parameters. Only allowlisted (param, value) pairs."""
    from .rules import PERTURBATIONS
    allowed = PERTURBATIONS.get(topic, {})
    for k, v in params.items():
        if k not in allowed or v not in allowed[k]:
            raise ToolError(f"perturbation {k}={v!r} not allowed for {topic}")
    if symbol not in set(trading):
        raise ToolError(f"symbol {symbol!r} is not in the trading universe")
    return REGISTRY[TOPIC_TOOL[topic]].fn(snap, symbol, **params)
