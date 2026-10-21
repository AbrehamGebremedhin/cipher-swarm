"""Compare public funding histories; run manually: python tools/venue_gap.py."""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cipher_swarm.live import (HOUR_MS, HYPERLIQUID, HL_COIN_OVERRIDES, _q,
                               http_fetch, parse_funding, parse_hl_funding)
from cipher_swarm.quant import annualize_funding_pct, infer_interval_h
from cipher_swarm.snapshot import load_universe, trading_symbols


def funding_history(symbol, venue, start_ms, end_ms, fetch=http_fetch):
    """Funding only, bounded to [start_ms, end_ms), including paginated 1h Binance symbols."""
    hl = venue == "hyperliquid"
    cap, key = (500, "time") if hl else (1000, "fundingTime")
    rows, cursor = [], start_ms
    while cursor < end_ms:
        if hl:
            coin = HL_COIN_OVERRIDES.get(symbol, symbol.removesuffix("USDT"))
            page = fetch(HYPERLIQUID, {"type": "fundingHistory", "coin": coin,
                                      "startTime": cursor, "endTime": end_ms - 1})
        else:
            page = fetch(_q("/fapi/v1/fundingRate", symbol=symbol, startTime=cursor,
                            endTime=end_ms - 1, limit=1000), None)
        if not isinstance(page, list):
            raise ValueError(f"{venue} funding history expected a list; got {type(page).__name__}")
        rows.extend(r for r in page if start_ms <= int(r[key]) < end_ms)
        if len(page) < cap:
            break
        last = max(int(r[key]) for r in page)
        if last < cursor:
            raise ValueError(f"{venue} funding page did not advance for {symbol}")
        cursor = last + 1
    return parse_hl_funding(rows) if hl else parse_funding(rows)


def compare(symbol, hl, bn):
    interval = infer_interval_h([t for t, _ in bn]) if len(bn) >= 3 else None

    def aprs(rows, hours):
        return [(ts, annualize_funding_pct(rate, hours)) for ts, rate in rows] if hours else []

    def daily(rows):
        days = defaultdict(list)
        for ts, rate in rows:
            days[ts // 86400].append(rate)
        return {day: statistics.fmean(rates) for day, rates in days.items()}

    hl_aprs, bn_aprs = aprs(hl, 1), aprs(bn, interval)
    hd, bd = daily(hl_aprs), daily(bn_aprs)
    days = sorted(hd.keys() & bd.keys())
    x, y = [hd[d] for d in days], [bd[d] for d in days]
    correlation = statistics.correlation(x, y) if len(days) >= 2 and len(set(x)) > 1 and len(set(y)) > 1 else None
    return {"symbol": symbol, "hyperliquid_rows": len(hl), "binance_rows": len(bn),
            "hyperliquid_apr_pct": statistics.fmean(r for _, r in hl_aprs) if hl_aprs else None,
            "binance_apr_pct": statistics.fmean(r for _, r in bn_aprs) if bn_aprs else None,
            "daily_correlation": correlation, "matched_days": len(days),
            "mean_abs_apr_points": statistics.fmean(abs(a - b) for a, b in zip(x, y)) if days else None}


def main(fetch=http_fetch, now_ms=None):
    end = int(time.time() * 1000) if now_ms is None else now_ms
    start = end - 30 * 24 * HOUR_MS
    results = []
    print("Last 30 days; simple annualised funding; matched UTC daily means for correlation / gap.")
    print(f"{'Symbol':12s} {'Hyperliquid APR%':>17s} {'Binance APR%':>14s} {'Daily corr':>12s} {'Abs gap APR pts':>17s} {'Days':>5s}")
    for symbol in trading_symbols(load_universe(None)):
        result = compare(symbol, funding_history(symbol, "hyperliquid", start, end, fetch),
                         funding_history(symbol, "binance", start, end, fetch))
        results.append(result)
        values = ["n/a" if result[k] is None else f"{result[k]:.4f}" for k in
                  ("hyperliquid_apr_pct", "binance_apr_pct", "daily_correlation", "mean_abs_apr_points")]
        print(f"{symbol:12s} {values[0]:>17s} {values[1]:>14s} {values[2]:>12s} {values[3]:>17s} {result['matched_days']:5d}")
    output = Path("runs/venue_gap.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"start_ms": start, "end_ms": end, "symbols": results}, indent=2,
                                 allow_nan=False) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
