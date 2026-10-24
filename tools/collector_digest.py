#!/usr/bin/env python3
"""Daily batch digests of a collector archive, so a day's data can later be shown to be unchanged.

Read-only and stdlib-only (the archive is opened mode=ro&immutable=1: nothing is written, no sidecar file is made).
For every UTC day (by each row's fetched_at) it prints a sha256 over that day's rows of fetches, asset_ctx, predicted
and no_data, each table in primary-key order, every column of every row as one canonical JSON line, with the table
name as a separator. The digest of a day does not change when later days are appended; it changes if any of its rows
is edited, deleted or added. A day that is not over yet is marked `open`: its digest is not final.

Nothing is posted anywhere. Keep the output (for example next to the archive) and compare it later.

  python3 tools/collector_digest.py --archive archive/collector.db [--day 2026-10-23] [--now 2026-10-24T10:00Z]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collector_check import DAY, open_ro, parse_now  # noqa: E402

TABLES = ("fetches", "asset_ctx", "predicted", "no_data")  # each has an integer primary key `id` and a fetched_at


def digests(path: str, now: float) -> list:
    """[{day, sha256, rows, open}] oldest first."""
    db = open_ro(path)
    try:
        days: dict = {}
        for t in TABLES:
            cols = [c[1] for c in db.execute(f"PRAGMA table_info({t})")]
            if "id" not in cols or "fetched_at" not in cols:
                raise ValueError(f"{path}: table {t} is not a collector table")
            for row in db.execute(f"SELECT * FROM {t} ORDER BY id"):
                day = int(row[cols.index("fetched_at")] // DAY)
                h = days.setdefault(day, [hashlib.sha256(), 0, set()])
                if t not in h[2]:
                    h[0].update(f"\x00{t}\x00".encode())
                    h[2].add(t)
                h[0].update(json.dumps(list(row), separators=(",", ":")).encode() + b"\n")
                h[1] += 1
    finally:
        db.close()
    return [{"day": dt.datetime.fromtimestamp(d * DAY, dt.timezone.utc).strftime("%Y-%m-%d"), "sha256": h[0].hexdigest(),
             "rows": h[1], "open": (d + 1) * DAY > now} for d, h in sorted(days.items())]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--archive", required=True)
    ap.add_argument("--day", default=None, help="print one UTC day, YYYY-MM-DD")
    ap.add_argument("--now", default=None, help="epoch seconds or ISO time (default: the clock; for tests)")
    a = ap.parse_args(argv)
    if not os.path.exists(a.archive):
        print(f"no such archive: {a.archive}", file=sys.stderr)
        return 2
    try:
        out = digests(a.archive, parse_now(a.now))
    except Exception as e:
        print(f"cannot digest {a.archive}: {e}", file=sys.stderr)
        return 2
    for d in out:
        if a.day is None or d["day"] == a.day:
            print(f"{d['day']}  {d['sha256']}  rows={d['rows']}" + ("  open" if d["open"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
