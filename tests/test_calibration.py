import os
import tempfile
import unittest

from cipher_swarm import calibration as C
from cipher_swarm.scoreboard import Scoreboard, causal_base_rates


class TestCalibration(unittest.TestCase):
    def test_causal_base_rates_wait_for_min_n_and_use_only_ended_horizons(self):
        rows = [(0, 1, 1), (0, 1, 0), (3600, 1, 1), (7200, 1, 0)]  # (t0, horizon_h, y)
        self.assertEqual(causal_base_rates(rows, 2), [None, None, 0.5, 2 / 3])
        self.assertEqual(causal_base_rates(rows, 5), [None] * 4)

    def test_bootstrap_interval_of_a_constant_is_that_constant_and_needs_enough_blocks(self):
        self.assertEqual(C.block_bootstrap_ci([0.2] * 10, 3, 200, 1), (0.2, 0.2))
        self.assertIsNone(C.block_bootstrap_ci([0.2] * 5, 3, 200, 1))
        xs = [0.1, -0.3, 0.2, 0.0, 0.4, -0.1, 0.3, 0.2]
        self.assertEqual(C.block_bootstrap_ci(xs, 2, 300, 5), C.block_bootstrap_ci(xs, 2, 300, 5))

    def test_buckets(self):
        pairs = [(0.01, 0), (0.03, 1), (0.1, 0), (0.3, 0), (0.9, 1)]
        got = {b["lo"]: (b["n"], b["freq"]) for b in C.buckets(pairs)}
        self.assertEqual(got, {0.0: (2, 0.5), 0.05: (1, 0.0), 0.2: (1, 0.0), 0.5: (1, 1.0)})

    def test_report_hand_computed(self):
        with tempfile.TemporaryDirectory() as dd:
            path = os.path.join(dd, "s.db")
            b = Scoreboard(path)
            # one forecast per cut-off, p=0.5, outcome known 1h later: cut-off i sees i earlier outcomes
            for i, y in enumerate([1, 0, 1, 0, 1, 0]):
                b.db.execute("INSERT INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, p_final, resolved, y)"
                             " VALUES (?,?,?,?,?,?,?,1,?)", (f"f{i}", "r", "BTCUSDT", "fund_hi", i * 3600, 1, 0.5, y))
            b.db.commit()
            b.close()
            r = C.report(path, min_n=2, block=1, boot=200)["qtypes"]["fund_hi"]
        # cut-offs 2..5: base rates 1/2, 2/3, 1/2, 3/5 against y 1, 0, 1, 0
        self.assertEqual((r["n"], r["cutoffs"], r["positives"]), (4, 4, 2))
        self.assertAlmostEqual(r["model_brier"], 0.25, places=4)
        self.assertAlmostEqual(r["causal_base_rate_brier"], (0.25 + 4 / 9 + 0.25 + 0.36) / 4, places=4)
        self.assertAlmostEqual(r["diff"], -0.0761, places=4)

    def test_report_says_so_when_there_is_not_enough_history(self):
        with tempfile.TemporaryDirectory() as dd:
            path = os.path.join(dd, "s.db")
            b = Scoreboard(path)
            b.db.execute("INSERT INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, p_final, resolved, y)"
                         " VALUES ('f','r','BTCUSDT','up_7d',0,1,0.5,1,1)")
            b.db.commit()
            b.close()
            self.assertEqual(C.report(path)["qtypes"]["up_7d"]["n"], 0)


if __name__ == "__main__":
    unittest.main()
