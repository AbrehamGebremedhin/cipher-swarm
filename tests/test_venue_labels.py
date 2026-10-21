import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace

from cipher_swarm import forecasting as F
from cipher_swarm.forecast_roles import forecast_report
from cipher_swarm.roles import reference_brief
from cipher_swarm.snapshot import Snapshot, build_snapshot


UNI = {"trading": {"t": ["BTCUSDT"]}}


class TestVenueLabels(unittest.TestCase):

    def test_old_binance_text_and_hyperliquid_text_and_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "snap.db")
            build_snapshot(path, UNI)
            for venue in (None, "Binance", "Hyperliquid"):
                if venue:
                    with sqlite3.connect(path) as db:
                        db.execute("INSERT OR REPLACE INTO meta VALUES ('venue', ?)", (venue,))
                    db.close()
                snap = Snapshot(path)
                try:
                    name = venue or "Binance"
                    self.assertEqual(snap.venue, name)
                    rec = F.quant_forecast(snap, "BTCUSDT", "fund_hi")
                    self.assertEqual(rec["text"], f"Will {name} funding on BTCUSDT over the next 72h average at least 7.82% APR (the carry's break-even after costs)?")
                    self.assertEqual(rec["venue"], name)
                    brief = reference_brief(snap, UNI, ["BTCUSDT"], ["funding"])
                    self.assertEqual(brief.get("venue"), venue)
                    doc = forecast_report(SimpleNamespace(deps={}, run_id="r"), SimpleNamespace(snap=snap)).result["report"]
                    self.assertEqual(doc["venue"], name)
                finally:
                    snap.close()

    def test_predictions_follow_snapshot_venue(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "snap.db")
            build_snapshot(path, UNI)
            with sqlite3.connect(path) as db:
                db.execute("INSERT INTO meta VALUES ('venue','Hyperliquid')")
                db.execute("DELETE FROM predicted_funding")
                as_of = float(db.execute("SELECT v FROM meta WHERE k='as_of'").fetchone()[0])
                db.executemany("INSERT INTO predicted_funding VALUES (?,?,?,?,?,?)", [
                    ("BTCUSDT", as_of, "hyperliquid", 0.00002, 1, as_of + 3600),
                    ("BTCUSDT", as_of, "binance", 0.7, 8, as_of + 3600)])
            db.close()
            snap = Snapshot(path)
            try:
                self.assertEqual(F.predicted_next(snap, "BTCUSDT")[0], 0.00002)
                self.assertEqual(F.fund_hi(snap, "BTCUSDT")["context"]["source"], "predicted+ar1")
            finally:
                snap.close()
