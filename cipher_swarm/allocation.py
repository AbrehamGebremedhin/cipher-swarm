"""Allocation research: deterministic sizing proposals and the risk maths that judges them.

Research-only. Nothing here is read by the risk kernel: the allocation report has its own
schema and gate (`validate_allocation`) and `brief.accept_brief` rejects it.

Inputs are the *verified* brief (only recomputed, verified cells) plus the frozen snapshot,
so every number can be recomputed by the verifier and by replay.

Position model (stylized, documented so it can be argued with):
  * Sleeve A (carry): capital w buys spot notional N and posts N/leverage margin on the short
    perp, so N = w / (1 + 1/leverage). Daily P&L per unit notional = funding received - change
    in perp premium (price moves cancel between the legs).
  * Sleeve B (trend): weight w is unlevered notional, direction +1/-1 from the verified trend
    label. Daily P&L per unit = direction * daily log return.
  * A coin can sit in only one sleeve (no opposing positions on the same symbol, a Cipher-1 failure).
  * Capped weight is never redistributed: excess stays in cash, so caps can only reduce deployment.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import statistics
from typing import Optional

from . import quant as q
from .rules import ALLOC, ALLOC_METHODS, LIQ, RISK_TOPIC_METRICS, RISK_LABELS, RISK_TOPICS, STRESS
from .snapshot import Snapshot, trading_symbols, universe_digest

DAYS = 59  # default for snapshots of 60 days; history_days() uses more when the snapshot has it
MAX_DAYS = 179


def history_days(snap: Snapshot, syms) -> int:
    syms = list(syms)
    if not syms:
        return DAYS
    return max(20, min(MAX_DAYS, min(snap.hours_available(s) for s in syms) // 24 - 1))


class AllocationError(Exception):
    pass


# ---------------------------------------------------------------- eligibility
def _cell(brief: dict, sym: str, topic: str) -> Optional[dict]:
    return brief["symbols"].get(sym, {}).get(topic)


def _stable(stability, sym, topics) -> bool:
    from .rules import STABILITY
    need = STABILITY["min_for_allocation"]
    if not stability or need <= 0:
        return True
    cells = stability.get(sym, {})
    return all(cells.get(t, {}).get("stability") is None or cells[t]["stability"] >= need for t in topics)


def eligible(brief: dict, stability: Optional[dict] = None) -> dict:
    """Pick candidates from verified cells only. A missing cell means not eligible.
    With STABILITY['min_for_allocation'] > 0, labels that resampling shows to be fragile also exclude a coin."""
    a, b = [], []
    for sym in sorted(brief["symbols"]):
        carry, liq, oi = _cell(brief, sym, "carry"), _cell(brief, sym, "liq"), _cell(brief, sym, "oi_check")
        if (carry and liq and oi and carry["label"] in ("harvest", "marginal")
                and carry["metrics"]["net_apr_pct"] > 0 and liq["label"] != "unsafe" and oi["label"] != "unreliable"
                and _stable(stability, sym, ("carry", "liq"))):
            a.append(sym)
    for sym in sorted(brief["symbols"]):
        if sym in a:
            continue  # one sleeve per coin
        trend, reg, vfc, oi = (_cell(brief, sym, t) for t in ("trend", "regime", "volfc", "oi_check"))
        if (trend and reg and vfc and oi and trend["label"] in ("trend_up", "trend_down")
                and reg["label"] != "mean_reverting" and oi["label"] != "unreliable"
                and _stable(stability, sym, ("trend", "regime"))):
            b.append((sym, 1 if trend["label"] == "trend_up" else -1))
    return {"A": a, "B": b}


# ---------------------------------------------------------------- P&L streams
def notional_per_capital() -> float:
    return 1.0 / (1.0 + 1.0 / LIQ["leverage"])


def carry_daily_pnl(snap: Snapshot, sym: str, days: int = DAYS) -> list[float]:
    """Per unit notional: funding received that day minus the day's change in perp premium."""
    fund = {ts: r for ts, r in snap.funding(sym, days * 24 + 24)}  # enough rows even for 1h-interval symbols
    prem = snap.premium(sym, days * 24 + 1)
    if len(prem) < days * 24 + 1:
        raise AllocationError(f"{sym}: insufficient premium history")
    out = []
    for d in range(days):
        start, end = prem[d * 24], prem[(d + 1) * 24]
        f = sum(r for ts, r in fund.items() if start[0] < ts <= end[0])
        out.append(f - (end[1] - start[1]))
    return out


def trend_daily_returns(snap: Snapshot, sym: str, days: int = DAYS) -> list[float]:
    closes = [r[4] for r in snap.candles(sym, days * 24 + 1)]
    if len(closes) < days * 24 + 1:
        raise AllocationError(f"{sym}: insufficient candle history")
    daily = closes[::24]
    return q.log_returns(daily)


