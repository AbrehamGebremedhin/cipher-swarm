"""Batch 4: prompt evolution, the sceptic (deflated Sharpe, PBO), HCS-10 conversations, the lab."""
import json
import math
import os
import random
import shutil
import sqlite3
import statistics
import tempfile
import unittest

from cipher_swarm import evolve as E
from cipher_swarm import hcs10 as H
from cipher_swarm import ledger as L
from cipher_swarm import sceptic as SC
from cipher_swarm.llm import MOCK_CUES, MockLLM, parse_model
from cipher_swarm.roles import WORKER_ROLES
from cipher_swarm.rules import TOPICS
from cipher_swarm.runtime import get_hcs10, get_sceptic, submit_run
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.store import Store, result_hash
from cipher_swarm.supervisor import run_swarm

AS_OF = 1_800_000_000.0
SYMS = trading_symbols(DEFAULT_UNIVERSE)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.dir.name, "s.db")
        build_snapshot(cls.path, DEFAULT_UNIVERSE, hours=1440, as_of=AS_OF)
        cls.snap = Snapshot(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.snap.close()
        cls.dir.cleanup()


# ---------------------------------------------------------------- sceptic
class TestScepticMaths(unittest.TestCase):
    def test_expected_max_sharpe_matches_simulation(self):
        rng = random.Random(1)
        sims = [max(rng.gauss(0, 1) for _ in range(100)) for _ in range(2000)]
        self.assertAlmostEqual(SC.expected_max_sharpe(1.0, 100), statistics.fmean(sims), delta=0.06)
        self.assertEqual(SC.expected_max_sharpe(1.0, 1), 0.0)
        self.assertGreater(SC.expected_max_sharpe(1.0, 1000), SC.expected_max_sharpe(1.0, 10))

    def test_deflated_sharpe_properties(self):
        rng = random.Random(2)
        r = [0.001 + rng.gauss(0, 0.01) for _ in range(500)]
        sr = SC.sharpe(r)
        self.assertAlmostEqual(SC.deflated_sharpe(r, sr), 0.5, places=9)  # benchmark equal to the estimate
        self.assertGreater(SC.deflated_sharpe(r, 0.0), SC.deflated_sharpe(r, 0.1))

    def test_pbo_high_for_noise_low_for_a_real_edge(self):
        rng = random.Random(3)
        noise = {f"v{i}": [rng.gauss(0, 1) for _ in range(240)] for i in range(20)}
        self.assertGreater(SC.pbo_cscv(noise, 8)["pbo"], 0.3)
        edge = dict(noise)
        edge["v_real"] = [0.6 + rng.gauss(0, 1) for _ in range(240)]
        self.assertLess(SC.pbo_cscv(edge, 8)["pbo"], 0.05)


class TestScepticBacktest(Base):
    def test_selection_never_uses_funding_after_the_day_starts(self):
        """Change every funding rate after time T in a copy: each day's choice of coins, for days starting at or
        before T, must not move (and returns for days that ended before T must not either)."""
        vs = SC.variants()[:6]
        a = SC.backtest(self.snap, SYMS, vs)
        other = os.path.join(self.dir.name, "altered.db")
        shutil.copy(self.path, other)
        T = AS_OF - 10 * 86400
        con = sqlite3.connect(other)
        con.execute("UPDATE funding SET rate = rate * -5 + 0.001 WHERE ts > ?", (T,))
        con.commit()
        con.close()
        alt = Snapshot(other)
        try:
            b = SC.backtest(alt, SYMS, vs)
        finally:
            alt.close()
        prem = self.snap.premium(SYMS[0], a["days"] * 24 + 1)
        safe = sum(1 for d in range(a["days"]) if prem[(d + 1) * 24][0] <= T)
        self.assertGreater(safe, 10)
        for k in a["returns"]:
            self.assertEqual(a["returns"][k][:safe], b["returns"][k][:safe], k)
            self.assertNotEqual(a["returns"][k], b["returns"][k])
        started = [d for d, t in enumerate(a["day_start"]) if t <= T]
        self.assertEqual(started[-1], safe)  # T falls on a day boundary: the next day starts exactly at T
        for k in a["chosen"]:
            self.assertEqual([a["chosen"][k][d] for d in started], [b["chosen"][k][d] for d in started], k)
        self.assertTrue(any(a["chosen"][k] != b["chosen"][k] for k in a["chosen"]))  # the change does matter later

    def test_assess_report(self):
        rep = SC.assess(self.snap, SYMS)
        self.assertEqual(rep["trials"], 36)
        self.assertEqual(rep["pbo"]["splits"], 70)
        self.assertIn(rep["label"], ("robust", "doubtful", "overfit"))
        self.assertGreaterEqual(rep["best"]["sharpe_ann"], rep["default"]["sharpe_ann"])
        self.assertTrue(0 <= rep["default"]["dsr"] <= 1)


# ---------------------------------------------------------------- prompt evolution
class TestEvolve(Base):
    def setUp(self):
        self.train, self.val, self.test = E.split_cells(self.snap, DEFAULT_UNIVERSE, SYMS[:10], list(TOPICS), seed=0)

    def student(self, cue=True):
        return lambda: MockLLM(hallucinate_p=0.35, malformed_p=0.15, loop_p=0.08, seed=1, cue_sensitive=cue)

    def test_split_has_no_overlap_and_skips_cells_without_data(self):
        allc = self.train + self.val + self.test
        self.assertEqual(len(allc), len(set(allc)))
        self.assertTrue(self.train and self.val and self.test)

    def test_cues_reduce_matching_mistakes(self):
        llm = self.student()()
        base = [E.rollout(llm, [], self.snap, DEFAULT_UNIVERSE, s, t, f"k:{s}:{t}")["ok"] for s, t in self.val]
        cued = [E.rollout(llm, [c[1] for c in MOCK_CUES.values()], self.snap, DEFAULT_UNIVERSE, s, t, f"k:{s}:{t}")["ok"]
                for s, t in self.val]
        self.assertGreater(sum(cued), sum(base) + len(self.val) * 0.2)

    def test_evolution_improves_held_out_cells_and_rejects_distractors(self):
        out = E.evolve(self.snap, DEFAULT_UNIVERSE, self.student(), parse_model("mock:reflector"), self.train, self.val,
                       rounds=10, minibatch=8, seed=0, test=self.test)
        self.assertGreater(out["test"]["best"], out["test"]["base"] + 0.1)
        self.assertTrue(all(any(c[1] == x for c in MOCK_CUES.values()) for x in out["best"]["extra"]))
        self.assertTrue(any(h.get("result") == "rejected" for h in out["history"]))
        again = E.evolve(self.snap, DEFAULT_UNIVERSE, self.student(), parse_model("mock:reflector"), self.train, self.val,
                         rounds=10, minibatch=8, seed=0, test=self.test)
        self.assertEqual(out["best"], again["best"])  # deterministic

    def test_a_model_that_ignores_instructions_gets_none_accepted(self):
        """Control: with common random numbers, a cue-insensitive student is never strictly better with an
        extra instruction, so nothing is accepted. Accepted instructions are not luck."""
        out = E.evolve(self.snap, DEFAULT_UNIVERSE, self.student(cue=False), parse_model("mock:reflector"), self.train,
                       self.val, rounds=8, minibatch=8, seed=0)
        self.assertEqual(out["best"]["extra"], [])
        self.assertFalse(any(h.get("result") == "accepted" for h in out["history"]))

    def test_bad_reflector_output_is_ignored(self):
        class Junk:
            agent = "junk"

            def complete(self, messages, tools, meta):
                from cipher_swarm.llm import LLMResponse
                return LLMResponse("not json at all", [])
        out = E.evolve(self.snap, DEFAULT_UNIVERSE, self.student(), Junk(), self.train, self.val, rounds=3, minibatch=6)
        self.assertEqual(len(out["candidates"]), 1)
        self.assertTrue(all(h["result"] in ("no usable instruction", "parent perfect on minibatch") for h in out["history"]))


# ---------------------------------------------------------------- HCS-10
class TestHCS10Formats(unittest.TestCase):
    def test_memos_and_operations(self):
        self.assertEqual(H.registry_memo(60), "hcs-10:0:60:3")
        self.assertEqual(H.inbound_memo("0.0.42", 60), "hcs-10:0:60:0:0.0.42")
        self.assertEqual(H.outbound_memo(60), "hcs-10:0:60:1")
        self.assertEqual(H.connection_memo("0.0.7", 3, 60), "hcs-10:1:60:2:0.0.7:3")
        m = H.op("message", operator_id="0.0.7@0.0.42", data="{}")
        self.assertEqual((m["p"], m["op"]), ("hcs-10", "message"))
        for bad in ({"p": "hcs-10", "op": "message", "operator_id": "0.0.7@0.0.42"},       # no data
                    {"p": "hcs-10", "op": "message", "operator_id": "0.0.7", "data": "x"},  # operator_id format
                    {"p": "hcs-11", "op": "register", "account_id": "0.0.1"},
                    {"p": "hcs-10", "op": "connection_created", "connection_topic_id": "t", "connected_account_id": "a",
                     "operator_id": "t@a", "connection_id": "1"}):                       # id must be a number
            with self.assertRaises(H.HCS10Error):
                H.validate(bad)

    def test_ledger_workers_hold_the_publishing_role(self):
        self.assertNotIn("hcs10", WORKER_ROLES)
        self.assertNotIn("anchor", WORKER_ROLES)


class TestSwarmBatch4(unittest.TestCase):
    """One run with the sceptic, HCS-10 publishing and evolved instructions switched on."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        d = cls.dir.name
        cls.sp, cls.db, cls.lp = (os.path.join(d, x) for x in ("s.db", "r.db", "l.db"))
        build_snapshot(cls.sp, DEFAULT_UNIVERSE, hours=1440, as_of=AS_OF)
        cls.extra = [MOCK_CUES["values"][1], MOCK_CUES["json"][1]]
        cls.st = Store(cls.db)
        submit_run(cls.st, "b4", SYMS[:4], TOPICS, ledger=True, sceptic=True, hcs10=True, prompt_extra=cls.extra)
        env = {"SWARM_MOCK": json.dumps({"latency_s": 0.0, "hallucinate_p": 0.15, "seed": 9})}
        cls.stats = run_swarm(cls.db, "b4", 4, cls.sp, env_extra=env, timeout_s=400, ledger_spec="local:" + cls.lp)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def test_run_finished_and_ledger_commits_the_sceptic_report(self):
        self.assertFalse(self.stats["timed_out"])
        res = L.verify_run(self.st, "b4", L.LocalLedger(self.lp, read_only=True))
        self.assertTrue(res["ok"], res["problems"])
        self.assertEqual(res["final"]["sceptic_digest"], get_sceptic(self.st, "b4")["digest"])

    def test_completion_events_commit_to_results(self):
        evs = {e["task_id"]: e for e in self.st.raw_events("b4") if e["kind"] == "completed"}
        for t in self.st.tasks("b4"):
            if t["status"] == "done":
                self.assertEqual(json.loads(evs[t["id"]]["data"])["result_h"], result_hash(t["result"]), t["idem_key"])

    def test_research_tasks_carry_the_evolved_instructions(self):
        for t in self.st.tasks("b4", "research"):
            self.assertEqual(t["payload"]["prompt_extra"], self.extra)

    def test_hcs10_conversations_check_out_and_tampering_is_caught(self):
        pub = get_hcs10(self.st, "b4")
        self.assertTrue(pub["conversations"])
        led = L.LocalLedger(self.lp, read_only=True)
        self.assertEqual(H.verify_conversations(self.st, "b4", led, pub), [])
        self.assertEqual(led.topic_memo(pub["registry"]), H.registry_memo())
        for role, a in pub["agents"].items():
            self.assertEqual(led.topic_memo(a["inbound"]), H.inbound_memo(pub["account_id"]))
        for cell, conv in pub["conversations"].items():
            self.assertTrue(led.topic_memo(conv["connection_topic"]).startswith("hcs-10:1:"))
            ops = [m["op"] for m in conv["messages"]]
            self.assertEqual(ops[:2], ["connection_request", "connection_created"])
            for m in conv["messages"]:
                got = led.get(m["topic_id"], m["hcs_seq"])
                self.assertEqual(got["memo"], H.TX_MEMO[m["op"]])
                self.assertLessEqual(len(got["message"]), L.MAX_MESSAGE)
        # tamper with one judge result in a copy of the store: the conversation no longer matches
        other = os.path.join(self.dir.name, "tampered.db")
        src = sqlite3.connect(self.db)
        dst = sqlite3.connect(other)
        src.backup(dst)
        src.close()
        cell = sorted(pub["conversations"])[0]
        dst.execute("UPDATE tasks SET result=? WHERE run_id='b4' AND idem_key=?",
                    (json.dumps({"cell": cell, "verdict": "upheld", "forged": True}), f"judge:{cell}"))
        dst.commit()
        dst.close()
        probs = H.verify_conversations(Store(other), "b4", led, pub)
        self.assertTrue(any("digest" in p for p in probs), probs)


class TestLab(unittest.TestCase):
    def test_quick_lab_writes_a_results_table(self):
        from cipher_swarm.lab import run_lab
        with tempfile.TemporaryDirectory() as d:
            res = run_lab(d, quick=True)
            self.assertTrue(os.path.exists(os.path.join(d, "results.md")))
            self.assertEqual(len(res["summary"]), 8)
            sw = res["details"]["swarm"]
            self.assertTrue(sw["ledger_ok"])
            self.assertEqual(sw["hcs10_problems"], [])
            self.assertTrue(sw["sceptic_committed"])


if __name__ == "__main__":
    unittest.main()
