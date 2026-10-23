"""30-minute collector: a point-in-time archive of what Hyperliquid reports now and keeps no history of.

Run by cron every 30 minutes (collect.sh), never at the 00:05 UTC daily run. Each run makes two public
requests through live.http_fetch, with the same retry, backoff and Hyperliquid pause settings as the
snapshot exporter:
  metaAndAssetCtxs   open interest, current funding, premium, mark and oracle price per coin
  predictedFundings  Hyperliquid's predicted next funding rate (HlPerp entry)
No API keys, no other venue, no paid or keyed feed.

The archive is its own SQLite file, never a run database or a snapshot, and every table is append-only
(triggers refuse UPDATE and DELETE). Every row has event_ts and fetched_at. Neither endpoint returns a
timestamp, so event_ts is the observation instant (= fetched_at); predicted rows also carry next_ts, the
settlement they predict. A failed request, a coin missing from the response, a run inside the blackout
window, and a 30-minute slot no run recorded at all each write explicit no_data rows, so a hole in the
archive never reads as "nothing happened".

Snapshots read this archive with fetched_at <= as_of only (live.export_snapshot(archive=...)).
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from typing import Optional

from . import live
from .snapshot import load_universe, trading_symbols

SLOT_S = 1800
BLACKOUT_UTC_MIN = (0, 20)   # minutes after 00:00 UTC: the daily run (cron 00:05) fetches from the same IP then
MAX_MISSED_SLOTS = 48 * 14   # back-fill at most two weeks of "missed" rows after an outage
SOURCES = ("metaAndAssetCtxs", "predictedFundings")
SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS fetches(id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, fetched_at REAL, status TEXT,
                                   detail TEXT);
CREATE TABLE IF NOT EXISTS asset_ctx(id INTEGER PRIMARY KEY AUTOINCREMENT, fetch_id INTEGER, symbol TEXT, event_ts REAL,
                                     fetched_at REAL, open_interest REAL, funding REAL, premium REAL, mark_px REAL,
                                     oracle_px REAL);
CREATE TABLE IF NOT EXISTS predicted(id INTEGER PRIMARY KEY AUTOINCREMENT, fetch_id INTEGER, symbol TEXT, event_ts REAL,
                                     fetched_at REAL, venue TEXT, rate REAL, interval_h REAL, next_ts INTEGER);
CREATE TABLE IF NOT EXISTS no_data(id INTEGER PRIMARY KEY AUTOINCREMENT, fetch_id INTEGER, symbol TEXT, source TEXT,
                                   event_ts REAL, fetched_at REAL, reason TEXT);
CREATE INDEX IF NOT EXISTS asset_ctx_sym ON asset_ctx(symbol, fetched_at);
CREATE INDEX IF NOT EXISTS predicted_sym ON predicted(symbol, fetched_at);
CREATE INDEX IF NOT EXISTS no_data_sym ON no_data(symbol, fetched_at);
"""
APPEND_ONLY = ("fetches", "asset_ctx", "predicted", "no_data")
FOREIGN_TABLES = {"tasks", "runs", "anchors", "candles", "forecasts"}  # a run db, a snapshot or a scoreboard


def open_archive(path: str) -> sqlite3.Connection:
    """Open (or create) a collector archive. Refuses any existing database that is not one."""
    exists = os.path.exists(path) and os.path.getsize(path) > 0
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if exists and (tables & FOREIGN_TABLES or (tables and "archive_meta" not in tables)):
        db.close()
        raise ValueError(f"{path} is not a collector archive; refusing to write into it")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    for t in APPEND_ONLY:
        for op in ("UPDATE", "DELETE"):
            db.execute(f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t} "
                       f"BEGIN SELECT RAISE(ABORT, 'collector archive is append-only'); END")
    db.execute("INSERT OR IGNORE INTO archive_meta VALUES ('kind', 'cipher_swarm collector archive v1')")
    return db


def _coin(symbol: str) -> str:
    return live.HL_COIN_OVERRIDES.get(symbol, symbol.removesuffix("USDT"))


def parse_asset_ctxs(resp) -> dict:
    """metaAndAssetCtxs -> {coin: (open_interest, funding, premium, mark_px, oracle_px)}; contexts are in universe order."""
    out = {}
    if not (isinstance(resp, list) and len(resp) == 2 and isinstance(resp[0], dict)):
        raise ValueError("unexpected metaAndAssetCtxs shape")
    for meta, ctx in zip(resp[0].get("universe", []), resp[1]):
        try:
            f = lambda k: None if ctx.get(k) is None else float(ctx[k])
            out[meta["name"]] = (f("openInterest"), f("funding"), f("premium"), f("markPx"), f("oraclePx"))
        except (AttributeError, TypeError, ValueError, KeyError):
            continue
    return out


