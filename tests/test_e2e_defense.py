import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from cipher_swarm import ledger as L
from cipher_swarm.defense import producing_task
from cipher_swarm.rules import LABELERS, TOPICS
from cipher_swarm.runtime import get_allocation, get_brief, get_defense, submit_run
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.store import Store
from cipher_swarm.supervisor import run_swarm
from cipher_swarm.tools import compute_cell_params

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYMS = trading_symbols(DEFAULT_UNIVERSE)[:10]


class DefenseE2E(unittest.TestCase):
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

    def go(self, name, mock=None, env=None, chaos=None):
        db = os.path.join(self.dir.name, f"{name}.db")
        lp = os.path.join(self.dir.name, f"{name}-ledger.db")
        store = Store(db)
        submit_run(store, name, SYMS, TOPICS, ledger=True)
        e = {"SWARM_MOCK": json.dumps({"latency_s": 0.0, **(mock or {})}), **(env or {})}
        stats = run_swarm(db, name, 4, self.snap_path, env_extra=e, lease_s=3, timeout_s=300,
                          ledger_spec="local:" + lp, chaos_kill_mean_s=chaos)
        self.assertFalse(stats["timed_out"])
        return store, L.LocalLedger(lp, read_only=True)

    def test_honest_run_verdicts_match_recomputation_and_ledger_commits_to_reports(self):
        store, led = self.go("honest")
        df = get_defense(store, "honest")
        self.assertTrue(df["cells"])
        brief = get_brief(store, "honest")
        trading = trading_symbols(DEFAULT_UNIVERSE)
        for cell, v in df["cells"].items():
            sym, topic = cell.split(":")
            ch = v["challenge"]
            flipped = LABELERS[topic](compute_cell_params(self.snap, trading, topic, sym, {ch["param"]: ch["value"]})) \
                != brief["symbols"][sym][topic]["label"]
            self.assertEqual(v["verdict"], "fragile" if flipped else "upheld", cell)  # honest mock concedes flips
            self.assertFalse(v["overclaim"])
            self.assertGreaterEqual(v["citations_valid"], 2)
        res = L.verify_run(store, "honest", led)
        self.assertTrue(res["ok"], res["problems"])
        self.assertEqual(res["final"]["brief_digest"], brief["digest"])
        self.assertEqual(res["final"]["alloc_digest"], get_allocation(store, "honest")["digest"])
        self.assertEqual(res["final"]["defense_digest"], df["digest"])
        self.assertEqual(res["unanchored_tail"], 1)  # only the final anchor task's own completion

    def test_lying_defenders_are_judged_unproven(self):
        store, _ = self.go("liars", mock={"hallucinate_p": 0.6, "seed": 21})
        df = get_defense(store, "liars")
        defends = {t["payload"]["cell"]: t["result"] for t in store.tasks("liars", "defend") if t["status"] == "done"}
        self.assertTrue(defends)
        for cell, v in df["cells"].items():
            d = defends.get(cell)
            if v["verdict"] == "no_challenge" or d is None:
                continue
            own = {e["seq"] for e in store.raw_events("liars") if e["task_id"] == producing_task(store, "liars", cell)["id"]}
            fake = any(c["event_seq"] not in own for c in d["citations"]) or \
                any(L.prove(store, "liars", c["event_seq"])["anchor"]["hcs_sequence"] != c["hcs_sequence"]
                    for c in d["citations"] if c["event_seq"] in own) or \
                any(s["label"] == "made_up_label" for s in d["sensitivity"])
            if fake:
                self.assertEqual(v["verdict"], "unproven", cell)
            if v.get("overclaim"):
                self.assertEqual(v["verdict"], "fragile", cell)
        self.assertGreater(df["summary"].get("unproven", 0), 0)

    def test_survives_worker_kills_including_the_anchor_worker(self):
        store, led = self.go("chaos", chaos=1.5, env={"SWARM_CRASH_P": "0.2"})
        self.assertIsNotNone(get_defense(store, "chaos"))
        self.assertTrue(L.verify_run(store, "chaos", led)["ok"])

    def test_tampering_after_the_run_is_detected(self):
        store, led = self.go("tamper")
        brief_task = [t for t in store.tasks("tamper", "synth")][0]
        ev = [e for e in store.raw_events("tamper") if e["task_id"] == brief_task["id"] and e["kind"] == "completed"][0]
        con = sqlite3.connect(store.path, isolation_level=None)
        con.execute("UPDATE events SET worker='someone-else' WHERE seq=?", (ev["seq"],))
        res = L.verify_run(store, "tamper", led)
        self.assertFalse(res["ok"])
        self.assertTrue(L.verify_proof(L.prove(store, "tamper", ev["seq"]), led))

    def test_only_the_anchor_worker_writes_to_the_ledger(self):
        store, _ = self.go("custody")
        anchors = [t for t in store.tasks("custody", "anchor")]
        self.assertTrue(anchors)
        claimed_by = {e["worker"] for e in store.events("custody", ["claimed"]) if e["task_id"] in {t["id"] for t in anchors}}
        self.assertTrue(claimed_by and all(w.startswith("anchor") for w in claimed_by))
        others = {e["worker"] for e in store.events("custody", ["claimed"])} - claimed_by
        self.assertTrue(others and not any(w.startswith("anchor") for w in others))

    def test_citation_checks_on_hand_built_citations(self):
        from cipher_swarm.defense import check_citations, steps_for
        store, led = self.go("cites")
        cell = next(iter(get_defense(store, "cites")["cells"]))
        task = producing_task(store, "cites", cell)
        steps = steps_for(store, "cites", task["id"])
        good = [{"event_seq": x["event_seq"], "topic_id": x["anchor"]["topic_id"], "hcs_sequence": x["anchor"]["hcs_sequence"]}
                for x in steps if x["kind"] in ("tool_call", "completed")]
        ok, problems, n = check_citations(store, "cites", cell, good, led)
        self.assertTrue(ok, problems)
        self.assertEqual(n, len(good))

        # (a) right event, wrong ledger message (the final anchor exists, so this is a real message)
        final_hcs = [a for a in store.anchors("cites") if a["kind"] == "final"][0]["hcs_seq"]
        wrong_msg = [dict(c, hcs_sequence=final_hcs) if i == 0 else c for i, c in enumerate(good)]
        self.assertFalse(check_citations(store, "cites", cell, wrong_msg, led)[0])

        # (b) a real, anchored step, but from a different task
        other = next(e for e in store.raw_events("cites") if e["task_id"] not in (None, task["id"])
                     and e["kind"] == "completed" and L.find_anchor(store, "cites", e["seq"]))
        ref = L.anchor_ref(L.find_anchor(store, "cites", other["seq"]))
        borrowed = good + [{"event_seq": other["seq"], "topic_id": ref["topic_id"], "hcs_sequence": ref["hcs_sequence"]}]
        self.assertFalse(check_citations(store, "cites", cell, borrowed, led)[0])

        # (c) dropping the completed step leaves the defense incomplete
        kinds = {x["event_seq"]: x["kind"] for x in steps}
        no_completed = [c for c in good if kinds[c["event_seq"]] != "completed"]
        ok, problems, _ = check_citations(store, "cites", cell, no_completed, led)
        self.assertFalse(ok)
        self.assertTrue(any("completed" in p for p in problems))

    def test_cli_run_verify_and_prove(self):
        db = os.path.join(self.dir.name, "cli.db")
        env = {**os.environ, "SWARM_MOCK": json.dumps({"latency_s": 0.0})}
        out = os.path.join(self.dir.name, "cli")
        r = subprocess.run([sys.executable, "-m", "cipher_swarm", "run", "--db", db, "--snapshot", self.snap_path,
                            "--workers", "3", "--symbols", ",".join(SYMS[:5]), "--run-id", "c1", "--out", out + "-brief.json",
                            "--alloc-out", out + "-alloc.json", "--defense-out", out + "-defense.json"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ledger: OK", r.stdout)
        spec = "local:" + os.path.join(self.dir.name, "ledger.db")
        v = subprocess.run([sys.executable, "-m", "cipher_swarm", "verify-ledger", "--db", db, "--run-id", "c1",
                            "--ledger", spec], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(v.returncode, 0, v.stdout)
        p = subprocess.run([sys.executable, "-m", "cipher_swarm", "prove", "--db", db, "--run-id", "c1", "--event", "5",
                            "--ledger", spec], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(json.loads(p.stdout)["problems"], [])
        with open(out + "-defense.json") as f:
            self.assertEqual(json.load(f)["authority"], "research_only")


if __name__ == "__main__":
    unittest.main()
