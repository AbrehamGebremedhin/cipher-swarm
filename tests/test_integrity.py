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


class TestGap4SparseWindowsDoNotResolve(unittest.TestCase):
    """A forecast gets a label only from a complete window with the right endpoints."""
    AS_OF = 1_800_000_000.0
    H = 3600

    def setUp(self):
        from cipher_swarm.snapshot import build_snapshot
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "s.db")
        build_snapshot(self.path, {"trading": {"t": ["BTCUSDT"]}}, hours=500, as_of=self.AS_OF)

    def tearDown(self):
        import gc
        gc.collect()
        self.dir.cleanup()

    def forecast(self, qtype, t0, **params):
        from cipher_swarm import forecasting as F
        return {"qid": f"BTCUSDT:{qtype}", "symbol": "BTCUSDT", "qtype": qtype, "t0": t0,
                "horizon_h": F.QTYPES[qtype]["horizon_h"], "params": params, "p_final": 0.5,
                "members": [{"agent": "quant", "p": 0.5}]}

    def keep_only(self, table, t0, end, keep):
        """Delete the table's rows inside the forecast window (t0, end] except the bar open times in `keep`."""
        import sqlite3
        from cipher_swarm.snapshot import KNOWN_AFTER
        lag = KNOWN_AFTER[table]
        db = sqlite3.connect(self.path)
        keep_sql = f" AND ts NOT IN ({','.join('?' * len(keep))})" if keep else ""
        db.execute(f"DELETE FROM {table} WHERE ts>? AND ts<=?{keep_sql}", (t0 - lag, end - lag, *keep))
        db.commit()
        db.close()

    def resolve(self, f):
        from cipher_swarm import forecasting as F
        from cipher_swarm.snapshot import Snapshot
        snap = Snapshot(self.path)
        try:
            return F.resolve(snap, f)
        finally:
            snap.close()

    def test_168h_window_with_two_candles_gets_no_label(self):
        t0 = self.AS_OF - 300 * self.H
        end = t0 + 168 * self.H
        self.keep_only("candles", t0, end, [int(t0 + 80 * self.H), int(end - self.H)])  # 2 of 168 bars
        for qt, prm in (("up_7d", {"close_t0": 1.0}), ("liq_touch_7d", {"level": 1e12})):
            with self.subTest(qtype=qt):
                out = self.resolve(self.forecast(qt, t0, **prm))
                self.assertNotIn("y", out)
                self.assertTrue(out.get("censored"))
                self.assertIn("unresolvable", out)

    def test_missing_last_bar_is_retried_then_censored(self):
        from cipher_swarm import forecasting as F
        for back_h, expect in ((200, "retry"), (300, "censored")):  # end is 32h vs 132h before as_of
            with self.subTest(back_h=back_h):
                t0 = self.AS_OF - back_h * self.H
                end = t0 + 168 * self.H
                import sqlite3
                db = sqlite3.connect(self.path)
                db.execute("DELETE FROM candles WHERE ts=?", (int(end - self.H),))  # the bar closing at the horizon
                db.commit()
                db.close()
                out = self.resolve(self.forecast("up_7d", t0, close_t0=1.0))
                self.assertNotIn("y", out)
                if expect == "retry":
                    self.assertIn("retry", out)
                    self.assertNotIn("unresolvable", out)
                else:
                    self.assertTrue(out.get("censored"))
        self.assertTrue(32 < F.RESOLVE_GRACE_H < 132)  # the two cases straddle the grace period

    def test_sparse_vol_and_funding_windows_get_no_label(self):
        t0 = self.AS_OF - 300 * self.H
        self.keep_only("candles", t0 - self.H, t0 + 24 * self.H, [int(t0 + k * self.H) for k in range(19)] + [int(t0 + 23 * self.H)])
        out = self.resolve(self.forecast("vol_up_24h", t0, ref_vol_pct=50.0))  # 20 closes used to be enough
        self.assertNotIn("y", out)
        self.keep_only("funding", t0, t0 + 72 * self.H, [int(t0 + 71 * self.H)])  # 1 of 9 settlements
        out = self.resolve(self.forecast("fund_hi", t0, interval_h=8.0, thr_apr_pct=10.0))
        self.assertNotIn("y", out)
        self.assertTrue(out.get("censored"))

    def test_complete_windows_still_resolve(self):
        t0 = self.AS_OF - 300 * self.H
        for qt, prm in (("up_7d", {"close_t0": 1.0}), ("liq_touch_7d", {"level": 1e12}),
                        ("vol_up_24h", {"ref_vol_pct": 50.0}), ("fund_hi", {"interval_h": 8.0, "thr_apr_pct": 10.0})):
            with self.subTest(qtype=qt):
                self.assertIn("y", self.resolve(self.forecast(qt, t0, **prm)))

    def test_scoreboard_keeps_retryable_rows_open_and_censored_rows_unresolvable(self):
        import sqlite3
        from cipher_swarm.snapshot import Snapshot
        sparse_t0, retry_t0 = self.AS_OF - 300 * self.H, self.AS_OF - 200 * self.H
        self.keep_only("candles", sparse_t0, sparse_t0 + 168 * self.H, [int(sparse_t0 + 80 * self.H), int(sparse_t0 + 167 * self.H)])
        db = sqlite3.connect(self.path)
        db.execute("DELETE FROM candles WHERE ts=?", (int(retry_t0 + 167 * self.H),))
        db.commit()
        db.close()
        doc = {"run_id": "r", "venue": "Binance", "forecasts": [
            dict(self.forecast("up_7d", sparse_t0, close_t0=1.0), qid="A:up_7d"),
            dict(self.forecast("up_7d", retry_t0, close_t0=1.0), qid="B:up_7d")]}
        doc["digest"] = report_digest(doc)
        board = Scoreboard(os.path.join(self.dir.name, "scores.db"))
        snap = Snapshot(self.path)
        try:
            board.record_run(doc)
            out = board.resolve_all(snap)
            self.assertEqual(out, {"resolved": 0, "unresolvable": 1, "retry": 1})
            rows = dict(board.db.execute("SELECT fid, resolved FROM forecasts"))
            self.assertEqual(rows, {"r|A:up_7d": -1, "r|B:up_7d": 0})
            self.assertEqual(board.report()["counts"], {"open": 1, "unresolvable": 1})
        finally:
            snap.close()
            board.close()


class TestGap5LiquidationLabelIsABarrierTouch(unittest.TestCase):
    """liq_touch_7d resolves on traded hourly highs against a fixed level: a barrier touch, not a margin breach.
    Its docstring and question text must say so, and the missing margin-breach target must be on record."""

    def test_question_text_and_docstrings_say_barrier_touch(self):
        from cipher_swarm import forecasting as F
        text = F.QTYPES["liq_touch_7d"]["text"].format(sym="BTCUSDT", lvl=123.0)
        self.assertIn("barrier", text.lower())
        self.assertIn("not a margin", text.lower())
        for doc in (F.liq_touch_7d.__doc__ or "", F.__doc__):
            self.assertIn("barrier", doc.lower())
            self.assertIn("margin", doc.lower())

    def test_margin_breach_target_is_an_explicit_todo(self):
        import inspect
        from pathlib import Path
        from cipher_swarm import forecasting as F
        self.assertTrue("TODO(margin-breach)" in inspect.getsource(F), "no TODO(margin-breach) in forecasting.py")
        review = (Path(__file__).resolve().parents[1] / "docs" / "REVIEW.md").read_text()
        self.assertTrue("margin-breach" in review, "no margin-breach entry in docs/REVIEW.md")


if __name__ == "__main__":
    unittest.main()
