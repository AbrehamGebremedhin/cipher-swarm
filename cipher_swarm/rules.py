"""Deterministic interpretation rules. Thresholds are placeholders: tune them to Cipher v2's sleeves.

The verifier applies these same rules to recomputed metrics, so an agent's
*label* (its reading of the numbers) is checked, not just the numbers.
"""
from __future__ import annotations

THRESHOLDS = {
    "funding_candidate_apr_pct": 8.0,   # annualized funding to call a harvest candidate
    "funding_candidate_pos_frac": 0.8,  # share of recent periods with positive funding
    "funding_avoid_pos_frac": 0.5,
    "trend_z": 1.0,                     # |z| beyond which the window return counts as a trend
    "vol_expand": 1.5,                  # rv24 / rv168
    "vol_contract": 0.67,
}

TOPICS = ("funding", "trend", "vol")
TOPIC_TOOL = {"funding": "funding_stats", "trend": "trend_stats", "vol": "vol_stats"}
TOPIC_METRICS = {
    "funding": ("annualized_pct", "positive_frac"),
    "trend": ("return_pct", "z"),
    "vol": ("vol_ratio",),
}
LABELS = {
    "funding": ("candidate", "neutral", "avoid"),
    "trend": ("trend_up", "trend_down", "range"),
    "vol": ("expanding", "contracting", "stable"),
}


def label_funding(m: dict) -> str:
    t = THRESHOLDS
    if m["annualized_pct"] >= t["funding_candidate_apr_pct"] and m["positive_frac"] >= t["funding_candidate_pos_frac"]:
        return "candidate"
    if m["annualized_pct"] <= 0 or m["positive_frac"] < t["funding_avoid_pos_frac"]:
        return "avoid"
    return "neutral"


def label_trend(m: dict) -> str:
    z = THRESHOLDS["trend_z"]
    if m["z"] >= z:
        return "trend_up"
    if m["z"] <= -z:
        return "trend_down"
    return "range"


def label_vol(m: dict) -> str:
    if m["vol_ratio"] >= THRESHOLDS["vol_expand"]:
        return "expanding"
    if m["vol_ratio"] <= THRESHOLDS["vol_contract"]:
        return "contracting"
    return "stable"


LABELERS = {"funding": label_funding, "trend": label_trend, "vol": label_vol}


def rules_text() -> str:
    t = THRESHOLDS
    return (
        f"funding: 'candidate' if annualized_pct>={t['funding_candidate_apr_pct']} and positive_frac>={t['funding_candidate_pos_frac']}; "
        f"'avoid' if annualized_pct<=0 or positive_frac<{t['funding_avoid_pos_frac']}; else 'neutral'. "
        f"trend: 'trend_up' if z>={t['trend_z']}, 'trend_down' if z<=-{t['trend_z']}, else 'range'. "
        f"vol: 'expanding' if vol_ratio>={t['vol_expand']}, 'contracting' if <={t['vol_contract']}, else 'stable'."
    )
