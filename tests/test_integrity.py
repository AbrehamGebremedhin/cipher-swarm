"""Regression tests for the five integrity gaps found in the Swarm 2.0 review (docs/REVIEW.md, 2026-10-23)."""
import copy
import hashlib
import json
import os
import tempfile
import unittest

from cipher_swarm.scoreboard import Scoreboard


def report_digest(doc):
    """Independent of the code under test: forecast_roles hashes the report before its digest field exists."""
    body = {k: v for k, v in doc.items() if k != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def forecast_report(p=0.2):
    doc = {"schema_version": 1, "authority": "research_only", "run_id": "r1", "venue": "Binance", "missing": [],
           "forecasts": [{"qid": "BTCUSDT:up_7d", "symbol": "BTCUSDT", "qtype": "up_7d", "t0": 100.0, "horizon_h": 168,
                          "params": {"close_t0": 1.0}, "p_final": p, "members": [{"agent": "quant", "p": p}]}]}
    doc["digest"] = report_digest(doc)
    return doc


class TestGap1ReportDigestRecomputed(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.board = Scoreboard(os.path.join(self.dir.name, "scores.db"))

    def tearDown(self):
        self.board.close()
        self.dir.cleanup()

    def count(self):
        return self.board.db.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0]

    def test_report_edited_after_hashing_is_refused_even_when_committed(self):
        doc = forecast_report(0.2)
        committed = {"forecast_digest": doc["digest"]}
        edited = copy.deepcopy(doc)
        edited["forecasts"][0]["p_final"] = 0.9  # digest field left as it was
        with self.assertRaisesRegex(ValueError, "digest"):
            self.board.record_run(edited, committed, require_commit=True)
        self.assertEqual(self.count(), 0)

    def test_report_edited_after_hashing_is_refused_without_a_ledger(self):
        edited = forecast_report(0.2)
        edited["forecasts"][0]["p_final"] = 0.9
        with self.assertRaisesRegex(ValueError, "digest"):
            self.board.record_run(edited)  # what daily.sh does (--no-ledger)
        self.assertEqual(self.count(), 0)

    def test_report_without_a_digest_is_refused(self):
        doc = forecast_report()
        del doc["digest"]
        with self.assertRaisesRegex(ValueError, "digest"):
            self.board.record_run(doc)

    def test_intact_report_is_recorded(self):
        doc = forecast_report()
        self.assertEqual(self.board.record_run(doc, {"forecast_digest": doc["digest"]}, require_commit=True), 1)
        self.assertEqual(self.count(), 1)


if __name__ == "__main__":
    unittest.main()
