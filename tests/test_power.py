"""Paired Brier SD and the minimum detectable difference: formula, n_eff, pairing and the causal base-rate cross-check.
Offline: hand-built scoreboards with known answers, and a small synthetic walk-forward."""
import gc
import json
import math
import os
import random
import statistics
import tempfile
import unittest

from cipher_swarm import power
from cipher_swarm.scoreboard import Scoreboard

DAY = 86400


class TestFormulas(unittest.TestCase):
    def test_mde_is_two_point_eight_sd_over_root_n_eff(self):
        self.assertAlmostEqual(power.mde(0.1, 25), 2.8 * 0.1 / 5)
        self.assertAlmostEqual(power.mde(0.04, 100), 0.0112)

    def test_n_eff_is_n_for_independent_days_and_smaller_for_positive_autocorrelation(self):
        self.assertEqual(power.n_eff([0.0], 30), 30.0)
        self.assertEqual(power.n_eff([], 30), 30.0)
        ne = power.n_eff([0.5, 0.25], 90)
        self.assertAlmostEqual(ne, 90 / (1 + 2 * ((1 - 1 / 90) * 0.5 + (1 - 2 / 90) * 0.25)))
        self.assertLess(ne, 90)
        self.assertEqual(power.n_eff([-0.6], 30), 30.0)  # negative autocorrelation: capped at n
        self.assertAlmostEqual(power.n_eff([0.999, 0.999, 0.999], 14), 14 / (1 + 2 * 0.999 * (13 + 12 + 11) / 14))
        self.assertEqual(power.n_eff([5.0, 5.0], 14), 1.0)  # an inflation that would push n_eff below 1: floored at 1

    def test_autocorr_of_a_known_ar1_series(self):
        rng, x, xs = random.Random(1), 0.0, []
        for _ in range(4000):
            x = 0.6 * x + rng.gauss(0, 1)
            xs.append(x)
        self.assertAlmostEqual(power.autocorr(xs, 1), 0.6, delta=0.05)
        self.assertAlmostEqual(power.autocorr(xs, 2), 0.36, delta=0.06)
        self.assertEqual(power.autocorr([1.0, 1.0, 1.0], 1), 0.0)  # constant series


def fake_forecast(qtype, day, sym, p, base, y, horizon_h=24, p_quant=None):
    t0 = float(day * DAY)
    rec = {"qid": f"{sym}:{qtype}", "symbol": sym, "qtype": qtype, "t0": t0, "horizon_h": horizon_h, "params": {},
           "p_final": p, "p_quant": p if p_quant is None else p_quant,
           "members": [{"agent": "quant", "p": p}, {"agent": "base_rate", "p": base}]}
    return rec, y


