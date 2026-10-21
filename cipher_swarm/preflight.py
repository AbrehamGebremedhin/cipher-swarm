"""Preflight: check everything a live test needs before spending money or time.

    python -m cipher_swarm preflight                      # data sources + local checks
    python -m cipher_swarm preflight --llm deepseek       # also checks the key and that the model exists
    python -m cipher_swarm preflight --ledger hedera:testnet

Each check prints PASS / FAIL / SKIP with a hint. Exit code 1 if anything FAILs.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.request
from typing import Callable, Optional

from .ledger import MIRROR


def _http(url: str, body: Optional[dict] = None, headers: Optional[dict] = None, timeout: float = 15.0):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})} if body is not None else dict(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def run_checks(llm: str = "mock", ledger: Optional[str] = None, http: Callable = _http, env: Optional[dict] = None, source: str = "live") -> list:
    env = os.environ if env is None else env
    out = []

    def check(name, fn, hint=""):
        try:
            detail = fn()
            out.append(("PASS", name, detail or ""))
        except _Skip as s:
            out.append(("SKIP", name, str(s)))
        except Exception as e:  # noqa: BLE001 - report every failure
            out.append(("FAIL", name, f"{type(e).__name__}: {e}"[:200] + (f"  -> {hint}" if hint else "")))

    def py():
        if sys.version_info < (3, 11):
            raise RuntimeError(f"Python {sys.version.split()[0]}")
        return sys.version.split()[0]

    def disk():
        with tempfile.NamedTemporaryFile(dir=".", delete=True) as f:
            f.write(b"x")
        return "working directory is writable"

    def binance():
        if source == "hyperliquid":
            raise _Skip("using Hyperliquid source; Binance is not required")
        _http_ok = http("https://fapi.binance.com/fapi/v1/ping")
        info = http("https://fapi.binance.com/fapi/v1/fundingInfo")
        adj = [x for x in info if float(x.get("fundingIntervalHours", 8)) != 8] if isinstance(info, list) else []
        return f"reachable; {len(adj)} symbols on a non-8h funding interval (handled by interval inference)"

    def hyperliquid():
        meta = http("https://api.hyperliquid.xyz/info", {"type": "meta"})
        return f"reachable; {len(meta.get('universe', []))} perps listed"

    def deepseek():
        if llm != "deepseek":
            raise _Skip("not using DeepSeek (--llm mock)")
        key = env.get("DEEPSEEK_API_KEY")
        if not key:
            raise RuntimeError("DEEPSEEK_API_KEY is not set")
        model = env.get("SWARM_DEEPSEEK_MODEL", "deepseek-flash")
        models = [m["id"] for m in http("https://api.deepseek.com/models", headers={"Authorization": f"Bearer {key}"}).get("data", [])]
        if model not in models:
            raise RuntimeError(f"model {model!r} not offered; available: {models}")
        return f"key works; model {model} available"

    def hedera():
        if not ledger or not ledger.startswith("hedera"):
            raise _Skip("not using Hedera (local ledger)")
        net = ledger.partition(":")[2] or "testnet"
        missing = [k for k in ("HEDERA_OPERATOR_ID", "HEDERA_OPERATOR_KEY") if not env.get(k)]
        if missing:
            raise RuntimeError(f"missing {missing}")
        import importlib
        importlib.import_module("hiero_sdk_python")
        acct = http(f"{MIRROR[net]}/api/v1/accounts/{env['HEDERA_OPERATOR_ID']}")
        bal = acct.get("balance", {}).get("balance", 0) / 1e8
        if bal < 5:
            raise RuntimeError(f"operator balance {bal:.2f} HBAR; top up from the testnet faucet")
        return f"SDK installed; operator {env['HEDERA_OPERATOR_ID']} has {bal:.1f} HBAR on {net}"

    check("python >= 3.11", py)
    check("disk", disk)
    check("binance futures API", binance, "is the VPS IP region-blocked by Binance?")
    check("hyperliquid API", hyperliquid)
    check("deepseek", deepseek, "check the key and SWARM_DEEPSEEK_MODEL")
    check("hedera", hedera, "uv sync; set HEDERA_OPERATOR_ID/KEY")
    return out


class _Skip(Exception):
    pass


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="cipher_swarm preflight")
    ap.add_argument("--llm", choices=["mock", "deepseek"], default="mock")
    ap.add_argument("--ledger", default=None)
    ap.add_argument("--source", choices=["live", "hyperliquid"], default="live")
    a = ap.parse_args(argv)
    res = run_checks(a.llm, a.ledger, source=a.source)
    for status, name, detail in res:
        print(f"{status:4s}  {name:24s} {detail}")
    return 1 if any(s == "FAIL" for s, _, _ in res) else 0
