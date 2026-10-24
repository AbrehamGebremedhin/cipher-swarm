#!/usr/bin/env python3
"""One screen for the morning: did the daily run happen, what has resolved, is the collector healthy.

READ-ONLY. It never writes, never runs daily.sh or anything else, and imports nothing from cipher_swarm (whose
modules open databases for writing): only the standard library and tools/collector_check.py, itself read-only. Databases
are opened mode=ro&immutable=1, so not even a -shm file appears next to scores.db.

Prints: the last daily run (id, its t0, when its output was written); whether a run exists after 00:05 UTC today; the
tail of runs/daily/cron.log; resolved/open/unresolvable forecast counts per question type from scores.db; and the
collector_check verdict. Exit code: 0 all fine, 1 warning, 2 failure (no scores.db, a collector FAIL, or no daily run
after 00:05 UTC today once it is past 00:35).

  python3 tools/morning_check.py --repo /path/to/cipher-swarm --archive /path/to/collector.db
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector_check as cc  # noqa: E402

QTYPES = ("fund_hi", "up_7d", "vol_up_24h", "liq_touch_7d")


def run_outputs(daily: str) -> list:
    """[(mtime, path)] of the files a daily run writes, newest first."""
    files = glob.glob(os.path.join(daily, "brief-daily-*.json")) + glob.glob(os.path.join(daily, "daily-*.db"))
    return sorted(((os.stat(f).st_mtime, f) for f in files), reverse=True)


def scores(daily: str) -> dict:
    path = os.path.join(daily, "scores.db")
    if not os.path.exists(path):
        return {"error": f"no scores.db at {path}"}
    try:
        db = cc.open_ro(path)
        try:
            last = db.execute("SELECT run_id, MAX(t0) FROM forecasts GROUP BY run_id ORDER BY MAX(t0) DESC LIMIT 1").fetchone()
            by_q = {q: (r, o, u) for q, r, o, u in db.execute(
                "SELECT qtype, SUM(resolved=1), SUM(resolved=0), SUM(resolved=-1) FROM forecasts GROUP BY qtype")}
        finally:
            db.close()
    except sqlite3.DatabaseError as e:
        return {"error": f"cannot read scores.db: {e}"}
    return {"last": last, "by_qtype": by_q}


def tail(path: str, n: int) -> list:
    try:
        with open(path, "r", errors="replace") as f:
            return f.read().splitlines()[-n:]
    except OSError as e:
        return [f"(cannot read {path}: {e})"]


def report(repo: str, archive: str, now: float, cron_lines: int = 12) -> tuple:
    daily = os.path.join(repo, "runs", "daily")
    today = int(now // 86400) * 86400
    out, code = [f"morning check, {cc.utc(now)}", ""], cc.PASS
    sc = scores(daily)
    outputs = run_outputs(daily)
    if "error" in sc:
        out.append(f"daily scores: {sc['error']}")
        code = cc.FAIL
    elif sc["last"]:
        run_id, t0 = sc["last"]
        written = next((cc.utc(m) for m, f in outputs if run_id in os.path.basename(f)), "output file not found")
        out.append(f"last daily run: {run_id}  (forecasts as of {cc.utc(t0)}; output written {written})")
    else:
        out.append("last daily run: none recorded in scores.db")
    after = [(m, f) for m, f in outputs if m >= today + 5 * 60]
    if after:
        out.append(f"run after 00:05 UTC today: YES  ({os.path.basename(after[0][1])}, {cc.utc(after[0][0])})")
    elif now < today + 35 * 60:
        out.append("run after 00:05 UTC today: not yet (it is before 00:35 UTC)")
    else:
        out.append("run after 00:05 UTC today: NO")
        code = cc.FAIL
    out += ["", f"tail of {os.path.join(daily, 'cron.log')}:"] + [f"  {l}" for l in tail(os.path.join(daily, "cron.log"), cron_lines)]
    out += ["", "forecasts in scores.db (resolved / open / unresolvable):"]
    if "by_qtype" in sc:
        for q in sorted(sc["by_qtype"], key=lambda q: (q not in QTYPES, q)):
            r, o, u = sc["by_qtype"][q]
            out.append(f"  {q:<14} {r or 0:>5} / {o or 0:>5} / {u or 0:>3}")
        if not sc["by_qtype"]:
            out.append("  (none)")
    try:
        rep = cc.analyse(archive, now)
        out += ["", f"collector: {['PASS', 'WARN', 'FAIL'][rep['verdict']]}"
                + (f"  ({'; '.join(rep['reasons'])})" if rep["reasons"] else ""),
                f"  last fetch {cc.utc(rep['last_run']) if rep['last_run'] else 'never'}; "
                f"{rep['runs']} runs; missed slots {len(rep.get('missed', []))}; size {rep['size_bytes'] / 1e6:.2f} MB"]
        code = max(code, rep["verdict"])
    except ValueError as e:
        out += ["", f"collector: FAIL  ({e})"]
        code = cc.FAIL
    return "\n".join(out), code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True, help="the daily-test checkout (has runs/daily)")
    ap.add_argument("--archive", required=True, help="the collector archive")
    ap.add_argument("--now", default=None, help="epoch seconds or ISO time (default: the clock; for tests)")
    ap.add_argument("--cron-log-lines", type=int, default=12)
    a = ap.parse_args(argv)
    text, code = report(a.repo, a.archive, cc.parse_now(a.now), a.cron_log_lines)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
