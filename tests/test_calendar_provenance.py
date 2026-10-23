"""Calendar provenance: Deribit expiries are sourced_by_rule (rules, not a date list); FOMC/CPI known_since stays
the retrieval date; an optional lead-time assumption is labelled everywhere and skips events whose date changed
between retrievals. No publication date is ever invented."""
import copy
import datetime as dt
import gc
import os
import sqlite3
import tempfile
import unittest

from cipher_swarm import econ_calendar as E
from cipher_swarm import live
from cipher_swarm.snapshot import SCHEMA, Snapshot
from cipher_swarm.tools import calendar_ahead

from test_live import NOW, UNIVERSE, FakeAPI

COL = {c: i for i, c in enumerate(E.COLUMNS)}


def ts(iso):
    return int(dt.datetime.fromisoformat(iso).replace(tzinfo=dt.timezone.utc).timestamp())


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        gc.collect()
        self.dir.cleanup()

    def snapshot(self, as_of_iso, lead=None, retrievals=None):
        """A snapshot holding the calendar as built with the given lead assumption, viewed at as_of."""
        p = os.path.join(self.dir.name, f"cal-{as_of_iso}-{lead}.db")
        db = sqlite3.connect(p)
        db.executescript(SCHEMA)
        meta = [("snapshot_id", "cal"), ("as_of", str(float(ts(as_of_iso))))]
        if lead is not None:
            meta += [("calendar_assumption", f"lead_time_assumption_days={lead:g}"),
                     ("calendar_excluded_date_changed", str(E.changed_keys(retrievals)).replace("'", '"'))]
        db.executemany("INSERT INTO meta VALUES (?,?)", meta)
        db.executemany(f"INSERT INTO calendar VALUES ({','.join('?' * len(E.COLUMNS))})", E.rows(lead, retrievals))
        db.commit()
        db.close()
        return Snapshot(p)


def moved(retrievals, key, new_iso):
    """The same retrievals plus a third in which `key` has a different date."""
    third = copy.deepcopy(retrievals[-1])
    third.update(seq=3, retrieved="2026-11-02", retrieved_at=None)
    third["events"][key] = new_iso
    return retrievals + [third]


class TestDeribitRows(Base):
    def test_expiry_rows_are_sourced_by_rule_with_the_rule_and_the_page(self):
        opex = [r for r in E.rows() if r[COL["kind"]].startswith("opex")]
        self.assertEqual(len(opex), 24)
        for r in opex:
            self.assertEqual(r[COL["status"]], "sourced_by_rule")
            self.assertEqual(r[COL["note"]], E.OPEX_RULE)
            self.assertIn("08:00 UTC", r[COL["note"]])
            self.assertIn("last Friday", r[COL["note"]])
            self.assertIn(E.DERIBIT_URL, r[COL["source"]])
            self.assertIn("rules, not a date list", r[COL["source"]])
            self.assertEqual(dt.datetime.fromtimestamp(r[COL["event_ts"]], dt.timezone.utc).weekday(), 4)  # a Friday
            self.assertEqual(dt.datetime.fromtimestamp(r[COL["event_ts"]], dt.timezone.utc).hour, 8)
        kinds = {r[COL["id"]]: r[COL["kind"]] for r in opex}
        self.assertEqual(kinds["opex_q:2026-12-25"], "opex_q")
        self.assertEqual(kinds["opex_m:2026-11-27"], "opex_m")

    def test_code_and_docs_say_the_page_gives_rules_not_dates(self):
        self.assertIn("rules, not a date list", E.__doc__)
        from pathlib import Path
        docs = (Path(__file__).resolve().parents[1] / "docs" / "SWARM2.md").read_text()
        self.assertIn("rules, not a date list", docs)
        self.assertIn("sourced_by_rule", docs)

    def test_the_tool_shows_rule_based_events_as_such(self):
        snap = self.snapshot("2026-10-26T00:00")
        try:
            out = calendar_ahead(snap, "BTCUSDT", 168)
            by = {e["id"]: e for e in out["events"]}
            self.assertEqual(by["opex_m:2026-10-30"]["status"], "sourced_by_rule")
            self.assertEqual(by["opex_m:2026-10-30"]["basis"], "rule")
            self.assertEqual(by["fomc:2026-10"]["basis"], "page")
            self.assertEqual(out["unsourced_skipped"], 0)
            self.assertIsNone(out["assumption"])
            self.assertNotIn("assumption_note", out)
        finally:
            snap.close()


