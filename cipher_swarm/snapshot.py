"""Market-data snapshot: the only data the swarm can see.

The swarm never touches Binance or the live database. It reads one frozen,
read-only SQLite snapshot. That gives three properties Cipher v2 needs:
  * no credentials anywhere near the swarm,
  * every claim can be re-derived later from the same snapshot (verification + replay),
  * the connection is opened mode=ro, so even buggy tool code cannot write.

`build_snapshot` generates *synthetic* data for tests and the eval. To use real
data, write an exporter that fills the same three tables (meta, candles,
funding) from your Timescale/Binance fetch; nothing else changes.

Availability rule (one rule for every view): a row of table T stamped ts is visible in a view at
as_of if and only if ts + KNOWN_AFTER[T] <= as_of. Collector log rows are visible iff fetched_at <= as_of
and calendar rows iff known_since <= as_of. A cutoff view uses as_of = cutoff; the full ("live")
view uses as_of = the snapshot's own as_of and applies the same filter, so a live run and a replay at
the same as_of see exactly the same rows. Exporters must therefore stamp each row no later than the
moment it counts as known; see live.export_snapshot for observations made during the export.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sqlite3
import time
from typing import Optional

# PLACEHOLDER universe: 24 trading symbols in four tiers plus a few training-only
# symbols. Replace with Cipher v2's real tiers. Only the shape matters here.
DEFAULT_UNIVERSE = {
    "trading": {
        "tier1": ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"],
        "tier2": ["ADAUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT", "TRXUSDT", "LTCUSDT"],
        "tier3": ["ATOMUSDT", "NEARUSDT", "APTUSDT", "ARBUSDT", "OPUSDT", "INJUSDT"],
        "tier4": ["SUIUSDT", "SEIUSDT", "TIAUSDT", "FILUSDT", "AAVEUSDT", "UNIUSDT"],
    },
    "training_only": ["AXSUSDT", "SANDUSDT", "MANAUSDT", "GALAUSDT"],
}


def trading_symbols(universe: dict) -> list[str]:
    return [s for tier in universe["trading"].values() for s in tier]


def universe_digest(universe: dict) -> str:
    blob = json.dumps(universe, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def load_universe(path: Optional[str]) -> dict:
    if not path:
        return DEFAULT_UNIVERSE
    with open(path) as f:
        return json.load(f)


SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE candles(symbol TEXT, ts INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL, PRIMARY KEY(symbol, ts));
CREATE TABLE funding(symbol TEXT, ts INTEGER, rate REAL, PRIMARY KEY(symbol, ts));
CREATE TABLE funding_hl(symbol TEXT, ts INTEGER, rate REAL, PRIMARY KEY(symbol, ts));
CREATE TABLE premium(symbol TEXT, ts INTEGER, premium REAL, PRIMARY KEY(symbol, ts));
CREATE TABLE oi(symbol TEXT, ts INTEGER, oi REAL, volume REAL, PRIMARY KEY(symbol, ts));
CREATE TABLE predicted_funding(symbol TEXT, ts INTEGER, venue TEXT, rate REAL, interval_h REAL, next_ts INTEGER,
                               PRIMARY KEY(symbol, ts, venue));
CREATE TABLE taker(symbol TEXT, ts INTEGER, buy_vol REAL, sell_vol REAL, PRIMARY KEY(symbol, ts));
CREATE TABLE log_asset_ctx(id INTEGER PRIMARY KEY, symbol TEXT, event_ts REAL, fetched_at REAL, open_interest REAL,
                           funding REAL, premium REAL, mark_px REAL, oracle_px REAL);
CREATE TABLE log_predicted(id INTEGER PRIMARY KEY, symbol TEXT, event_ts REAL, fetched_at REAL, venue TEXT, rate REAL,
                           interval_h REAL, next_ts INTEGER);
CREATE TABLE log_no_data(id INTEGER PRIMARY KEY, symbol TEXT, source TEXT, event_ts REAL, fetched_at REAL, reason TEXT);
CREATE TABLE calendar(id TEXT PRIMARY KEY, kind TEXT, scope TEXT, event_ts INTEGER, precision TEXT, known_since INTEGER,
                      status TEXT, source TEXT, note TEXT, assumption TEXT, date_changed INTEGER);
"""
DATA_TABLES = {"candles": "symbol, ts", "funding": "symbol, ts", "funding_hl": "symbol, ts", "premium": "symbol, ts",
               "oi": "symbol, ts", "predicted_funding": "symbol, ts, venue", "taker": "symbol, ts",
               "log_asset_ctx": "id", "log_predicted": "id", "log_no_data": "id", "calendar": "id"}  # -> primary key


