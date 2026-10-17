"""The sceptic: is the carry selection rule better than what you'd expect from trying many rules?

A rule like "hold the top N coins whose trailing funding beats costs by X" has knobs (lookback, threshold,
N). Trying many settings and keeping the best inflates its backtest. The sceptic backtests a grid of
settings on the snapshot, point in time (each day's choice uses only funding settled before that day), and
reports two standard checks:

  Deflated Sharpe Ratio (Bailey & Lopez de Prado 2014): the probability that the true Sharpe ratio is above
    zero after allowing for the number of settings tried, the length of the record, skew and fat tails.
      SR0 = sqrt(V[SR_n]) * ((1 - g) * Z^-1(1 - 1/N) + g * Z^-1(1 - 1/(N e))),  g = Euler-Mascheroni
      DSR = Z((SR - SR0) * sqrt(T - 1) / sqrt(1 - skew * SR + (kurt - 1) / 4 * SR^2))
  Probability of Backtest Overfitting via CSCV (Bailey, Borwein, Lopez de Prado & Zhu 2017): split the days
    into S blocks; for every way of choosing half the blocks as "in sample", pick the best setting there and
    see where it ranks on the other half. PBO = the share of splits where the in-sample winner falls in the
    bottom half out of sample.

Daily P&L per unit notional is the carry's (funding received minus the change in perp premium), scaled to
capital like the allocation agents, minus turnover at the round-trip cost.
"""
from __future__ import annotations

import bisect
import hashlib
import itertools
import json
import math
import statistics
from statistics import NormalDist

from . import quant as q
from .allocation import AllocationError, carry_daily_pnl, history_days, notional_per_capital
from .rules import COSTS, SCEPTIC
from .snapshot import Snapshot

EULER_GAMMA = 0.5772156649015329
Z = NormalDist()


def variants() -> list[dict]:
    g = SCEPTIC["grid"]
    return [{"lookback_h": a, "min_net_apr_pct": b, "top_n": c}
            for a in g["lookback_h"] for b in g["min_net_apr_pct"] for c in g["top_n"]]


def _vid(v: dict) -> str:
    return f"L{v['lookback_h']}_A{v['min_net_apr_pct']:g}_N{v['top_n']}"


def backtest(snap: Snapshot, symbols: list, vs: list[dict]) -> dict:
    """Daily returns (fraction of capital) for each variant, same days for all."""
    syms = [s for s in symbols if snap.funding(s, 2)]
    days = history_days(snap, syms) - max(v["lookback_h"] for v in vs) // 24 - 1
    if days < 2 * SCEPTIC["blocks"]:
        raise AllocationError(f"only {days} usable days; need at least {2 * SCEPTIC['blocks']}")
    pnl, fund, interval, day_start = {}, {}, {}, None
    for s in syms:
        try:
            pnl[s] = carry_daily_pnl(snap, s, days)
        except AllocationError:
            continue
        rows = snap.funding(s, 10**6)
        fund[s] = ([t for t, _ in rows], [r for _, r in rows])
        interval[s] = q.infer_interval_h(fund[s][0])
        if day_start is None:
            prem = snap.premium(s, days * 24 + 1)
            day_start = [prem[d * 24][0] for d in range(days)]
    syms = sorted(pnl)
    k = notional_per_capital()
    cost = COSTS["round_trip_bps"] / 1e4 / 2  # per side
    hurdle = q.amortized_cost_apr_pct(COSTS["round_trip_bps"], COSTS["hold_days"])
    out, picks = {}, {}
    for v in vs:
        rets, prev, chosen_by_day = [], {}, []
        for d in range(days):
            t0 = day_start[d]
            scores = []
            for s in syms:
                ts, rs = fund[s]
                hi = bisect.bisect_right(ts, t0)  # settled by the start of the day: no lookahead
                lo = bisect.bisect_right(ts, t0 - v["lookback_h"] * 3600)
                if hi - lo < 2:
                    continue
                net = q.annualize_funding_pct(statistics.fmean(rs[lo:hi]), interval[s]) - hurdle
                if net >= v["min_net_apr_pct"]:
                    scores.append((net, s))
            chosen = [s for _, s in sorted(scores, reverse=True)[:v["top_n"]]]
            chosen_by_day.append(chosen)
            w = {s: 1.0 / len(chosen) for s in chosen} if chosen else {}
            turn = math.fsum(abs(w.get(s, 0.0) - prev.get(s, 0.0)) for s in set(w) | set(prev))
            r = math.fsum(w[s] * pnl[s][d] for s in chosen) * k - turn * k * cost
            rets.append(r)
            prev = w
        out[_vid(v)] = rets
        picks[_vid(v)] = chosen_by_day
    return {"days": days, "symbols": syms, "returns": out, "chosen": picks, "day_start": day_start}


def sharpe(r: list[float]) -> float:
    sd = statistics.pstdev(r)
    return statistics.fmean(r) / sd if sd > 0 else 0.0


