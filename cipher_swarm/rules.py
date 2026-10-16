"""Deterministic interpretation rules and strategy constants.

PLACEHOLDERS: every threshold and constant below is a starting value, not a
tuned one. Set them from Cipher v2's own fee tier, leverage policy and backtests.

The verifier applies these same rules to recomputed metrics, so an agent's
*label* (its reading of the numbers) is checked, not just the numbers.
"""
from __future__ import annotations

# ---- strategy constants (Sleeve A cost model and short-leg risk) -------------
COSTS = {
    "round_trip_bps": 30.0,  # perp taker 5 + spot taker 10, in and out
    "hold_days": 14.0,       # assumed holding period to amortize entry/exit
}
LIQ = {
    "leverage": 3.0,         # isolated short perp leg
    "maint_margin": 0.005,
}
INTERVAL_H = {"binance": 8.0, "hyperliquid": 1.0}

THRESHOLDS = {
    "funding_candidate_apr_pct": 8.0,
    "funding_candidate_pos_frac": 0.8,
    "funding_avoid_pos_frac": 0.5,
    "trend_z": 1.0,
    "vol_expand": 1.5,
    "vol_contract": 0.67,
    "carry_harvest_net_apr_pct": 8.0,
    "carry_min_half_life_h": 72.0,
    "xvenue_spread_apr_pct": 5.0,
    "liq_safe_p168": 0.01,
    "liq_caution_p168": 0.05,
    "volfc_rising": 1.25,
    "volfc_falling": 0.8,
    "regime_z": 2.0,
    "oi_suspect_frac": 0.05,
}

TOPICS = ("funding", "trend", "vol", "carry", "xvenue", "liq", "volfc", "regime", "oi_check")
SLEEVE_A = ("funding", "carry", "xvenue", "liq", "oi_check")
SLEEVE_B = ("trend", "vol", "volfc", "regime", "oi_check")

TOPIC_TOOL = {
    "funding": "funding_stats", "trend": "trend_stats", "vol": "vol_stats",
    "carry": "carry_stats", "xvenue": "xvenue_stats", "liq": "liq_stats",
    "volfc": "volfc_stats", "regime": "regime_stats", "oi_check": "oi_check",
}
TOPIC_METRICS = {
    "funding": ("annualized_pct", "positive_frac"),
    "trend": ("return_pct", "z"),
    "vol": ("vol_ratio",),
    "carry": ("net_apr_pct", "funding_apr_pct", "breakeven_periods", "half_life_h", "basis_pct"),
    "xvenue": ("hl_apr_pct", "binance_apr_pct", "spread_apr_pct"),
    "liq": ("liq_distance_pct", "sigma_hourly_pct", "touch_prob_24h", "touch_prob_168h"),
    "volfc": ("yz_vol_pct", "cc_vol_pct", "garch_vol_pct", "har_vol_pct", "forecast_ratio"),
    "regime": ("vr_24", "vr_z", "hurst"),
    "oi_check": ("violation_frac", "max_excess_ratio", "oi_change_7d_pct"),
}
LABELS = {
    "funding": ("candidate", "neutral", "avoid"),
    "trend": ("trend_up", "trend_down", "range"),
    "vol": ("expanding", "contracting", "stable"),
    "carry": ("harvest", "marginal", "skip"),
    "xvenue": ("hl_richer", "binance_richer", "aligned"),
    "liq": ("safe", "caution", "unsafe"),
    "volfc": ("rising", "falling", "flat"),
    "regime": ("trending", "mean_reverting", "random_walk"),
    "oi_check": ("clean", "suspect", "unreliable"),
}
# Hard bounds the brief gate enforces on top of "finite number".
RANGES = {
    "positive_frac": (0.0, 1.0), "touch_prob_24h": (0.0, 1.0), "touch_prob_168h": (0.0, 1.0),
    "violation_frac": (0.0, 1.0), "liq_distance_pct": (0.0, 100.0), "hurst": (-1.0, 2.0),
    "breakeven_periods": (0.0, 9999.0), "half_life_h": (0.0, 9999.0 * 8), "vr_24": (0.0, 100.0),
}

