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
import bisect
import hashlib
import json
import math
import os
import random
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


# ====================================================================== rules v2: one pre-registered trial
# Experiment 1, trial 2. Everything that decides the outcome is in eval_results/watcher_v2_protocol.json, which is
# read first, must be committed, and is hashed into the rules file and the report. `tune` picks thresholds from the
# first half of the window only; `evaluate` runs once on the second half. See that file for every definition.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROTOCOL_PATH = os.path.join(REPO_ROOT, "eval_results", "watcher_v2_protocol.json")
RULES_V2_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watch_rules_v2.json")
FAMILIES = ("ret1h_z", "ret4h_z", "volume_x", "premium_jump")
T, SYM, BLOCK, SPIKE, Z1, Z4, VOL, PREM, PCT, RV, HALF = range(11)  # row layout
MIN_INDEX = 192  # first eligible bar: 168 returns of lookback plus 24 values of rv24 before the percentile window
# numbers fixed by the protocol (a test keeps them equal to the text of watcher_v2_protocol.json)
FIRE_DAY_CAP = 0.15        # v2 must fire on at most this share of days, on both halves
MIN_KEPT = 30              # fewest kept triggers a grid point may have on the tuning half
MATCH_TOL_MIN, MATCH_TOL_FRAC = 3, 0.05   # baseline count matches when |diff| <= max(3, ceil(5% of v2's count))
INVALID_DRAW_FRAC = 0.05   # more dropped bootstrap draws than this and the pass rule is not satisfied


class ProtocolError(RuntimeError):
    """The trial's own rules forbid this run."""


def load_protocol(path: Optional[str] = None) -> dict:
    with open(path or PROTOCOL_PATH) as f:
        return json.load(f)


def file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def git_commit_of(path: str) -> Optional[str]:
    """Last commit that touched `path`; None if it is untracked, modified, or not in a git work tree."""
    import subprocess
    d, name = os.path.dirname(os.path.abspath(path)), os.path.basename(path)

    def git(*a):
        return subprocess.run(["git", *a], cwd=d, capture_output=True, text=True, timeout=30).stdout.strip()
    try:
        if git("rev-parse", "--is-inside-work-tree") != "true" or git("status", "--porcelain", "--", name):
            return None
        return git("log", "-1", "--format=%H", "--", name) or None
    except (OSError, subprocess.SubprocessError):
        return None


def grid_points(protocol: dict) -> list:
    """Threshold tuples in protocol order, null (off) first, last family varying fastest; the all-off point is dropped."""
    import itertools
    fam = protocol["trigger_rules"]["families"]
    pts = [g for g in itertools.product(*[fam[f]["grid"] for f in FAMILIES]) if any(x is not None for x in g)]
    if len(pts) != protocol["trigger_rules"]["grid_points"]:
        raise ProtocolError(f"grid has {len(pts)} points, protocol says {protocol['trigger_rules']['grid_points']}")
    return pts


