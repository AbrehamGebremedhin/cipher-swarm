import os
import sqlite3
import tempfile
import threading
import unittest

from cipher_swarm.agent import run_agent
from cipher_swarm.guards import (BudgetExceeded, Cancelled, Killed, LoopDetected, LoopGuard, TaskBudget)
from cipher_swarm.llm import GuardedLLM, LLMResponse, MockLLM, ToolCall
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.store import Store
from cipher_swarm.tools import ToolBox, ToolError

TRADING = trading_symbols(DEFAULT_UNIVERSE)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.snap_path = os.path.join(self.dir.name, "snap.db")
        build_snapshot(self.snap_path, DEFAULT_UNIVERSE, as_of=1_800_000_000)
        self.snap = Snapshot(self.snap_path)
        self.store = Store(os.path.join(self.dir.name, "s.db"))
        self.store.create_run("r", token_cap=10_000, call_cap=50)
        self.store.submit("r", "research:x:a1", "research", {"symbol": "BTCUSDT", "topic": "funding", "stage": 1})

    def tearDown(self):
        self.snap.close()
        self.store.close()
        self.dir.cleanup()

    def guarded(self, llm, budget=None, cancel=None):
        claim = self.store.claim("w1", run_id="r", lease_s=60)
        return GuardedLLM(llm, self.store, claim, "w1", budget or TaskBudget(), cancel or threading.Event()), claim


class ScriptedLLM:
    """Always asks for the same tool call, forever."""

    def complete(self, messages, tools, meta):
        return LLMResponse(None, [ToolCall("c", "funding_stats", {"symbol": "BTCUSDT"})], tokens=100)


class TestToolBox(Base):
    def box(self, allowed=("funding_stats",)):
        return ToolBox(self.snap, TRADING, set(allowed))

    def test_unlisted_tool_refused(self):
        with self.assertRaises(ToolError):
            self.box().call("trend_stats", {"symbol": "BTCUSDT"})

    def test_training_only_symbol_refused(self):
        """Cipher-1 failure mode: training/trading symbol mismatch."""
        with self.assertRaises(ToolError):
            self.box().call("funding_stats", {"symbol": "AXSUSDT"})

    def test_extra_args_refused(self):
        with self.assertRaises(ToolError):
            self.box().call("funding_stats", {"symbol": "BTCUSDT", "periods": 9999})

    def test_unknown_tool_name_at_construction(self):
        with self.assertRaises(ValueError):
            ToolBox(self.snap, TRADING, {"place_order"})

    def test_snapshot_is_read_only(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.snap._db.execute("INSERT INTO meta VALUES ('x','y')")

    def test_results_are_deterministic_and_cite_a_source(self):
        a, b = self.box().call("funding_stats", {"symbol": "ETHUSDT"}), self.box().call("funding_stats", {"symbol": "ETHUSDT"})
        self.assertEqual(a, b)
        self.assertTrue(a["source_id"].endswith(self.snap.id))


class TestLoopGuard(unittest.TestCase):
    def test_third_identical_call_raises(self):
        g = LoopGuard(max_repeat=2)
        g.check("t", {"a": 1})
        g.check("t", {"a": 1})
        with self.assertRaises(LoopDetected):
            g.check("t", {"a": 1})

    def test_different_args_are_fine_until_total_cap(self):
        g = LoopGuard(max_total=3)
        for i in range(3):
            g.check("t", {"a": i})
        with self.assertRaises(LoopDetected):
            g.check("t", {"a": 99})


class TestGuardedLLM(Base):
    def test_agent_loop_is_stopped_by_loop_guard(self):
        g, _ = self.guarded(ScriptedLLM())
        with self.assertRaises(LoopDetected):
            run_agent(g, self.box(), "sys", "{}", max_steps=20)

    def box(self):
        return ToolBox(self.snap, TRADING, {"funding_stats"})

    def test_call_budget(self):
        g, _ = self.guarded(ScriptedLLM(), budget=TaskBudget(max_calls=2))
        g.complete([], [])
        g.complete([], [])
        with self.assertRaises(BudgetExceeded):
            g.complete([], [])

    def test_task_token_budget(self):
        g, _ = self.guarded(ScriptedLLM(), budget=TaskBudget(max_tokens=150))
        g.complete([], [])
        with self.assertRaises(BudgetExceeded):
            g.complete([], [])

    def test_run_budget_kills_everything(self):
        self.store.submit("r", "other", "research", {})
        g, claim = self.guarded(ScriptedLLM(), budget=TaskBudget(max_calls=1000, max_tokens=10**9))
        with self.assertRaises(Killed):
            for _ in range(200):  # 100 tokens each vs 10_000 run cap
                g.complete([], [])
        self.assertTrue(self.store.is_killed("r"))
        self.assertEqual(self.store.run_state("r")["kill_reason"], "budget")
        self.assertIsNone(self.store.claim("w2", run_id="r"))

    def test_operator_kill_stops_agent_at_next_call(self):
        g, _ = self.guarded(ScriptedLLM())
        g.complete([], [])
        self.store.kill("r", "operator")
        with self.assertRaises(Killed):
            g.complete([], [])

    def test_lease_loss_cancels(self):
        cancel = threading.Event()
        g, _ = self.guarded(ScriptedLLM(), cancel=cancel)
        cancel.set()
        with self.assertRaises(Cancelled):
            g.complete([], [])

    def test_every_call_is_traced(self):
        g, claim = self.guarded(ScriptedLLM())
        g.complete([], [])
        ev = self.store.events("r", ["llm_call"])
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["data"]["idem_key"], claim.idem_key)
        self.assertEqual(ev[0]["data"]["response"]["tool_calls"][0]["name"], "funding_stats")


class TestMockFaults(Base):
    def run_mock(self, **faults):
        llm = MockLLM(seed=1, **faults)
        box = ToolBox(self.snap, TRADING, {"funding_stats"})
        g, _ = self.guarded(llm)
        return run_agent(g, box, "sys", '{"symbol":"BTCUSDT","topic":"funding","snapshot_id":"x"}')

    def test_faults_are_reproducible(self):
        a = self.run_mock(hallucinate_p=1.0)
        self.setUp()  # fresh store/claim, same seed
        b = self.run_mock(hallucinate_p=1.0)
        self.assertEqual(a, b)

    def test_malformed_output_is_not_json(self):
        out = self.run_mock(malformed_p=1.0)
        with self.assertRaises(ValueError):
            __import__("json").loads(out)


if __name__ == "__main__":
    unittest.main()
