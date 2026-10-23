"""Watcher dry-run: replay hourly history through frozen trigger rules. No LLM, no model calls, no runs started.

Experiment 1 of the Swarm 2.0 plan. It answers two questions before any triggered run exists:
  * how often would the rules fire (share of days with at least one trigger, triggers per day)?
  * does a trigger precede a 24-hour realized-volatility spike more often than an hour picked at random?

Rules, cooldown, daily cap, the spike definition and the kill thresholds live in a versioned JSON file
(watch_rules.json); its digest is reported with every result. At each hour t (the close of the bar that
opened at t - 1h) a rule sees only bars closed by t, and premium rows known by t (snapshot.KNOWN_AFTER).
The outcome window is the 24 bars after t. Per symbol, a trigger starts a cooldown; across symbols, at most
daily_cap triggers count per UTC day (later ones are dropped and counted as capped).

Rules marked live_only (open interest) need the collector archive, which has no history yet: they are listed
as not evaluated.

Caveat built into the report: outcome windows of nearby hours overlap and volatility clusters, so the Wilson
interval on precision is too narrow. Treat it as a screen for the kill rule, not as a significance test.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from typing import Optional

from .snapshot import Snapshot, trading_symbols, load_universe

H = 3600
RULES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watch_rules.json")


def load_rules(path: Optional[str] = None) -> dict:
    with open(path or RULES_PATH) as f:
        rules = json.load(f)
    if not isinstance(rules.get("version"), int):
        raise ValueError("rules file needs an integer version")
    return rules


def rules_digest(rules: dict) -> str:
    return hashlib.sha256(json.dumps(rules, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def wilson(k: int, n: int, z: float = 1.96) -> Optional[list]:
    if n == 0:
        return None
    p = k / n
    c = (p + z * z / (2 * n)) / (1 + z * z / n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)]


def _series(snap: Snapshot, sym: str, start: float) -> tuple:
    bars = [b for b in snap.candles(sym, 10 ** 7) if b[0] >= start]
    prem = dict(snap.premium(sym, 10 ** 7))
    return bars, prem


def _fires(rule: dict, i: int, bars: list, r2cum: list, vcum: list, prem: dict) -> bool:
    """Does `rule` fire at the close of bar i? Uses bars[0..i] only."""
    kind = rule["kind"]
    if kind == "abs_return_z":
        k, lb = rule["bars"], rule["lookback_h"]
        if i - k - lb < 0:
            return False
        var = (r2cum[i - k] - r2cum[i - k - lb]) / lb  # hourly variance from the lb returns before the move
        if var <= 0:
            return False
        move = math.log(bars[i][4] / bars[i - k][4])
        return abs(move) / math.sqrt(var * k) >= rule["z"]
    if kind == "volume_ratio":
        lb = rule["lookback_h"]
        if i - lb < 0:
            return False
        mean = (vcum[i] - vcum[i - lb]) / lb  # bars i-lb .. i-1
        return mean > 0 and bars[i][5] / mean >= rule["ratio"]
    if kind == "premium_abs_change":
        a, b = prem.get(bars[i][0]), prem.get(bars[i][0] - H)  # premium bar i is known at its close, like the candle
        return a is not None and b is not None and abs(a - b) >= rule["threshold"]
    raise ValueError(f"unknown rule kind {kind}")


def dry_run(snapshot: str, symbols: Optional[list] = None, rules: Optional[dict] = None, days: int = 200,
            universe: Optional[dict] = None) -> dict:
    rules = rules or load_rules()
    snap = Snapshot(snapshot)
    try:
        syms = symbols or trading_symbols(universe or load_universe(None))
        start = snap.as_of - days * 86400 - (max(r.get("lookback_h", 0) for r in rules["rules"]) + 8) * H
        oc = rules["outcome"]
        hz, ref_h, mult = oc["horizon_h"], oc["ref_h"], oc["mult"]
        live = [r for r in rules["rules"] if not r.get("live_only")]
        candidates = []  # (t, symbol, [rule ids], spike)
        base_n = base_k = 0
        eval_start = snap.as_of - days * 86400
        per_symbol = {}
        for sym in syms:
            bars, prem = _series(snap, sym, start)
            if len(bars) < ref_h + hz + 2:
                per_symbol[sym] = {"skipped": f"only {len(bars)} bars"}
                continue
            # r2cum[i]: sum of squared log returns 1..i (return j ends at bar j); vcum[m]: volume of bars 0..m-1
            r2cum, vcum = [0.0], [0.0]
            for j in range(1, len(bars)):
                r2cum.append(r2cum[-1] + math.log(bars[j][4] / bars[j - 1][4]) ** 2)
            for b in bars:
                vcum.append(vcum[-1] + b[5])
            n_sym = k_sym = 0
            for i in range(ref_h + 1, len(bars) - hz):
                t = bars[i][0] + H
                if t <= eval_start:
                    continue
                if bars[i + hz][0] - bars[i][0] != hz * H or bars[i][0] - bars[i - ref_h][0] != ref_h * H:
                    continue  # a gap in the history: skip rather than mis-measure
                ref = (r2cum[i] - r2cum[i - ref_h]) / ref_h
                fut = (r2cum[i + hz] - r2cum[i]) / hz
                spike = int(ref > 0 and math.sqrt(fut / ref) > mult)
                n_sym += 1
                k_sym += spike
                fired = [r["id"] for r in live if _fires(r, i, bars, r2cum, vcum, prem)]
                if fired:
                    candidates.append((t, sym, fired, spike))
            base_n += n_sym
            base_k += k_sym
            per_symbol[sym] = {"hours": n_sym, "spike_rate": round(k_sym / n_sym, 4) if n_sym else None}
        candidates.sort()
        last_fire, per_day, triggers, capped, cooled = {}, {}, [], 0, 0
        for t, sym, fired, spike in candidates:
            if sym in last_fire and t - last_fire[sym] < rules["cooldown_h"] * H:
                cooled += 1
                continue
            day = int(t // 86400)
            if per_day.get(day, 0) >= rules["daily_cap"]:
                capped += 1
                continue
            last_fire[sym] = t
            per_day[day] = per_day.get(day, 0) + 1
            triggers.append({"t": t, "symbol": sym, "rules": fired, "spike": spike})
        n, k = len(triggers), sum(x["spike"] for x in triggers)
        base = base_k / base_n if base_n else None
        prec = k / n if n else None
        by_rule = {}
        for r in live:
            hits = [x for x in triggers if r["id"] in x["rules"]]
            by_rule[r["id"]] = {"triggers": len(hits), "spikes": sum(x["spike"] for x in hits),
                                "precision": round(sum(x["spike"] for x in hits) / len(hits), 4) if hits else None}
        fire_days = len(per_day)
        lift = prec / base if prec is not None and base else None
        kill = rules["kill"]
        reasons = []
        if fire_days / days > kill["max_fire_day_share"]:
            reasons.append(f"fires on {fire_days / days:.0%} of days (> {kill['max_fire_day_share']:.0%})")
        if lift is None or lift <= kill["min_lift"]:
            reasons.append("precision is no better than the base rate" if lift is not None else "no triggers to judge")
        for sym, v in per_symbol.items():
            if "hours" in v:
                v["triggers"] = sum(1 for x in triggers if x["symbol"] == sym)
        return {
            "kind": "watcher_dry_run", "authority": "research_only", "starts_runs": False,
            "rules_version": rules["version"], "rules_digest": rules_digest(rules),
            "snapshot_id": snap.id, "as_of": snap.as_of, "days": days, "symbols": len(syms),
            "triggers": n, "triggers_per_day": round(n / days, 3), "fire_day_share": round(fire_days / days, 4),
            "dropped_by_cooldown": cooled, "dropped_by_daily_cap": capped,
            "precision": round(prec, 4) if prec is not None else None, "precision_wilson95": wilson(k, n),
            "base_rate": round(base, 4) if base is not None else None, "base_hours": base_n,
            "lift": round(lift, 3) if lift is not None else None,
            "by_rule": by_rule, "per_symbol": per_symbol, "trigger_log": triggers,
            "not_evaluated": {r["id"]: "live_only: needs the collector archive (no history yet)"
                              for r in rules["rules"] if r.get("live_only")},
            "kill": {"triggered": bool(reasons), "reasons": reasons},
            "caveat": "overlapping outcome windows and volatility clustering make the Wilson interval too narrow",
        }
    finally:
        snap.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cipher_swarm watch-dryrun", description=__doc__.split("\n")[0])
    ap.add_argument("--snapshot", required=True, help="a long snapshot, e.g. snapshot --source hyperliquid --hours 4900")
    ap.add_argument("--rules", default=None, help=f"rules file (default {RULES_PATH})")
    ap.add_argument("--days", type=int, default=200)
    ap.add_argument("--symbols", default="all")
    ap.add_argument("--universe")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    syms = None if a.symbols == "all" else a.symbols.split(",")
    rep = dry_run(a.snapshot, syms, load_rules(a.rules), a.days, load_universe(a.universe))
    text = json.dumps(rep, indent=2, sort_keys=True)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
