"""Read-only, allowlisted, deterministic data tools.

Least privilege is enforced here, not in the prompt:
  * a ToolBox only exposes the tools it was constructed with (per role/topic),
  * symbols outside the *trading* universe are refused (training-only symbols
    are exactly Cipher-1's symbol-mismatch failure mode),
  * tools are pure functions of the snapshot, so the verifier can re-run them
    and replay is exact.
Every result carries a source_id that findings must cite.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Callable

from .rules import TOPIC_TOOL
from .snapshot import Snapshot

ANN_FUNDING = 3 * 365  # 8h funding periods per year
HOURS_PER_YEAR = 24 * 365


class ToolError(Exception):
    pass


def _logrets(closes: list[float]) -> list[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:])]


def funding_stats(snap: Snapshot, symbol: str, periods: int = 21) -> dict:
    rates = [r[1] for r in snap.funding(symbol, periods)]
    if len(rates) < periods // 2:
        raise ToolError("insufficient funding data")
    mean = sum(rates) / len(rates)
    return {
        "periods": len(rates),
        "annualized_pct": round(mean * ANN_FUNDING * 100, 6),
        "positive_frac": round(sum(1 for x in rates if x > 0) / len(rates), 6),
    }


def trend_stats(snap: Snapshot, symbol: str, bars: int = 168) -> dict:
    closes = [r[4] for r in snap.candles(symbol, bars + 1)]
    if len(closes) < bars // 2:
        raise ToolError("insufficient candle data")
    lr = _logrets(closes)
    s = statistics.pstdev(lr)
    window_vol = s * math.sqrt(len(lr))
    total = math.log(closes[-1] / closes[0])
    return {
        "bars": len(lr),
        "return_pct": round((closes[-1] / closes[0] - 1) * 100, 6),
        "z": round(total / window_vol, 6) if window_vol > 0 else 0.0,
    }


def vol_stats(snap: Snapshot, symbol: str) -> dict:
    closes = [r[4] for r in snap.candles(symbol, 169)]
    if len(closes) < 100:
        raise ToolError("insufficient candle data")
    lr = _logrets(closes)
    s24, s168 = statistics.pstdev(lr[-24:]), statistics.pstdev(lr)
    ann = math.sqrt(HOURS_PER_YEAR) * 100
    return {
        "rv24_pct": round(s24 * ann, 6),
        "rv168_pct": round(s168 * ann, 6),
        "vol_ratio": round(s24 / s168, 6) if s168 > 0 else 0.0,
    }


@dataclass(frozen=True)
class ToolSpec:
    fn: Callable
    description: str


REGISTRY = {
    "funding_stats": ToolSpec(funding_stats, "Annualized mean funding rate (percent) and share of positive periods over the last 21 funding periods."),
    "trend_stats": ToolSpec(trend_stats, "Return (percent) and z-score of the move over the last 168 hourly bars."),
    "vol_stats": ToolSpec(vol_stats, "24h vs 7d realized volatility and their ratio."),
}


class ToolBox:
    def __init__(self, snap: Snapshot, trading_symbols: list[str], allowed: set[str]):
        unknown = allowed - set(REGISTRY)
        if unknown:
            raise ValueError(f"unknown tools {unknown}")
        self.snap = snap
        self.trading = set(trading_symbols)
        self.allowed = set(allowed)

    def source_id(self, name: str, symbol: str) -> str:
        return f"{name}:{symbol}@{self.snap.id}"

    def specs(self) -> list[dict]:
        return [
            {"type": "function", "function": {
                "name": n, "description": REGISTRY[n].description,
                "parameters": {"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]},
            }}
            for n in sorted(self.allowed)
        ]

    def call(self, name: str, args: dict) -> dict:
        if name not in self.allowed:
            raise ToolError(f"tool {name!r} is not permitted here")
        if not isinstance(args, dict) or set(args) != {"symbol"} or not isinstance(args["symbol"], str):
            raise ToolError("args must be exactly {'symbol': str}")
        sym = args["symbol"]
        if sym not in self.trading:
            raise ToolError(f"symbol {sym!r} is not in the trading universe")
        return {"source_id": self.source_id(name, sym), "data": REGISTRY[name].fn(self.snap, sym)}


def compute_cell(snap: Snapshot, trading: list[str], topic: str, symbol: str) -> dict:
    """Independent recomputation used by the verifier and the reference brief."""
    box = ToolBox(snap, trading, set(REGISTRY))
    return box.call(TOPIC_TOOL[topic], {"symbol": symbol})["data"]
