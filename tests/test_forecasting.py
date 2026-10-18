import copy
import json
import math
import os
import random
import statistics
import tempfile
import unittest

from cipher_swarm import forecasting as F
from cipher_swarm import quant as q
from cipher_swarm import walkforward as W
from cipher_swarm.scoreboard import Scoreboard
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols

AS_OF = 1_800_000_000.0
H = 3600
SYMS = trading_symbols(DEFAULT_UNIVERSE)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.dir.name, "s.db")
        build_snapshot(cls.path, DEFAULT_UNIVERSE, hours=1440 + 168, as_of=AS_OF)
        cls.full = Snapshot(cls.path)
        cls.cut = Snapshot(cls.path, cutoff=AS_OF - 168 * H)

    @classmethod
    def tearDownClass(cls):
        cls.full.close()
        cls.cut.close()
        cls.dir.cleanup()


class TestPointInTime(Base):
    def test_no_row_after_the_cutoff_is_visible(self):
        c = self.cut.cutoff
        for s in SYMS[:5]:
            self.assertLessEqual(self.cut.candles(s, 10**6)[-1][0], c - H)  # last bar closed by the cutoff
            self.assertLessEqual(self.cut.funding(s, 10**6)[-1][0], c)
            self.assertLessEqual(self.cut.oi(s, 10**6)[-1][0], c - H)
        self.assertNotEqual(self.cut.id, self.full.id)

    def test_resolution_window_cannot_look_ahead(self):
        with self.assertRaises(ValueError):
            self.cut.window("candles", "ts, c", SYMS[0], self.cut.cutoff, self.cut.cutoff + H)

    def test_cutoff_after_snapshot_rejected(self):
        with self.assertRaises(ValueError):
            Snapshot(self.path, cutoff=AS_OF + H)

    def test_forecast_is_independent_of_data_after_the_cutoff(self):
        """Delete everything after the cutoff from a copy: every forecast must come out identical."""
        import shutil
        import sqlite3
        other = os.path.join(self.dir.name, "truncated.db")
        shutil.copy(self.path, other)
        c = self.cut.cutoff
        con = sqlite3.connect(other)
        for table, lag in (("candles", H), ("premium", H), ("oi", H), ("taker", H), ("funding", 0), ("funding_hl", 0),
                           ("predicted_funding", 0)):
            con.execute(f"DELETE FROM {table} WHERE ts > ?", (c - lag,))
        con.commit()
        con.close()
        trunc = Snapshot(other, cutoff=c)
        try:
            for s in SYMS[:4]:
                for qt in F.QTYPES:
                    a, b = F.quant_forecast(self.cut, s, qt), F.quant_forecast(trunc, s, qt)
                    self.assertEqual(a["p_quant"], b["p_quant"], (s, qt))
                    self.assertEqual(a.get("interval"), b.get("interval"))
        finally:
            trunc.close()


class TestResolution(Base):
    def test_resolutions_match_hand_computation(self):
        s = SYMS[1]
        f = F.quant_forecast(self.cut, s, "up_7d")
        end = f["t0"] + 168 * H
        close_end = [r for r in self.full.candles(s, 10**6) if r[0] <= end - H][-1][4]
        self.assertEqual(F.resolve(self.full, f)["y"], int(close_end > f["params"]["close_t0"]))
        f = F.quant_forecast(self.cut, s, "liq_touch_7d")
        highs = [r[2] for r in self.full.candles(s, 10**6) if f["t0"] - H < r[0] <= end - H]
        self.assertEqual(F.resolve(self.full, f)["y"], int(max(highs) >= f["params"]["level"]))

    def test_not_yet_resolvable(self):
        f = F.quant_forecast(self.full, SYMS[0], "up_7d")  # t0 = end of data: horizon not passed
        self.assertIsNone(F.resolve(self.full, f))

    def test_probabilities_are_clipped_and_texts_filled(self):
        for qt in F.QTYPES:
            f = F.quant_forecast(self.cut, SYMS[2], qt)
            self.assertTrue(0.01 <= f["p_quant"] <= 0.99)
            self.assertNotIn("{", f["text"])


class TestMathsOfForecasts(unittest.TestCase):
    def test_ar1_average_forecast_is_calibrated(self):
        """Simulate many AR(1) paths: P(avg of next k >= thr) from ar1_mean_forecast should be calibrated."""
        rng = random.Random(1)
        b, sd, mu, k, thr = 0.8, 1.0, 0.0, 9, 0.5
        hits, ps = [], []
        for _ in range(3000):
            x = rng.gauss(0, sd / math.sqrt(1 - b * b))
            m, s = q.ar1_mean_forecast(x, mu, b, sd, k)
            p = 1 - q.norm_cdf((thr - m) / s)
            path, y = [], x
            for _ in range(k):
                y = mu + b * (y - mu) + rng.gauss(0, sd)
                path.append(y)
            ps.append(p)
            hits.append(int(statistics.fmean(path) >= thr))
        self.assertAlmostEqual(statistics.fmean(ps), statistics.fmean(hits), delta=0.02)
        hi = [h for p, h in zip(ps, hits) if p > 0.7]
        self.assertGreater(statistics.fmean(hi), 0.7 - 0.05)

    def test_aggregation(self):
        self.assertAlmostEqual(q.aggregate_logodds([0.7, 0.7]), 0.7)
        self.assertGreater(q.aggregate_logodds([0.7, 0.7], extremize=1.5), 0.7)
        self.assertAlmostEqual(q.aggregate_logodds([0.9, 0.1], [1, 1]), 0.5)
        self.assertGreater(q.aggregate_logodds([0.9, 0.1], [3, 1]), 0.5)

    def test_conformal_quantile(self):
        self.assertEqual(q.conformal_quantile(list(range(1, 10)), 0.2), 8)
        self.assertEqual(q.conformal_quantile([1.0], 0.2), float("inf"))


