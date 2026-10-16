import os
import statistics
import tempfile
import unittest

from cipher_swarm import quant as q
from cipher_swarm.rules import COSTS, LABELERS, TOPIC_METRICS, TOPICS
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.tools import REGISTRY, ToolBox, ToolError, compute_cell

TRADING = trading_symbols(DEFAULT_UNIVERSE)
TIER4 = DEFAULT_UNIVERSE["trading"]["tier4"]


def snap_at(d, name, **kw):
    p = os.path.join(d, name)
    build_snapshot(p, DEFAULT_UNIVERSE, as_of=1_800_000_000, **kw)
    return Snapshot(p)


class TestNewTools(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.snap = snap_at(cls.dir.name, "a.db")

    @classmethod
    def tearDownClass(cls):
        cls.snap.close()
        cls.dir.cleanup()

    def cell(self, topic, sym="BTCUSDT"):
        return compute_cell(self.snap, TRADING, topic, sym)

    def test_every_topic_has_tool_metrics_and_labeler(self):
        for t in TOPICS:
            m = self.cell(t, "ETHUSDT")
            self.assertTrue(set(TOPIC_METRICS[t]) <= set(m), t)
            self.assertIn(LABELERS[t](m), __import__("cipher_swarm.rules", fromlist=["LABELS"]).LABELS[t])

    def test_tools_are_deterministic(self):
        for t in TOPICS:
            self.assertEqual(self.cell(t, "SOLUSDT"), self.cell(t, "SOLUSDT"), t)

    def test_carry_net_is_funding_minus_amortized_cost(self):
        m = self.cell("carry")
        cost = q.amortized_cost_apr_pct(COSTS["round_trip_bps"], COSTS["hold_days"])
        self.assertAlmostEqual(m["net_apr_pct"], m["funding_apr_pct"] - cost, places=5)
        if m["funding_apr_pct"] <= 0:
            self.assertEqual(m["breakeven_h"], q.CAP)

    def test_funding_maths_is_independent_of_the_symbols_interval(self):
        """Same economic carry published every 8h, 4h or 1h must give the same APR and break-even time."""
        out = {}
        with tempfile.TemporaryDirectory() as d:
            for iv in (8, 4, 1):
                sn = snap_at(d, f"iv{iv}.db", funding_intervals={"BTCUSDT": iv})
                try:
                    f = compute_cell(sn, TRADING, "funding", "BTCUSDT")
                    c = compute_cell(sn, TRADING, "carry", "BTCUSDT")
                    x = compute_cell(sn, TRADING, "xvenue", "BTCUSDT")
                    out[iv] = (f["interval_h"], f["annualized_pct"], c["funding_apr_pct"], c["breakeven_h"], x["binance_apr_pct"])
                finally:
                    sn.close()
        for iv in (4, 1):
            self.assertEqual(out[iv][0], float(iv))
            for k in range(1, 5):
                self.assertAlmostEqual(out[iv][k], out[8][k], places=3, msg=(iv, k))

    def test_xvenue_missing_listing_is_a_tool_error(self):
        with self.assertRaises(ToolError):
            self.cell("xvenue", TIER4[0])
        m = self.cell("xvenue", "BTCUSDT")
        self.assertAlmostEqual(m["spread_apr_pct"], m["hl_apr_pct"] - m["binance_apr_pct"], places=5)

    def test_liq_uses_the_more_pessimistic_volatility(self):
        for sym in TRADING[:6]:
            bars = [r[1:5] for r in self.snap.candles(sym, 169)]
            yz = q.yang_zhang_var(bars) ** 0.5
            cc = statistics.variance(q.log_returns([b[3] for b in bars])) ** 0.5
            self.assertAlmostEqual(self.cell("liq", sym)["sigma_hourly_pct"], max(yz, cc) * 100, places=5)

    def test_volfc_ratio_is_against_close_to_close(self):
        m = self.cell("volfc")
        self.assertAlmostEqual(m["forecast_ratio"], (m["garch_vol_pct"] + m["har_vol_pct"]) / 2 / m["cc_vol_pct"], places=4)

    def test_oi_misreporters_are_flagged_and_only_them(self):
        flagged = {s for s in TRADING if self.cell("oi_check", s)["violation_frac"] > 0}
        self.assertEqual(len(flagged), 2)
        with tempfile.TemporaryDirectory() as d:
            clean = snap_at(d, "clean.db", oi_misreporters=0)
            try:
                self.assertTrue(all(compute_cell(clean, TRADING, "oi_check", s)["violation_frac"] == 0 for s in TRADING))
            finally:
                clean.close()

    def test_toolbox_still_least_privilege(self):
        box = ToolBox(self.snap, TRADING, {"carry_stats"})
        with self.assertRaises(ToolError):
            box.call("liq_stats", {"symbol": "BTCUSDT"})
        self.assertEqual(set(REGISTRY) >= {"carry_stats", "xvenue_stats", "liq_stats", "volfc_stats",
                                           "regime_stats", "oi_check"}, True)


if __name__ == "__main__":
    unittest.main()