def streams(snap: Snapshot, elig: dict) -> dict:
    """Return per-unit-of-capital daily P&L series for every eligible position (common length)."""
    k = notional_per_capital()
    days = history_days(snap, list(elig["A"]) + [s for s, _ in elig["B"]])
    out = {}
    for sym in elig["A"]:
        out[sym] = [k * x for x in carry_daily_pnl(snap, sym, days)]
    for sym, direction in elig["B"]:
        out[sym] = [direction * x for x in trend_daily_returns(snap, sym, days)]
    return out


def shrunk_cov(series: dict, names: list[str]) -> list[list[float]]:
    n = len(names)
    mats = [series[s] for s in names]
    means = [statistics.fmean(x) for x in mats]
    T = len(mats[0])
    S = [[sum((mats[i][t] - means[i]) * (mats[j][t] - means[j]) for t in range(T)) / (T - 1)
          for j in range(n)] for i in range(n)]
    d = ALLOC["shrink"]
    return [[S[i][j] if i == j else (1 - d) * S[i][j] for j in range(n)] for i in range(n)]


# ---------------------------------------------------------------- sizing methods
def _risk_parity(cov: list[list[float]], iters: int = 2000) -> list[float]:
    """Equal risk contribution weights (sum to 1) by multiplicative fixed-point iteration."""
    n = len(cov)
    w = [1.0 / math.sqrt(cov[i][i]) if cov[i][i] > 0 else 1.0 for i in range(n)]
    s = sum(w)
    w = [x / s for x in w]
    for _ in range(iters):
        sw = [sum(cov[i][j] * w[j] for j in range(n)) for i in range(n)]
        var = sum(w[i] * sw[i] for i in range(n))
        if var <= 0:
            break
        w = [w[i] * math.sqrt((var / n) / (w[i] * sw[i])) if w[i] * sw[i] > 0 else w[i] for i in range(n)]
        s = sum(w)
        w = [x / s for x in w]
    return w


def risk_contributions(w: list[float], cov: list[list[float]]) -> list[float]:
    n = len(w)
    sw = [sum(cov[i][j] * w[j] for j in range(n)) for i in range(n)]
    var = sum(w[i] * sw[i] for i in range(n))
    return [w[i] * sw[i] / var for i in range(n)] if var > 0 else [0.0] * n


def _sleeve_weights(method: str, names: list[str], series: dict, budget: float, brief: dict, sleeve: str) -> list[float]:
    n = len(names)
    if n == 0:
        return []
    sd = [statistics.stdev(series[s]) or 1e-12 for s in names]
    if method == "equal":
        raw = [1.0] * n
    elif method == "inv_vol" or (method == "kelly_carry" and sleeve == "B"):
        # Kelly needs an expected return; the trend sleeve has no verified one, so it falls back to inverse vol.
        raw = [1 / x for x in sd]
    elif method == "risk_parity":
        raw = _risk_parity(shrunk_cov(series, names))
    elif method == "kelly_carry":
        k = notional_per_capital()
        f = []
        for s, x in zip(names, sd):
            mu = brief["symbols"][s]["carry"]["metrics"]["net_apr_pct"] / 100 / 365 * k  # per unit capital per day
            f.append(max(0.0, ALLOC["kelly_fraction"] * mu / (x * x)))
        tot = sum(f)
        scale = min(1.0, budget / tot) if tot > 0 else 0.0  # Kelly may ask for less than the budget, never more
        return [x * scale for x in f]
    else:
        raise AllocationError(f"unknown method {method}")
    tot = sum(raw)
    return [budget * x / tot for x in raw]


def propose(method: str, brief: dict, snap: Snapshot, stability: Optional[dict] = None) -> dict:
    if method not in ALLOC_METHODS:
        raise AllocationError(f"unknown method {method}")
    elig = eligible(brief, stability)
    series = streams(snap, elig)
    weights = {}
    for sleeve in ("A", "B"):
        entries = elig[sleeve] if sleeve == "A" else [s for s, _ in elig[sleeve]]
        dirs = {} if sleeve == "A" else dict(elig["B"])
        ws = _sleeve_weights(method, entries, series, ALLOC["sleeve_budget"][sleeve], brief, sleeve)
        for s, w in zip(entries, ws):
            w = math.floor(min(w, ALLOC["coin_cap"]) * 1e6) / 1e6  # round down: rounding must never add capital
            if w > 0:
                weights[s] = {"sleeve": sleeve, "direction": "carry" if sleeve == "A" else ("long" if dirs[s] > 0 else "short"),
                              "weight": w}
    deployed = round(sum(v["weight"] for v in weights.values()), 6)
    return {"method": method, "weights": weights, "deployed": deployed, "cash": round(1 - deployed, 6)}