def _in_blackout(now: float) -> bool:
    minute = (int(now) % 86400) // 60
    return BLACKOUT_UTC_MIN[0] <= minute < BLACKOUT_UTC_MIN[1]


def _no_data(db, fetch_id, symbols, source, event_ts, now, reason):
    db.executemany("INSERT INTO no_data(fetch_id, symbol, source, event_ts, fetched_at, reason) VALUES (?,?,?,?,?,?)",
                   [(fetch_id, s, source, event_ts, now, reason) for s in symbols])


def _record_missed(db, symbols, now) -> int:
    """No run recorded anything for a 30-minute slot: write a "missed" no_data row per symbol and slot."""
    last = db.execute("SELECT MAX(fetched_at) FROM fetches").fetchone()[0]
    if last is None:
        return 0
    slots = [last + k * SLOT_S for k in range(1, MAX_MISSED_SLOTS + 1) if last + k * SLOT_S <= now - SLOT_S / 2]
    if not slots:
        return 0
    cur = db.execute("INSERT INTO fetches(source, fetched_at, status, detail) VALUES ('*', ?, 'missed', ?)",
                     (now, f"{len(slots)} slot(s) since {last:.0f} with no run"))
    for source in SOURCES:
        for t in slots:
            _no_data(db, cur.lastrowid, symbols, source, t, now, "missed: no collector run in this slot")
    return len(slots)


def collect_once(path: str, universe: dict, fetch: live.Fetch = live.http_fetch, now: Optional[float] = None) -> dict:
    """One collector run. Appends rows to the archive at `path`; returns a summary. Never raises on a failed fetch."""
    symbols = trading_symbols(universe)
    db = open_archive(path)
    clock = (lambda: float(now)) if now is not None else time.time  # tests inject the clock
    try:
        now = clock()
        db.execute("BEGIN IMMEDIATE")
        summary = {"fetched_at": now, "missed_slots": _record_missed(db, symbols, now), "sources": {}}
        if _in_blackout(now):
            for source in SOURCES:
                cur = db.execute("INSERT INTO fetches(source, fetched_at, status, detail) VALUES (?,?,?,?)",
                                 (source, now, "skipped", "blackout: daily run window"))
                _no_data(db, cur.lastrowid, symbols, source, now, now, "skipped: blackout around the 00:05 UTC daily run")
                summary["sources"][source] = "skipped"
            db.execute("COMMIT")
            return summary
        db.execute("COMMIT")
        for source in SOURCES:
            try:
                resp = fetch(live.HYPERLIQUID, {"type": source})
                got = (parse_asset_ctxs(resp) if source == "metaAndAssetCtxs"
                       else {c: r[1:] for c, r in live.parse_hl_predicted(resp, int(now * 1000)).items()})
                status, detail = "ok", None
            except Exception as e:  # a failed fetch must leave a row, not a hole
                got, status, detail = {}, "failed", f"{type(e).__name__}: {e}"[:500]
            fetched_at = clock()
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("INSERT INTO fetches(source, fetched_at, status, detail) VALUES (?,?,?,?)",
                             (source, fetched_at, status, detail))
            fid, missing = cur.lastrowid, []
            for s in symbols:
                v = got.get(_coin(s))
                if v is None:
                    missing.append(s)
                elif source == "metaAndAssetCtxs":
                    db.execute("INSERT INTO asset_ctx(fetch_id, symbol, event_ts, fetched_at, open_interest, funding, premium, "
                               "mark_px, oracle_px) VALUES (?,?,?,?,?,?,?,?,?)", (fid, s, fetched_at, fetched_at, *v))
                else:
                    db.execute("INSERT INTO predicted(fetch_id, symbol, event_ts, fetched_at, venue, rate, interval_h, next_ts) "
                               "VALUES (?,?,?,?,?,?,?,?)", (fid, s, fetched_at, fetched_at, *v))
            _no_data(db, fid, missing, source, fetched_at, fetched_at,
                     f"failed: {detail}" if status == "failed" else "not listed in the response")
            db.execute("COMMIT")
            summary["sources"][source] = {"status": status, "rows": len(symbols) - len(missing), "no_data": len(missing)}
        return summary
    finally:
        db.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cipher_swarm collect", description=__doc__.split("\n")[0])
    ap.add_argument("--archive", required=True, help="the collector's own SQLite file (never a run database)")
    ap.add_argument("--universe")
    a = ap.parse_args(argv)
    import json
    out = collect_once(a.archive, load_universe(a.universe))
    print(json.dumps(out, sort_keys=True))
    bad = [s for s, v in out["sources"].items() if isinstance(v, dict) and v["status"] != "ok"]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