def content_digest(db: sqlite3.Connection) -> str:
    """sha256 over every data table's rows in primary-key order, as canonical JSON (REAL affinity already
    stores ints as floats, so equal data always hashes equal). meta is excluded: it holds the id itself."""
    h = hashlib.sha256()
    for table, key in sorted(DATA_TABLES.items()):
        h.update(f"\x00{table}\x00".encode())
        for row in db.execute(f"SELECT * FROM {table} ORDER BY {key}"):
            h.update(json.dumps(list(row), separators=(",", ":")).encode() + b"\n")
    return h.hexdigest()


# candles: hourly OHLCV, ts = bar open time (s). funding: Binance 8h rate. funding_hl: Hyperliquid
# hourly rate (absent = not listed). premium: hourly perp premium over index (fraction).
# oi: hourly open interest at bar end and contracts traded during the bar.
# predicted_funding: the venue's running estimate, observed at ts, of the rate it will settle at next_ts.
# taker: hourly taker buy and sell volume (aggressor side), ts = bar open time.
# log_*: rows copied from the 30-minute collector archive (collector.py), keyed by the archive's row id; a row is
# visible once fetched_at <= as_of. log_no_data marks failed, missed or skipped fetches, so a hole is never silent.
# calendar: scheduled events (econ_calendar.py); a row is visible once known_since <= as_of.


DEFAULT_FUNDING_INTERVALS = {"ARBUSDT": 4, "OPUSDT": 4, "INJUSDT": 1}  # Binance varies the interval per symbol


