import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from tools import venue_gap


HOUR = 3_600_000


class TestVenueGap(unittest.TestCase):
    def test_paging_caps_deduplication_and_cutoff(self):
        for venue, cap, key in (("hyperliquid", 500, "time"), ("binance", 1000, "fundingTime")):
            with self.subTest(venue=venue):
                calls = []
                cutoff = (cap + 2) * HOUR

                def fetch(url, body):
                    params = body if body else {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
                    calls.append(params)
                    if venue == "hyperliquid":
                        self.assertEqual(params["type"], "fundingHistory")
                        self.assertEqual(params["coin"], "BTC")
                    else:
                        self.assertEqual(urlparse(url).path, "/fapi/v1/fundingRate")
                        self.assertEqual(params["symbol"], "BTCUSDT")
                        self.assertEqual(params["limit"], "1000")
                    self.assertEqual(int(params["endTime"]), cutoff - 1)
                    if len(calls) == 1:
                        return [{key: i * HOUR, "fundingRate": "0.00001"} for i in reversed(range(cap))]
                    self.assertEqual(int(params["startTime"]), (cap - 1) * HOUR + 1)
                    return [{key: cap * HOUR, "fundingRate": "0.00002"},
                            {key: (cap - 1) * HOUR, "fundingRate": "0.00003"},
                            {key: cutoff, "fundingRate": "99"},
                            {key: cutoff + HOUR, "fundingRate": "99"},
                            {key: -HOUR, "fundingRate": "99"}]

                rows = venue_gap.funding_history("BTCUSDT", venue, 0, cutoff, fetch)
                self.assertEqual(len(calls), 2)
                self.assertEqual(len(rows), cap + 1)
                self.assertEqual(rows[0], (0, 0.00001))
                self.assertEqual(rows[-2:], [((cap - 1) * 3600, 0.00003), (cap * 3600, 0.00002)])

    def test_stalled_full_page_is_rejected(self):
        page = [{"time": i * HOUR, "fundingRate": "0.00001"} for i in range(500)]
        with self.assertRaisesRegex(ValueError, "advance"):
            venue_gap.funding_history("BTCUSDT", "hyperliquid", 0, 1000 * HOUR, lambda *_: page)

    def test_existing_hyperliquid_coin_override_is_used(self):
        def fetch(url, body):
            self.assertEqual(body["coin"], "XBT")
            return []

        with patch.dict(venue_gap.HL_COIN_OVERRIDES, {"BTCUSDT": "XBT"}):
            self.assertEqual(venue_gap.funding_history("BTCUSDT", "hyperliquid", 0, HOUR, fetch), [])

    def test_response_shape_change_is_rejected(self):
        for venue in ("hyperliquid", "binance"):
            with self.subTest(venue=venue), self.assertRaisesRegex(ValueError, "expected a list"):
                venue_gap.funding_history("BTCUSDT", venue, 0, HOUR, lambda *_: {})

    def test_hourly_and_eight_hour_funding_compare_on_daily_apr(self):
        hl = [(i * 3600, [0.00001, 0.00002, 0.00003][i // 24]) for i in range(72)]
        bn = [(i * 8 * 3600, [0.00008, 0.00024, 0.00016][i // 3]) for i in range(9)]
        result = venue_gap.compare("BTCUSDT", hl, bn)
        self.assertAlmostEqual(result["hyperliquid_apr_pct"], 17.52)
        self.assertAlmostEqual(result["binance_apr_pct"], 17.52)
        self.assertAlmostEqual(result["daily_correlation"], 0.5)
        self.assertAlmostEqual(result["mean_abs_apr_points"], 5.84)
        self.assertEqual(result["matched_days"], 3)
        self.assertEqual(result["hyperliquid_rows"], 72)
        self.assertEqual(result["binance_rows"], 9)

    def test_four_hour_binance_interval_is_inferred(self):
        rows = [(i * 4 * 3600, 0.00004) for i in range(18)]
        self.assertAlmostEqual(venue_gap.compare("BTCUSDT", [], rows)["binance_apr_pct"], 8.76)

    def test_missing_or_constant_history_has_no_correlation(self):
        for bn in ([], [(0, 0.00008), (28800, 0.00008)], [(i * 8 * 3600, 0.00008) for i in range(9)]):
            with self.subTest(rows=len(bn)):
                result = venue_gap.compare("BTCUSDT", [(i * 3600, 0.00001) for i in range(72)], bn)
                self.assertAlmostEqual(result["hyperliquid_apr_pct"], 8.76)
                self.assertIsNone(result["daily_correlation"])
                if len(bn) < 3:
                    self.assertIsNone(result["binance_apr_pct"])
                    self.assertIsNone(result["mean_abs_apr_points"])

    def test_nonoverlapping_days_do_not_produce_a_gap(self):
        hl = [(i * 3600, 0.00001) for i in range(24)]
        bn = [((i * 8 + 48) * 3600, 0.00008) for i in range(3)]
        result = venue_gap.compare("BTCUSDT", hl, bn)
        self.assertEqual(result["matched_days"], 0)
        self.assertIsNone(result["mean_abs_apr_points"])
        self.assertIsNone(result["daily_correlation"])

    def test_main_prints_table_and_writes_thirty_day_json(self):
        requests = []
        cutoff = 800 * HOUR

        def fetch(url, body):
            params = body if body else {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
            requests.append(params)
            self.assertEqual(int(params["startTime"]), 80 * HOUR)
            self.assertEqual(int(params["endTime"]), cutoff - 1)
            key = "time" if body else "fundingTime"
            return [{key: (80 + i * 8) * HOUR, "fundingRate": "0.00001"} for i in range(3)]

        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            try:
                os.chdir(directory)
                output = io.StringIO()
                with patch.object(venue_gap, "load_universe", return_value={"trading": {"tier1": ["BTCUSDT"]}}), contextlib.redirect_stdout(output):
                    venue_gap.main(fetch=fetch, now_ms=cutoff)
                report = json.loads(Path("runs/venue_gap.json").read_text())
            finally:
                os.chdir(previous)
        self.assertEqual(len(requests), 2)
        self.assertEqual(report["start_ms"], 80 * HOUR)
        self.assertEqual(report["end_ms"], cutoff)
        self.assertEqual(report["symbols"][0]["symbol"], "BTCUSDT")
        for label in ("Hyperliquid", "Binance", "APR", "BTCUSDT"):
            self.assertIn(label, output.getvalue())
