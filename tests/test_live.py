"""The exporter's network path is untested here (no network). These tests feed it fake
responses in the exact shapes the APIs return and check parsing, joining and that every
research tool runs on the resulting snapshot."""
import contextlib
import email.message
import io
import json
import math
import os
import random
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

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


class FakeHyperliquid:
    def __init__(self, hours=5105):
        self.calls = []
        start = (NOW // HOUR - hours) * HOUR
        self.bars = [{"t": t, "T": t + HOUR - 1, "o": "100", "h": "102", "l": "99",
                      "c": "101", "v": "123"} for t in range(start, NOW + HOUR, HOUR)]
        self.rates = [{"time": t + 35, "fundingRate": "0.0000125", "premium": "-0.0003"}
                      for t in range(start, NOW + HOUR, HOUR)]

    def __call__(self, url, body):
        self.calls.append(body)
        assert url == live.HYPERLIQUID, url
        if body["type"] == "predictedFundings":
            return [["BTC", [["HlPerp", {"fundingRate": "0.00002", "nextFundingTime": NOW + HOUR,
                                        "fundingIntervalHours": 1}]]]]
        if body["type"] == "candleSnapshot":
            req = body["req"]
            assert req["coin"] == "BTC" and req["interval"] == "1h"
            assert req["endTime"] - req["startTime"] < 5000 * HOUR
            rows = [r for r in self.bars if req["startTime"] <= r["t"] <= req["endTime"]][:5000]
        else:
            assert body["type"] == "fundingHistory" and body["coin"] == "BTC"
            rows = [r for r in self.rates if body["startTime"] <= r["time"] <= body["endTime"]][:500]
        # Real pages are sorted; deliberately return overlaps and disorder to test the parser too.
        if body["type"] == "fundingHistory" and len(rows) == 500:
            return list(reversed(rows[:-1])) + rows[:1]
        return list(reversed(rows)) + rows[:1]


class TestHyperliquid(unittest.TestCase):
    def test_invalid_source_rejected_before_writing(self):
        with self.assertRaisesRegex(ValueError, "unknown live source"):
            live.export_snapshot("must-not-exist.db", UNIVERSE, source="invalid")

    def test_coin_override_and_empty_history(self):
        from unittest.mock import patch
        with patch.dict(live.HL_COIN_OVERRIDES, {"OTHERUSDT": "BTC"}):
            data = live.fetch_hyperliquid_symbol("OTHERUSDT", 50, NOW, FakeHyperliquid(100), 0)
        self.assertEqual(len(data["candles"]), 50)
        self.assertTrue(all(not rows for rows in live.fetch_hyperliquid_symbol("BTCUSDT", 50, NOW,
                                                                              lambda *_: [], 0).values()))

    def test_stalled_funding_page_fails_clearly(self):
        def stalled(url, body):
            return [] if body["type"] == "candleSnapshot" else [
                {"time": 0, "fundingRate": "0", "premium": "0"}] * 500
        with self.assertRaisesRegex(ValueError, "did not advance"):
            live.fetch_hyperliquid_symbol("BTCUSDT", 50, NOW, stalled, 0)

    def test_cli_source_and_as_of(self):
        from unittest.mock import patch
        from cipher_swarm.cli import main
        with patch("cipher_swarm.cli._load_dotenv"), patch.object(live, "export_snapshot", return_value="test") as export:
            self.assertEqual(main(["snapshot", "--source", "hyperliquid", "--as-of", "2026-10-01", "--out", "fake.db"]), 0)
        self.assertEqual(export.call_args.kwargs["source"], "hyperliquid")
        self.assertEqual(export.call_args.kwargs["now_ms"], 1790812800000)
        self.assertTrue(export.call_args.kwargs["historical"])

    def test_paging_caps_dedupe_and_premium_proxy(self):
        api = FakeHyperliquid()
        data = live.fetch_hyperliquid_symbol("BTCUSDT", 5100, NOW, api, 0)
        self.assertEqual(len(data["candles"]), 5100)
        self.assertEqual(len({r[0] for r in data["candles"]}), 5100)
        self.assertEqual(data["candles"], sorted(data["candles"]))
        self.assertEqual(data["candles"][-1][1:], (100., 102., 99., 101., 123.))
        self.assertGreater(len(data["funding"]), 5000)
        self.assertEqual(data["funding"], sorted(set(data["funding"])))
        self.assertTrue(all(r[1] == 0.0000125 for r in data["funding"]))
        self.assertTrue(data["premium"] == [(t, -0.0003) for t, _ in data["funding"]])
        self.assertEqual(data["oi"], [])
        self.assertEqual(data["taker"], [])
        self.assertEqual(data["funding_hl"], [])  # cannot compare Hyperliquid against itself
        self.assertGreater(len([b for b in api.calls if b["type"] == "candleSnapshot"]), 1)
        self.assertGreater(len([b for b in api.calls if b["type"] == "fundingHistory"]), 10)
        self.assertTrue(all((b.get("req", b))["endTime"] < NOW for b in api.calls))

    def test_as_of_filters_even_if_server_returns_future_rows(self):
        api = FakeHyperliquid(100)
        cutoff = NOW - 10 * HOUR

        def leaky(url, body):
            page = api(url, body)
            if body["type"] == "candleSnapshot":
                return page + api.bars[-2:]
            return page + [{"time": cutoff, "fundingRate": "1", "premium": "1"}] + api.rates[-2:]

        data = live.fetch_hyperliquid_symbol("BTCUSDT", 50, cutoff, leaky, 0)
        self.assertTrue(data["candles"] and data["funding"])
        self.assertTrue(all(t * 1000 + HOUR <= cutoff for t, *_ in data["candles"]))
        for table in ("funding", "premium"):
            self.assertTrue(all(t * 1000 < cutoff for t, _ in data[table]))
            self.assertTrue(all(v != 1 for _, v in data[table]))
        self.assertTrue(all(b.get("req", b)["endTime"] <= cutoff - 1 for b in api.calls))

    def test_export_metadata_hourly_and_historical_prediction(self):
        with tempfile.TemporaryDirectory() as d:
            for historical in (False, True):
                api = FakeHyperliquid(100)
                p = os.path.join(d, f"{historical}.db")
                live.export_snapshot(p, {"trading": {"t": ["BTCUSDT"]}}, hours=50, fetch=api,
                                     now_ms=NOW, pause=0, historical=historical, source="hyperliquid")
                snap = Snapshot(p)
                try:
                    self.assertEqual(snap.meta["source"], "hyperliquid")
                    self.assertEqual(snap.meta["venue"], "Hyperliquid")
                    self.assertEqual(snap.meta.get("historical"), "1" if historical else None)
                    self.assertEqual(json.loads(snap.meta["unavailable_topics"])["oi_check"],
                                     "no OI history on this venue")
                    self.assertEqual(len(snap.candles("BTCUSDT", 1000)), 50)
                    self.assertEqual([r[1] for r in snap.predicted_funding("BTCUSDT", 10)],
                                     [] if historical else ["hyperliquid"])
                finally:
                    snap.close()


class Opener:
    """Fake urlopen: raises each queued error in turn, then serves the payload."""

    def __init__(self, errors, payload=b"[]"):
        self.errors, self.payload, self.calls = list(errors), payload, 0

    def __call__(self, req, timeout):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return io.BytesIO(self.payload)


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(live.HYPERLIQUID, code, "error", headers, None)


FUNDING = {"type": "fundingHistory", "coin": "BTC", "startTime": 0}


class TestHttpRetry(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"SWARM_HL_PAUSE": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sleeps = []

    def fetch(self, opener, url=live.HYPERLIQUID, body=FUNDING, **kw):
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                return live.http_fetch(url, body, sleep=self.sleeps.append, opener=opener, **kw)
        finally:
            self.log = err.getvalue().splitlines()

    def test_429_twice_then_success(self):
        opener = Opener([http_error(429), http_error(429)], b'[{"time": 1}]')
        self.assertEqual(self.fetch(opener), [{"time": 1}])
        self.assertEqual(opener.calls, 3)
        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(2.0 <= self.sleeps[0] <= 2.5 and 4.0 <= self.sleeps[1] <= 5.0, self.sleeps)
        self.assertEqual(len(self.log), 2)
        self.assertIn("symbol=BTC attempt=1/6 wait=", self.log[0])
        self.assertIn("fundingHistory", self.log[0])

    def test_429_forever_fails_after_the_attempt_limit(self):
        opener = Opener([http_error(429)] * 100)
        with self.assertRaisesRegex(live.FetchError, r"Hyperliquid fundingHistory for BTC failed after 6 attempts"):
            self.fetch(opener)
        self.assertEqual(opener.calls, 6)
        self.assertEqual(len(self.sleeps), 5)
        for i, wait in enumerate(self.sleeps):
            self.assertTrue(2.0 * 2 ** i <= wait <= min(60.0, 2.5 * 2 ** i), (i, wait))
        self.assertEqual(len(self.log), 5)

    def test_backoff_is_capped(self):
        opener = Opener([http_error(503)] * 100)
        with self.assertRaises(live.FetchError):
            self.fetch(opener, attempts=9)
        self.assertEqual(self.sleeps[-1], 60.0)

    def test_geo_block_and_other_4xx_fail_at_once(self):
        for code in (451, 403, 400, 404):
            opener = Opener([http_error(code)] * 10)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.fetch(opener)
            self.assertEqual(caught.exception.code, code)
            self.assertNotIsInstance(caught.exception, live.FetchError)
            self.assertEqual(opener.calls, 1)
        self.assertEqual(self.sleeps, [])

    def test_retry_after_honored_and_capped(self):
        opener = Opener([http_error(429, "7"), http_error(503, "900")])
        self.fetch(opener)
        self.assertEqual(self.sleeps, [7.0, 120.0])
        self.assertIn("wait=7.0s", self.log[0])

    def test_network_errors_and_timeouts_are_retried(self):
        opener = Opener([urllib.error.URLError("reset"), TimeoutError("timed out")])
        self.assertEqual(self.fetch(opener, url=live._q("/fapi/v1/fundingRate", symbol="ETHUSDT"), body=None), [])
        self.assertEqual(len(self.sleeps), 2)
        self.assertIn("Binance /fapi/v1/fundingRate symbol=ETHUSDT attempt=1/6", self.log[0])

    def test_hyperliquid_requests_are_spaced(self):
        with mock.patch.dict(os.environ, {"SWARM_HL_PAUSE": "0.25"}), mock.patch.object(live, "_last_hl", 0.0):
            self.fetch(Opener([]))
            self.fetch(Opener([]))
            self.fetch(Opener([]), url=live._q("/fapi/v1/klines", symbol="BTCUSDT"), body=None)
        self.assertEqual(len(self.sleeps), 1)
        self.assertTrue(0.2 < self.sleeps[0] <= 0.25, self.sleeps)

    def test_cli_exits_non_zero_with_a_clear_message(self):
        from cipher_swarm.cli import main
        failure = live.FetchError("Hyperliquid fundingHistory for BTC failed after 6 attempts: HTTP Error 429")
        err = io.StringIO()
        with mock.patch("cipher_swarm.cli._load_dotenv"), mock.patch.object(live, "export_snapshot", side_effect=failure), \
                contextlib.redirect_stderr(err):
            self.assertEqual(main(["snapshot", "--source", "hyperliquid", "--out", "fake.db"]), 1)
        self.assertIn("snapshot failed: Hyperliquid fundingHistory for BTC failed after 6 attempts", err.getvalue())


if __name__ == "__main__":
    unittest.main()