def _moments(r: list[float]) -> tuple[float, float]:
    m, sd = statistics.fmean(r), statistics.pstdev(r)
    if sd == 0:
        return 0.0, 3.0
    n = len(r)
    skew = sum(((x - m) / sd) ** 3 for x in r) / n
    kurt = sum(((x - m) / sd) ** 4 for x in r) / n
    return skew, kurt


def expected_max_sharpe(sr_var: float, n_trials: int) -> float:
    if n_trials < 2:
        return 0.0
    return math.sqrt(max(0.0, sr_var)) * ((1 - EULER_GAMMA) * Z.inv_cdf(1 - 1 / n_trials)
                                          + EULER_GAMMA * Z.inv_cdf(1 - 1 / (n_trials * math.e)))


def deflated_sharpe(r: list[float], sr0: float) -> float:
    """P(true SR > sr0) for per-period returns r (probabilistic Sharpe ratio at benchmark sr0)."""
    sr, n = sharpe(r), len(r)
    skew, kurt = _moments(r)
    den = 1 - skew * sr + (kurt - 1) / 4 * sr * sr
    if n < 2 or den <= 0:
        return 0.0
    return Z.cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(den))


def pbo_cscv(returns: dict, blocks: int) -> dict:
    """Probability of backtest overfitting by combinatorially symmetric cross-validation."""
    names = sorted(returns)
    T = len(returns[names[0]])
    size = T // blocks
    idx = [list(range(b * size, (b + 1) * size)) for b in range(blocks)]
    logits = []
    for is_blocks in itertools.combinations(range(blocks), blocks // 2):
        is_rows = [i for b in is_blocks for i in idx[b]]
        os_rows = [i for b in range(blocks) if b not in is_blocks for i in idx[b]]
        is_sr = {n: sharpe([returns[n][i] for i in is_rows]) for n in names}
        os_sr = {n: sharpe([returns[n][i] for i in os_rows]) for n in names}
        best = max(names, key=lambda n: (is_sr[n], n))
        # relative rank of the in-sample winner out of sample, in (0, 1); ties share the average rank
        below = sum(1 for n in names if os_sr[n] < os_sr[best])
        equal = sum(1 for n in names if os_sr[n] == os_sr[best])
        omega = (below + (equal + 1) / 2) / (len(names) + 1)
        logits.append(math.log(omega / (1 - omega)))
    return {"pbo": round(sum(1 for x in logits if x <= 0) / len(logits), 4), "splits": len(logits),
            "median_logit": round(statistics.median(logits), 4)}


def assess(snap: Snapshot, symbols: list) -> dict:
    vs = variants()
    bt = backtest(snap, symbols, vs)
    R = bt["returns"]
    srs = {n: sharpe(r) for n, r in R.items()}
    sr0 = expected_max_sharpe(statistics.pvariance(list(srs.values())), len(R))
    best = max(R, key=lambda n: (srs[n], n))
    default = _vid(SCEPTIC["default"])
    ann = math.sqrt(365)
    pbo = pbo_cscv(R, SCEPTIC["blocks"])
    dsr_best, dsr_default = deflated_sharpe(R[best], sr0), deflated_sharpe(R[default], sr0)
    if pbo["pbo"] > SCEPTIC["pbo_overfit"]:
        label = "overfit"
    elif dsr_default < SCEPTIC["dsr_robust"]:
        label = "doubtful"
    else:
        label = "robust"
    return {
        "days": bt["days"], "symbols": len(bt["symbols"]), "trials": len(R),
        "default": {"variant": default, "sharpe_ann": round(srs[default] * ann, 4), "dsr": round(dsr_default, 4),
                    "psr_vs_zero": round(deflated_sharpe(R[default], 0.0), 4)},
        "best": {"variant": best, "sharpe_ann": round(srs[best] * ann, 4), "dsr": round(dsr_best, 4)},
        "expected_max_sharpe_ann": round(sr0 * ann, 4), "pbo": pbo, "label": label,
        "sharpe_ann_by_variant": {n: round(s * ann, 4) for n, s in sorted(srs.items())},
    }


# ---------------------------------------------------------------- swarm role
def sceptic_task(claim, ctx):
    from . import roles
    from .snapshot import trading_symbols
    symbols = claim.payload.get("symbols") or trading_symbols(ctx.universe)
    try:
        res = assess(ctx.snap, symbols)
    except AllocationError as e:
        raise roles.TaskFailure(f"sceptic: {e}", retryable=False)
    doc = {"schema_version": 1, "authority": "research_only", "run_id": claim.run_id, "snapshot_id": ctx.snap.id,
           "rule": "carry: top N coins by trailing net funding APR above a threshold", **res}
    doc["digest"] = hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return roles.Outcome({"report": doc})


HANDLERS = {"sceptic": sceptic_task}