# ---------------------------------------------------------------- risk metrics
def portfolio_daily(proposal: dict, snap: Snapshot) -> list[float]:
    w = proposal["weights"]
    if not w:
        return [0.0] * DAYS
    elig = {"A": [s for s, v in w.items() if v["sleeve"] == "A"],
            "B": [(s, 1 if v["direction"] == "long" else -1) for s, v in w.items() if v["sleeve"] == "B"]}
    series = streams(snap, elig)
    days = len(next(iter(series.values())))
    return [sum(w[s]["weight"] * series[s][t] for s in w) for t in range(days)]


def expected_shortfall(pnl: list[float], level: float) -> float:
    """Historical ES as a positive loss: mean of the worst ceil((1-level)*n) outcomes."""
    k = max(1, math.ceil(round((1 - level) * len(pnl), 9)))  # round first: 0.01*100 is 1.0000000000000009
    worst = sorted(pnl)[:k]
    return max(0.0, -statistics.fmean(worst))


def risk_es(proposal: dict, snap: Snapshot) -> dict:
    pnl = portfolio_daily(proposal, snap)
    sd = statistics.stdev(pnl) if any(pnl) else 0.0
    return {"vol_ann_pct": round(sd * math.sqrt(365) * 100, 6),
            "es95_daily_pct": round(expected_shortfall(pnl, 0.95) * 100, 6),
            "es99_daily_pct": round(expected_shortfall(pnl, 0.99) * 100, 6)}


def risk_stress(proposal: dict, snap: Snapshot) -> dict:
    """Instantaneous scenarios. P&L as a fraction of total capital; losses reported as positive %.

    Carry leg (notional n, long spot + isolated short perp with margin n/leverage):
      * while the perp survives, price moves cancel and a premium change dp costs -n*dp;
      * if the shock reaches the liquidation distance, the perp loses its whole margin plus a
        penalty, and the spot leg is left unhedged:
          squeeze          = n*x - n/leverage - n*penalty   (spot gain partly offsets)
          squeeze_reversal = -n/leverage - n*penalty        (price returns: the margin is simply gone)
    Trend leg (weight w, direction s): P&L = w * s * shock; the reversal nets to zero."""
    k = notional_per_capital()
    lev = LIQ["leverage"]
    d = q.short_liq_distance(lev, LIQ["maint_margin"])
    x = STRESS["squeeze"]
    # terms are collected and summed with fsum (exactly rounded), so the result cannot depend on the order the
    # weights arrive in: a JSON round trip through the task store reorders them, and a last-bit difference
    # can flip the 6th decimal the verifier compares
    terms = {k_: [] for k_ in ("crash", "squeeze", "squeeze_reversal", "flip", "adl", "collateral", "exit_cost")}
    add = lambda k_, x_: terms[k_].append(x_)
    liquidated = 0
    for _, v in sorted(proposal["weights"].items()):
        w = v["weight"]
        if v["sleeve"] == "A":
            n = w * k
            add("crash", -n * STRESS["basis_crash"])
            if x >= d:
                liquidated += 1
                lost = n / lev + n * STRESS["liq_penalty"]
                add("squeeze", n * x - lost)
                add("squeeze_reversal", -lost)
            else:
                add("squeeze", -n * STRESS["basis_squeeze"])
            add("flip", n * STRESS["flip_rate"] * STRESS["flip_periods"])
            # ADL closes the profitable short at adl_at; the spot leg rides the rest of the crash unhedged
            add("adl", -n * (STRESS["adl_at"] - STRESS["crash"]))
            add("collateral", -n / lev * STRESS["collateral_haircut"])
            add("exit_cost", -2 * n * STRESS["exit_cost"])
        else:
            sign = 1 if v["direction"] == "long" else -1
            add("crash", w * sign * STRESS["crash"])
            add("adl", w * sign * STRESS["crash"])
            add("squeeze", w * sign * x)
            add("collateral", -w * STRESS["collateral_haircut"])  # a 1x perp posts its full notional as margin
            add("exit_cost", -w * STRESS["exit_cost"])
    losses = {(f"{k_}_pct" if k_ == "exit_cost" else f"{k_}_loss_pct"): round(max(0.0, -math.fsum(ys)) * 100, 6)
              for k_, ys in terms.items()}
    return {**losses, "worst_loss_pct": max(losses.values()), "liquidated_legs": liquidated}


