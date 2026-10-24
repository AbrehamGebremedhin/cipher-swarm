"""Experiment 3: do scheduled events (FOMC, CPI, Deribit monthly expiries) move realised volatility? Power-gated, one shot.

Everything that decides the outcome is in eval_results/events_protocol.json, which is read first, must be committed, and
is hashed into the report. No LLM, no model calls, no network: it reads one pinned Hyperliquid snapshot and the calendar.

The order is fixed:
  1. read the protocol;
  2. find the eligible events and give each its matched placebo windows, from timestamps only;
  3. POWER GATE, from placebo windows only: the SD of (outcome - mean of its placebos) over placebo-vs-placebo groups,
     the minimum detectable difference 2.8 * SD / sqrt(n_events) against the minimum worthwhile effect ln(1.2);
  4. if the study is underpowered: write the report ("outcomes not read", events found and needed, the date that many
     are reachable) and stop. The code path that computes an event window's outcome (`Outcomes.event`) is never called;
  5. only if the gate passes: read the event outcomes once and report the bootstrap interval of the mean difference.

Unit of analysis: the event. The 24 coins' outcomes at one event are averaged into one number.
Every result is labelled with the lead-time assumption the calendar rows were built with.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import math
import os
import random
import statistics
import sys
from typing import Optional

from . import econ_calendar
from .snapshot import Snapshot, load_universe, trading_symbols
from .watcher import ProtocolError, file_sha256, git_commit_of, quantile

H, DAY = 3600, 86400
WINDOW_H, REF_H = 24, 168            # the 24 bars of a window and the 168 returns before it (protocol: outcome)
SEPARATION_S = 3 * DAY               # a placebo start is at least this far from every calendar event (protocol: placebo)
Z_POWER = 2.8                        # 80% power at the two-sided 5% level (protocol: power_gate)
MIN_EFFECT = math.log(1.2)           # the minimum worthwhile effect: a 20% change in volatility
MIN_PLACEBOS = 2                     # an event with fewer matched placebos is dropped
FIRST_RETURN = REF_H + 1             # bars before a window start that its reference needs: 169
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROTOCOL_PATH = os.path.join(REPO_ROOT, "eval_results", "events_protocol.json")


def load_protocol(path: Optional[str] = None) -> dict:
    with open(path or PROTOCOL_PATH) as f:
        return json.load(f)


def utc(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def slot_class(start: int) -> tuple:
    d = dt.datetime.fromtimestamp(start, dt.timezone.utc)
    return d.weekday(), d.hour


# ---------------------------------------------------------------------------------------------------- bars and outcomes
class Bars:
    """Hourly closes of the coins with a gap-free series, and the per-window outcome built from them."""

    def __init__(self, snapshot_path: str, symbols: list, min_coins: int):
        snap = Snapshot(snapshot_path)
        try:
            self.as_of = snap.as_of
            self.snapshot_id = snap.id
            raw = {s: snap.candles(s, 10 ** 7) for s in symbols}
        finally:
            snap.close()
        self.coins, self.left_out = {}, {}
        for sym, rows in raw.items():
            if not rows:
                self.left_out[sym] = "no bars"
            elif any(b[0] - a[0] != H for a, b in zip(rows, rows[1:])):
                self.left_out[sym] = "gap in the hourly series"
            else:
                cum = [0.0]
                for j, r in enumerate(rows):
                    cum.append(cum[-1] + (math.log(r[4] / rows[j - 1][4]) ** 2 if j else 0.0))
                self.coins[sym] = (int(rows[0][0]), len(rows), cum)
        if len(self.coins) < min_coins:
            raise ProtocolError(f"only {len(self.coins)} usable coins, the protocol needs {min_coins}: {self.left_out}")
        self.min_coins = min_coins
        self.first = min(c[0] for c in self.coins.values()) + FIRST_RETURN * H
        self.last = max(c[0] + (c[1] - 1) * H for c in self.coins.values()) - (WINDOW_H - 1) * H

    def _index(self, coin: tuple, start: int) -> Optional[int]:
        i, rem = divmod(start - coin[0], H)
        return i if rem == 0 and FIRST_RETURN <= i and i + WINDOW_H - 1 <= coin[1] - 1 else None

    def covers(self, start: int) -> bool:
        """Timestamps only: do enough coins have the reference and the window? Never looks at a value."""
        return sum(1 for c in self.coins.values() if self._index(c, start) is not None) >= self.min_coins

    def window(self, start: int) -> Optional[float]:
        """Mean over coins of 0.5 * ln(F / R) for the window starting at `start`; None if too few coins have it."""
        ys = []
        for coin in self.coins.values():
            i = self._index(coin, start)
            if i is None:
                continue
            cum = coin[2]
            f, r = (cum[i + WINDOW_H] - cum[i]) / WINDOW_H, (cum[i] - cum[i - REF_H]) / REF_H
            if f > 0 and r > 0:
                ys.append(0.5 * math.log(f / r))
        return statistics.fmean(ys) if len(ys) >= self.min_coins else None


class Outcomes:
    """The only two ways to read an outcome. `placebo` serves the power gate and the placebo side; `event` is called
    only after the gate has passed (a test replaces it with a function that raises)."""

    def __init__(self, bars: Bars):
        self.bars = bars

    def placebo(self, start: int) -> Optional[float]:
        return self.bars.window(start)

    def event(self, start: int) -> Optional[float]:
        return self.bars.window(start)


# ---------------------------------------------------------------------------------------------------- events and placebos
def calendar_events(protocol: dict, retrievals: Optional[list] = None) -> tuple:
    """-> (events, all_event_times). Events: the protocol's kinds, built under its lead-time assumption (changed-date events
    are excluded by the calendar then). all_event_times: every event of every kind, changed dates included, for placebo
    separation."""
    lead = protocol["events"]["lead_time_assumption_days"]
    kinds = set(protocol["events"]["kinds"])
    events = [{"id": r[0], "kind": r[1], "event_ts": int(r[3]), "start": int(r[3]) // H * H}
              for r in econ_calendar.rows(lead, retrievals) if r[1] in kinds]
    times = sorted(int(r[3]) for r in econ_calendar.rows(None, retrievals))
    return sorted(events, key=lambda e: (e["event_ts"], e["id"])), times


def placebo_pools(bars: Bars, classes: set, times: list) -> dict:
    """{class: [start, ...]} chronological: every hour-aligned start of that (weekday, hour) with data, at least
    SEPARATION_S from every calendar event."""
    pools = {c: [] for c in classes}
    for start in range(int(math.ceil(bars.first / H)) * H, int(bars.last) + 1, H):
        c = slot_class(start)
        if c in pools and bars.covers(start) and min(abs(start - t) for t in times) >= SEPARATION_S:
            pools[c].append(start)
    return pools


def assign_placebos(events: list, pools: dict, per_event: int) -> tuple:
    """Events in time order each take the `per_event` nearest unused placebos of their class (ties: the earlier).
    -> ({event id: [starts]}, [dropped event ids])."""
    used, out, dropped = set(), {}, []
    for e in events:
        free = [s for s in pools.get(slot_class(e["start"]), []) if s not in used]
        mine = sorted(free, key=lambda s: (abs(s - e["start"]), s))[:per_event]
        if len(mine) < MIN_PLACEBOS:
            dropped.append(e["id"])
            continue
        used.update(mine)
        out[e["id"]] = sorted(mine)
    return out, dropped


def pseudo_groups(pool: list, per_event: int) -> list:
    """Placebo-vs-placebo groups of one class: the earliest unused slot is the pseudo-event, its `per_event` nearest unused
    slots are its pseudo-placebos, then all are used. -> [(pseudo_event_start, [placebo starts])]."""
    unused, out = list(pool), []
    while len(unused) >= per_event + 1:
        p = unused.pop(0)
        mine = sorted(unused, key=lambda s: (abs(s - p), s))[:per_event]
        out.append((p, sorted(mine)))
        unused = [s for s in unused if s not in mine]
    return out


# ---------------------------------------------------------------------------------------------------- the gate
def gate_sd(outcomes: Outcomes, pools: dict, per_event: int) -> tuple:
    """SD of the placebo-vs-placebo difference, from placebo outcomes only. -> (sd or None, groups used, groups dropped)."""
    ds, dropped = [], 0
    for c in sorted(pools):
        for p, mine in pseudo_groups(pools[c], per_event):
            y, ys = outcomes.placebo(p), [outcomes.placebo(s) for s in mine]
            if y is None or any(v is None for v in ys):
                dropped += 1
            else:
                ds.append(y - statistics.fmean(ys))
    return (statistics.stdev(ds) if len(ds) >= 2 else None), len(ds), dropped


def events_needed(sd: float) -> int:
    return math.ceil((Z_POWER * sd / MIN_EFFECT) ** 2)


def reachable(found: int, needed: int, future: list, per_year: float, as_of: float) -> dict:
    """The date `needed` events are reached: the calendar's later study events in time order, then its yearly rate."""
    more = max(0, needed - found)
    if more == 0:
        return {"events_still_needed": 0, "date": "already reached", "within_calendar": True}
    if more <= len(future):
        t, inside = future[more - 1] + WINDOW_H * H, True
    else:
        t = (future[-1] if future else as_of) + WINDOW_H * H + (more - len(future)) / per_year * 365.25 * DAY
        inside = False
    return {"events_still_needed": more, "date": utc(t)[:10], "within_calendar": inside}


