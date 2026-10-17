import json
import os
import tempfile
import unittest

from cipher_swarm import ledger as L
from cipher_swarm.rules import TOPICS
from cipher_swarm.runtime import get_forecasts, submit_run
from cipher_swarm.scoreboard import Scoreboard, record_agent_claims
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.store import Store
from cipher_swarm.supervisor import run_swarm

AS_OF = 1_800_000_000.0


class ForecastE2E(unittest.TestCase):
    def test_swarm_forecasts_are_pre_registered_then_scored(self):
        with tempfile.TemporaryDirectory() as d:
            sp, db, lp = (os.path.join(d, x) for x in ("s.db", "r.db", "l.db"))
            build_snapshot(sp, DEFAULT_UNIVERSE, hours=1440 + 168, as_of=AS_OF)
            cut = AS_OF - 168 * 3600
            syms = trading_symbols(DEFAULT_UNIVERSE)[:4]
            st = Store(db)
            submit_run(st, "f1", syms, TOPICS, ledger=True, forecast=True)
            env = {"SWARM_MOCK": json.dumps({"latency_s": 0.0, "hallucinate_p": 0.2, "seed": 3}), "SWARM_ROUTE": "all"}
            stats = run_swarm(db, "f1", 3, sp, env_extra=env, timeout_s=300, ledger_spec="local:" + lp, cutoff=cut)
            self.assertFalse(stats["timed_out"])
            doc = get_forecasts(st, "f1")
            self.assertEqual(len(doc["forecasts"]), 4 * 4)
            self.assertEqual(doc["as_of"], cut)
            # every forecast consulted the AI (route=all); invalid probabilities were retried, never recorded
            for f in doc["forecasts"]:
                self.assertEqual(len(f["members"]), 2)
                self.assertTrue(all(0 < m["p"] < 1 for m in f["members"]))
            res = L.verify_run(st, "f1", L.LocalLedger(lp, read_only=True))
            self.assertTrue(res["ok"])
            self.assertEqual(res["final"]["forecast_digest"], doc["digest"])
            b = Scoreboard(os.path.join(d, "scores.db"))
            b.record_run(doc, res["final"], require_commit=True)
            record_agent_claims(b, st, "f1")
            full = Snapshot(sp)
            self.assertEqual(b.resolve_all(full)["resolved"], 16)
            rep = b.report()
            self.assertEqual(rep["agents"]["mock"]["forecasts"], 16)
            self.assertGreater(rep["agents"]["mock"]["claims"], 0)  # verifier outcomes credited to the model
            full.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
