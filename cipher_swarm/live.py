"""Live snapshot exporter: Binance USD-M futures + Hyperliquid public market data -> snapshot tables.

STATUS: the parse/join layer is tested against API-shaped fixtures; the network path has
NOT been run (the build sandbox has no network). Expect to fix small things on first live run.

Public endpoints only, no API keys:
  Binance  GET /fapi/v1/klines               hourly OHLCV (limit 1500)
           GET /fapi/v1/fundingRate          funding history, paged (limit 1000); the interval is per symbol
                                             (8h, 4h or 1h) and is inferred from the timestamps
           GET /fapi/v1/premiumIndexKlines   hourly premium index (limit 1500)
           GET /futures/data/openInterestHist hourly OI; Binance only serves about the last 30 days,
                                             so for longer history poll and keep your own copy
  Hyperliquid POST /info {"type":"fundingHistory","coin":..,"startTime":..}  hourly funding

Availability: the snapshot's as_of is the export moment floored to the hour, and every row is visible
only once ts + KNOWN_AFTER <= as_of (snapshot.py), in the live view and in cutoff views alike. Closed
bars and settled funding already satisfy that. The "now only" observations (Binance premiumIndex and
Hyperliquid predictedFundings) are made during the export, after as_of; they are stamped at as_of, the
hour the export belongs to, so the live view and a replay at as_of both see them. Their real observation
time (the latest one) is kept in meta `predicted_observed_at`. This trades exactness for keeping the
feature: an estimate may include premium samples from as_of up to its observation, i.e. the start
minute plus however long the export has run (minutes for the 00:05 UTC daily run).

Documented bound: a value stamped at as_of was observed at most PREDICTED_MAX_SHIFT_S (one hour) after as_of,
so meta predicted_observed_at - as_of is in [0, PREDICTED_MAX_SHIFT_S]. An observation later than that (an export
that ran into the next hour) is not stamped: it is dropped and counted in meta `predicted_dropped`.

Archive option: with `predicted_from_archive=True` (needs `archive`) the Hyperliquid predicted rate comes from the
collector archive instead: the latest observation with as_of - PREDICTED_ARCHIVE_MAX_AGE_S < fetched_at <= as_of
whose settlement is still ahead of as_of, stamped at its real fetched_at, so nothing is shifted and a historical
snapshot gets a real point-in-time value. A symbol with no such row falls back to the export-time path above (or to
nothing, in a historical export). Meta `predicted_sources` counts both. Binance predicted rates are not archived and
always use the export-time path.

Known gaps to check on first run: Hyperliquid coin names differ for some assets
(e.g. kPEPE vs 1000PEPEUSDT) -> HL_COIN_OVERRIDES; a symbol missing on Hyperliquid is fine
(xvenue becomes a missing cell, the brief is marked degraded).
"""
from __future__ import annotations

import email.utils
import hashlib
import http.client
import json
import os
import random
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional

from .snapshot import SCHEMA, content_digest, trading_symbols, universe_digest

BINANCE = "https://fapi.binance.com"
HYPERLIQUID = "https://api.hyperliquid.xyz/info"
HOUR_MS = 3_600_000
HL_COIN_OVERRIDES: dict[str, str] = {}

Fetch = Callable[[str, Optional[dict]], object]  # (url, json_body or None) -> parsed JSON
PREDICTED_MAX_SHIFT_S = 3600         # see the module docstring: how far past as_of a stamped prediction may have been observed
PREDICTED_ARCHIVE_MAX_AGE_S = 3600   # an archived prediction older than this is not used (the collector runs every 30 min)


class FetchError(RuntimeError):
    """A request was still rate limited or unreachable after the last retry."""


RETRY_ATTEMPTS = 6
BACKOFF_START_S, BACKOFF_CAP_S, RETRY_AFTER_CAP_S = 2.0, 60.0, 120.0
_last_hl = 0.0  # monotonic time of the last Hyperliquid request


