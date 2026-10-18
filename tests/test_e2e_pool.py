"""End to end: a two-model pool, stability scoring and ranked defense in one swarm run, then replay."""
import json
import os
import tempfile
import unittest

from cipher_swarm import ledger as L
from cipher_swarm.replay import replay_run
from cipher_swarm.rules import TOPICS
from cipher_swarm.runtime import get_defense, get_forecasts, get_stability, submit_run
from cipher_swarm.scoreboard import Scoreboard, record_agent_claims
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, build_snapshot, trading_symbols
from cipher_swarm.store import Store
from cipher_swarm.supervisor import run_swarm

SYMS = trading_symbols(DEFAULT_UNIVERSE)[:5]


class PoolE2E(unittest.TestCase):
    def test_pool_stability_and_ranked_defense(self):
        with tempfile.TemporaryDirectory() as d:
            sp, db, lp, sb = (os.path.join(d, x) for x in ("s.db", "r.db", "l.db", "scores.db"))
            build_snapshot(sp, DEFAULT_UNIVERSE, as_of=1_800_000_000.0)
            st = Store(db)
            submit_run(st, "p1", SYMS, TOPICS, ledger=True, forecast=True, stability=True)
            Scoreboard(sb).close()
            env = {"SWARM_MOCK": json.dumps({"latency_s": 0.0, "seed": 5}), "SWARM_MODELS": "mock:a,mock:b?h=0.3",
                   "SWARM_ROUTE": "all", "SWARM_SCOREBOARD": sb}
            stats = run_swarm(db, "p1", 4, sp, env_extra=env, timeout_s=400, ledger_spec="local:" + lp)
            self.assertFalse(stats["timed_out"])

            stab = get_stability(st, "p1")
            self.assertEqual(sorted(stab), sorted(SYMS))
            for cells in stab.values():
                for v in cells.values():
                    self.assertIn("margin", v)

            # who answered what
            used: dict = {}
            for e in st.events("p1", ["llm_call"]):
                used.setdefault(e["data"]["idem_key"], set()).add(e["data"]["agent"])
            self.assertEqual({a for s in used.values() for a in s}, {"mock:a", "mock:b"})
            challenges = [k for k in used if k.startswith("challenge:")]
            self.assertTrue(challenges)
            for k in challenges:
                cell = k.split(":", 1)[1]
                researchers = set().union(*(v for kk, v in used.items() if kk.startswith(f"research:{cell}:")))
                if len(researchers) == 1:  # a challenger must be a different model from the one it challenges
                    self.assertFalse(used[k] & researchers, k)

            df = get_defense(st, "p1")
            sel = [r["cell"] for r in df["selection"] if r["selected"]]
            self.assertEqual(sorted(sel), sorted(df["cells"]))
            prios = [r["priority"] for r in df["selection"]]
            self.assertEqual(prios, sorted(prios, reverse=True))

            fdoc = get_forecasts(st, "p1")
            self.assertTrue(all(len(f["members"]) == 4 for f in fdoc["forecasts"]))  # quant + base rate + both models
            self.assertTrue(all(f["members"][1]["agent"] == "base_rate" for f in fdoc["forecasts"]))

            res = L.verify_run(st, "p1", L.LocalLedger(lp, read_only=True))
            self.assertTrue(res["ok"], res["problems"])
            b = Scoreboard(sb)
            record_agent_claims(b, st, "p1")
            rep = b.reputation()
            b.close()
            self.assertTrue({"mock:a", "mock:b"} <= set(rep["agents"]))

            out = replay_run(db, "p1", sp, DEFAULT_UNIVERSE, d)
            self.assertTrue(out["match"], out)


if __name__ == "__main__":
    unittest.main()
