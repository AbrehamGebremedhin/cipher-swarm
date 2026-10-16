"""Market-data snapshot: the only data the swarm can see.

The swarm never touches Binance or the live database. It reads one frozen,
read-only SQLite snapshot. That gives three properties Cipher v2 needs:
  * no credentials anywhere near the swarm,
  * every claim can be re-derived later from the same snapshot (verification + replay),
  * the connection is opened mode=ro, so even buggy tool code cannot write.

`build_snapshot` generates *synthetic* data for tests and the eval. To use real
data, write an exporter that fills the same three tables (meta, candles,
funding) from your Timescale/Binance fetch; nothing else changes.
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


def build_snapshot(path: str, universe: dict, seed: int = 7, as_of: Optional[float] = None, hours: int = 720) -> str:
    as_of = float(int(as_of if as_of is not None else time.time()) // 3600 * 3600)
    sid = hashlib.sha256(f"{seed}:{as_of}:{universe_digest(universe)}".encode()).hexdigest()[:12]
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.executescript(
        """CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
           CREATE TABLE candles(symbol TEXT, ts INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL, PRIMARY KEY(symbol, ts));
           CREATE TABLE funding(symbol TEXT, ts INTEGER, rate REAL, PRIMARY KEY(symbol, ts));"""
    )
    symbols = trading_symbols(universe) + list(universe.get("training_only", []))
    for sym in symbols:
        rng = random.Random(f"{seed}:{sym}")
        price = rng.uniform(5, 800)
        vol = rng.uniform(0.003, 0.012)
        seg = hours // 3
        drifts = [rng.choice([-0.0006, 0.0, 0.0006]) for _ in range(3)]
        rows = []
        for i in range(hours):
            mu = drifts[min(2, i // seg)]
            ret = rng.gauss(mu, vol * (1.6 if i >= hours - 24 and rng.random() < 0.4 else 1.0))
            o, c = price, price * math.exp(ret)
            h = max(o, c) * (1 + abs(rng.gauss(0, vol * 0.3)))
            l = min(o, c) * (1 - abs(rng.gauss(0, vol * 0.3)))
            ts = int(as_of - (hours - i) * 3600)
            rows.append((sym, ts, o, h, l, c, rng.uniform(1e3, 1e5)))
            price = c
        db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?)", rows)
        base = rng.choice([-0.00005, 0.00002, 0.0001, 0.00015])
        x, frows = base, []
        for j in range(hours // 8):
            x = base + 0.8 * (x - base) + rng.gauss(0, 0.00004)
            frows.append((sym, int(as_of - (hours // 8 - j) * 8 * 3600), x))
        db.executemany("INSERT INTO funding VALUES (?,?,?)", frows)
    db.executemany("INSERT INTO meta VALUES (?,?)", [
        ("snapshot_id", sid), ("as_of", str(as_of)), ("synthetic", "1"), ("seed", str(seed)),
    ])
    db.commit()
    db.close()
    return sid


class Snapshot:
    """Read-only view. Opened with mode=ro; writes raise sqlite3.OperationalError."""

    def __init__(self, path: str):
        self.path = str(path)
        self._db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        meta = dict(self._db.execute("SELECT k, v FROM meta"))
        self.id: str = meta["snapshot_id"]
        self.as_of: float = float(meta["as_of"])

    def candles(self, symbol: str, n: int) -> list[tuple]:
        rows = self._db.execute(
            "SELECT ts, o, h, l, c, v FROM candles WHERE symbol=? ORDER BY ts DESC LIMIT ?", (symbol, n)).fetchall()
        return rows[::-1]

    def funding(self, symbol: str, n: int) -> list[tuple]:
        rows = self._db.execute(
            "SELECT ts, rate FROM funding WHERE symbol=? ORDER BY ts DESC LIMIT ?", (symbol, n)).fetchall()
        return rows[::-1]

    def close(self):
        self._db.close()
