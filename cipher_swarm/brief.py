"""The Cipher v2 contract: what the swarm is allowed to hand to the risk kernel.

The kernel (sole API-key holder) should treat a brief the way it treats any
untrusted input: call `accept_brief`, which validates everything and raises
BriefRejected otherwise. The brief is advisory by construction:
  * strict schema (unknown keys are rejected, and a deny-list scan catches
    order/sizing/credential-shaped keys anywhere in the document),
  * only symbols from the *trading* universe (training-only symbols rejected),
  * universe digest must match the kernel's own universe,
  * snapshot must be fresh and not from the future,
  * content digest must match (detects tampering/corruption),
  * coverage numbers must be self-consistent.
Nothing here can express an order. The kernel stays free to ignore it entirely.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from typing import Optional

from .rules import LABELS, RANGES, TOPIC_METRICS, TOPICS
from .snapshot import trading_symbols, universe_digest

SCHEMA_VERSION = 1
TOP_KEYS = {"schema_version", "authority", "snapshot_id", "as_of", "universe_digest",
            "symbols", "coverage", "degraded", "digest"}
CELL_KEYS = {"metrics", "label"}
FORBIDDEN_KEYS = {"order", "orders", "qty", "quantity", "size", "leverage", "side", "price",
                  "action", "api_key", "apikey", "secret", "signature", "position", "positions"}


class BriefRejected(Exception):
    def __init__(self, violations: list[str]):
        super().__init__("; ".join(violations))
        self.violations = violations


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def brief_digest(brief: dict) -> str:
    body = {k: v for k, v in brief.items() if k != "digest"}
    return hashlib.sha256(_canonical(body)).hexdigest()


def coverage_summary(brief: dict) -> str:
    cov = brief["coverage"]
    text = f"{cov['verified_cells']}/{cov['expected_cells']}"
    unavailable = brief.get("no_data", {})
    if unavailable:
        reasons = "; ".join(sorted({d["reason"] for d in unavailable.values()}))
        text += f" available cells ({len(unavailable)} not available: {reasons})"
    return text


def build_brief(snapshot_id: str, as_of: float, universe: dict, cells: dict, expected: list,
                venue: Optional[str] = None, unavailable: Optional[dict] = None) -> dict:
    """cells: {(symbol, topic): {"metrics": {...}, "label": str}} for verified cells only."""
    symbols: dict = {}
    for (sym, topic), cell in sorted(cells.items()):
        symbols.setdefault(sym, {})[topic] = {"metrics": dict(cell["metrics"]), "label": cell["label"]}
    no_data = {f"{s}:{t}": {"status": "no data", "reason": unavailable[t]}
               for s, t in expected if t in (unavailable or {})}
    expected = [(s, t) for s, t in expected if f"{s}:{t}" not in no_data]
    missing = sorted(f"{s}:{t}" for s, t in expected if (s, t) not in cells)
    brief = {
        "schema_version": SCHEMA_VERSION,
        "authority": "advisory",
        "snapshot_id": snapshot_id,
        "as_of": as_of,
        "universe_digest": universe_digest(universe),
        "symbols": symbols,
        "coverage": {"expected_cells": len(expected), "verified_cells": len(cells), "missing": missing},
        "degraded": bool(missing),
    }
    if venue is not None:
        brief["venue"] = venue
    if no_data:
        brief["no_data"] = no_data
    brief["digest"] = brief_digest(brief)
    return brief


def _scan_keys(obj, path="$") -> list[str]:
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in FORBIDDEN_KEYS:
                out.append(f"forbidden key {k!r} at {path}")
            out += _scan_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += _scan_keys(v, f"{path}[{i}]")
    return out


def validate_brief(brief, universe: dict, now: Optional[float] = None, max_age_s: float = 3600.0) -> list[str]:
    now = time.time() if now is None else now
    if not isinstance(brief, dict):
        return ["brief is not an object"]
    v: list[str] = []
    keys = set(brief)
    if keys - {"venue", "no_data"} != TOP_KEYS:
        v.append(f"top-level keys mismatch: extra={sorted(keys - TOP_KEYS)} missing={sorted(TOP_KEYS - keys)}")
        return v + _scan_keys(brief)
    v += _scan_keys(brief)
    if "venue" in brief and brief["venue"] not in ("Binance", "Hyperliquid"):
        v.append("unknown venue")
    if brief["schema_version"] != SCHEMA_VERSION:
        v.append("unsupported schema_version")
    if brief["authority"] != "advisory":
        v.append("authority must be 'advisory'")
    if brief["digest"] != brief_digest(brief):
        v.append("digest mismatch (tampered or corrupted)")
    if brief["universe_digest"] != universe_digest(universe):
        v.append("universe digest mismatch: brief was built for a different universe")
    age = now - float(brief["as_of"]) if isinstance(brief["as_of"], (int, float)) else None
    if age is None:
        v.append("as_of is not a number")
    elif age > max_age_s:
        v.append(f"stale snapshot: {age:.0f}s old (max {max_age_s:.0f}s)")
    elif age < -60:
        v.append("snapshot from the future")

    trading = set(trading_symbols(universe))
    counted = 0
    if not isinstance(brief["symbols"], dict):
        return v + ["symbols is not an object"]
    for sym, topics in brief["symbols"].items():
        if sym not in trading:
            v.append(f"symbol {sym!r} is not in the trading universe")
            continue
        if not isinstance(topics, dict):
            v.append(f"{sym}: malformed")
            continue
        for topic, cell in topics.items():
            if topic not in TOPICS:
                v.append(f"{sym}: unknown topic {topic!r}")
                continue
            if not isinstance(cell, dict) or set(cell) != CELL_KEYS:
                v.append(f"{sym}:{topic}: cell keys must be {sorted(CELL_KEYS)}")
                continue
            counted += 1
            m = cell["metrics"]
            if not isinstance(m, dict) or set(m) != set(TOPIC_METRICS[topic]):
                v.append(f"{sym}:{topic}: metrics must be exactly {list(TOPIC_METRICS[topic])}")
            else:
                for name, val in m.items():
                    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                        v.append(f"{sym}:{topic}:{name}: not a finite number")
                    elif name in RANGES and not RANGES[name][0] <= val <= RANGES[name][1]:
                        v.append(f"{sym}:{topic}:{name}: out of range {list(RANGES[name])}")
            if cell["label"] not in LABELS[topic]:
                v.append(f"{sym}:{topic}: invalid label {cell['label']!r}")

    cov = brief["coverage"]
    if not isinstance(cov, dict) or set(cov) != {"expected_cells", "verified_cells", "missing"}:
        v.append("coverage malformed")
    else:
        if cov["verified_cells"] != counted:
            v.append("coverage.verified_cells does not match the cells present")
        if cov["verified_cells"] + len(cov["missing"]) != cov["expected_cells"]:
            v.append("coverage does not add up")
        if brief["degraded"] != bool(cov["missing"]):
            v.append("degraded flag inconsistent with coverage")
    no_data = brief.get("no_data", {})
    if not isinstance(no_data, dict):
        v.append("no data must be an object")
    else:
        for cell, detail in no_data.items():
            sym, _, topic = cell.partition(":") if isinstance(cell, str) else ("", "", "")
            verified = brief["symbols"].get(sym, {})
            if (sym not in trading or topic not in TOPICS or not isinstance(detail, dict) or
                    set(detail) != {"status", "reason"} or detail.get("status") != "no data" or
                    not isinstance(detail.get("reason"), str) or not detail["reason"] or
                    (isinstance(verified, dict) and topic in verified) or
                    (isinstance(cov, dict) and cell in cov.get("missing", []))):
                v.append(f"invalid no data cell: {cell}")
    return v


def accept_brief(source, universe: dict, now: Optional[float] = None, max_age_s: float = 3600.0) -> dict:
    """The single entry point for the risk kernel. `source` is a path or an already-parsed dict."""
    if isinstance(source, (str, os.PathLike)):
        try:
            with open(source) as f:
                source = json.load(f)
        except (OSError, ValueError) as e:
            raise BriefRejected([f"unreadable brief: {e}"])
    violations = validate_brief(source, universe, now, max_age_s)
    if violations:
        raise BriefRejected(violations)
    return source


def write_brief(brief: dict, path: str):
    """Atomic write: the kernel can never observe a half-written brief."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".brief.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(brief, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