def split_time(protocol: dict) -> int:
    return int(protocol["data"]["as_of"]) - (protocol["split"]["window_days"] // 2) * 86400


def build_rows(snap: Snapshot, symbols: list, protocol: dict, halves: tuple = ("tuning", "evaluation")) -> tuple:
    """-> (rows, skipped). One row per eligible (symbol, bar), sorted by (t, symbol); only rows of the requested halves
    are built, so a tuning run never touches evaluation rows. Features use bars closed by t only."""
    as_of, S = int(protocol["data"]["as_of"]), split_time(protocol)
    out_cfg = protocol["rows"]["outcome"]
    hz, ref_h, mult = out_cfg["horizon_h"], out_cfg["ref_h"], out_cfg["mult"]
    start = as_of - protocol["split"]["window_days"] * 86400
    rows, skipped = [], {}
    for sym in symbols:
        bars = snap.candles(sym, 10 ** 7)
        n = len(bars)
        if n < MIN_INDEX + hz + 2:
            skipped[sym] = f"only {n} bars"
            continue
        prem = dict(snap.premium(sym, 10 ** 7))
        ts = [b[0] for b in bars]
        close, volume = [b[4] for b in bars], [b[5] for b in bars]
        cum, vcum, gcum = [0.0], [0.0], [0]  # cum[j+1]: sum of squared returns 0..j (return 0 is 0); gcum: spacing gaps
        for j in range(n):
            cum.append(cum[-1] + (math.log(close[j] / close[j - 1]) ** 2 if j else 0.0))
            vcum.append(vcum[-1] + volume[j])
            gcum.append(gcum[-1] + (1 if j and ts[j] - ts[j - 1] != H else 0))
        rv, srt, pct = [0.0] * n, [], [None] * n
        for j in range(24, n):
            rv[j] = math.sqrt((cum[j + 1] - cum[j - 23]) / 24)
            bisect.insort(srt, rv[j])
            if j - 720 >= 24:
                del srt[bisect.bisect_left(srt, rv[j - 720])]
            pct[j] = bisect.bisect_right(srt, rv[j]) / len(srt)
        for i in range(MIN_INDEX, n - hz):
            if gcum[i + hz + 1] - gcum[i - MIN_INDEX + 1]:
                continue  # a gap in bars i-192..i+24
            t = int(ts[i]) + H
            if t <= start:
                continue
            if t + hz * H <= S:
                half = "tuning"
            elif t > S and t + hz * H <= as_of:
                half = "evaluation"
            else:
                continue  # the embargo between the halves
            if half not in halves:
                continue
            ref = (cum[i + 1] - cum[i - ref_h + 1]) / ref_h
            fut = (cum[i + hz + 1] - cum[i + 1]) / hz
            v1, v4 = (cum[i] - cum[i - 168]) / 168, (cum[i - 3] - cum[i - 171]) / 168
            vmean = (vcum[i] - vcum[i - 168]) / 168
            a, b = prem.get(ts[i]), prem.get(ts[i] - H)
            rows.append((t, sym, -(-(t - S) // 86400) - 1, int(ref > 0 and math.sqrt(fut / ref) > mult),
                         abs(math.log(close[i] / close[i - 1])) / math.sqrt(v1) if v1 > 0 else 0.0,
                         abs(math.log(close[i] / close[i - 4])) / math.sqrt(v4 * 4) if v4 > 0 else 0.0,
                         volume[i] / vmean if vmean > 0 else 0.0,
                         abs(a - b) if a is not None and b is not None else 0.0, pct[i], rv[i], half))
    rows.sort(key=lambda r: (r[T], r[SYM]))
    return rows, skipped


def fired_families(row: tuple, g: tuple) -> list:
    """Which families of threshold tuple g (order FAMILIES; None = off) fire on this row."""
    return [f for f, thr, x in zip(FAMILIES, g, (row[Z1], row[Z4], row[VOL], row[PREM])) if thr is not None and x >= thr]


def select_triggers(cands: list, cooldown_h: float, cap: int) -> tuple:
    """cands: [(row, fired)] in time order. Per-symbol cooldown over kept triggers, then the cap of kept triggers per
    day block, in that order (the v1 order). -> (kept, dropped_by_cooldown, dropped_by_cap)."""
    last, per_block, kept, cooled, capped = {}, {}, [], 0, 0
    for row, fired in cands:
        t, sym, b = row[T], row[SYM], row[BLOCK]
        if sym in last and t - last[sym] < cooldown_h * H:
            cooled += 1
        elif per_block.get(b, 0) >= cap:
            capped += 1
        else:
            last[sym] = t
            per_block[b] = per_block.get(b, 0) + 1
            kept.append((row, fired))
    return kept, cooled, capped


def baseline_match(rows: list, target: int, cooldown_h: float, cap: int) -> dict:
    """The rate-matched volatility-persistence baseline on `rows` (one half): fire on the top k rows ranked by rv24_pct
    (ties: raw rv24, then time, then symbol), k chosen so the kept count (same cooldown and cap) is as close as possible
    to `target`: the smallest k reaching it, compared with k - 1, ties to the smaller k."""
    if target <= 0 or not rows:
        return {"theta": None, "share": 0.0, "kept": [], "dropped_by_cooldown": 0, "dropped_by_cap": 0}
    order = sorted(rows, key=lambda r: (-r[PCT], -r[RV], r[T], r[SYM]))
    n, cache = len(order), {}

    def at(k):
        if k not in cache:
            cands = sorted(order[:k], key=lambda r: (r[T], r[SYM]))
            cache[k] = select_triggers([(r, ()) for r in cands], cooldown_h, cap)
        return cache[k]

    lo, hi = 0, 1  # kept(0) = 0 < target
    while hi < n and len(at(hi)[0]) < target:  # gallop up from the rarest cut, then bisect
        lo, hi = hi, min(n, 2 * hi)
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if len(at(mid)[0]) >= target else (mid, hi)
    k = hi
    if k > 1 and abs(len(at(k - 1)[0]) - target) <= abs(len(at(k)[0]) - target):
        k -= 1
    kept, cooled, capped = at(k)
    return {"theta": order[k - 1][PCT], "share": k / n, "kept": kept,
            "dropped_by_cooldown": cooled, "dropped_by_cap": capped}


def _precision(kept: list) -> Optional[float]:
    return sum(r[SPIKE] for r, _ in kept) / len(kept) if kept else None


def _days(rows: list) -> int:
    return len({r[BLOCK] for r in rows})


def quantile(sorted_vals: list, q: float) -> float:
    """Type 7 (linear interpolation between order statistics)."""
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (pos - lo) * (sorted_vals[hi] - sorted_vals[lo])


def bootstrap(per_block: dict, draws: int, seed: int) -> dict:
    """Day-block bootstrap. per_block: {block: (v2_n, v2_k, base_n, base_k, rows_n, rows_k)}. Each draw resamples the
    blocks with replacement and recomputes the ratios from the summed counts. Draws with no v2 or no baseline trigger are
    dropped and counted."""
    blocks = sorted(per_block)
    rng = random.Random(seed)
    diff, lift_base, lift_baseline, dropped = [], [], [], 0
    for _ in range(draws):
        s = [0] * 6
        for b in rng.choices(blocks, k=len(blocks)):
            s = [x + y for x, y in zip(s, per_block[b])]
        n2, k2, nb, kb, nr, kr = s
        if not n2 or not nb:
            dropped += 1
            continue
        p2, pb = k2 / n2, kb / nb
        diff.append(p2 - pb)
        if kr:
            lift_base.append(p2 / (kr / nr))
        if kb:
            lift_baseline.append(p2 / pb)

    def ci(v):
        v = sorted(v)
        return None if not v else {"mean": round(sum(v) / len(v), 6), "lo90": round(quantile(v, 0.05), 6),
                                   "hi90": round(quantile(v, 0.95), 6), "draws": len(v)}
    return {"draws": draws, "seed": seed, "dropped_draws": dropped, "precision_diff": ci(diff),
            "lift_over_base_rate": ci(lift_base), "lift_over_baseline": ci(lift_baseline)}


def _prepare(snapshot: str, protocol: dict, halves: tuple) -> tuple:
    snap = Snapshot(snapshot)
    try:
        if snap.as_of != float(protocol["data"]["as_of"]):
            raise ProtocolError(f"snapshot as_of {snap.as_of} is not the protocol's {protocol['data']['as_of']}: "
                                "a different snapshot is a different trial")
        rows, skipped = build_rows(snap, trading_symbols(load_universe(None)), protocol, halves)
        return rows, skipped, snap.id
    finally:
        snap.close()


def _require_committed(path: str, what: str, enforce: bool) -> Optional[str]:
    commit = git_commit_of(path)
    if enforce and not commit:
        raise ProtocolError(f"{what} is not committed: commit {os.path.basename(path)} before running the trial")
    return commit


def tune(snapshot: str, protocol_path: Optional[str] = None, rules_out: Optional[str] = None,
         enforce_commit: bool = True) -> dict:
    """Choose v2's thresholds from the grid on the tuning half only and write the rules file. Refuses to overwrite it:
    tuning twice is a second look."""
    protocol = load_protocol(protocol_path)  # first: nothing is computed before the protocol is read
    protocol_path = protocol_path or PROTOCOL_PATH
    rules_out = rules_out or RULES_V2_PATH
    if os.path.exists(rules_out):
        raise ProtocolError(f"{rules_out} exists: this trial tunes once")
    commit = _require_committed(protocol_path, "the protocol", enforce_commit)
    pts = grid_points(protocol)
    rows, skipped, snap_id = _prepare(snapshot, protocol, ("tuning",))
    sel, tr = protocol["selection"], protocol["trigger_rules"]
    cooldown, cap = tr["cooldown_h"], tr["daily_cap"]
    days = _days(rows)
    lows = [min(x for x in col if x is not None) for col in zip(*pts)]
    pre = [r for r in rows if r[Z1] >= lows[0] or r[Z4] >= lows[1] or r[VOL] >= lows[2] or r[PREM] >= lows[3]]
    bcache, best, feasible, table = {}, None, 0, []
    for idx, g in enumerate(pts):
        cands = [(r, f) for r in pre if (f := fired_families(r, g))]
        kept, _, _ = select_triggers(cands, cooldown, cap)
        n, share = len(kept), _days([r for r, _ in kept]) / days
        ok = share <= FIRE_DAY_CAP and n >= MIN_KEPT
        entry = {"index": idx, "thresholds": dict(zip(FAMILIES, g)), "kept": n, "fire_day_share": round(share, 4),
                 "feasible": ok}
        if ok:
            feasible += 1
            if n not in bcache:
                bcache[n] = baseline_match(rows, n, protocol["baseline"]["cooldown_h"], protocol["baseline"]["daily_cap"])
            pv2, pb = _precision(kept), _precision(bcache[n]["kept"])
            entry.update(precision=round(pv2, 4), baseline_precision=round(pb, 4), objective=round(pv2 - pb, 6))
            key = (-(pv2 - pb), share, n, idx)
            if best is None or key < best[0]:
                best = (key, idx, g, entry)
        table.append(entry)
    out = {"version": 2, "protocol_sha256": file_sha256(protocol_path), "protocol_commit": commit,
           "snapshot_id": snap_id, "note": "Chosen on the tuning half only (watcher_v2_protocol.json). Do not edit by hand: "
           "a changed threshold is a new trial.",
           "cooldown_h": cooldown, "daily_cap": cap, "outcome": protocol["rows"]["outcome"],
           "tuning": {"rows": len(rows), "days": days, "skipped_symbols": skipped, "grid_points": len(pts),
                      "feasible": feasible, "none_feasible": best is None,
                      "ranked_top": sorted([e for e in table if e["feasible"]], key=lambda e: -e["objective"])[:10]}}
    if best is None:
        out.update(selected=None, rules=[])
    else:
        _, idx, g, entry = best
        kinds = {f: protocol["trigger_rules"]["families"][f]["kind"] for f in FAMILIES}
        bars = {"ret1h_z": 1, "ret4h_z": 4}
        key = {"abs_return_z": "z", "volume_ratio": "ratio", "premium_abs_change": "threshold"}
        out["selected"] = {**entry, "baseline": {k: v for k, v in bcache[entry["kept"]].items() if k != "kept"}}
        out["rules"] = [{"id": f, "kind": kinds[f], **({"bars": bars[f], "lookback_h": 168} if f in bars else {}),
                         **({"lookback_h": 168} if f == "volume_x" else {}), key[kinds[f]]: thr}
                        for f, thr in zip(FAMILIES, g) if thr is not None]
    with open(rules_out, "x") as f:
        json.dump(out, f, indent=2)
        f.write("\n")
    return out


def feasibility_counts(snapshot: str, protocol: dict) -> dict:
    """Why the grid was (in)feasible: kept-trigger counts and fire-day shares per grid point on the TUNING half. Counts
    only, no outcome labels, so it cannot guide a re-tune; it only explains a failure."""
    pts = grid_points(protocol)
    rows, _, _ = _prepare(snapshot, protocol, ("tuning",))
    tr, days = protocol["trigger_rules"], _days(rows)
    lows = [min(x for x in col if x is not None) for col in zip(*pts)]
    pre = [r for r in rows if r[Z1] >= lows[0] or r[Z4] >= lows[1] or r[VOL] >= lows[2] or r[PREM] >= lows[3]]
    stats = []
    for g in pts:
        kept, _, _ = select_triggers([(r, f) for r in pre if (f := fired_families(r, g))], tr["cooldown_h"], tr["daily_cap"])
        stats.append((g, len(kept), _days([r for r, _ in kept]) / days))
    by_g = {x[0]: x for x in stats}
    point = lambda x: {"thresholds": dict(zip(FAMILIES, x[0])), "kept": x[1], "fire_day_share": round(x[2], 4)}
    cap_ok = [x for x in stats if x[2] <= FIRE_DAY_CAP]
    enough = [x for x in stats if x[1] >= MIN_KEPT]
    return {"grid_points": len(stats), "tuning_days": days, "meet_cap": len(cap_ok), "meet_min_kept": len(enough),
            "meet_both": sum(1 for x in stats if x[2] <= FIRE_DAY_CAP and x[1] >= MIN_KEPT),
            "most_kept_among_points_meeting_cap": point(max(cap_ok, key=lambda x: (x[1], -x[2]))) if cap_ok else None,
            "lowest_fire_day_share_among_points_with_enough_kept": point(min(enough, key=lambda x: (x[2], -x[1])))
            if enough else None,
            "all_families_on_loosest": point(by_g[tuple(lows)]),
            "all_families_on_strictest": point(by_g[tuple(max(x for x in col if x is not None) for col in zip(*pts))])}


def _by_rule(kept: list) -> dict:
    out = {f: {"triggers": 0, "spikes": 0} for f in FAMILIES}
    for r, fired in kept:
        for f in fired:
            out[f]["triggers"] += 1
            out[f]["spikes"] += r[SPIKE]
    return {f: {**v, "precision": round(v["spikes"] / v["triggers"], 4) if v["triggers"] else None}
            for f, v in out.items()}


def _log(kept: list) -> list:
    return [{"t": r[T], "symbol": r[SYM], "block": r[BLOCK], "rules": list(fired), "spike": r[SPIKE]} for r, fired in kept]


def evaluate(snapshot: str, out_path: str, protocol_path: Optional[str] = None, rules_path: Optional[str] = None,
             enforce_commit: bool = True) -> dict:
    """Run v2 once on the evaluation half and write the report. Refuses a second evaluation."""
    protocol = load_protocol(protocol_path)  # first
    protocol_path = protocol_path or PROTOCOL_PATH
    rules_path = rules_path or RULES_V2_PATH
    pcommit = _require_committed(protocol_path, "the protocol", enforce_commit)
    rcommit = _require_committed(rules_path, "the tuned rules file", enforce_commit)
    import glob
    prior = glob.glob(os.path.join(os.path.dirname(os.path.abspath(out_path)), "watcher_v2_2*.json"))
    if prior or os.path.exists(out_path):
        raise ProtocolError(f"a v2 report exists ({(prior or [out_path])[0]}): this trial is evaluated once")
    with open(rules_path) as f:
        rules = json.load(f)
    if rules.get("protocol_sha256") != file_sha256(protocol_path):
        raise ProtocolError("the rules file was tuned under a different protocol")
    head = {"protocol": {"file": os.path.basename(protocol_path), "sha256": file_sha256(protocol_path), "commit": pcommit},
            "rules": {"file": os.path.basename(rules_path), "sha256": file_sha256(rules_path), "commit": rcommit,
                      "version": rules["version"], "selected": rules.get("selected")},
            "trial_log": {"trial": 2, "grid_points_searched": rules["tuning"]["grid_points"],
                          "feasible_on_tuning": rules["tuning"]["feasible"], "evaluations_of_evaluation_half": 1}}

    def finish(verdict, body):
        report = {"verdict": verdict, **head, **body}
        with open(out_path, "x") as f:
            json.dump(report, f, indent=2)
            f.write("\n")
        return report

    if rules.get("selected") is None:
        return finish(f"FAIL: no grid point met the firing cap ({FIRE_DAY_CAP:.0%} of days) and the minimum trigger count on the tuning "
                      "half, so v2 was not evaluated. Experiment 1 stops; no v3.",
                      {"evaluation": None, "diagnostics_tuning_half_counts_only": feasibility_counts(snapshot, protocol)})
    g = tuple(next((r[k] for r in rules["rules"] if r["id"] == f for k in ("z", "ratio", "threshold") if k in r), None)
              for f in FAMILIES)
    rows, skipped, snap_id = _prepare(snapshot, protocol, ("evaluation",))
    tr, bl = protocol["trigger_rules"], protocol["baseline"]
    days = _days(rows)
    v2, cooled, capped = select_triggers([(r, f) for r in rows if (f := fired_families(r, g))], tr["cooldown_h"], tr["daily_cap"])
    base = baseline_match(rows, len(v2), bl["cooldown_h"], bl["daily_cap"])
    n2, nb = len(v2), len(base["kept"])
    tol = max(MATCH_TOL_MIN, math.ceil(MATCH_TOL_FRAC * n2))
    per_block = {b: [0] * 6 for b in {r[BLOCK] for r in rows}}
    for r in rows:
        per_block[r[BLOCK]][4] += 1
        per_block[r[BLOCK]][5] += r[SPIKE]
    for kept, off in ((v2, 0), (base["kept"], 2)):
        for r, _ in kept:
            per_block[r[BLOCK]][off] += 1
            per_block[r[BLOCK]][off + 1] += r[SPIKE]
    iv = protocol["interval"]
    bs = bootstrap({b: tuple(v) for b, v in per_block.items()}, iv["draws"], iv["seed"])
    p2, pb = _precision(v2), _precision(base["kept"])
    base_rate = sum(r[SPIKE] for r in rows) / len(rows) if rows else None
    fire2, fireb = _days([r for r, _ in v2]) / days, _days([r for r, _ in base["kept"]]) / days
    lo = bs["precision_diff"]["lo90"] if bs["precision_diff"] else None
    cap_ok, stable = fire2 <= FIRE_DAY_CAP, bs["dropped_draws"] <= INVALID_DRAW_FRAC * bs["draws"]
    if n2 == 0:
        verdict = "FAIL: v2 fired no triggers on the evaluation half, so there is nothing to compare."
    elif not cap_ok:
        verdict = f"FAIL: v2 fires on {fire2:.1%} of evaluation days, above the {FIRE_DAY_CAP:.0%} cap. Experiment 1 stops; no v3."
    elif lo is None or not stable:
        verdict = "FAIL: too many bootstrap draws had no trigger to compare. Experiment 1 stops; no v3."
    elif lo > 0:
        verdict = (f"PASS: v2 beats the rate-matched volatility-persistence baseline (precision {p2:.3f} vs {pb:.3f}; lower 90% "
                   f"bound of the difference {lo:+.3f} > 0) and fires on {fire2:.1%} of days (cap {FIRE_DAY_CAP:.0%}).")
    else:
        verdict = (f"FAIL: v2 does not beat the rate-matched volatility-persistence baseline (precision {p2:.3f} vs {pb:.3f}; "
                   f"lower 90% bound of the difference {lo:+.3f} is not > 0). Experiment 1 stops; no v3.")
    rnd = lambda x: None if x is None else round(x, 4)
    return finish(verdict, {
        "data": {"snapshot_id": snap_id, "as_of": protocol["data"]["as_of"], "skipped_symbols": skipped,
                 "eligible_rows": len(rows), "days": days},
        "evaluation": {
            "v2": {"triggers": n2, "fire_days": _days([r for r, _ in v2]), "fire_day_share": rnd(fire2),
                   "dropped_by_cooldown": cooled, "dropped_by_cap": capped, "precision": rnd(p2), "by_rule": _by_rule(v2)},
            "baseline": {"name": bl["name"], "theta": base["theta"], "share_of_rows_firing": rnd(base["share"]),
                         "triggers": nb, "fire_days": _days([r for r, _ in base["kept"]]), "fire_day_share": rnd(fireb),
                         "dropped_by_cooldown": base["dropped_by_cooldown"], "dropped_by_cap": base["dropped_by_cap"],
                         "precision": rnd(pb), "count_matched": abs(nb - n2) <= tol, "tolerance": tol},
            "base_rate": rnd(base_rate), "lift_over_base_rate": rnd(p2 / base_rate) if p2 is not None and base_rate else None,
            "lift_over_baseline": rnd(p2 / pb) if p2 is not None and pb else None,
            "bootstrap_90": bs,
            "wilson95_reference": {"label": "too narrow: overlapping outcome windows and volatility clustering",
                                   "v2": wilson(sum(r[SPIKE] for r, _ in v2), n2),
                                   "baseline": wilson(sum(r[SPIKE] for r, _ in base["kept"]), nb)},
            "pass_rule": {"firing_cap_ok": cap_ok, "bootstrap_stable": stable, "precision_diff_lo90": lo,
                          "satisfied": bool(n2 and cap_ok and stable and lo is not None and lo > 0)},
            "per_day": {str(b): {"v2": v[0:2], "baseline": v[2:4], "rows": v[4:6]} for b, v in sorted(per_block.items())}},
        "trigger_logs": {"v2": _log(v2), "baseline": _log(base["kept"])}})


def main_v2(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cipher_swarm watch-v2", description="rules v2: one pre-registered trial")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("tune", "evaluate"):
        p = sub.add_parser(name)
        p.add_argument("--snapshot", required=True)
        p.add_argument("--protocol", default=None)
        p.add_argument("--rules", default=None, help="the tuned rules file (default cipher_swarm/watch_rules_v2.json)")
    sub.choices["evaluate"].add_argument("--out", required=True, help="eval_results/watcher_v2_<date>.json")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "tune":
            res = tune(a.snapshot, a.protocol, a.rules)
            print(json.dumps({k: res[k] for k in ("selected", "tuning")}, indent=2))
        else:
            res = evaluate(a.snapshot, a.out, a.protocol, a.rules)
            print(res["verdict"])
    except ProtocolError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    return 0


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