class TestPairing(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "s.db")

    def tearDown(self):
        gc.collect()
        self.dir.cleanup()

    def fill(self, items, unresolved=()):
        b = Scoreboard(self.path)
        for i, (rec, y) in enumerate(items):
            b.db.execute("INSERT INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, params, record, p_final, members, "
                         "resolved, y) VALUES (?,?,?,?,?,?,?,?,?,?,1,?)",
                         (f"r|{i}", "r", rec["symbol"], rec["qtype"], rec["t0"], rec["horizon_h"], "{}", json.dumps(rec),
                          rec["p_final"], json.dumps(rec["members"]), y))
        for j, (rec, y) in enumerate(unresolved):
            b.db.execute("INSERT INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, params, record, p_final, members, "
                         "resolved) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                         (f"u|{j}", "u", rec["symbol"], rec["qtype"], rec["t0"], rec["horizon_h"], "{}", json.dumps(rec),
                          rec["p_final"], json.dumps(rec["members"])))
        b.close()

    def test_d_is_forecaster_brier_minus_base_rate_brier_and_only_resolved_rows_count(self):
        items = [fake_forecast("vol_up_24h", 1, "A", 0.8, 0.5, 1), fake_forecast("vol_up_24h", 1, "B", 0.8, 0.5, 0),
                 fake_forecast("up_7d", 2, "A", 0.3, 0.5, 0, 168)]
        self.fill(items, unresolved=[fake_forecast("vol_up_24h", 3, "A", 0.9, 0.5, 0)])
        out = power.paired_differences(self.path)
        self.assertEqual({k: len(v) for k, v in out.items()}, {"vol_up_24h": 2, "up_7d": 1})
        d = {r[1]: r[3] for r in out["vol_up_24h"]}
        self.assertAlmostEqual(d["A"], (0.8 - 1) ** 2 - (0.5 - 1) ** 2)   # -0.21: better than the base rate
        self.assertAlmostEqual(d["B"], (0.8 - 0) ** 2 - (0.5 - 0) ** 2)   # +0.39: worse
        self.assertAlmostEqual(out["up_7d"][0][3], (0.3 - 0) ** 2 - (0.5 - 0) ** 2)

    def test_quant_and_ensemble_are_paired_separately(self):
        self.fill([fake_forecast("vol_up_24h", 1, "A", 0.8, 0.5, 1, p_quant=0.6)])
        row = power.paired_differences(self.path)["vol_up_24h"][0]
        self.assertAlmostEqual(row[3], 0.04 - 0.25)
        self.assertAlmostEqual(row[4], 0.16 - 0.25)

    def test_report_sd_matches_statistics_and_uses_daily_means_for_the_window_numbers(self):
        rng = random.Random(4)
        items = []
        for day in range(1, 61):
            for s in "ABCDEF":
                y = int(rng.random() < 0.4)
                items.append(fake_forecast("vol_up_24h", day, s, 0.55, 0.4, y))
        self.fill(items)
        rep = power.analyse(self.path, "synthetic test data")
        r = rep["by_qtype"]["vol_up_24h"]
        self.assertEqual(r["resolved_forecasts"], 360)
        d = [row[3] for row in power.paired_differences(self.path)["vol_up_24h"]]
        e = r["ensemble_vs_base_rate"]
        self.assertAlmostEqual(e["sd_d_per_forecast"], statistics.stdev(d), places=5)
        daily = [statistics.fmean(d[i:i + 6]) for i in range(0, 360, 6)]
        self.assertAlmostEqual(e["sd_d_daily_mean"], statistics.stdev(daily), places=5)
        self.assertEqual(e["days"], 60)
        for n in ("14", "30", "90"):
            w = e["windows"][n]
            self.assertAlmostEqual(w["mde"], 2.8 * e["sd_d_daily_mean"] / math.sqrt(w["n_eff"]), places=4)
            self.assertAlmostEqual(w["mde_relative_to_base_rate_brier"], w["mde"] / e["mean_base_rate_brier"], places=3)
            self.assertLessEqual(w["n_eff"], int(n))
        self.assertGreater(e["windows"]["14"]["mde"], e["windows"]["90"]["mde"])  # longer tests detect smaller effects
        self.assertGreater(e["windows"]["30"]["mde"], e["windows"]["30"]["naive_mde_if_coin_days_were_independent"])
        self.assertEqual(rep["data"], "synthetic test data")

    def test_overlapping_horizons_inflate_the_mde_through_autocorrelation(self):
        rng, level, items = random.Random(9), 0.0, []
        for day in range(1, 121):  # a day effect that persists, as overlapping 7-day outcomes would make it
            level = 0.8 * level + rng.gauss(0, 1)
            for s in "ABC":
                y = int(rng.random() < 1 / (1 + math.exp(-level)))
                items.append(fake_forecast("up_7d", day, s, 0.5, 0.5, y, 168, p_quant=0.9))
        self.fill(items)
        e = power.analyse(self.path, "x")["by_qtype"]["up_7d"]["quant_vs_base_rate"]
        self.assertEqual(e["lags_L"], 6)
        self.assertGreater(e["autocorr_daily_lags_1_to_L"][0], 0.3)
        self.assertLess(e["windows"]["90"]["n_eff"], 90)
        self.assertGreater(e["windows"]["90"]["mde"], e["windows"]["90"]["mde_if_days_were_independent"])

    def test_too_few_forecasts_are_reported_not_estimated(self):
        self.fill([fake_forecast("fund_hi", d, "A", 0.5, 0.5, 1) for d in range(1, 6)])
        self.assertIn("too few", power.analyse(self.path, "x")["by_qtype"]["fund_hi"]["note"])


class TestOnAWalkForward(unittest.TestCase):
    def test_the_recorded_base_rate_equals_the_recomputed_causal_one(self):
        from cipher_swarm import walkforward as W
        from cipher_swarm.snapshot import build_snapshot
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            snap = os.path.join(d, "s.db")
            uni = {"trading": {"t": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"]}}
            build_snapshot(snap, uni, hours=24 * 100, as_of=1_800_000_000)
            board = Scoreboard(os.path.join(d, "wf.db"))
            W.run(snap, board, ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"], start_day=35, step_h=24, personas=[])
            board.close()
            rep = power.analyse(os.path.join(d, "wf.db"), "small synthetic walk-forward")
            self.assertEqual(set(rep["by_qtype"]), {"fund_hi", "up_7d", "vol_up_24h", "liq_touch_7d"})
            for qt, r in rep["by_qtype"].items():
                self.assertGreater(r["resolved_forecasts"], 100, qt)
                self.assertLess(r["base_rate_recompute_max_abs_diff"], 2e-6, qt)  # recorded to 6 decimals
                for who in ("ensemble_vs_base_rate", "quant_vs_base_rate"):
                    self.assertGreater(r[who]["sd_d_daily_mean"], 0)


if __name__ == "__main__":
    unittest.main()