def risk_conc(proposal: dict, snap: Snapshot) -> dict:
    w = proposal["weights"]
    dep = sum(v["weight"] for v in w.values())
    if dep <= 0:
        return {"deployed_pct": 0.0, "max_weight_pct": 0.0, "effective_n": 0.0, "max_cluster_pct": 0.0}
    names = sorted(w)
    shares = [w[s]["weight"] / dep for s in names]
    elig = {"A": [s for s in names if w[s]["sleeve"] == "A"],
            "B": [(s, 1 if w[s]["direction"] == "long" else -1) for s in names if w[s]["sleeve"] == "B"]}
    series = streams(snap, elig)
    # single-linkage clusters on correlation of position P&L
    parent = list(range(len(names)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = series[names[i]], series[names[j]]
            if statistics.pstdev(a) > 0 and statistics.pstdev(b) > 0 and statistics.correlation(a, b) > ALLOC["cluster_corr"]:
                parent[find(i)] = find(j)
    clusters: dict = {}
    for i, s in enumerate(shares):
        clusters[find(i)] = clusters.get(find(i), 0.0) + s
    return {"deployed_pct": round(dep * 100, 6), "max_weight_pct": round(max(v["weight"] for v in w.values()) * 100, 6),
            "effective_n": round(1 / sum(s * s for s in shares), 6),
            "max_cluster_pct": round(max(clusters.values()) * 100, 6)}


def risk_mc(proposal: dict, snap: Snapshot) -> dict:
    from .montecarlo import simulate
    return simulate(proposal, snap)


RISK_FUNCS = {"es": risk_es, "stress": risk_stress, "conc": risk_conc, "mc": risk_mc}


# ---------------------------------------------------------------- report + gate
REPORT_KEYS = {"schema_version", "authority", "snapshot_id", "as_of", "universe_digest", "brief_digest",
               "proposals", "ranking", "digest"}


def report_digest(doc: dict) -> str:
    body = {k: v for k, v in doc.items() if k != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build_report(brief: dict, universe: dict, proposals: dict, risk: dict) -> dict:
    """risk: {method: {topic: {"metrics","label"}}} for *verified* risk cells only."""
    out = {}
    proposals, risk = copy.deepcopy(proposals), copy.deepcopy(risk)  # never alias the caller's data
    for m in ALLOC_METHODS:
        if m not in proposals:
            continue
        r = risk.get(m, {})
        unverified = [t for t in RISK_TOPICS if t not in r]
        passes = not unverified and r["es"]["label"] == "within" and r["stress"]["label"] == "within" \
            and r["conc"]["label"] in ("diversified",) and r["mc"]["label"] == "within"
        out[m] = {**proposals[m], "risk": r, "unverified": unverified, "passes_limits": passes}
    ranking = sorted(out, key=lambda m: (not out[m]["passes_limits"], len(out[m]["unverified"]),
                                        out[m]["risk"].get("stress", {}).get("metrics", {}).get("worst_loss_pct", 1e9),
                                        ALLOC_METHODS.index(m)))
    doc = {"schema_version": 1, "authority": "research_only", "snapshot_id": brief["snapshot_id"],
           "as_of": brief["as_of"], "universe_digest": universe_digest(universe), "brief_digest": brief["digest"],
           "proposals": out, "ranking": ranking}
    doc["digest"] = report_digest(doc)
    return doc


def validate_allocation(doc, universe: dict) -> list[str]:
    """Sanity gate for the research report (for the paper-trading harness, not the kernel)."""
    if not isinstance(doc, dict) or set(doc) != REPORT_KEYS:
        return ["allocation report keys mismatch"]
    v = []
    if doc["authority"] != "research_only":
        v.append("authority must be 'research_only'")
    if doc["digest"] != report_digest(doc):
        v.append("digest mismatch")
    if doc["universe_digest"] != universe_digest(universe):
        v.append("universe digest mismatch")
    trading = set(trading_symbols(universe))
    for m, p in doc["proposals"].items():
        if m not in ALLOC_METHODS:
            v.append(f"unknown method {m}")
            continue
        tot = 0.0
        for s, x in p["weights"].items():
            if s not in trading:
                v.append(f"{m}: {s} not in trading universe")
            if not 0 < x["weight"] <= ALLOC["coin_cap"] + 1e-9:
                v.append(f"{m}: {s} weight {x['weight']} outside (0, coin_cap]")
            if x["sleeve"] not in ("A", "B") or x["direction"] not in ("carry", "long", "short"):
                v.append(f"{m}: {s} bad sleeve/direction")
            tot += x["weight"]
        for sleeve, budget in ALLOC["sleeve_budget"].items():
            st = sum(x["weight"] for x in p["weights"].values() if x["sleeve"] == sleeve)
            if st > budget + 1e-6:
                v.append(f"{m}: sleeve {sleeve} uses {st:.4f} > budget {budget}")
        if tot > 1 + 1e-6:
            v.append(f"{m}: deployed {tot:.4f} > 100% of capital")
        for t, cell in p["risk"].items():
            if set(cell["metrics"]) != set(RISK_TOPIC_METRICS[t]) or cell["label"] not in RISK_LABELS[t]:
                v.append(f"{m}:{t} malformed risk cell")
    return v
