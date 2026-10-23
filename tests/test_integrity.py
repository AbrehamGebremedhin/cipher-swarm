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


class TestGap2LiveAndCutoffViewsAgree(unittest.TestCase):
    """A live view and a cutoff view at the same as_of must see exactly the same rows."""

    ACCESSORS = ("candles", "funding", "funding_hl", "premium", "oi", "predicted_funding", "taker")

    def export(self, d):
        from test_live import NOW, UNIVERSE, FakeAPI
        from cipher_swarm import live
        p = os.path.join(d, "live.db")
        live.export_snapshot(p, UNIVERSE, hours=300, fetch=FakeAPI(400), now_ms=NOW, pause=0)
        return p, ["BTCUSDT", "ETHUSDT", "SUIUSDT"]

    def assert_same_rows(self, p, syms):
        from cipher_swarm.snapshot import Snapshot
        live_view = Snapshot(p)
        cut_view = Snapshot(p, cutoff=live_view.as_of)
        try:
            for name in self.ACCESSORS:
                for s in syms:
                    with self.subTest(table=name, symbol=s):
                        self.assertEqual(getattr(live_view, name)(s, 10**6), getattr(cut_view, name)(s, 10**6))
        finally:
            live_view.close()
            cut_view.close()

    def test_live_export_is_seen_the_same_by_both_views(self):
        with tempfile.TemporaryDirectory() as d:
            p, syms = self.export(d)
            self.assert_same_rows(p, syms)
            from cipher_swarm.snapshot import Snapshot
            snap = Snapshot(p)
            try:  # the export-time observation is kept, not lost
                self.assertEqual(sorted(r[1] for r in snap.predicted_funding("BTCUSDT", 10)), ["binance", "hyperliquid"])
                self.assertTrue(all(r[0] == snap.as_of for r in snap.predicted_funding("BTCUSDT", 10)))
                from test_live import NOW
                self.assertEqual(snap.meta["predicted_observed_at"], str(NOW // 1000))  # the real time is kept
            finally:
                snap.close()

    def test_rows_stamped_after_as_of_are_hidden_from_both_views(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            p, syms = self.export(d)
            db = sqlite3.connect(p)
            as_of = int(float(dict(db.execute("SELECT k, v FROM meta"))["as_of"]))
            db.execute("INSERT INTO taker VALUES ('BTCUSDT', ?, 1, 1)", (as_of,))  # a still-forming bar
            db.execute("INSERT INTO funding VALUES ('BTCUSDT', ?, 0.5)", (as_of + 600,))
            db.commit()
            db.close()
            self.assert_same_rows(p, syms)


class TestGap3SnapshotIdHashesContent(unittest.TestCase):
    def export(self, d, name, api):
        from test_live import NOW, UNIVERSE
        from cipher_swarm import live
        p = os.path.join(d, name)
        return p, live.export_snapshot(p, UNIVERSE, hours=300, fetch=api, now_ms=NOW, pause=0)

    def test_same_counts_different_prices_get_different_ids(self):
        from test_live import FakeAPI

        class OnePriceOff(FakeAPI):
            def _bars(self, sym):
                bars = super()._bars(sym)
                if sym == "BTCUSDT":
                    bars[-5][4] = str(float(bars[-5][4]) * 1.01)
                return bars

        with tempfile.TemporaryDirectory() as d:
            pa, a = self.export(d, "a.db", FakeAPI(400))
            pb, b = self.export(d, "b.db", OnePriceOff(400))
            _, a2 = self.export(d, "a2.db", FakeAPI(400))
            import sqlite3
            counts = [dict(sqlite3.connect(p).execute("SELECT k, v FROM meta"))["counts"] for p in (pa, pb)]
            self.assertEqual(counts[0], counts[1])  # the old id could not tell these apart
            self.assertNotEqual(a, b)
            self.assertEqual(a, a2)  # deterministic

    def test_existing_snapshot_keeps_its_stored_id(self):
        import sqlite3
        from test_live import FakeAPI
        from cipher_swarm.snapshot import Snapshot
        with tempfile.TemporaryDirectory() as d:
            p, _ = self.export(d, "old.db", FakeAPI(400))
            db = sqlite3.connect(p)
            db.execute("UPDATE meta SET v='0123456789ab' WHERE k='snapshot_id'")  # an id made by the old exporter
            db.commit()
            db.close()
            snap = Snapshot(p)
            try:
                self.assertEqual(snap.id, "0123456789ab")
            finally:
                snap.close()


if __name__ == "__main__":
    unittest.main()
