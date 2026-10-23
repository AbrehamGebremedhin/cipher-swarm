"""The step daily.sh runs once scores.db exists: `resolve` against a newer snapshot. No network."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from cipher_swarm import forecasting as F
from cipher_swarm.cli import main
from cipher_swarm.scoreboard import Scoreboard, report_digest
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols

H = 3600
T0 = 1_800_000_000.0
SYMS = trading_symbols(DEFAULT_UNIVERSE)[:3]
HORIZON = {qt: F.QTYPES[qt]["horizon_h"] for qt in F.QTYPES}


def resolve_cli(scores: str, snapshot: str) -> dict:
    out = io.StringIO()
    with mock.patch.dict(os.environ), contextlib.redirect_stdout(out):  # main() loads ./.env: keep it out of other tests
        main(["resolve", "--scores", scores, "--snapshot", snapshot])
    return json.loads(out.getvalue())


class TestResolvePath(unittest.TestCase):
    def test_resolve_scores_matured_forecasts_in_stages_and_only_once(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as dd:
            p = {k: os.path.join(dd, f"{k}.db") for k in ("a", "b", "c")}
            build_snapshot(p["a"], DEFAULT_UNIVERSE, hours=1440, as_of=T0)               # forecasts are made here
            build_snapshot(p["b"], DEFAULT_UNIVERSE, hours=1440, as_of=T0 + 100 * H)     # 24h and 72h have passed, 168h not
            build_snapshot(p["c"], DEFAULT_UNIVERSE, hours=1440, as_of=T0 + 200 * H)     # everything has passed
            snap = Snapshot(p["a"])
            recs = [F.quant_forecast(snap, s, qt) for s in SYMS for qt in F.QTYPES]
            snap.close()
            for r in recs:
                r["members"] = [{"agent": "quant", "p": r["p_quant"]}]
                r["p_final"] = r["p_quant"]
            n_short = sum(1 for r in recs if r["horizon_h"] <= 100)
            board = Scoreboard(os.path.join(dd, "scores.db"))
            doc = {"run_id": "daily-x", "forecasts": recs}
            doc["digest"] = report_digest(doc)
            self.assertEqual(board.record_run(doc), len(recs))
            board.close()
            scores = os.path.join(dd, "scores.db")

            self.assertEqual(resolve_cli(scores, p["a"]), {"resolved": 0, "unresolvable": 0})  # nothing due at t0
            self.assertEqual(resolve_cli(scores, p["b"])["resolved"], n_short)
            board = Scoreboard(scores)
            rows = board.db.execute("SELECT qtype, resolved, y, brier, p_final, outcome, resolved_at FROM forecasts").fetchall()
            for qt, resolved, y, brier, pf, outcome, at in rows:
                if HORIZON[qt] <= 100:
                    self.assertEqual(resolved, 1, qt)
                    self.assertIn(y, (0, 1))
                    self.assertAlmostEqual(brier, (pf - y) ** 2, places=9)
                    self.assertIn("realized", json.loads(outcome))
                    self.assertIsNotNone(at)
                else:
                    self.assertEqual((resolved, y, brier), (0, None, None), qt)  # not due yet: untouched
            n, total = board.stat("quant", "brier")
            self.assertEqual(n, n_short)
            self.assertAlmostEqual(total, sum(r[3] for r in rows if r[1] == 1), places=9)
            self.assertEqual(board.stat("quant", "brier:fund_hi")[0], len(SYMS))
            board.close()

            self.assertEqual(resolve_cli(scores, p["b"])["resolved"], 0)                   # a rerun does not double count
            self.assertEqual(resolve_cli(scores, p["c"])["resolved"], len(recs) - n_short)  # the long horizons, later
            board = Scoreboard(scores)
            self.assertEqual(board.stat("quant", "brier")[0], len(recs))
            self.assertEqual(board.db.execute("SELECT COUNT(*) FROM forecasts WHERE resolved=0").fetchone()[0], 0)
            board.close()


if __name__ == "__main__":
    unittest.main()
