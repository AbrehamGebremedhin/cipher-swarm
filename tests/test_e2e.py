import json
import os
import tempfile
import threading
import time
import unittest

from cipher_swarm.brief import accept_brief
from cipher_swarm.replay import replay_run
from cipher_swarm.roles import reference_brief
from cipher_swarm.runtime import get_brief, get_refuted, submit_run
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.store import Store
from cipher_swarm.supervisor import run_swarm

TOPICS = ["funding", "trend", "vol"]
SYMS = trading_symbols(DEFAULT_UNIVERSE)[:5]


class E2E(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.snap_path = os.path.join(self.dir.name, "snap.db")
        build_snapshot(self.snap_path, DEFAULT_UNIVERSE)
        self.snap = Snapshot(self.snap_path)
        self.ref = reference_brief(self.snap, DEFAULT_UNIVERSE, SYMS, TOPICS)

    def tearDown(self):
        self.snap.close()
        self.dir.cleanup()

    def go(self, name, workers=3, mock=None, symbols=SYMS, env=None, **kw):
        db = os.path.join(self.dir.name, f"{name}.db")
        store = Store(db)
        submit_run(store, name, symbols, TOPICS, **kw.pop("run_kw", {}))
        e = {"SWARM_MOCK": json.dumps({"latency_s": 0.02, **(mock or {})}), **(env or {})}
        stats = run_swarm(db, name, workers, self.snap_path, env_extra=e, lease_s=kw.pop("lease_s", 1.5),
                          timeout_s=120, **kw)
        return db, store, stats

    def completions(self, store, rid):
        from collections import Counter
        return Counter(e["task_id"] for e in store.events(rid, ["completed"]))

    def test_clean_run_matches_reference_and_passes_gate(self):
        _, store, stats = self.go("clean")
        brief = get_brief(store, "clean")
        self.assertEqual(brief["digest"], self.ref["digest"])
        accept_brief(brief, DEFAULT_UNIVERSE, now=self.snap.as_of + 60)
        self.assertEqual(store.run_state("clean")["counts"], {"done": len(store.tasks("clean"))})
        self.assertFalse(stats["timed_out"])

    def test_workers_hard_killed_mid_task_run_still_completes_exactly_once(self):
        """Real os._exit(137) on the second model call of ~half the tasks' first attempts."""
        _, store, stats = self.go("crash", env={"SWARM_CRASH_P": "0.5"})
        brief = get_brief(store, "crash")
        self.assertIsNotNone(brief)
        self.assertEqual(brief["digest"], self.ref["digest"])  # retries recover everything
        ev = {e["kind"] for e in store.events("crash")}
        self.assertIn("lease_expired", ev)  # crashes really happened and were recovered by lease expiry
        self.assertGreater(stats["restarts"], 0)
        self.assertTrue(all(n == 1 for n in self.completions(store, "crash").values()))  # no duplicate completion

    def test_hallucinations_never_reach_the_brief(self):
        _, store, _ = self.go("halluc", mock={"hallucinate_p": 0.5, "seed": 5})
        brief = get_brief(store, "halluc")
        ref_cells = {(s, t): c for s, ts in self.ref["symbols"].items() for t, c in ts.items()}
        for s, ts in brief["symbols"].items():
            for t, cell in ts.items():
                self.assertEqual(cell, ref_cells[(s, t)])  # every cell present is exactly the truth
        self.assertTrue(brief["degraded"] or brief["digest"] == self.ref["digest"])
        accept_brief(brief, DEFAULT_UNIVERSE, now=self.snap.as_of + 60)

    def test_escalation_recovers_refuted_cells(self):
        _, store, _ = self.go("esc", mock={"hallucinate_p": 0.4, "seed": 11})
        brief = get_brief(store, "esc")
        state = store.run_state("esc")
        self.assertGreater(state["calls_used"], len(SYMS) * 3 * 2)  # stage-2 researchers actually ran
        # with 40% faults per attempt, two stages recover most cells: well above the single-stage ~60%
        self.assertGreaterEqual(brief["coverage"]["verified_cells"], int(0.7 * brief["coverage"]["expected_cells"]))

    def test_malformed_and_looping_models_are_retried(self):
        _, store, _ = self.go("bad", mock={"malformed_p": 0.3, "loop_p": 0.2, "seed": 2})
        kinds = [e["data"].get("error", "") for e in store.events("bad", ["failed_retry", "dead"])]
        self.assertTrue(any("malformed" in k for k in kinds) or any("loop" in k for k in kinds))
        self.assertIsNotNone(get_brief(store, "bad"))

    def test_kill_switch_stops_a_live_run(self):
        db = os.path.join(self.dir.name, "kill.db")
        store = Store(db)
        submit_run(store, "kill", trading_symbols(DEFAULT_UNIVERSE), TOPICS)
        threading.Timer(1.0, lambda: store.kill("kill", "test")).start()
        t0 = time.time()
        stats = run_swarm(db, "kill", 3, self.snap_path, env_extra={"SWARM_MOCK": json.dumps({"latency_s": 0.2})},
                          timeout_s=60)
        self.assertLess(time.time() - t0, 20)
        self.assertTrue(store.is_killed("kill"))
        self.assertIsNone(get_brief(store, "kill"))
        self.assertFalse(stats["timed_out"])

    def test_run_token_budget_kills_run(self):
        _, store, _ = self.go("budget", run_kw={"token_cap": 2000})
        st = store.run_state("budget")
        self.assertTrue(st["killed"])
        self.assertEqual(st["kill_reason"], "budget")
        self.assertIsNone(get_brief(store, "budget"))

    def test_training_only_symbol_is_refused_at_plan_time(self):
        _, store, _ = self.go("mismatch", symbols=["AXSUSDT"], workers=1)
        plan = store.tasks("mismatch", "plan")[0]
        self.assertEqual(plan["status"], "dead")
        self.assertIn("not in trading universe", plan["error"])
        self.assertEqual(len(store.tasks("mismatch")), 1)  # nothing was spawned
        self.assertIsNone(get_brief(store, "mismatch"))

    def test_all_topics_with_missing_venue_data(self):
        """Nine topics, one symbol not listed on Hyperliquid: its xvenue cell is reported missing
        (degraded brief), its tool error is not retried, and every other cell is exact."""
        from cipher_swarm.rules import TOPICS as ALL
        syms = ["BTCUSDT", "ETHUSDT", DEFAULT_UNIVERSE["trading"]["tier4"][0]]
        db = os.path.join(self.dir.name, "all.db")
        store = Store(db)
        submit_run(store, "all", syms, ALL)
        run_swarm(db, "all", 3, self.snap_path, env_extra={"SWARM_MOCK": json.dumps({"latency_s": 0.01})},
                  lease_s=5, timeout_s=180)
        brief = get_brief(store, "all")
        ref = reference_brief(self.snap, DEFAULT_UNIVERSE, syms, list(ALL))
        self.assertEqual(brief["digest"], ref["digest"])
        self.assertTrue(brief["degraded"])
        self.assertEqual(brief["coverage"]["missing"], [f"{syms[2]}:xvenue"])
        dead = [t for t in store.tasks("all", "research") if t["status"] == "dead"]
        self.assertTrue(dead and all(t["attempts"] == 1 and "tool error" in t["error"] for t in dead))
        accept_brief(brief, DEFAULT_UNIVERSE, now=self.snap.as_of + 60)

    def test_replay_of_a_faulty_crashy_run_reproduces_the_brief(self):
        db, store, _ = self.go("rp", mock={"hallucinate_p": 0.3, "malformed_p": 0.2, "seed": 4},
                               env={"SWARM_CRASH_P": "0.3"})
        res = replay_run(db, "rp", self.snap_path, DEFAULT_UNIVERSE, self.dir.name)
        self.assertTrue(res["match"], res)
        self.assertTrue(res["research_results_equal"])
        self.assertGreater(res["recorded_calls"], 0)


if __name__ == "__main__":
    unittest.main()
