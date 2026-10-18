"""The exporter's network path is untested here (no network). These tests feed it fake
responses in the exact shapes the APIs return and check parsing, joining and that every
research tool runs on the resulting snapshot."""
import json
import math
import os
import random
import tempfile
import unittest
import urllib.parse

from cipher_swarm import live
from cipher_swarm.rules import TOPICS
from cipher_swarm.snapshot import Snapshot
from cipher_swarm.tools import ToolError, compute_cell

HOUR = 3_600_000
NOW = 1_800_000_000_000 + 1_234_567  # mid-hour, so the last kline is still forming
UNIVERSE = {"trading": {"tier1": ["BTCUSDT", "ETHUSDT"], "tier4": ["SUIUSDT"]}, "training_only": ["AXSUSDT"]}
NOT_ON_HL = {"SUI"}


class FakeAPI:
    """Serves Binance/Hyperliquid-shaped JSON generated from a seeded walk."""

    def __init__(self, hours=1500):
        self.hours, self.calls = hours, []

    def _bars(self, sym):
        rng, p, out = random.Random(sym), 100.0, []
        start = (NOW // HOUR - self.hours) * HOUR
        for i in range(self.hours + 1):  # last one is still forming
            o = p
            p *= math.exp(rng.gauss(0, 0.008))
            h, l = max(o, p) * 1.002, min(o, p) * 0.998
            t = start + i * HOUR
            out.append([t, str(o), str(h), str(l), str(p), str(rng.uniform(1e3, 1e4)), t + HOUR - 1,
                        "0", 100, "0", "0", "0"])
        return out

    def __call__(self, url, body):
        self.calls.append((url, body))
        if body is not None and body.get("type") == "predictedFundings":
            return [[c, [["BinPerp", {"fundingRate": "0.0001", "nextFundingTime": NOW + HOUR}],
                         ["HlPerp", {"fundingRate": "0.0000125", "nextFundingTime": NOW + HOUR, "fundingIntervalHours": 1}]]]
                    for c in ("BTC", "ETH")] + [["XYZ", [["HlPerp", None]]]]
        if body is not None:
            coin = body["coin"]
            if coin in NOT_ON_HL:
                return []
            start = max(body["startTime"], (NOW // HOUR - 1500) * HOUR)
            times = list(range((start // HOUR + 1) * HOUR, NOW, HOUR))[:500]  # 500 per page
            return [{"coin": coin, "fundingRate": "0.0000125", "premium": "0.0001", "time": t} for t in times]
        u = urllib.parse.urlparse(url)
        qs = dict(urllib.parse.parse_qsl(u.query))
        sym = qs["symbol"]
        if u.path in ("/fapi/v1/klines", "/fapi/v1/premiumIndexKlines"):
            bars = [b for b in self._bars(sym) if b[0] >= int(qs.get("startTime", 0))][:int(qs.get("limit", 500))]
            if u.path == "/fapi/v1/klines":
                return bars
            return [[b[0], "0.0001", "0.0002", "0", "0.00015", "0", b[6], "0", 0, "0", "0", "0"] for b in bars]
        if u.path == "/fapi/v1/fundingRate":
            iv = 1 if sym == "ETHUSDT" else 8  # Binance sets the interval per symbol
            first = (int(qs["startTime"]) // (iv * HOUR) + 1) * iv * HOUR
            return [{"symbol": sym, "fundingTime": t + 3, "fundingRate": f"{0.0001 * iv / 8:.10f}", "markPrice": "1"}
                    for t in range(first, NOW, iv * HOUR)][:1000]
        if u.path == "/futures/data/takerlongshortRatio":
            return [{"buySellRatio": "1.1", "buyVol": f"{1000 + (b[0] // HOUR) % 7 * 10}", "sellVol": "1000",
                     "timestamp": b[0]} for b in self._bars(sym)[-501:-1]]
        if u.path == "/fapi/v1/premiumIndex":
            return {"symbol": sym, "markPrice": "1", "indexPrice": "1", "lastFundingRate": "0.00012",
                    "interestRate": "0.0001", "nextFundingTime": (NOW // (8 * HOUR) + 1) * 8 * HOUR, "time": NOW}
        if u.path == "/futures/data/openInterestHist":
            bars = self._bars(sym)[-501:-1]
            lvl, out = 1e6, []
            for b in bars:
                lvl += 0.3 * float(b[5])
                out.append({"symbol": sym, "sumOpenInterest": str(lvl), "sumOpenInterestValue": "0",
                            "timestamp": b[0] + HOUR})
            return out
        raise AssertionError(f"unexpected url {url}")


class TestParsers(unittest.TestCase):
    def test_forming_kline_dropped(self):
        bars = FakeAPI(10)._bars("BTCUSDT")
        self.assertEqual(len(live.parse_klines(bars, NOW)), 10)

    def test_funding_dedup_and_sort(self):
        rows = [{"fundingTime": 2000, "fundingRate": "0.1"}, {"fundingTime": 1000, "fundingRate": "0.2"},
                {"fundingTime": 2000, "fundingRate": "0.1"}]
        self.assertEqual(live.parse_funding(rows), [(1, 0.2), (2, 0.1)])

    def test_oi_joined_to_the_bar_that_ended_at_the_sample(self):
        candles = [(0, 1, 1, 1, 1, 50.0), (3600, 1, 1, 1, 1, 70.0)]
        oi = [(3600, 1000.0), (7200, 1010.0), (10800, 999.0)]  # last has no bar
        self.assertEqual(live.join_oi_volume(oi, candles), [(0, 1000.0, 50.0), (3600, 1010.0, 70.0)])


class TestExport(unittest.TestCase):
    def test_long_history_is_paged_without_duplicates(self):
        api = FakeAPI(hours=3200)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "long.db")
            live.export_snapshot(p, {"trading": {"t": ["BTCUSDT"]}}, hours=3000, fetch=api, now_ms=NOW, pause=0)
            snap = Snapshot(p)
            try:
                c = snap.candles("BTCUSDT", 10**6)
                self.assertEqual(len(c), 3000)
                self.assertEqual(len({r[0] for r in c}), 3000)
                self.assertEqual(len(snap.premium("BTCUSDT", 10**6)), 3000)
            finally:
                snap.close()

    def test_export_end_to_end_with_fake_api(self):
        api = FakeAPI()
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "live.db")
            sid = live.export_snapshot(p, UNIVERSE, hours=1440, fetch=api, now_ms=NOW, pause=0)
            snap = Snapshot(p)
            try:
                self.assertEqual(snap.id, sid)
                self.assertEqual(len(snap.candles("BTCUSDT", 5000)), 1440)
                self.assertFalse(snap.candles("AXSUSDT", 10))  # training-only never exported
                self.assertGreater(len(snap.funding_hl("BTCUSDT", 5000)), 1000)  # pagination worked
                trading = ["BTCUSDT", "ETHUSDT", "SUIUSDT"]
                for t in TOPICS:
                    for s in trading:
                        if t == "xvenue" and s == "SUIUSDT":
                            with self.assertRaises(ToolError):
                                compute_cell(snap, trading, t, s)
                        else:
                            compute_cell(snap, trading, t, s)
                carry = compute_cell(snap, trading, "carry", "BTCUSDT")
                self.assertAlmostEqual(carry["funding_apr_pct"], 10.95, places=4)
                self.assertGreater(len(snap.funding("ETHUSDT", 5000)), 1000)  # funding pagination worked
                eth = compute_cell(snap, trading, "funding", "ETHUSDT")
                self.assertEqual(eth["interval_h"], 1.0)
                self.assertAlmostEqual(eth["annualized_pct"], 10.95, places=4)  # 1h interval annualized correctly
                self.assertAlmostEqual(compute_cell(snap, trading, "xvenue", "BTCUSDT")["spread_apr_pct"], 0.0, places=4)
                self.assertEqual(compute_cell(snap, trading, "oi_check", "BTCUSDT")["violation_frac"], 0.0)
                self.assertEqual(len(snap.taker("BTCUSDT", 5000)), 500)
                pf = snap.predicted_funding("BTCUSDT", 10)
                self.assertEqual(sorted(r[1] for r in pf), ["binance", "hyperliquid"])
                self.assertEqual(next(r for r in pf if r[1] == "binance")[2:4], (0.00012, 8.0))
                self.assertEqual([r[1] for r in snap.predicted_funding("SUIUSDT", 10)], ["binance"])  # not on HL
            finally:
                snap.close()
            self.assertFalse(os.path.exists(p + ".tmp"))
        self.assertTrue(all("AXS" not in (u + json.dumps(b)) for u, b in api.calls))

    def test_historical_export_is_bounded_and_skips_now_only_endpoints(self):
        api = FakeAPI()
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "hist.db")
            live.export_snapshot(p, {"trading": {"t": ["BTCUSDT"]}}, hours=1440, fetch=api, now_ms=NOW, pause=0,
                                 historical=True)
            snap = Snapshot(p)
            try:
                self.assertEqual(snap.meta["historical"], "1")
                self.assertEqual(len(snap.candles("BTCUSDT", 5000)), 1440)
                self.assertEqual(snap.taker("BTCUSDT", 5000), [])
                self.assertEqual(snap.predicted_funding("BTCUSDT", 10), [])
                self.assertEqual(snap._db.execute("SELECT COUNT(*) FROM oi").fetchone()[0], 0)
            finally:
                snap.close()
        for url, body in api.calls:
            self.assertFalse(any(k in url for k in ("openInterestHist", "takerlongshortRatio", "/fapi/v1/premiumIndex?")), url)
            self.assertNotEqual((body or {}).get("type"), "predictedFundings")
            self.assertTrue(f"endTime={NOW - 1}" in url if body is None else body["endTime"] == NOW - 1, (url, body))


if __name__ == "__main__":
    unittest.main()