def bootstrap(ds: list, draws: int, seed: int) -> dict:
    """Bootstrap over events: resample with replacement, statistic = mean. 95% interval, type 7 percentiles."""
    rng, means = random.Random(seed), []
    for _ in range(draws):
        means.append(statistics.fmean(rng.choices(ds, k=len(ds))))
    means.sort()
    return {"draws": draws, "seed": seed, "mean_d": round(statistics.fmean(ds), 6), "lo95": round(quantile(means, 0.025), 6),
            "hi95": round(quantile(means, 0.975), 6)}


def run(snapshot: str, out_path: str, protocol_path: Optional[str] = None, outcomes: Optional[Outcomes] = None,
        enforce_commit: bool = True, retrievals: Optional[list] = None) -> dict:
    protocol = load_protocol(protocol_path)  # first: nothing is computed before the protocol is read
    protocol_path = protocol_path or PROTOCOL_PATH
    commit = git_commit_of(protocol_path)
    if enforce_commit and not commit:
        raise ProtocolError("the protocol is not committed: commit events_protocol.json before running the study")
    prior = glob.glob(os.path.join(os.path.dirname(os.path.abspath(out_path)), "events_v1_*.json"))
    if prior or os.path.exists(out_path):
        raise ProtocolError(f"an events report exists ({(prior or [out_path])[0]}): this study is run once")
    bars = build_bars(snapshot, protocol)
    if bars.as_of != float(protocol["data"]["as_of"]):
        raise ProtocolError(f"snapshot as_of {bars.as_of} is not the protocol's {protocol['data']['as_of']}: a different study")
    outcomes = outcomes or Outcomes(bars)
    per_event = protocol["placebo"]["per_event"]
    lead = protocol["events"]["lead_time_assumption_days"]
    label = f"lead_time_assumption_days={lead:g}"

    # 2. events and placebos: timestamps only
    events, times = calendar_events(protocol, retrievals)
    eligible = [e for e in events if bars.covers(e["start"])]
    classes = {slot_class(e["start"]) for e in eligible}
    pools = placebo_pools(bars, classes, times)
    placebos, dropped = assign_placebos(eligible, pools, per_event)
    used = [e for e in eligible if e["id"] in placebos]
    by_kind = lambda evs: {k: sum(1 for e in evs if e["kind"] == k) for k in protocol["events"]["kinds"]}
    found = {"calendar_events_of_the_study_kinds": len(events), "by_kind_in_calendar": by_kind(events),
             "eligible_inside_the_data": len(eligible), "by_kind_eligible": by_kind(eligible),
             "dropped_for_too_few_placebos": dropped, "used": len(used), "by_kind_used": by_kind(used)}

    # 3. the power gate: placebo outcomes only
    sd, groups, groups_dropped = gate_sd(outcomes, pools, per_event)
    n = len(used)
    mdd = Z_POWER * sd / math.sqrt(n) if sd is not None and n else None
    gate = {"placebo_groups": groups, "groups_dropped_for_missing_outcomes": groups_dropped, "sd_of_difference": sd,
            "events_used": n, "z_power": Z_POWER, "minimum_detectable_difference": mdd,
            "minimum_worthwhile_effect": MIN_EFFECT, "minimum_groups": protocol["power_gate"]["minimum_groups"]}
    head = {"lead_time_assumption": label, "protocol": {"file": os.path.basename(protocol_path), "sha256": file_sha256(protocol_path),
                                                       "commit": commit},
            "data": {"snapshot_id": bars.snapshot_id, "as_of": bars.as_of, "coins": len(bars.coins), "coins_left_out": bars.left_out},
            "events": found, "gate": gate}

    def finish(verdict, body):
        report = {"verdict": verdict, **head, **body}
        with open(out_path, "x") as f:
            json.dump(report, f, indent=2)
            f.write("\n")
        return report

    cannot = sd is None or groups < protocol["power_gate"]["minimum_groups"] or not n
    if cannot or mdd > MIN_EFFECT:
        future = sorted(e["event_ts"] for e in events if e["event_ts"] > bars.as_of)
        years = sorted({dt.datetime.fromtimestamp(e["event_ts"], dt.timezone.utc).year for e in events})
        per_year = sum(1 for e in events if dt.datetime.fromtimestamp(e["event_ts"], dt.timezone.utc).year == years[-1]) or 1
        needed = None if sd is None else events_needed(sd)
        reach = None if needed is None else reachable(n, needed, future, per_year, bars.as_of)
        why = ("the SD could not be estimated from enough placebo groups" if cannot
               else f"the minimum detectable difference {mdd:.3f} exceeds the minimum worthwhile effect {MIN_EFFECT:.3f}")
        return finish(
            f"UNDERPOWERED: outcomes not read. {n} usable events; {why}." +
            (f" About {needed} events are needed, reachable around {reach['date']} (assumptions listed in the report)." if reach else "") +
            f" Every figure assumes {label}.",
            {"event_outcomes_read": False, "events_needed": needed,
             "reachable": None if reach is None else {**reach, "study_events_per_year_in_calendar": per_year,
                                                       "calendar_year_used_for_the_rate": years[-1]},
             "assumptions_of_the_date": protocol["power_gate"]["underpowered_report"][-1]})

    # 5. the gate passed: read the event outcomes, once
    rows, skipped = [], []
    for e in used:
        y = outcomes.event(e["start"])
        base = [outcomes.placebo(s) for s in placebos[e["id"]]]
        if y is None or any(v is None for v in base):
            skipped.append(e["id"])
        else:
            rows.append({"id": e["id"], "kind": e["kind"], "start": utc(e["start"]), "event_outcome": round(y, 6),
                         "placebo_mean": round(statistics.fmean(base), 6), "d": round(y - statistics.fmean(base), 6)})
    if len(rows) < 2:
        return finish("UNDERPOWERED: too few events had outcomes. " + f"Every figure assumes {label}.",
                      {"event_outcomes_read": True, "events_skipped_for_missing_outcomes": skipped})
    iv = protocol["evaluation_if_the_gate_passes"]["interval"]
    bs = bootstrap([r["d"] for r in rows], iv["draws"], iv["seed"])
    reading = ("the interval excludes 0: event windows differ from matched placebos" if bs["lo95"] > 0 or bs["hi95"] < 0 else
               "the interval includes 0")
    if -MIN_EFFECT < bs["lo95"] and bs["hi95"] < MIN_EFFECT:
        reading += "; it lies inside +/- ln(1.2): no effect larger than the minimum worthwhile effect"
    elif bs["lo95"] <= 0 <= bs["hi95"]:
        reading += "; it is wider than +/- ln(1.2): inconclusive"
    return finish(f"EVALUATED: mean event-minus-placebo log volatility ratio {bs['mean_d']:+.3f} (95% interval "
                  f"{bs['lo95']:+.3f} to {bs['hi95']:+.3f}) over {len(rows)} events; {reading}. Every figure assumes {label}.",
                  {"event_outcomes_read": True, "interval": bs, "events_skipped_for_missing_outcomes": skipped, "per_event": rows})


def build_bars(snapshot: str, protocol: dict) -> Bars:
    return Bars(snapshot, trading_symbols(load_universe(None)), protocol["data"]["min_coins"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cipher_swarm events-study", description=__doc__.split("\n")[0])
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--out", required=True, help="eval_results/events_v1_<date>.json")
    ap.add_argument("--protocol", default=None)
    a = ap.parse_args(argv)
    try:
        report = run(a.snapshot, a.out, a.protocol)
    except ProtocolError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(report["verdict"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
