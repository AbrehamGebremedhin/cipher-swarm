import json
import os
import tempfile
import unittest

from cipher_swarm import walkforward as W
from cipher_swarm.scoreboard import Scoreboard
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, build_snapshot, trading_symbols

H = 3600


def add(board, fid, qtype, t0, horizon_h, y, resolved=1):
    board.db.execute("INSERT INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, p_final, resolved, y)"
                     " VALUES (?,?,?,?,?,?,0.5,?,?)", (fid, "r", "BTCUSDT", qtype, t0, horizon_h, resolved, y))


class TestBaseRateMember(unittest.TestCase):
    def test_laplace_rate_over_outcomes_known_at_t0_hand_computed(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as dd:
            b = Scoreboard(os.path.join(dd, "s.db"))
            add(b, "A", "fund_hi", 0, 1, 1)         # outcome known at 3600
            add(b, "B", "fund_hi", 0, 1, 1)         # known at 3600
            add(b, "D", "fund_hi", 100, 1, 1)       # known at 3700
            add(b, "C", "fund_hi", 3600, 24, 0)     # known at 90000
            add(b, "O", "up_7d", 0, 1, 0)           # another question type: never counted
            add(b, "U", "fund_hi", 0, 1, 1, resolved=0)  # not resolved: never counted
            cases = [
                (0, 0.5),            # nothing known: (0 + 1) / (0 + 2)
                (3599, 0.5),         # an outcome that ends one second later is not known yet
                (3600, 3 / 4),       # A and B end exactly at t0: known. (2 + 1) / (2 + 2)
                (3699, 3 / 4),       # D ends at 3700: not known
                (3700, 4 / 5),       # (3 + 1) / (3 + 2)
                (90000, 4 / 6),      # C is known: (3 + 1) / (4 + 2)
            ]
            for t0, expected in cases:
                self.assertAlmostEqual(b.base_rate("fund_hi", t0), expected, places=12, msg=t0)
            self.assertAlmostEqual(b.base_rate("up_7d", 3600), 1 / 3)       # one negative: (0 + 1) / (1 + 2)
            self.assertEqual(b.base_rate("liq_touch_7d", 10**9), 0.5)       # no history at all
            b.close()

    def test_weights_are_per_agent_and_question_type(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as dd:
            b = Scoreboard(os.path.join(dd, "s.db"))
            self.assertEqual(b.weight("x", "fund_hi"), 1.0)  # a new agent starts at 1 on every question type
            b.add_stat("x", "brier:fund_hi", 50.0, n=100)    # bad on one kind of question (mean Brier 0.5)...
            b.add_stat("x", "brier:up_7d", 1.0, n=100)       # ...good on another (mean 0.01)
            b.add_stat("x", "brier", 51.0, n=200)
            self.assertLess(b.weight("x", "fund_hi"), 1.0)
            self.assertGreater(b.weight("x", "up_7d"), 1.0)
            self.assertEqual(b.weight("x"), b.weight("x"))   # the global weight still works for reputation()
            self.assertNotEqual(b.weight("x", "fund_hi"), b.weight("x"))
            b.close()


class TestWalkForwardHasNoLeak(unittest.TestCase):
    def test_every_base_rate_member_uses_only_outcomes_that_had_ended(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as dd:
            snap = os.path.join(dd, "s.db")
            build_snapshot(snap, DEFAULT_UNIVERSE, hours=2400, as_of=1_800_000_000.0)
            b = Scoreboard(os.path.join(dd, "scores.db"))
            stats = W.run(snap, b, trading_symbols(DEFAULT_UNIVERSE)[:4], start_day=60, step_h=72, personas=[])
            self.assertGreater(stats["cutoffs"], 5)
            rows = b.db.execute("SELECT qtype, t0, horizon_h, y, members FROM forecasts").fetchall()
            known = [(qt, t0 + h * 3600, y) for qt, t0, h, y, _ in rows if y is not None]
            leaked_cells, with_history = 0, 0
            for qt, t0, _, _, members in rows:
                member = next(m for m in json.loads(members) if m["agent"] == "base_rate")
                ended = [y for q2, end, y in known if q2 == qt and end <= t0]  # brute force, no shared code
                with_history += bool(ended)
                if abs(member["p"] - (sum(ended) + 1) / (len(ended) + 2)) > 1e-6:
                    leaked_cells += 1
            self.assertEqual(leaked_cells, 0)
            self.assertGreater(with_history, len(rows) // 2)  # the check is not vacuous
            b.close()


if __name__ == "__main__":
    unittest.main()