class TestKnownSince(Base):
    def test_default_known_since_is_a_retrieval_date_and_nothing_is_invented(self):
        rows = E.rows()
        self.assertEqual({r[COL["known_since"]] for r in rows}, {ts("2026-10-23T00:00")})
        self.assertTrue(all(r[COL["assumption"]] == "" and r[COL["date_changed"]] == 0 for r in rows))

    def test_a_replay_before_the_retrieval_sees_nothing_by_default(self):
        snap = self.snapshot("2026-01-10T00:00")
        try:
            self.assertEqual(calendar_ahead(snap, "BTCUSDT", 168)["n"], 0)  # the CPI of 13 Jan was public, but not known to us
        finally:
            snap.close()

    def test_the_two_real_retrievals_agree(self):
        self.assertEqual(len(E.RETRIEVALS), 2)
        self.assertEqual(E.changed_keys(), [])
        self.assertEqual(E.RETRIEVALS[0]["events"], E.RETRIEVALS[1]["events"])
        self.assertEqual(E.RETRIEVALS[0]["retrieved"], E.RETRIEVED)

    def test_a_changed_date_is_known_from_the_retrieval_that_showed_the_new_date(self):
        rt = moved(E.RETRIEVALS, "fomc:2026-10", "2026-10-29T00:00")
        self.assertEqual(E.changed_keys(rt), ["fomc:2026-10"])
        row = next(r for r in E.rows(retrievals=rt) if r[COL["id"]] == "fomc:2026-10")
        self.assertEqual(row[COL["event_ts"]], ts("2026-10-29T00:00"))
        self.assertEqual(row[COL["known_since"]], ts("2026-11-02T00:00"))  # not the earlier retrieval: that showed 10-28
        self.assertEqual(row[COL["date_changed"]], 1)
        self.assertIn("DATE CHANGED", row[COL["note"]])
        others = [r for r in E.rows(retrievals=rt) if r[COL["id"]] != "fomc:2026-10"]
        self.assertTrue(all(r[COL["date_changed"]] == 0 for r in others))


class TestLeadTimeAssumption(Base):
    def test_default_is_none_and_the_rows_are_unchanged_by_the_parameter(self):
        self.assertEqual(E.rows(), E.rows(None))
        self.assertEqual(E.digest(), E.digest(None))
        self.assertNotEqual(E.digest(), E.digest(7))

    def test_known_since_becomes_the_earlier_of_retrieval_and_event_minus_lead(self):
        rows = {r[COL["id"]]: r for r in E.rows(7)}
        past = rows["cpi:2025-12"]  # 2026-01-13T13:30Z
        self.assertEqual(past[COL["known_since"]], ts("2026-01-06T13:30"))
        future = rows["cpi:2026-12"]  # 2027-01-13: 7 days before is after the retrieval, so the retrieval date stands
        self.assertEqual(future[COL["known_since"]], ts("2026-10-23T00:00"))
        self.assertTrue(all(r[COL["known_since"]] <= ts("2026-10-23T00:00") for r in rows.values()))
        self.assertTrue(all(r[COL["assumption"]] == "lead_time_assumption_days=7" for r in rows.values()))
        self.assertEqual(len(rows), len(E.rows()))  # nothing changed between the real retrievals: nothing excluded

    def test_bad_values_are_refused(self):
        for bad in (0, -1, 366, True, "7"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                E.rows(bad)

    def test_events_whose_date_changed_are_excluded_when_the_assumption_is_used(self):
        rt = moved(E.RETRIEVALS, "cpi:2026-11", "2026-12-11T13:30")
        with_assumption = {r[COL["id"]] for r in E.rows(7, rt)}
        without = {r[COL["id"]] for r in E.rows(None, rt)}
        self.assertNotIn("cpi:2026-11", with_assumption)
        self.assertIn("cpi:2026-11", without)  # flagged, not dropped, when no assumption is made
        self.assertEqual(without - with_assumption, {"cpi:2026-11"})

    def test_every_result_built_with_it_is_labelled_an_assumption(self):
        snap = self.snapshot("2026-01-10T00:00", lead=7)
        try:
            out = calendar_ahead(snap, "BTCUSDT", 168)
            self.assertEqual([e["id"] for e in out["events"]], ["cpi:2025-12"])  # visible only because of the assumption
            self.assertEqual(out["assumption"], "lead_time_assumption_days=7")
            self.assertTrue(out["assumption_note"].startswith("ASSUMPTION"))
            self.assertIn("not to a publication date", out["assumption_note"])
        finally:
            snap.close()

    def test_the_label_and_exclusions_reach_the_snapshot_meta_through_the_exporter(self):
        p = os.path.join(self.dir.name, "s.db")
        live.export_snapshot(p, UNIVERSE, hours=300, fetch=FakeAPI(400), now_ms=NOW, pause=0, calendar=True,
                             lead_time_assumption_days=7)
        snap = Snapshot(p)
        try:
            self.assertEqual(snap.meta["calendar_assumption"], "lead_time_assumption_days=7")
            self.assertEqual(snap.meta["calendar_excluded_date_changed"], "[]")
            self.assertEqual(snap.meta["calendar_digest"], E.digest(7))
            self.assertEqual(calendar_ahead(snap, "BTCUSDT", 24 * 400)["assumption"], "lead_time_assumption_days=7")
        finally:
            snap.close()
        plain = os.path.join(self.dir.name, "plain.db")
        live.export_snapshot(plain, UNIVERSE, hours=300, fetch=FakeAPI(400), now_ms=NOW, pause=0, calendar=True)
        snap = Snapshot(plain)
        try:
            self.assertNotIn("calendar_assumption", snap.meta)
            self.assertIsNone(calendar_ahead(snap, "BTCUSDT", 24 * 400)["assumption"])
        finally:
            snap.close()
        with self.assertRaisesRegex(ValueError, "needs calendar"):
            live.export_snapshot(os.path.join(self.dir.name, "x.db"), UNIVERSE, fetch=FakeAPI(400), now_ms=NOW, pause=0,
                                 lead_time_assumption_days=7)

    def test_cli_flag_needs_the_calendar(self):
        from cipher_swarm.cli import main
        with self.assertRaises(SystemExit):
            main(["snapshot", "--source", "live", "--lead-time-assumption-days", "7", "--out",
                  os.path.join(self.dir.name, "x.db")])


if __name__ == "__main__":
    unittest.main()
