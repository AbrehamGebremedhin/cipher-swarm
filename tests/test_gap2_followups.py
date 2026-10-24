"""Gap 2 follow-ups: how far past as_of a stamped predicted funding value may have been observed, and the option to
take it from the collector archive (fetched_at <= as_of) with the export-time value as the fallback. Offline: the
fake API of test_live and a hand-filled collector archive."""
import gc
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from cipher_swarm import collector, live
from cipher_swarm.snapshot import Snapshot

from test_live import NOW, UNIVERSE, FakeAPI

AS_OF = (NOW // 3_600_000) * 3600  # 1_800_000_000: the export moment floored to the hour
SYMS = ["BTCUSDT", "ETHUSDT", "SUIUSDT"]  # SUI is not listed on Hyperliquid in the fake


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.archive = os.path.join(self.dir.name, "archive.db")
        collector.open_archive(self.archive).close()

    def tearDown(self):
        gc.collect()
        self.dir.cleanup()

    def put(self, sym, fetched_at, rate, next_ts=AS_OF + 3600, interval_h=1.0, venue="hyperliquid"):
        db = sqlite3.connect(self.archive)
        db.execute("INSERT INTO predicted(fetch_id, symbol, event_ts, fetched_at, venue, rate, interval_h, next_ts) "
                   "VALUES (1,?,?,?,?,?,?,?)", (sym, fetched_at, fetched_at, venue, rate, interval_h, next_ts))
        db.commit()
        db.close()

    def export(self, name="s.db", api=None, **kw):
        p = os.path.join(self.dir.name, name)
        kw.setdefault("hours", 300)
        live.export_snapshot(p, UNIVERSE, fetch=api or FakeAPI(400), now_ms=NOW, pause=0, **kw)
        return p

    def meta(self, p):
        db = sqlite3.connect(p)
        try:
            return dict(db.execute("SELECT k, v FROM meta"))
        finally:
            db.close()

    def predicted(self, p, view_cutoff=None):
        snap = Snapshot(p, cutoff=view_cutoff)
        try:
            return {s: snap.predicted_funding(s, 100) for s in SYMS}
        finally:
            snap.close()


class TestShiftBound(Base):
    def test_a_normal_export_is_within_the_documented_bound(self):
        p = self.export()
        shift = float(self.meta(p)["predicted_observed_at"]) - AS_OF
        self.assertEqual(shift, NOW // 1000 - AS_OF)  # 1234 s: the fake export started 20 minutes into the hour
        self.assertGreaterEqual(shift, 0)
        self.assertLessEqual(shift, live.PREDICTED_MAX_SHIFT_S)
        self.assertEqual(live.PREDICTED_MAX_SHIFT_S, 3600)
        self.assertIn("PREDICTED_MAX_SHIFT_S", live.__doc__)  # documented
        self.assertTrue(all(r[0] == AS_OF for rows in self.predicted(p).values() for r in rows))
        self.assertNotIn("predicted_dropped", self.meta(p))

    def test_an_observation_past_the_bound_is_dropped_not_stamped(self):
        class LateEth(FakeAPI):
            def __call__(self, url, body):
                out = super().__call__(url, body)
                if isinstance(out, dict) and out.get("symbol") == "ETHUSDT" and "lastFundingRate" in out:
                    out["time"] = NOW + 2 * 3_600_000  # observed two hours after the export began
                return out

        p = self.export(api=LateEth(400))
        meta = self.meta(p)
        pred = self.predicted(p)
        self.assertEqual(sorted(r[1] for r in pred["ETHUSDT"]), ["hyperliquid"])  # its Binance estimate is gone
        self.assertEqual(sorted(r[1] for r in pred["BTCUSDT"]), ["binance", "hyperliquid"])
        self.assertEqual(meta["predicted_dropped"], "1")
        shift = float(meta["predicted_observed_at"]) - AS_OF
        self.assertLessEqual(shift, live.PREDICTED_MAX_SHIFT_S)  # without the enforcement this is 8434 s

    def test_the_bound_is_what_decides_it(self):
        with mock.patch.object(live, "PREDICTED_MAX_SHIFT_S", 1000):  # the fake export's own shift is 1234 s
            p = self.export()
        meta = self.meta(p)
        self.assertTrue(all(not rows for rows in self.predicted(p).values()))
        self.assertNotIn("predicted_observed_at", meta)
        self.assertEqual(int(meta["predicted_dropped"]), 5)  # BTC and ETH: Binance + Hyperliquid, and SUI: Binance


class TestPredictedFromArchive(Base):
    def test_latest_row_at_or_before_as_of_is_used_at_its_real_time(self):
        self.put("BTCUSDT", AS_OF - 5400, 0.0000011)      # older than the max age: not eligible
        self.put("BTCUSDT", AS_OF - 1800, 0.0000022)
        self.put("BTCUSDT", AS_OF - 600, 0.0000033)       # the one to use
        self.put("BTCUSDT", AS_OF + 300, 0.0000044)       # fetched after as_of: never visible
        self.put("ETHUSDT", AS_OF - 900, 0.0000055)
        p = self.export(archive=self.archive, predicted_from_archive=True)
        pred = self.predicted(p)
        hl = {s: [r for r in rows if r[1] == "hyperliquid"] for s, rows in pred.items()}
        self.assertEqual(hl["BTCUSDT"], [(AS_OF - 600, "hyperliquid", 0.0000033, 1.0, AS_OF + 3600)])
        self.assertEqual(hl["ETHUSDT"], [(AS_OF - 900, "hyperliquid", 0.0000055, 1.0, AS_OF + 3600)])
        self.assertEqual(hl["SUIUSDT"], [])
        self.assertEqual(self.meta(p)["predicted_sources"], '{"archive": 2, "export": 0, "none": 1}')
        # nothing is shifted: every archived row is stamped at or before as_of, and Binance rows keep the old path
        self.assertTrue(all(r[0] <= AS_OF for rows in hl.values() for r in rows))
        self.assertTrue(all(r[0] == AS_OF for rows in pred.values() for r in rows if r[1] == "binance"))
        self.assertEqual(predicted_rows(pred), predicted_rows(self.predicted(p, view_cutoff=AS_OF)))  # live == cutoff view
        early = self.predicted(p, view_cutoff=AS_OF - 3600)
        self.assertTrue(all(r[1] != "hyperliquid" for rows in early.values() for r in rows))  # not known an hour earlier

    def test_falls_back_to_the_export_time_value(self):
        self.put("BTCUSDT", AS_OF + 300, 0.0000044)                        # only after as_of
        self.put("ETHUSDT", AS_OF - 7200, 0.0000055)                       # too old
        self.put("ETHUSDT", AS_OF - 600, 0.0000066, next_ts=AS_OF - 100)   # its settlement has already happened
        p = self.export(archive=self.archive, predicted_from_archive=True)
        hl = {s: [r for r in rows if r[1] == "hyperliquid"] for s, rows in self.predicted(p).items()}
        for s in ("BTCUSDT", "ETHUSDT"):  # the fake API's own Hyperliquid prediction, stamped at as_of
            self.assertEqual(hl[s], [(AS_OF, "hyperliquid", 0.0000125, 1.0, (NOW + 3_600_000) // 1000)], s)
        self.assertEqual(self.meta(p)["predicted_sources"], '{"archive": 0, "export": 2, "none": 1}')

    def test_mixed_archive_and_fallback(self):
        self.put("BTCUSDT", AS_OF - 600, 0.0000033)
        p = self.export(archive=self.archive, predicted_from_archive=True)
        hl = {s: [r for r in rows if r[1] == "hyperliquid"] for s, rows in self.predicted(p).items()}
        self.assertEqual(hl["BTCUSDT"][0][:3], (AS_OF - 600, "hyperliquid", 0.0000033))
        self.assertEqual(hl["ETHUSDT"][0][:3], (AS_OF, "hyperliquid", 0.0000125))
        self.assertEqual(self.meta(p)["predicted_sources"], '{"archive": 1, "export": 1, "none": 1}')

    def test_an_empty_archive_gives_exactly_the_old_path(self):
        old = self.predicted(self.export("old.db"))
        new = self.predicted(self.export("new.db", archive=self.archive, predicted_from_archive=True))
        self.assertEqual(old, new)

    def test_without_the_option_the_archive_does_not_change_predicted_funding(self):
        self.put("BTCUSDT", AS_OF - 600, 0.0000033)
        old = self.predicted(self.export("old.db"))
        new = self.predicted(self.export("new.db", archive=self.archive))
        self.assertEqual(old, new)
        self.assertNotIn("predicted_sources", self.meta(os.path.join(self.dir.name, "new.db")))

    def test_the_option_needs_an_archive(self):
        with self.assertRaisesRegex(ValueError, "needs an archive"):
            self.export(predicted_from_archive=True)
        from cipher_swarm.cli import main
        with self.assertRaises(SystemExit):
            main(["snapshot", "--source", "live", "--predicted-from-archive", "--out", os.path.join(self.dir.name, "x.db")])

    def test_a_historical_snapshot_gets_a_real_point_in_time_value(self):
        self.put("BTCUSDT", AS_OF - 600, 0.0000033)
        self.put("BTCUSDT", AS_OF + 300, 0.0000044)
        plain = self.predicted(self.export("plain.db", historical=True))
        self.assertTrue(all(not rows for rows in plain.values()))  # the old path has nothing for a past as_of
        p = self.export("hist.db", historical=True, archive=self.archive, predicted_from_archive=True)
        hl = [r for r in self.predicted(p)["BTCUSDT"]]
        self.assertEqual(hl, [(AS_OF - 600, "hyperliquid", 0.0000033, 1.0, AS_OF + 3600)])


def predicted_rows(pred):
    return {s: list(rows) for s, rows in pred.items()}


if __name__ == "__main__":
    unittest.main()
