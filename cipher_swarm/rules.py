"""Deterministic interpretation rules and strategy constants.

PLACEHOLDERS: every threshold and constant below is a starting value, not a
tuned one. Set them from Cipher v2's own fee tier, leverage policy and backtests.

The verifier applies these same rules to recomputed metrics, so an agent's
*label* (its reading of the numbers) is checked, not just the numbers.
"""
from __future__ import annotations

# ---- strategy constants (Sleeve A cost model and short-leg risk) -------------
# Fees are per side, in basis points, for a regular (VIP 0) Binance account paying taker on both legs:
# USDS-M perp taker 0.05% (checked on Binance's fee page, 2026-10-18); spot taker 0.10% (standard rate, not
# re-checked). BNB discounts (10% on futures) are NOT applied. A higher tier lowers these; change them here.
FEES_BPS = {"perp_taker": 5.0, "spot_taker": 10.0}
COSTS = {
    # enter and exit both legs: 2 * (perp + spot) = 30 bps
    "round_trip_bps": 2 * (FEES_BPS["perp_taker"] + FEES_BPS["spot_taker"]),
    "hold_days": 14.0,       # assumed holding period to amortize entry/exit (a guess, not Cipher v2 policy)
}
LIQ = {
    "leverage": 3.0,         # isolated short perp leg
    "maint_margin": 0.005,
}
INTERVAL_H = {"hyperliquid": 1.0}  # Binance intervals vary per symbol and are inferred from the data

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
    "cp_fresh_prob": 0.5,
    "cp_recent_h": 168.0,
    "ews_warning": 0.5,
    "ews_elevated": 0.25,
}

TOPICS = ("funding", "trend", "vol", "carry", "xvenue", "liq", "volfc", "regime", "oi_check", "changepoint", "flow")
# changepoint and flow are context: reported and verified, but no allocation rule reads them
SLEEVE_A = ("funding", "carry", "xvenue", "liq", "oi_check")
SLEEVE_B = ("trend", "vol", "volfc", "regime", "oi_check")