class TestScoreboard(Base):
    def doc(self):
        fs = []
        for s in SYMS[:3]:
            for qt in F.QTYPES:
                f = F.quant_forecast(self.cut, s, qt)
                f.update(members=[{"agent": "quant", "p": f["p_quant"]}, {"agent": "mock:x", "p": 0.9}],
                         weights=[1, 1], p_final=f["p_quant"], routed_to_ai=True)
                fs.append(f)
        d = {"run_id": "t", "forecasts": fs}
        import hashlib
        d["digest"] = hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()
        return d

    def test_refuses_uncommitted_or_mismatched_reports(self):
        with tempfile.TemporaryDirectory() as dd:
            b = Scoreboard(os.path.join(dd, "s.db"))
            d = self.doc()
            with self.assertRaises(ValueError):
                b.record_run(d, None, require_commit=True)
            with self.assertRaises(ValueError):
                b.record_run(d, {"forecast_digest": "00" * 32}, require_commit=True)
            self.assertEqual(b.record_run(d, {"forecast_digest": d["digest"]}, require_commit=True), len(d["forecasts"]))
            b.close()

    def test_resolve_scores_members_and_builds_track_records(self):
        with tempfile.TemporaryDirectory() as dd:
            b = Scoreboard(os.path.join(dd, "s.db"))
            d = self.doc()
            b.record_run(d)
            self.assertEqual(b.resolve_all(self.cut)["resolved"], 0)  # nothing has come due at the cutoff
            out = b.resolve_all(self.full)
            self.assertEqual(out["resolved"], len(d["forecasts"]))
            rep = b.report()
            self.assertEqual(rep["agents"]["quant"]["forecasts"], len(d["forecasts"]))
            self.assertEqual(rep["counts"], {"resolved": len(d["forecasts"])})
            # the overconfident 0.9 forecaster scores worse and gets less weight
            self.assertGreater(rep["agents"]["mock:x"]["brier"], rep["agents"]["quant"]["brier"])
            self.assertLess(b.weight("mock:x"), b.weight("quant"))
            self.assertEqual(b.resolve_all(self.full)["resolved"], 0)  # idempotent
            b.close()

    def test_rm_offset_widens_after_misses(self):
        with tempfile.TemporaryDirectory() as dd:
            b = Scoreboard(os.path.join(dd, "s.db"))
            for _ in range(20):
                b._rm_update("vol24", covered=0, nominal=0.8)
            self.assertGreater(b.rm_offset(), 0)
            b.close()


class TestWalkForward(unittest.TestCase):
    def test_calibration_and_routing_over_many_cutoffs(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "long.db")
            build_snapshot(p, DEFAULT_UNIVERSE, hours=24 * 110, as_of=AS_OF)
            b = Scoreboard(os.path.join(d, "wf.db"))
            pers = [{"name": "mock:biased", "bias": 0.15, "noise": 0.05}]
            out = W.run(p, b, SYMS[:8], personas=pers, step_h=72)
            rep = out["report"]
            self.assertGreater(out["forecasts"], 300)
            self.assertLess(out["asked_ai"], out["forecasts"])  # routing skipped confident questions
            cov = rep["coverage"]["vol24"]["coverage"]
            self.assertGreater(cov, 0.65)
            self.assertLess(cov, 0.93)
            # funding persistence is real in the generator: the baseline beats climatology
            fh = rep["by_qtype"]["fund_hi"]
            self.assertLess(fh["brier"], fh["climatology_brier"])
            self.assertLess(b.weight("mock:biased"), b.weight("quant"))
            b.close()

    def test_route_none_never_asks(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "long.db")
            build_snapshot(p, DEFAULT_UNIVERSE, hours=24 * 75, as_of=AS_OF)
            b = Scoreboard(os.path.join(d, "wf.db"))
            out = W.run(p, b, SYMS[:3], personas=[{"name": "m", "bias": 0, "noise": 0.1}], route="none", step_h=96)
            self.assertEqual(out["asked_ai"], 0)
            b.close()

    def test_causal_climatology_uses_only_outcomes_known_at_t0(self):
        with tempfile.TemporaryDirectory() as dd:
            b = Scoreboard(os.path.join(dd, "s.db"))
            # (t0, y), horizon 1h: A and B end at 3600, C at 7200, D at 10800
            for i, (t0, y) in enumerate([(0, 1), (0, 0), (3600, 1), (7200, 0)]):
                b.db.execute("INSERT INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, p_final, resolved, y)"
                             " VALUES (?,?,?,?,?,?,?,1,?)", (f"f{i}", "r", "BTCUSDT", "fund_hi", t0, 1, 0.5, y))
            # min_n=2: A, B have no history and are skipped. C sees {A, B}: base 1/2, loss 0.25.
            # D sees {A, B, C}: base 2/3, loss 4/9. Mean 0.3472.
            self.assertAlmostEqual(b._causal_climatology("fund_hi", min_n=2), 0.3472, places=4)
            self.assertIsNone(b._causal_climatology("fund_hi", min_n=10))
            b.close()


if __name__ == "__main__":
    unittest.main()
