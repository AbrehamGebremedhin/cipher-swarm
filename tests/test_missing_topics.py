import json
import os
import sqlite3
import tempfile
import unittest

from cipher_swarm.brief import accept_brief, build_brief, coverage_summary, validate_brief
from cipher_swarm.llm import MockLLM
from cipher_swarm.roles import reference_brief
from cipher_swarm.runtime import get_brief, get_refuted, submit_run
from cipher_swarm.snapshot import Snapshot, build_snapshot
from cipher_swarm.store import Store
from cipher_swarm.worker import Worker


UNI = {"trading": {"t": ["BTCUSDT"]}}
REASONS = {"oi_check": "no OI history on this venue", "flow": "no taker flow history on this venue",
           "xvenue": "no Binance comparison data on this venue"}


class TestMissingTopics(unittest.TestCase):
    def test_coverage_and_malformed_no_data(self):
        brief = build_brief("id", 100, UNI, {}, [("BTCUSDT", "flow")], unavailable=REASONS)
        self.assertEqual(coverage_summary(brief), "0/0 available cells (1 not available: no taker flow history on this venue)")
        self.assertEqual(coverage_summary({"coverage": {"verified_cells": 2, "expected_cells": 3}}), "2/3")
        for malformed in ([], None, {"BTCUSDT:flow": None}, {"BTCUSDT:flow": "no history"},
                          {"BTCUSDT:flow": {"status": "no data", "reason": ""}}):
            with self.subTest(malformed=malformed):
                brief["no_data"] = malformed
                self.assertTrue(any("no data" in v for v in validate_brief(brief, UNI, now=100)))

    def test_empty_venue_topics_are_no_data_and_do_not_fail_or_degrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "snap.db")
            build_snapshot(path, UNI)
            db = sqlite3.connect(path)
            db.executemany("INSERT INTO meta VALUES (?,?)", [("venue", "Hyperliquid"),
                           ("unavailable_topics", json.dumps(REASONS))])
            for table in ("oi", "taker", "funding_hl"):
                db.execute(f"DELETE FROM {table}")
            db.commit()
            db.close()
            store = Store(os.path.join(directory, "swarm.db"))
            topics = ["funding", "oi_check", "flow", "xvenue"]
            submit_run(store, "test", ["BTCUSDT"], topics, allocate=False)
            worker = Worker(store.path, "test", "test", path, UNI, llm_factory=MockLLM)
            try:
                worker.run()
                brief = get_brief(store, "test")
                self.assertFalse(brief["degraded"])
                self.assertEqual(brief["coverage"], {"expected_cells": 1, "verified_cells": 1, "missing": []})
                self.assertEqual(brief["no_data"], {f"BTCUSDT:{t}": {"status": "no data", "reason": reason}
                                                 for t, reason in REASONS.items()})
                self.assertEqual(get_refuted(store, "test"), {})
                self.assertTrue(all(t["status"] == "done" for t in store.tasks("test")))
                self.assertFalse(any(t["payload"].get("topic") in REASONS for t in store.tasks("test")))
                snap = Snapshot(path)
                try:
                    self.assertEqual(reference_brief(snap, UNI, ["BTCUSDT"], topics), brief)
                    accept_brief(brief, UNI, now=snap.as_of)
                finally:
                    snap.close()
            finally:
                worker.snap.close()
                worker.store.close()
                store.close()