def hl_pause() -> float:
    """Minimum gap between Hyperliquid requests (SWARM_HL_PAUSE seconds, default 0.25), on top of the per-call
    pause, so paging every symbol stays under the rate limit."""
    return float(os.environ.get("SWARM_HL_PAUSE", "0.25"))


def _describe(url: str, body: Optional[dict]) -> tuple[str, str, str]:
    """-> (venue, request type, symbol) for logs and errors."""
    if body is not None:
        coin = body.get("coin") or (body.get("req") or {}).get("coin") or "-"
        return "Hyperliquid", str(body.get("type", "?")), str(coin)
    u = urllib.parse.urlparse(url)
    return "Binance", u.path, dict(urllib.parse.parse_qsl(u.query)).get("symbol", "-")


def _retry_after(err: urllib.error.HTTPError) -> Optional[float]:
    value = err.headers.get("Retry-After") if err.headers is not None else None
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:  # the header may also be an HTTP date
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            return None
    return min(max(seconds, 0.0), RETRY_AFTER_CAP_S)


def http_fetch(url: str, body: Optional[dict] = None, timeout: float = 20.0, attempts: int = RETRY_ATTEMPTS,
               sleep: Callable[[float], None] = time.sleep, opener: Callable = urllib.request.urlopen) -> object:
    """Retry 429, 5xx, connection errors and timeouts with exponential backoff (2s doubling, capped at 60s, with
    jitter) or the server's Retry-After (capped at 120s). Any other HTTP error, 403/451 geo-blocks included,
    fails at once. Raises FetchError once every attempt is spent."""
    global _last_hl
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    venue, kind, symbol = _describe(url, body)
    err: Exception = RuntimeError("no attempt made")
    for attempt in range(1, attempts + 1):
        if url == HYPERLIQUID:
            gap = hl_pause() - (time.monotonic() - _last_hl)
            if gap > 0:
                sleep(gap)
            _last_hl = time.monotonic()
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST" if body is not None else "GET")
            with opener(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
            err, wait = e, _retry_after(e)
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            err, wait = e, None
        if attempt == attempts:
            break
        if wait is None:
            wait = min(BACKOFF_CAP_S, BACKOFF_START_S * 2 ** (attempt - 1) * random.uniform(1.0, 1.25))
        print(f"retry {venue} {kind} symbol={symbol} attempt={attempt}/{attempts} wait={wait:.1f}s: {err}",
              file=sys.stderr, flush=True)
        sleep(wait)
    raise FetchError(f"{venue} {kind} for {symbol} failed after {attempts} attempts: {err}") from err


def _q(path: str, **params) -> str:
    return f"{BINANCE}{path}?{urllib.parse.urlencode(params)}"


# ---------------------------------------------------------------- parsers (tested)
def parse_klines(rows: list, now_ms: int) -> list[tuple]:
    """-> [(open_ts_s, o, h, l, c, v)], closed bars only."""
    out = {}
    for k in rows:
        if int(k[6]) >= now_ms:  # still forming
            continue
        out[int(k[0]) // 1000] = (int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]))
    return [out[t] for t in sorted(out)]  # pages can overlap: one row per bar


def parse_funding(rows: list) -> list[tuple]:
    """-> [(ts_s, rate)], de-duplicated, sorted."""
    seen = {int(r["fundingTime"]) // 1000: float(r["fundingRate"]) for r in rows}
    return sorted(seen.items())


def parse_premium(rows: list, now_ms: int) -> list[tuple]:
    return [(ts, c) for ts, _, _, _, c, _ in parse_klines([r[:6] + [r[6]] for r in rows], now_ms)]


def parse_oi(rows: list) -> list[tuple]:
    """-> [(ts_s, open_interest)] where ts is the snapshot instant."""
    return sorted({int(r["timestamp"]) // 1000: float(r["sumOpenInterest"]) for r in rows}.items())


def join_oi_volume(oi: list[tuple], candles: list[tuple]) -> list[tuple]:
    """OI sampled at instant T is the level at the end of the bar that opened at T - 1h.
    -> [(bar_open_ts_s, oi_level, bar_volume)] for bars present in both."""
    vol = {c[0]: c[5] for c in candles}
    return [(ts - 3600, level, vol[ts - 3600]) for ts, level in oi if ts - 3600 in vol]


def parse_taker(rows: list) -> list[tuple]:
    """takerlongshortRatio -> [(ts_s, buy_vol, sell_vol)]. The row's timestamp is stored as the bar's open time:
    if Binance stamps the period end instead, the data only becomes visible an hour later than it could
    (conservative), never earlier."""
    seen = {int(r["timestamp"]) // 1000: (float(r["buyVol"]), float(r["sellVol"])) for r in rows}
    return [(t, b, s_) for t, (b, s_) in sorted(seen.items())]


def parse_premium_index(d: dict, interval_h: float) -> list[tuple]:
    """premiumIndex -> [(ts_s, 'binance', predicted_rate, interval_h, next_ts_s)]. lastFundingRate is the running
    estimate of the rate that settles at nextFundingTime. Only the moment of export is available: Binance keeps no
    history of its predictions, so older cut-offs of a live snapshot have no predicted rate."""
    if not isinstance(d, dict) or "lastFundingRate" not in d:
        return []
    return [(int(d["time"]) // 1000, "binance", float(d["lastFundingRate"]), float(interval_h), int(d["nextFundingTime"]) // 1000)]


def parse_hl_predicted(rows, now_ms: int) -> dict:
    """predictedFundings -> {coin: (ts_s, 'hyperliquid', rate, interval_h, next_ts_s)} from the HlPerp entry."""
    out = {}
    if not isinstance(rows, list):
        return out
    for item in rows:
        try:
            coin, venues = item[0], item[1]
            for name, info in venues:
                if name == "HlPerp" and info:
                    out[coin] = (now_ms // 1000, "hyperliquid", float(info["fundingRate"]),
                                 float(info.get("fundingIntervalHours", 1)), int(info["nextFundingTime"]) // 1000)
        except (TypeError, ValueError, KeyError, IndexError):
            continue
    return out


def parse_hl_funding(rows: list) -> list[tuple]:
    return sorted({int(r["time"]) // 1000: float(r["fundingRate"]) for r in rows}.items())


# ---------------------------------------------------------------- fetchers
def fetch_symbol(symbol: str, hours: int, now_ms: int, fetch: Fetch = http_fetch, pause: float = 0.15,
                 historical: bool = False) -> dict:
    """historical: the window ends at now_ms in the past. Every paged request gets an endTime, and the endpoints
    that only serve "now" (open interest, taker flow, predicted funding) are skipped: filling a past window with
    today's values would be look-ahead."""
    start = now_ms - (hours + 2) * HOUR_MS
    end = {"endTime": now_ms - 1} if historical else {}

    def paged_klines(path):
        rows, cursor = [], start
        for _ in range(hours // 1500 + 2):  # 1500 bars per page; longer histories (for ES, MC) need several
            page = fetch(_q(path, symbol=symbol, interval="1h", startTime=cursor, limit=1500, **end), None)
            time.sleep(pause)
            if not page:
                break
            rows += page
            if len(page) < 1500:
                break
            cursor = int(page[-1][0]) + HOUR_MS
        return rows

    kl = paged_klines("/fapi/v1/klines")
    fr, cursor = [], start
    for _ in range(10):  # 1000 rows per page; a 1h-interval symbol needs two pages for 60 days
        page = fetch(_q("/fapi/v1/fundingRate", symbol=symbol, startTime=cursor, limit=1000, **end), None)
        time.sleep(pause)
        if not page:
            break
        fr += page
        if len(page) < 1000:
            break
        cursor = max(int(r["fundingTime"]) for r in page) + 1
    pr = paged_klines("/fapi/v1/premiumIndexKlines")
    oi = [] if historical else fetch(_q("/futures/data/openInterestHist", symbol=symbol, period="1h", limit=500), None)
    time.sleep(pause)
    coin = HL_COIN_OVERRIDES.get(symbol, symbol.removesuffix("USDT"))
    hl, cursor = [], start
    for _ in range(20):  # paginate; each page is capped server-side
        page = fetch(HYPERLIQUID, {"type": "fundingHistory", "coin": coin, "startTime": cursor, **end})
        if not isinstance(page, list) or not page:
            break
        hl += page
        last = max(int(r["time"]) for r in page)
        if last <= cursor or last >= now_ms - HOUR_MS:
            break
        cursor = last + 1
        time.sleep(pause)
    tk = [] if historical else fetch(_q("/futures/data/takerlongshortRatio", symbol=symbol, period="1h", limit=500), None)
    time.sleep(pause)
    pi = {} if historical else fetch(_q("/fapi/v1/premiumIndex", symbol=symbol), None)
    time.sleep(pause)
    funding = parse_funding(fr)
    from .quant import infer_interval_h
    interval = infer_interval_h([t for t, _ in funding]) if len(funding) > 2 else 8.0
    candles = parse_klines(kl, now_ms)[-hours:]
    return {
        "taker": parse_taker(tk if isinstance(tk, list) else []),
        "predicted": parse_premium_index(pi, interval),
        "candles": candles,
        "funding": funding,
        "premium": parse_premium(pr, now_ms)[-hours:],
        "oi": join_oi_volume(parse_oi(oi), candles),
        "funding_hl": parse_hl_funding(hl),
    }


def fetch_hyperliquid_symbol(symbol: str, hours: int, now_ms: int, fetch: Fetch = http_fetch,
                             pause: float = 0.15) -> dict:
    """Hyperliquid-only history. Bound candle windows to the cap; funding pages advance by timestamp.

    The API only retains about 5000 recent candles: paging cannot recover older unavailable bars.
    Funding premiums are settlement-time observations used as a basis proxy, not premium-index candles.
    """
    coin = HL_COIN_OVERRIDES.get(symbol, symbol.removesuffix("USDT"))
    start = now_ms - (hours + 2) * HOUR_MS
    bars, cursor = [], start
    while cursor < now_ms:
        end = min(now_ms - 1, cursor + 5000 * HOUR_MS - 1)
        page = fetch(HYPERLIQUID, {"type": "candleSnapshot", "req": {
            "coin": coin, "interval": "1h", "startTime": cursor, "endTime": end}})
        bars.extend(page)
        cursor = end + 1
        time.sleep(pause)
    rows, cursor = [], start
    while cursor < now_ms:
        page = fetch(HYPERLIQUID, {"type": "fundingHistory", "coin": coin,
                                  "startTime": cursor, "endTime": now_ms - 1})
        rows.extend(r for r in page if start <= int(r["time"]) < now_ms)
        time.sleep(pause)
        if len(page) < 500:
            break
        last = max(int(r["time"]) for r in page)
        if last < cursor:
            raise ValueError(f"Hyperliquid funding page did not advance for {symbol}")
        cursor = last + 1
    candles = {int(r["t"]) // 1000: (int(r["t"]) // 1000, *(float(r[k]) for k in ("o", "h", "l", "c", "v")))
               for r in bars if start <= int(r["t"]) and int(r["t"]) + HOUR_MS <= now_ms and int(r["T"]) < now_ms}
    premium = sorted({int(r["time"]) // 1000: float(r["premium"]) for r in rows}.items())
    return {"candles": [candles[t] for t in sorted(candles)][-hours:], "funding": parse_hl_funding(rows),
            "premium": premium, "oi": [], "taker": [], "predicted": [], "funding_hl": []}


def copy_archive(db: sqlite3.Connection, archive: str, symbols: list[str], as_of: float, hours: int) -> dict:
    """Copy collector rows with as_of - hours < fetched_at <= as_of into the snapshot's log_* tables. Rows fetched
    after as_of (for example during this export) are left out: a replay at as_of could not have seen them."""
    src = sqlite3.connect(f"file:{archive}?mode=ro", uri=True)
    n = {}
    try:
        marks = ",".join("?" * len(symbols))
        for table, cols in (("asset_ctx", "id, symbol, event_ts, fetched_at, open_interest, funding, premium, mark_px, oracle_px"),
                            ("predicted", "id, symbol, event_ts, fetched_at, venue, rate, interval_h, next_ts"),
                            ("no_data", "id, symbol, source, event_ts, fetched_at, reason")):
            rows = src.execute(f"SELECT {cols} FROM {table} WHERE symbol IN ({marks}) AND fetched_at>? AND fetched_at<=?",
                               (*symbols, as_of - hours * 3600, as_of)).fetchall()
            db.executemany(f"INSERT INTO log_{table} ({cols}) VALUES ({','.join('?' * len(cols.split(',')))})", rows)
            n[table] = len(rows)
    finally:
        src.close()
    return n


def archive_predicted(archive: str, symbols: list[str], as_of: float) -> dict:
    """{symbol: (ts, 'hyperliquid', rate, interval_h, next_ts)} from the collector archive: per symbol the latest
    observation with as_of - PREDICTED_ARCHIVE_MAX_AGE_S < fetched_at <= as_of, kept only if the settlement it
    predicts is still ahead of as_of. ts is the real fetched_at (floored), never later than as_of."""
    src = sqlite3.connect(f"file:{archive}?mode=ro", uri=True)
    try:
        latest = {}
        for sym, fetched_at, rate, interval_h, next_ts in src.execute(
                "SELECT symbol, fetched_at, rate, interval_h, next_ts FROM predicted WHERE venue='hyperliquid' "
                "AND fetched_at>? AND fetched_at<=? ORDER BY fetched_at, id", (as_of - PREDICTED_ARCHIVE_MAX_AGE_S, as_of)):
            latest[sym] = (int(fetched_at), "hyperliquid", rate, interval_h, int(next_ts))
    finally:
        src.close()
    wanted = set(symbols)
    return {s: r for s, r in latest.items() if s in wanted and r[4] > as_of}


def export_snapshot(path: str, universe: dict, hours: int = 1440, fetch: Fetch = http_fetch,
                    now_ms: Optional[int] = None, pause: float = 0.15, historical: bool = False,
                    source: str = "live", archive: Optional[str] = None, calendar: bool = False,
                    predicted_from_archive: bool = False, lead_time_assumption_days: Optional[float] = None) -> str:
    """Fetch every trading symbol and write a snapshot atomically. Training-only symbols are not
    exported: the swarm never researches them. archive: a collector archive to copy log rows from
    (fetched_at <= as_of only). calendar: include the scheduled-event calendar (econ_calendar.py).
    predicted_from_archive: take the Hyperliquid predicted rate from the archive (module docstring).
    lead_time_assumption_days: with calendar, assume this lead time for scheduled events (econ_calendar.py): labelled
    in every row, in meta calendar_assumption and in every tool result; date-changed events are excluded."""
    if source not in ("live", "hyperliquid"):
        raise ValueError(f"unknown live source: {source}")
    if predicted_from_archive and not archive:
        raise ValueError("predicted_from_archive needs an archive")
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    as_of = float((now_ms // HOUR_MS) * 3600)
    tmp = path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    db = sqlite3.connect(tmp)
    db.executescript(SCHEMA)
    counts = {}
    try:
        hl_pred = {} if historical else parse_hl_predicted(fetch(HYPERLIQUID, {"type": "predictedFundings"}), now_ms)
    except Exception:  # optional data: a failure here must not lose the export
        hl_pred = {}
    symbols = trading_symbols(universe)
    archived = archive_predicted(archive, symbols, as_of) if predicted_from_archive else {}
    observed, dropped, sources = [], 0, {"archive": 0, "export": 0, "none": 0}
    for sym in symbols:
        d = (fetch_hyperliquid_symbol(sym, hours, now_ms, fetch, pause) if source == "hyperliquid"
             else fetch_symbol(sym, hours, now_ms, fetch, pause, historical))
        coin = HL_COIN_OVERRIDES.get(sym, sym.removesuffix("USDT"))
        export_rows = list(d["predicted"]) + ([hl_pred[coin]] if coin in hl_pred and sym not in archived else [])
        stamped = []
        for r in export_rows:  # availability rule and its bound: see the module docstring
            if r[0] - as_of > PREDICTED_MAX_SHIFT_S:
                dropped += 1
                continue
            observed.append(r[0])
            stamped.append((int(as_of), *r[1:]))
        if sym in archived:
            stamped.append(archived[sym])
            observed.append(archived[sym][0])
        hl_row = "archive" if sym in archived else "export" if any(r[1] == "hyperliquid" for r in stamped) else "none"
        sources[hl_row] += 1
        d["predicted"] = stamped
        db.executemany("INSERT INTO taker VALUES (?,?,?,?)", [(sym, *r) for r in d["taker"]])
        db.executemany("INSERT INTO predicted_funding VALUES (?,?,?,?,?,?)", [(sym, *r) for r in d["predicted"]])
        db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?)", [(sym, *c) for c in d["candles"]])
        db.executemany("INSERT INTO funding VALUES (?,?,?)", [(sym, *r) for r in d["funding"]])
        db.executemany("INSERT INTO premium VALUES (?,?,?)", [(sym, *r) for r in d["premium"]])
        db.executemany("INSERT INTO oi VALUES (?,?,?,?)", [(sym, *r) for r in d["oi"]])
        db.executemany("INSERT INTO funding_hl VALUES (?,?,?)", [(sym, *r) for r in d["funding_hl"]])
        counts[sym] = {k: len(v) for k, v in d.items()}
    extra = []
    if archive:
        extra.append(("log_counts", json.dumps(copy_archive(db, archive, trading_symbols(universe), as_of, hours),
                                               sort_keys=True)))
    if lead_time_assumption_days is not None and not calendar:
        raise ValueError("lead_time_assumption_days needs calendar=True")
    if calendar:
        from . import econ_calendar
        lead = lead_time_assumption_days
        db.executemany(f"INSERT INTO calendar VALUES ({','.join('?' * len(econ_calendar.COLUMNS))})",
                       econ_calendar.rows(lead))
        extra.append(("calendar_digest", econ_calendar.digest(lead)))
        if lead is not None:
            extra.append(("calendar_assumption", f"lead_time_assumption_days={lead:g}"))
            extra.append(("calendar_excluded_date_changed", json.dumps(econ_calendar.changed_keys())))
    blob = json.dumps(counts, sort_keys=True)
    # content plus provenance; snapshots exported before this keep the id stored in their meta table
    sid = hashlib.sha256(f"{source}:{as_of}:{universe_digest(universe)}:{content_digest(db)}".encode()).hexdigest()[:12]
    db.executemany("INSERT INTO meta VALUES (?,?)", [
        ("snapshot_id", sid), ("as_of", str(as_of)), ("source", source), ("hours", str(hours)),
        ("counts", blob), ("venue", "Hyperliquid" if source == "hyperliquid" else "Binance"),
    ] + ([("predicted_observed_at", str(max(observed)))] if observed else []) + (
        [("predicted_dropped", str(dropped))] if dropped else []) + (
        [("predicted_sources", json.dumps(sources, sort_keys=True))] if predicted_from_archive else []) + extra + ([("unavailable_topics", json.dumps({"oi_check": "no OI history on this venue",
                                           "flow": "no taker flow history on this venue",
                                           "xvenue": "no Binance comparison data on this venue"}))]
         if source == "hyperliquid" else []) + ([("historical", "1")] if historical else []))
    db.commit()
    db.close()
    os.replace(tmp, path)
    return sid