def build_snapshot(path: str, universe: dict, seed: int = 7, as_of: Optional[float] = None, hours: int = 1440,
                   hl_unlisted_tiers: tuple = ("tier4",), oi_misreporters: int = 2,
                   funding_intervals: Optional[dict] = None) -> str:
    """Synthetic snapshot with deliberately varied regimes so every label gets exercised:
    per-symbol drift segments, autocorrelated returns on some symbols, a volatility burst at the end
    on some, Hyperliquid listings missing for `hl_unlisted_tiers`, and `oi_misreporters` symbols whose
    open interest jumps by more than traded volume (the misreporting pattern)."""
    as_of = float(int(as_of if as_of is not None else time.time()) // 3600 * 3600)
    sid = hashlib.sha256(f"{seed}:{as_of}:{hours}:{universe_digest(universe)}".encode()).hexdigest()[:12]
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    trading = trading_symbols(universe)
    symbols = trading + list(universe.get("training_only", []))
    unlisted = {s for t in hl_unlisted_tiers for s in universe["trading"].get(t, [])}
    misreport = set(random.Random(f"{seed}:oi").sample(trading, min(oi_misreporters, len(trading))))
    intervals = DEFAULT_FUNDING_INTERVALS if funding_intervals is None else funding_intervals
    for sym in symbols:
        rng = random.Random(f"{seed}:{sym}")
        price = rng.uniform(5, 800)
        vol = rng.uniform(0.003, 0.012)
        phi = rng.choice([-0.15, 0.0, 0.0, 0.0, 0.25])
        burst = rng.random() < 0.35
        seg = hours // 3
        drifts = [rng.choice([-0.0006, 0.0, 0.0006]) for _ in range(3)]
        rows, eps = [], 0.0
        for i in range(hours):
            sd = vol * (2.2 if burst and i >= hours - 24 else 1.0)
            eps = phi * eps + rng.gauss(0, sd)
            ret = drifts[min(2, i // seg)] + eps
            o, c = price, price * math.exp(ret)
            h = max(o, c) * (1 + abs(rng.gauss(0, vol * 0.3)))
            l = min(o, c) * (1 - abs(rng.gauss(0, vol * 0.3)))
            rows.append((sym, int(as_of - (hours - i) * 3600), o, h, l, c, rng.uniform(1e3, 1e5)))
            price = c
        db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?)", rows)

        base = rng.choice([-0.00005, 0.00002, 0.0001, 0.00015, 0.00025])
        rho = rng.choice([0.6, 0.85, 0.95])
        x, frows = base, []  # frows: the latent 8h-equivalent funding path
        for j in range(hours // 8):
            x = base + rho * (x - base) + rng.gauss(0, 0.00004)
            frows.append((sym, int(as_of - (hours // 8 - j) * 8 * 3600), x))
        iv = int(intervals.get(sym, 8))
        brows = []  # what Binance would publish at this symbol's interval: same carry per hour
        for i in range(0, hours, iv):
            block = frows[min(len(frows) - 1, i // 8)][2]
            brows.append((sym, int(as_of - (hours - i) * 3600) + (iv - 1) * 3600, block * iv / 8))
        db.executemany("INSERT INTO funding VALUES (?,?,?)", brows)

        # the venue's predicted rate for the next settlement: noisy early in the interval, converging to the
        # settled value as the premium samples accumulate (what Binance's premiumIndex lastFundingRate does)
        prng, pred, k = random.Random(f"{seed}:{sym}:pred"), [], 0
        for i in range(hours):
            t = int(as_of - (hours - i) * 3600)
            while k < len(brows) and brows[k][1] <= t:
                k += 1
            if k == len(brows):
                break
            frac = (brows[k][1] - t) / (iv * 3600)
            pred.append((sym, t, "binance", brows[k][2] + prng.gauss(0, 0.00004 * iv / 8 * frac), float(iv), brows[k][1]))
        db.executemany("INSERT INTO predicted_funding VALUES (?,?,?,?,?,?)", pred)

        # taker flow: order-flow imbalance is AR(1); on symbols with a volatility burst, its persistence and
        # variance ramp up over the 4 days before the burst (the critical-slowing-down pattern)
        trng, x, trows = random.Random(f"{seed}:{sym}:taker"), 0.0, []
        for i in range(hours):
            kk = min(1.0, max(0.0, (i - (hours - 120)) / 96)) if burst else 0.0
            x = (0.3 + 0.6 * kk) * x + trng.gauss(0, 0.05 * (1 + 2 * kk))
            x = max(-0.95, min(0.95, x))
            v = rows[i][6]
            trows.append((sym, rows[i][1], v * (1 + x) / 2, v * (1 - x) / 2))
        db.executemany("INSERT INTO taker VALUES (?,?,?,?)", trows)

        if sym not in unlisted:
            offset = rng.choice([-0.00004, 0.0, 0.0, 0.00006])  # per 8h equivalent
            hrows, y = [], 0.0
            for i in range(hours):
                y = 0.7 * y + rng.gauss(0, 0.000004)
                eight_h = frows[min(len(frows) - 1, i // 8)][2]
                hrows.append((sym, int(as_of - (hours - i) * 3600), (eight_h + offset) / 8 + y))
            db.executemany("INSERT INTO funding_hl VALUES (?,?,?)", hrows)

        prows, z = [], 0.0
        for i in range(hours):
            z = 0.9 * z + rng.gauss(0, 0.0001)
            prows.append((sym, int(as_of - (hours - i) * 3600), frows[min(len(frows) - 1, i // 8)][2] * 3 + z))
        db.executemany("INSERT INTO premium VALUES (?,?,?)", prows)

        orows, level = [], rng.uniform(1e5, 1e7)
        for i in range(hours):
            v = rng.uniform(0.002, 0.02) * level
            d = rng.uniform(-0.6, 0.6) * v
            if sym in misreport and rng.random() < 0.12:
                d += rng.choice([-1, 1]) * v * rng.uniform(1.5, 4.0)
            level = max(1.0, level + d)
            orows.append((sym, int(as_of - (hours - i) * 3600), level, v))
        db.executemany("INSERT INTO oi VALUES (?,?,?,?)", orows)

    db.executemany("INSERT INTO meta VALUES (?,?)", [
        ("snapshot_id", sid), ("as_of", str(as_of)), ("source", "synthetic"), ("seed", str(seed)),
        ("hours", str(hours)),
    ])
    db.commit()
    db.close()
    return sid


# When a row becomes knowable: hourly bars are stamped with their open time, so they are only
# known an hour later; funding rows are stamped when they are applied.
KNOWN_AFTER = {"candles": 3600, "premium": 3600, "oi": 3600, "taker": 3600,
               "funding": 0, "funding_hl": 0, "predicted_funding": 0}


class Snapshot:
    """Read-only view. Opened with mode=ro; writes raise sqlite3.OperationalError.

    cutoff (epoch seconds) gives a point-in-time view: every query only returns rows that were
    knowable at that moment. Without a cutoff the same rule applies at the snapshot's own as_of. That is what lets the swarm forecast "as of" a past date and be scored
    on what happened next without lookahead. The id changes with the cutoff, so citations differ."""

    def __init__(self, path: str, cutoff: Optional[float] = None):
        self.path = str(path)
        self._db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        meta = dict(self._db.execute("SELECT k, v FROM meta"))
        self.meta = meta
        self.venue = meta.get("venue", "Binance")
        self.unavailable_topics = json.loads(meta.get("unavailable_topics", "{}"))
        self.base_id: str = meta["snapshot_id"]
        self.full_as_of: float = float(meta["as_of"])
        self.tables = {r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if cutoff is not None:
            cutoff = float(cutoff)
            if cutoff > self.full_as_of:
                raise ValueError("cutoff is after the snapshot's own as_of")
        self.cutoff = cutoff
        self.as_of: float = cutoff if cutoff is not None else self.full_as_of
        self.id: str = self.base_id if cutoff is None else f"{self.base_id}~{int(cutoff)}"

    def _last(self, table: str, cols: str, symbol: str, n: int) -> list[tuple]:
        if table not in self.tables:
            return []
        # the availability rule (module docstring): the same filter with or without a cutoff
        q = f"SELECT {cols} FROM {table} WHERE symbol=? AND ts<=? ORDER BY ts DESC LIMIT ?"
        rows = self._db.execute(q, (symbol, self.as_of - KNOWN_AFTER[table], n)).fetchall()
        return rows[::-1]

    def window(self, table: str, cols: str, symbol: str, start: float, end: float) -> list[tuple]:
        """Rows knowable in (start, end]. Used to resolve forecasts; refuses to look past the cutoff."""
        if self.cutoff is not None and end > self.cutoff:
            raise ValueError("window reaches past this view's cutoff (lookahead)")
        if table not in self.tables:
            return []
        lag = KNOWN_AFTER[table]
        return self._db.execute(f"SELECT {cols} FROM {table} WHERE symbol=? AND ts>? AND ts<=? ORDER BY ts",
                                (symbol, start - lag, end - lag)).fetchall()

    def hours_available(self, symbol: str) -> int:
        row = self._db.execute("SELECT MIN(ts) FROM candles WHERE symbol=?", (symbol,)).fetchone()
        return 0 if row[0] is None else int((self.as_of - row[0]) // 3600)

    def candles(self, symbol: str, n: int) -> list[tuple]:
        return self._last("candles", "ts, o, h, l, c, v", symbol, n)

    def funding(self, symbol: str, n: int) -> list[tuple]:
        return self._last("funding", "ts, rate", symbol, n)

    def funding_hl(self, symbol: str, n: int) -> list[tuple]:
        return self._last("funding_hl", "ts, rate", symbol, n)

    def premium(self, symbol: str, n: int) -> list[tuple]:
        return self._last("premium", "ts, premium", symbol, n)

    def oi(self, symbol: str, n: int) -> list[tuple]:
        return self._last("oi", "ts, oi, volume", symbol, n)

    def predicted_funding(self, symbol: str, n: int) -> list[tuple]:
        return self._last("predicted_funding", "ts, venue, rate, interval_h, next_ts", symbol, n)

    def taker(self, symbol: str, n: int) -> list[tuple]:
        return self._last("taker", "ts, buy_vol, sell_vol", symbol, n)

    def log(self, table: str, symbol: str, since: float) -> list[tuple]:
        """Collector rows for the symbol with since < fetched_at <= as_of, oldest first (the log's availability rule)."""
        if table not in ("log_asset_ctx", "log_predicted", "log_no_data"):
            raise ValueError(f"not a log table: {table}")
        if table not in self.tables:
            return []
        return self._db.execute(f"SELECT * FROM {table} WHERE symbol=? AND fetched_at>? AND fetched_at<=? "
                                "ORDER BY fetched_at, id", (symbol, since, self.as_of)).fetchall()

    def has_log(self) -> bool:
        return "log_no_data" in self.tables and any(
            self._db.execute(f"SELECT 1 FROM {t} WHERE fetched_at<=? LIMIT 1", (self.as_of,)).fetchone()
            for t in ("log_asset_ctx", "log_predicted", "log_no_data"))

    def has_calendar(self) -> bool:
        return "calendar" in self.tables and self._db.execute("SELECT 1 FROM calendar LIMIT 1").fetchone() is not None

    def calendar(self, start: float, end: float) -> list[tuple]:
        """Calendar rows known by as_of whose event is not over by `start` and starts by `end`. A day-precision
        event lasts the whole UTC day."""
        if "calendar" not in self.tables:
            return []
        return self._db.execute(
            "SELECT * FROM calendar WHERE known_since<=? AND event_ts + (CASE precision WHEN 'day' THEN 86400 ELSE 0 END) > ? "
            "AND event_ts<=? ORDER BY event_ts, id", (self.as_of, start, end)).fetchall()

    def close(self):
        self._db.close()