TOPIC_TOOL = {
    "funding": "funding_stats", "trend": "trend_stats", "vol": "vol_stats",
    "carry": "carry_stats", "xvenue": "xvenue_stats", "liq": "liq_stats",
    "volfc": "volfc_stats", "regime": "regime_stats", "oi_check": "oi_check",
    "changepoint": "changepoint_stats", "flow": "flow_stats",
}
TOPIC_METRICS = {
    "funding": ("annualized_pct", "positive_frac"),
    "trend": ("return_pct", "z"),
    "vol": ("vol_ratio",),
    "carry": ("net_apr_pct", "funding_apr_pct", "breakeven_h", "half_life_h", "basis_pct"),
    "xvenue": ("hl_apr_pct", "binance_apr_pct", "spread_apr_pct"),
    "liq": ("liq_distance_pct", "sigma_hourly_pct", "touch_prob_24h", "touch_prob_168h", "touch_prob_168h_fat"),
    "volfc": ("yz_vol_pct", "cc_vol_pct", "garch_vol_pct", "har_vol_pct", "forecast_ratio"),
    "regime": ("vr_24", "vr_z", "hurst"),
    "oi_check": ("violation_frac", "max_excess_ratio", "oi_change_7d_pct"),
    "changepoint": ("cp_prob_24h", "run_length_map", "run_length_mean"),
    "flow": ("tau_var", "tau_ac1", "ews_score", "imbalance_24h"),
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
    "changepoint": ("fresh_break", "recent_break", "stable"),
    "flow": ("warning", "elevated", "calm"),
}
# Hard bounds the brief gate enforces on top of "finite number".
RANGES = {
    "positive_frac": (0.0, 1.0), "touch_prob_24h": (0.0, 1.0), "touch_prob_168h": (0.0, 1.0),
    "violation_frac": (0.0, 1.0), "liq_distance_pct": (0.0, 100.0), "hurst": (-1.0, 2.0), "mc_liq_prob": (0.0, 1.0),
    "breakeven_h": (0.0, 9999.0), "half_life_h": (0.0, 9999.0), "vr_24": (0.0, 100.0), "touch_prob_168h_fat": (0.0, 1.0),
    "cp_prob_24h": (0.0, 1.0), "run_length_map": (0.0, 10000.0), "run_length_mean": (0.0, 10000.0),
    "tau_var": (-1.0, 1.0), "tau_ac1": (-1.0, 1.0), "ews_score": (-1.0, 1.0), "imbalance_24h": (-1.0, 1.0),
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
    # Label on the worse of the two: fat tails dominate far from the liquidation price, while at the same
    # variance the normal puts more weight on moderate moves. Taking the max is conservative in both regions.
    p = max(m["touch_prob_168h"], m["touch_prob_168h_fat"])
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


def label_changepoint(m):
    if m["cp_prob_24h"] >= T["cp_fresh_prob"]:
        return "fresh_break"
    return "recent_break" if m["run_length_map"] < T["cp_recent_h"] else "stable"


def label_flow(m):
    e = m["ews_score"]
    return "warning" if e >= T["ews_warning"] else "elevated" if e >= T["ews_elevated"] else "calm"


LABELERS = {
    "funding": label_funding, "trend": label_trend, "vol": label_vol, "carry": label_carry,
    "xvenue": label_xvenue, "liq": label_liq, "volfc": label_volfc, "regime": label_regime,
    "oi_check": label_oi, "changepoint": label_changepoint, "flow": label_flow,
}

_RULES_TEXT = {
    "funding": f"'candidate' if annualized_pct>={T['funding_candidate_apr_pct']} and positive_frac>={T['funding_candidate_pos_frac']}; "
               f"'avoid' if annualized_pct<=0 or positive_frac<{T['funding_avoid_pos_frac']}; else 'neutral'.",
    "trend": f"'trend_up' if z>={T['trend_z']}, 'trend_down' if z<=-{T['trend_z']}, else 'range'.",
    "vol": f"'expanding' if vol_ratio>={T['vol_expand']}, 'contracting' if <={T['vol_contract']}, else 'stable'.",
    "carry": f"'skip' if net_apr_pct<=0; 'harvest' if net_apr_pct>={T['carry_harvest_net_apr_pct']} and "
             f"half_life_h>={T['carry_min_half_life_h']}; else 'marginal'.",
    "xvenue": f"'hl_richer' if spread_apr_pct>={T['xvenue_spread_apr_pct']}, 'binance_richer' if <=-{T['xvenue_spread_apr_pct']}, else 'aligned'.",
    "liq": f"p = max(touch_prob_168h, touch_prob_168h_fat); 'safe' if p<{T['liq_safe_p168']}, 'caution' if <{T['liq_caution_p168']}, else 'unsafe'.",
    "volfc": f"'rising' if forecast_ratio>={T['volfc_rising']}, 'falling' if <={T['volfc_falling']}, else 'flat'.",
    "regime": f"'trending' if vr_z>={T['regime_z']}, 'mean_reverting' if vr_z<=-{T['regime_z']}, else 'random_walk'.",
    "oi_check": f"'clean' if violation_frac==0, 'suspect' if <{T['oi_suspect_frac']}, else 'unreliable'.",
    "changepoint": f"'fresh_break' if cp_prob_24h>={T['cp_fresh_prob']}; 'recent_break' if run_length_map<{T['cp_recent_h']}; else 'stable'.",
    "flow": f"'warning' if ews_score>={T['ews_warning']}, 'elevated' if >={T['ews_elevated']}, else 'calm'.",
}


def rules_text(topic: str | None = None) -> str:
    if topic:
        return f"{topic}: {_RULES_TEXT[topic]}"
    return " ".join(f"{t}: {_RULES_TEXT[t]}" for t in TOPICS)


# ---- allocation research (research-only; never read by the risk kernel) ------
# PLACEHOLDERS: set from Cipher v2's real policy before trusting any comparison.
ALLOC = {
    "sleeve_budget": {"A": 0.70, "B": 0.30},  # share of capital per sleeve
    "coin_cap": 0.15,          # max share of capital per coin; capped excess stays in cash
    "kelly_fraction": 0.25,
    "shrink": 0.30,            # covariance shrinkage toward the diagonal
    "cluster_corr": 0.70,      # coins correlated above this count as one cluster
    "es99_limit_pct": 3.0,     # daily ES99 limit, % of capital
    "stress_limit_pct": 10.0,  # worst scenario loss limit, % of capital
    "min_effective_n": 4.0,
    "max_cluster_frac": 0.5,   # largest correlated cluster, share of deployed capital
    "mc_es99_limit_pct": 12.0, # 7-day ES99 from Monte Carlo paths, % of capital
    "mc_paths": 400,
}
STRESS = {
    "crash": -0.30, "squeeze": 0.40,          # instantaneous price shocks
    "basis_crash": -0.01, "basis_squeeze": 0.02,  # perp premium change in each shock
    "liq_penalty": 0.015,                     # loss on a liquidated perp leg, fraction of its notional
    "flip_rate": -0.0003, "flip_periods": 21,  # funding flips negative for 7 days
    # October 2025 lessons (FTI): ADL closed profitable hedged shorts, a collateral stablecoin was
    # repriced ~35% on one venue, and top-of-book depth fell >90%.
    "adl_at": -0.15,                          # the short perp leg is auto-deleveraged here during the crash
    "collateral_haircut": 0.10,               # one venue marks the margin stablecoin down; USDe hit ~35% in Oct 2025,
                                              # so use 0.35 if margin sits in a yield-bearing synthetic stablecoin
    "exit_cost": 0.02,                        # cost to unwind each leg through a collapsed order book
}
ALLOC_METHODS = ("equal", "inv_vol", "risk_parity", "kelly_carry")

RISK_TOPICS = ("es", "stress", "conc", "mc")
RISK_TOPIC_TOOL = {"es": "risk_es", "stress": "risk_stress", "conc": "risk_conc", "mc": "risk_mc"}
RISK_TOPIC_METRICS = {
    "es": ("vol_ann_pct", "es95_daily_pct", "es99_daily_pct"),
    "stress": ("crash_loss_pct", "squeeze_loss_pct", "squeeze_reversal_loss_pct", "flip_loss_pct", "adl_loss_pct",
               "collateral_loss_pct", "exit_cost_pct", "worst_loss_pct", "liquidated_legs"),
    "mc": ("mc_var99_7d_pct", "mc_es99_7d_pct", "mc_liq_prob", "mc_paths"),
    "conc": ("deployed_pct", "max_weight_pct", "effective_n", "max_cluster_pct"),
}
RISK_LABELS = {"es": ("within", "breach"), "stress": ("within", "breach"),
               "conc": ("diversified", "concentrated", "empty"), "mc": ("within", "breach")}


def label_es(m):
    return "within" if m["es99_daily_pct"] <= ALLOC["es99_limit_pct"] else "breach"


def label_stress(m):
    return "within" if m["worst_loss_pct"] <= ALLOC["stress_limit_pct"] else "breach"


def label_conc(m):
    if m["deployed_pct"] == 0:
        return "empty"
    ok = m["effective_n"] >= ALLOC["min_effective_n"] and m["max_cluster_pct"] <= ALLOC["max_cluster_frac"] * 100
    return "diversified" if ok else "concentrated"


def label_mc(m):
    return "within" if m["mc_es99_7d_pct"] <= ALLOC["mc_es99_limit_pct"] else "breach"


RISK_LABELERS = {"es": label_es, "stress": label_stress, "conc": label_conc, "mc": label_mc}
_RULES_TEXT.update({
    "es": f"'within' if es99_daily_pct<={ALLOC['es99_limit_pct']}, else 'breach'.",
    "stress": f"'within' if worst_loss_pct<={ALLOC['stress_limit_pct']}, else 'breach'.",
    "conc": f"'empty' if deployed_pct==0; 'diversified' if effective_n>={ALLOC['min_effective_n']} and "
            f"max_cluster_pct<={ALLOC['max_cluster_frac'] * 100}; else 'concentrated'.",
    "mc": f"'within' if mc_es99_7d_pct<={ALLOC['mc_es99_limit_pct']}, else 'breach'.",
})

# Combined maps for code that handles both market and risk topics (mock LLM, agents).
ALL_TOPIC_TOOL = {**TOPIC_TOOL, **RISK_TOPIC_TOOL}
ALL_TOPIC_METRICS = {**TOPIC_METRICS, **RISK_TOPIC_METRICS}
ALL_LABELS = {**LABELS, **RISK_LABELS}
ALL_LABELERS = {**LABELERS, **RISK_LABELERS}


# ---- challenge allowlist: parameter changes a challenger may ask the judge to recompute -----
# Each tests whether a label survives a reasonable alternative choice of window or assumption.
PERTURBATIONS = {
    "funding": {"hours": [72, 336]},
    "trend": {"bars": [72, 336]},
    "vol": {"short": [12, 48]},
    "carry": {"hours": [72, 336], "hold_days": [7.0, 30.0]},
    "xvenue": {"hours": [72, 336]},
    "liq": {"vol_window": [72, 336]},
    "volfc": {"garch_window": [360, 1440]},
    "regime": {"q_": [12, 48]},
    "oi_check": {"window": [72, 336]},
    "changepoint": {"hazard_h": [100.0, 1000.0]},
    "flow": {"window": [24, 96]},
}


# ---- label margins: how far a cell sits from flipping its label (in threshold units) -----------
def _near(v, thresholds, scale):
    return min(abs(v - t) for t in thresholds) / scale


def _margin_liq(m):
    p = max(m["touch_prob_168h"], m["touch_prob_168h_fat"], 1e-6)
    import math
    return min(abs(math.log10(p / t)) for t in (T["liq_safe_p168"], T["liq_caution_p168"]))


LABEL_MARGIN = {
    "funding": lambda m: min(_near(m["annualized_pct"], (0.0, T["funding_candidate_apr_pct"]), 8.0),
                             _near(m["positive_frac"], (T["funding_avoid_pos_frac"], T["funding_candidate_pos_frac"]), 0.3)),
    "carry": lambda m: min(_near(m["net_apr_pct"], (0.0, T["carry_harvest_net_apr_pct"]), 8.0),
                           _near(m["half_life_h"], (T["carry_min_half_life_h"],), 72.0)),
    "xvenue": lambda m: _near(m["spread_apr_pct"], (-T["xvenue_spread_apr_pct"], T["xvenue_spread_apr_pct"]), 5.0),
    "liq": _margin_liq,
    "oi_check": lambda m: 1.0 if m["violation_frac"] == 0 else _near(m["violation_frac"], (T["oi_suspect_frac"],), T["oi_suspect_frac"]),
    "trend": lambda m: _near(m["z"], (-T["trend_z"], T["trend_z"]), 1.0),
    "vol": lambda m: _near(m["vol_ratio"], (T["vol_contract"], T["vol_expand"]), 0.5),
    "volfc": lambda m: _near(m["forecast_ratio"], (T["volfc_falling"], T["volfc_rising"]), 0.3),
    "regime": lambda m: _near(m["vr_z"], (-T["regime_z"], T["regime_z"]), 2.0),
    "changepoint": lambda m: min(_near(m["cp_prob_24h"], (T["cp_fresh_prob"],), 0.25),
                                 _near(m["run_length_map"], (T["cp_recent_h"],), 72.0)),
    "flow": lambda m: _near(m["ews_score"], (T["ews_elevated"], T["ews_warning"]), 0.25),
}

# topics whose stability is measured by resampling (volfc is left out: one GARCH fit per resample is too slow)
STABILITY = {"topics": ("funding", "carry", "xvenue", "liq", "trend", "vol", "regime"), "resamples": 40,
             "window_h": 720, "mean_block_h": 24, "min_for_allocation": 0.0,
             # contrast labels: resample each stretch only from itself (newest segment first, hours)
             "segments": {"trend": (168,), "vol": (24, 144)}}
DEFENSE = {"budget": 12}

# ---- sceptic: overfitting checks on the carry selection rule (sceptic.py) ----------------------
SCEPTIC = {
    "grid": {"lookback_h": (72, 168, 336), "min_net_apr_pct": (0.0, 4.0, 8.0, 12.0), "top_n": (3, 6, 10)},
    "default": {"lookback_h": 168, "min_net_apr_pct": 0.0, "top_n": 6},  # closest to the allocation rule in use
    "blocks": 8,          # CSCV splits: C(8, 4) = 70
    "pbo_overfit": 0.5,
    "dsr_robust": 0.95,
}
