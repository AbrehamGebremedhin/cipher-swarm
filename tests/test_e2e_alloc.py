import json
import os
import subprocess
import sys
import tempfile
import unittest

from cipher_swarm.allocation import validate_allocation
from cipher_swarm.alloc_roles import reference_report
from cipher_swarm.replay import replay_run
from cipher_swarm.rules import ALLOC_METHODS, RISK_TOPICS, TOPICS
from cipher_swarm.runtime import get_allocation, get_brief, submit_run
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.store import Store
from cipher_swarm.supervisor import run_swarm

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYMS = trading_symbols(DEFAULT_UNIVERSE)[:10]


class AllocE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.snap_path = os.path.join(cls.dir.name, "snap.db")
        build_snapshot(cls.snap_path, DEFAULT_UNIVERSE)
        cls.snap = Snapshot(cls.snap_path)

    @classmethod
    def tearDownClass(cls):
        cls.snap.close()
        cls.dir.cleanup()

    def go(self, name, mock=None, env=None, allocate=True):
        db = os.path.join(self.dir.name, f"{name}.db")
        store = Store(db)
        submit_run(store, name, SYMS, TOPICS, allocate=allocate)
        e = {"SWARM_MOCK": json.dumps({"latency_s": 0.005, **(mock or {})}), **(env or {})}
        run_swarm(db, name, 4, self.snap_path, env_extra=e, lease_s=3, timeout_s=300)
        return db, store

    def test_clean_report_equals_reference_and_is_valid(self):
        _, store = self.go("clean")
        brief, rep = get_brief(store, "clean"), get_allocation(store, "clean")
        self.assertEqual(rep["digest"], reference_report(brief, DEFAULT_UNIVERSE, self.snap)["digest"])
        self.assertEqual(validate_allocation(rep, DEFAULT_UNIVERSE), [])
        self.assertEqual(rep["brief_digest"], brief["digest"])  # tied to the brief it was built from
        self.assertEqual(rep["authority"], "research_only")
        for m in ALLOC_METHODS:
            self.assertEqual(rep["proposals"][m]["unverified"], [])

    def test_hallucinating_risk_agents_never_leak(self):
        _, store = self.go("halluc", mock={"hallucinate_p": 0.5, "seed": 9})
        brief, rep = get_brief(store, "halluc"), get_allocation(store, "halluc")
        ref = reference_report(brief, DEFAULT_UNIVERSE, self.snap)
        refuted = [t for t in store.tasks("halluc", "riskver") if t["status"] == "done" and not t["result"].get("noop")
                   and not t["result"]["ok"]]
        self.assertTrue(refuted, "fault injection should have produced refuted risk claims")
        for m, p in rep["proposals"].items():
            self.assertEqual(p["weights"], ref["proposals"][m]["weights"])
            for t, cell in p["risk"].items():
                self.assertEqual(cell, ref["proposals"][m]["risk"][t])
            if p["unverified"]:
                self.assertFalse(p["passes_limits"])  # unverified risk can never pass

    def test_replay_reproduces_brief_and_allocation(self):
        db, _ = self.go("rp", mock={"hallucinate_p": 0.3, "malformed_p": 0.2, "seed": 4}, env={"SWARM_CRASH_P": "0.3"})
        res = replay_run(db, "rp", self.snap_path, DEFAULT_UNIVERSE, self.dir.name)
        self.assertTrue(res["match"], res)
        self.assertTrue(res["allocation_match"], res)
        self.assertTrue(res["research_results_equal"], res)

    def test_allocation_can_be_switched_off(self):
        _, store = self.go("off", allocate=False)
        self.assertIsNotNone(get_brief(store, "off"))
        self.assertIsNone(get_allocation(store, "off"))
        self.assertFalse(store.tasks("off", "allocate"))

    def test_cli_writes_report_that_the_kernel_gate_rejects(self):
        db = os.path.join(self.dir.name, "cli.db")
        brief, rep = os.path.join(self.dir.name, "brief.json"), os.path.join(self.dir.name, "alloc.json")
        env = {**os.environ, "SWARM_MOCK": json.dumps({"latency_s": 0.0})}
        run = subprocess.run([sys.executable, "-m", "cipher_swarm", "run", "--db", db, "--snapshot", self.snap_path,
                              "--workers", "3", "--symbols", ",".join(SYMS[:4]), "--out", brief, "--alloc-out", rep],
                             cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stderr)
        gate = lambda p: subprocess.run([sys.executable, "-m", "cipher_swarm", "gate", "--brief", p, "--max-age", "1e9"],
                                        cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(gate(brief).returncode, 0)
        rejected = gate(rep)
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("REJECT", rejected.stdout)
        with open(rep) as f:
            self.assertEqual(validate_allocation(json.load(f), DEFAULT_UNIVERSE), [])


if __name__ == "__main__":
    unittest.main()
