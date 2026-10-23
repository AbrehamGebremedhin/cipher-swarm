"""A scoreboard belongs to its first explicitly observed venue."""
import os
import tempfile
import unittest
from types import SimpleNamespace

from cipher_swarm.scoreboard import Scoreboard, report_digest


def report(venue="Binance", run_id="first"):
    doc = {"run_id": run_id, "venue": venue, "forecasts": [{
        "qid": "funding", "symbol": "BTCUSDT", "qtype": "funding_positive",
        "t0": 100, "horizon_h": 24, "params": {}, "p_final": 0.6, "members": [],
    }]}
    doc["digest"] = report_digest(doc)
    return doc


class TestVenueGuard(unittest.TestCase):
    def test_record_claims_and_rejects_other_venue_without_partial_writes(self):
        for first, second in [("Binance", "Hyperliquid"), ("Hyperliquid", "Binance")]:
            with self.subTest(first=first), tempfile.TemporaryDirectory() as tmp:
                board = Scoreboard(os.path.join(tmp, "scores.db"))
                try:
                    self.assertEqual(board.record_run(report(first)), 1)
                    self.assertEqual(board.get_state("venue"), first)
                    with self.assertRaisesRegex(ValueError, f"{first}.*{second}"):
                        board.record_run(report(second, "other"))
                    self.assertEqual(board.db.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0], 1)
                    self.assertEqual(board.record_run(report(first, "same")), 1)
                finally:
                    board.close()

    def test_legacy_report_defaults_to_binance(self):
        board = Scoreboard(":memory:")
        try:
            doc = report()
            del doc["venue"]
            doc["digest"] = report_digest(doc)
            board.record_run(doc)
            self.assertEqual(board.get_state("venue"), "Binance")
        finally:
            board.close()

    def test_legacy_database_accepts_first_seen_venue_without_inferring_history(self):
        board = Scoreboard(":memory:")
        try:
            board.record_run(report())
            board.db.execute("DELETE FROM state WHERE k='venue'")
            board.record_run(report("Hyperliquid", "first-known"))
            self.assertEqual(board.get_state("venue"), "Hyperliquid")
            self.assertEqual(board.db.execute("SELECT COUNT(*) FROM forecasts").fetchone()[0], 2)
        finally:
            board.close()

    def test_first_claim_is_persistent_and_cannot_be_overwritten_by_another_connection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "scores.db")
            first, second = Scoreboard(path), Scoreboard(path)
            try:
                first.ensure_venue("Hyperliquid")
                second.ensure_venue("Hyperliquid")
                with self.assertRaisesRegex(ValueError, "Hyperliquid.*Binance"):
                    second.ensure_venue("Binance")
                self.assertEqual(first.get_state("venue"), "Hyperliquid")
            finally:
                first.close()
                second.close()
            reopened = Scoreboard(path)
            try:
                self.assertEqual(reopened.get_state("venue"), "Hyperliquid")
            finally:
                reopened.close()

    def test_resolve_rejects_other_venue_before_touching_forecasts(self):
        for first, second in [("Binance", "Hyperliquid"), ("Hyperliquid", "Binance")]:
            with self.subTest(first=first):
                board = Scoreboard(":memory:")
                try:
                    board.record_run(report(first))
                    with self.assertRaisesRegex(ValueError, f"{first}.*{second}"):
                        board.resolve_all(SimpleNamespace(venue=second, as_of=0))
                    self.assertEqual(board.report()["counts"], {"open": 1})
                    self.assertEqual(board.resolve_all(SimpleNamespace(venue=first, as_of=0)),
                                     {"resolved": 0, "unresolvable": 0})
                finally:
                    board.close()


if __name__ == "__main__":
    unittest.main()
