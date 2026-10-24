#!/usr/bin/env python3
"""Collector health: reads a collector archive (cipher_swarm/collector.py) and says in plain text whether it is sound.

Read-only and stdlib-only. The archive is opened with SQLite's mode=ro&immutable=1: no lock, no -shm or -wal file is
created, nothing is written anywhere. (Rows still sitting in a non-empty -wal file are not visible to an immutable
reader; the report says so when that file exists.)

Reports: fetch runs per UTC day against the expected 48 (cron minutes 25,55 by default) minus the runs the collector
skipped in its 00:00-00:20 UTC blackout; missed slots (an expected slot with no run near it); gaps longer than 45
minutes between fetching runs; the age of the last fetch; no-data rows by source and reason; the database size and
its growth per day.

Exit code: 0 PASS, 1 WARN, 2 FAIL.
  FAIL  archive missing, unreadable, or not a collector archive; no fetch at all; last fetch older than 2 hours; or
        fewer than 80% of the expected runs in the last 7 days.
  WARN  any missed slot, any gap over 45 minutes, any failed run, a last fetch older than 45 minutes, a non-empty
        -wal file, or fewer than 95% of the expected runs over the whole archive.
  PASS  none of those.

  python3 tools/collector_check.py --archive archive/collector.db [--minutes 25,55] [--now 2026-10-24T10:00Z]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
import sys
import urllib.parse

SLOT_S, DAY = 1800, 86400
GRACE_BEFORE_S, GRACE_AFTER_S = 300, 1200   # a run covers a slot if it is in [slot - 5 min, slot + 20 min]
GAP_WARN_S, STALE_WARN_S, STALE_FAIL_S = 45 * 60, 45 * 60, 2 * 3600
PRIMARY = "metaAndAssetCtxs"                  # one fetches row per run per source: count runs through this one
REQUIRED_TABLES = {"archive_meta", "fetches", "asset_ctx", "predicted", "no_data"}
PASS, WARN, FAIL = 0, 1, 2


def utc(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def parse_now(s) -> float:
    if s is None:
        import time
        return time.time()
    try:
        return float(s)
    except ValueError:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def open_ro(path: str) -> sqlite3.Connection:
    """Open a database for reading only, immutable: never locks, never creates a sidecar file."""
    uri = "file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def slots_between(lo: float, hi: float, minutes) -> list:
    """Cron slots (every hour at the given minutes, UTC) with lo <= slot <= hi."""
    out, hour = [], int(lo // 3600) * 3600
    while hour <= hi:
        out += [hour + m * 60 for m in minutes if lo <= hour + m * 60 <= hi]
        hour += 3600
    return out


def analyse(path: str, now: float, minutes=(25, 55)) -> dict:
    """Everything the report prints, as data. Raises ValueError for an archive that cannot be judged."""
    if not os.path.exists(path):
        raise ValueError(f"no such archive: {path}")
    try:
        db = open_ro(path)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.DatabaseError as e:
        raise ValueError(f"cannot read {path} as a database: {e}")
    if not REQUIRED_TABLES <= tables:
        raise ValueError(f"{path} is not a collector archive (missing {sorted(REQUIRED_TABLES - tables)})")
    try:
        runs = [(t, st) for t, st in db.execute("SELECT fetched_at, status FROM fetches WHERE source=? ORDER BY fetched_at, id",
                                                (PRIMARY,))]
        no_data = db.execute("SELECT source, substr(reason, 1, instr(reason || ':', ':') - 1), COUNT(*) FROM no_data "
                             "GROUP BY 1, 2 ORDER BY 1, 2").fetchall()
        rows = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("fetches", "asset_ctx", "predicted", "no_data")}
    finally:
        db.close()
    wal = path + "-wal"
    size = os.path.getsize(path) + (os.path.getsize(wal) if os.path.exists(wal) else 0)
    rep = {"path": path, "now": now, "minutes": list(minutes), "rows": rows, "size_bytes": size,
           "wal_nonempty": os.path.exists(wal) and os.path.getsize(wal) > 0,
           "no_data": [{"source": s, "kind": k, "n": n} for s, k, n in no_data]}
    if not runs:
        rep.update(runs=0, days=[], missed=[], gaps=[], last_run=None, age_s=None, verdict=FAIL, reasons=["no fetch at all"])
        return rep
    times = [t for t, _ in runs]
    first, last = times[0], times[-1]
    skipped_by_day, fetched_by_day, failed_by_day = {}, {}, {}
    for t, st in runs:
        d = int(t // DAY)
        if st == "skipped":
            skipped_by_day[d] = skipped_by_day.get(d, 0) + 1
        else:
            fetched_by_day[d] = fetched_by_day.get(d, 0) + 1
            failed_by_day[d] = failed_by_day.get(d, 0) + (st == "failed")
    slots = slots_between(first - GRACE_BEFORE_S, now - GRACE_AFTER_S, minutes)
    missed = [s for s in slots if not any(s - GRACE_BEFORE_S <= t <= s + GRACE_AFTER_S for t in times)]  # times sorted; small
    slots_by_day = {}
    for s in slots:
        slots_by_day[int(s // DAY)] = slots_by_day.get(int(s // DAY), 0) + 1
    days = []
    for d in sorted(set(slots_by_day) | set(fetched_by_day) | set(skipped_by_day)):
        expected = slots_by_day.get(d, 0) - skipped_by_day.get(d, 0)
        days.append({"day": dt.datetime.fromtimestamp(d * DAY, dt.timezone.utc).strftime("%Y-%m-%d"),
                     "fetches": fetched_by_day.get(d, 0), "failed": failed_by_day.get(d, 0),
                     "skipped": skipped_by_day.get(d, 0), "expected": expected,
                     "missed": sum(1 for s in missed if int(s // DAY) == d)})
    fetching = [t for t, st in runs if st != "skipped"]
    gaps = [{"from": a, "to": b, "minutes": round((b - a) / 60)} for a, b in zip(fetching, fetching[1:]) if b - a > GAP_WARN_S]
    age = now - last
    span_days = max(1.0, (last - first) / DAY)
    exp_total = sum(x["expected"] for x in days)
    exp_week = sum(x["expected"] for x in days if x["day"] >= utc(now - 7 * DAY)[:10])
    got_week = sum(x["fetches"] for x in days if x["day"] >= utc(now - 7 * DAY)[:10])
    complete = sum(x["fetches"] for x in days) / exp_total if exp_total else 1.0
    complete_week = got_week / exp_week if exp_week else 1.0
    reasons_fail = ([f"last fetch {age / 3600:.1f} h ago (over 2 h)"] if age > STALE_FAIL_S else []) + (
        [f"only {complete_week:.0%} of the expected runs in the last 7 days"] if complete_week < 0.80 else [])
    reasons_warn = ([f"{len(missed)} missed slot(s)"] if missed else []) + (
        [f"{len(gaps)} gap(s) over 45 minutes"] if gaps else []) + (
        [f"{sum(failed_by_day.values())} failed run(s)"] if sum(failed_by_day.values()) else []) + (
        [f"last fetch {age / 60:.0f} min ago (over 45)"] if STALE_WARN_S < age <= STALE_FAIL_S else []) + (
        ["a non-empty -wal file: recent rows may not be visible"] if rep["wal_nonempty"] else []) + (
        [f"{complete:.0%} of the expected runs overall"] if complete < 0.95 else [])
    rep.update(runs=len(runs), days=days, missed=missed, gaps=gaps, last_run=last, age_s=age,
               size_per_day_bytes=size / span_days, span_days=round(span_days, 2), completeness=round(complete, 4),
               completeness_7d=round(complete_week, 4), failed=sum(failed_by_day.values()),
               verdict=FAIL if reasons_fail else WARN if reasons_warn else PASS, reasons=reasons_fail + reasons_warn)
    return rep


def render(rep: dict) -> str:
    v = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL"}[rep["verdict"]]
    out = [f"collector check: {v}", f"archive: {rep['path']}  (as of {utc(rep['now'])}, cron minutes {rep['minutes']})"]
    out += [f"  - {r}" for r in rep["reasons"]]
    if not rep["runs"]:
        return "\n".join(out)
    out.append(f"runs: {rep['runs']} over {rep['span_days']} days; last fetch {utc(rep['last_run'])} "
               f"({rep['age_s'] / 60:.0f} min ago)")
    out.append("per UTC day: fetches (failed) / expected, skipped, missed slots")
    out += [f"  {d['day']}  {d['fetches']:>3} ({d['failed']}) / {d['expected']:>3}   skipped {d['skipped']}   missed {d['missed']}"
            for d in rep["days"]]
    out.append(f"missed slots: {len(rep['missed'])}" + ("".join(f"\n  {utc(s)}" for s in rep["missed"][:20])))
    out.append(f"gaps over 45 min: {len(rep['gaps'])}" + "".join(f"\n  {utc(g['from'])} -> {utc(g['to'])}  ({g['minutes']} min)"
                                                                 for g in rep["gaps"][:20]))
    out.append("no-data rows by source and kind: " + (", ".join(f"{x['source']}/{x['kind']}={x['n']}" for x in rep["no_data"]) or "none"))
    out.append(f"rows: " + ", ".join(f"{k}={n}" for k, n in rep["rows"].items()))
    out.append(f"size: {rep['size_bytes'] / 1e6:.2f} MB; growth about {rep['size_per_day_bytes'] / 1e6:.2f} MB per day")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--archive", required=True)
    ap.add_argument("--minutes", default="25,55", help="the cron minutes of the collector")
    ap.add_argument("--now", default=None, help="epoch seconds or ISO time (default: the clock; for tests)")
    a = ap.parse_args(argv)
    try:
        rep = analyse(a.archive, parse_now(a.now), tuple(int(m) for m in a.minutes.split(",")))
    except ValueError as e:
        print(f"collector check: FAIL\n  - {e}")
        return FAIL
    print(render(rep))
    return rep["verdict"]


if __name__ == "__main__":
    sys.exit(main())