T = THRESHOLDS


def label_funding(m):
    if m["annualized_pct"] >= T["funding_candidate_apr_pct"] and m["positive_frac"] >= T["funding_candidate_pos_frac"]:
        return "candidate"
    if m["annualized_pct"] <= 0 or m["positive_frac"] < T["funding_avoid_pos_frac"]:
        return "avoid"
    return "neutral"


def label_trend(m):
    return "trend_up" if m["z"] >= T["trend_z"] else "trend_down" if m["z"] <= -T["trend_z"] else "range"


def label_vol(m):
    if m["vol_ratio"] >= T["vol_expand"]:
        return "expanding"
    return "contracting" if m["vol_ratio"] <= T["vol_contract"] else "stable"


def label_carry(m):
    if m["net_apr_pct"] <= 0:
        return "skip"
    if m["net_apr_pct"] >= T["carry_harvest_net_apr_pct"] and m["half_life_h"] >= T["carry_min_half_life_h"]:
        return "harvest"
    return "marginal"


def label_xvenue(m):
    s = m["spread_apr_pct"]
    return "hl_richer" if s >= T["xvenue_spread_apr_pct"] else "binance_richer" if s <= -T["xvenue_spread_apr_pct"] else "aligned"


def label_liq(m):
    p = m["touch_prob_168h"]
    return "safe" if p < T["liq_safe_p168"] else "caution" if p < T["liq_caution_p168"] else "unsafe"


def label_volfc(m):
    r = m["forecast_ratio"]
    return "rising" if r >= T["volfc_rising"] else "falling" if r <= T["volfc_falling"] else "flat"


def label_regime(m):
    z = m["vr_z"]
    return "trending" if z >= T["regime_z"] else "mean_reverting" if z <= -T["regime_z"] else "random_walk"


def label_oi(m):
    f = m["violation_frac"]
    return "clean" if f == 0 else "suspect" if f < T["oi_suspect_frac"] else "unreliable"


LABELERS = {
    "funding": label_funding, "trend": label_trend, "vol": label_vol, "carry": label_carry,
    "xvenue": label_xvenue, "liq": label_liq, "volfc": label_volfc, "regime": label_regime,
    "oi_check": label_oi,
}

_RULES_TEXT = {
    "funding": f"'candidate' if annualized_pct>={T['funding_candidate_apr_pct']} and positive_frac>={T['funding_candidate_pos_frac']}; "
               f"'avoid' if annualized_pct<=0 or positive_frac<{T['funding_avoid_pos_frac']}; else 'neutral'.",
    "trend": f"'trend_up' if z>={T['trend_z']}, 'trend_down' if z<=-{T['trend_z']}, else 'range'.",
    "vol": f"'expanding' if vol_ratio>={T['vol_expand']}, 'contracting' if <={T['vol_contract']}, else 'stable'.",
    "carry": f"'skip' if net_apr_pct<=0; 'harvest' if net_apr_pct>={T['carry_harvest_net_apr_pct']} and "
             f"half_life_h>={T['carry_min_half_life_h']}; else 'marginal'.",
    "xvenue": f"'hl_richer' if spread_apr_pct>={T['xvenue_spread_apr_pct']}, 'binance_richer' if <=-{T['xvenue_spread_apr_pct']}, else 'aligned'.",
    "liq": f"'safe' if touch_prob_168h<{T['liq_safe_p168']}, 'caution' if <{T['liq_caution_p168']}, else 'unsafe'.",
    "volfc": f"'rising' if forecast_ratio>={T['volfc_rising']}, 'falling' if <={T['volfc_falling']}, else 'flat'.",
    "regime": f"'trending' if vr_z>={T['regime_z']}, 'mean_reverting' if vr_z<=-{T['regime_z']}, else 'random_walk'.",
    "oi_check": f"'clean' if violation_frac==0, 'suspect' if <{T['oi_suspect_frac']}, else 'unreliable'.",
}


def rules_text(topic: str | None = None) -> str:
    if topic:
        return f"{topic}: {_RULES_TEXT[topic]}"
    return " ".join(f"{t}: {_RULES_TEXT[t]}" for t in TOPICS)
