"""Swarm 2.0 phase 1: collector archive, calendar, events tools and the watcher dry-run. No network: every fetch
is a fake in the shape the Hyperliquid info endpoint returns (same pattern as test_live)."""
import datetime as dt
import gc
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cipher_swarm import collector, econ_calendar, live, watcher
from cipher_swarm.snapshot import SCHEMA, Snapshot
from cipher_swarm.tools import REGISTRY, ToolError, calendar_ahead, events_since

ROOT = Path(__file__).resolve().parents[1]
UNIVERSE = {"trading": {"tier1": ["BTCUSDT", "ETHUSDT"], "tier4": ["SUIUSDT"]}, "training_only": ["AXSUSDT"]}
T = 1_800_000_000.0 + 25 * 60  # 2027-01-15 08:25 UTC: outside the blackout


def utc(iso):
    return dt.datetime.fromisoformat(iso).replace(tzinfo=dt.timezone.utc).timestamp()


class FakeHL:
    """metaAndAssetCtxs / predictedFundings in the documented shapes. SUI is not listed."""

    def __init__(self, fail=()):
        self.calls, self.fail, self.k = [], set(fail), 0

    def __call__(self, url, body):
        self.calls.append((url, body))
        if body["type"] in self.fail:
            raise live.FetchError(f"Hyperliquid {body['type']} failed after 6 attempts: HTTP Error 429")
        self.k += 1
        if body["type"] == "metaAndAssetCtxs":
            names = ["BTC", "ETH", "AXS", "XYZ"]
            return [{"universe": [{"name": n, "szDecimals": 2, "maxLeverage": 20} for n in names]},
                    [{"openInterest": str(1000 + 10 * i + self.k), "funding": "0.0000125", "premium": "0.0003",
                      "markPx": "100.5", "oraclePx": "100.4", "dayNtlVlm": "1", "midPx": "100.5", "prevDayPx": "99",
                      "impactPxs": ["100.4", "100.6"]} for i, _ in enumerate(names)]]
        if body["type"] == "predictedFundings":
            return [[c, [["BinPerp", {"fundingRate": "0.0001", "nextFundingTime": 1_800_003_600_000}],
                         ["HlPerp", {"fundingRate": "0.00002", "nextFundingTime": 1_800_003_600_000,
                                     "fundingIntervalHours": 1}]]] for c in ("BTC", "ETH")]
        raise AssertionError(body)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.archive = os.path.join(self.dir.name, "archive.db")

    def tearDown(self):
        gc.collect()
        self.dir.cleanup()

    def q(self, sql, *args, path=None):
        db = sqlite3.connect(path or self.archive)
        try:
            return db.execute(sql, args).fetchall()
        finally:
            db.close()


class TestCollector(Base):
    def test_rows_have_event_time_and_fetched_at_and_unlisted_coins_get_no_data(self):
        api = FakeHL()
        out = collector.collect_once(self.archive, UNIVERSE, api, now=T)
        self.assertEqual(out["sources"]["metaAndAssetCtxs"], {"status": "ok", "rows": 2, "no_data": 1})
        rows = self.q("SELECT symbol, event_ts, fetched_at, open_interest, funding, premium, mark_px FROM asset_ctx ORDER BY symbol")
        self.assertEqual([r[0] for r in rows], ["BTCUSDT", "ETHUSDT"])  # training-only AXS is never collected
        self.assertTrue(all(r[1] == T and r[2] == T for r in rows))
        self.assertEqual(rows[0][4:], (0.0000125, 0.0003, 100.5))
        pred = self.q("SELECT symbol, venue, rate, interval_h, next_ts FROM predicted ORDER BY symbol")
        self.assertEqual(pred[0], ("BTCUSDT", "hyperliquid", 0.00002, 1.0, 1_800_003_600))
        gaps = self.q("SELECT symbol, source, reason FROM no_data ORDER BY source")
        self.assertEqual(gaps, [("SUIUSDT", "metaAndAssetCtxs", "not listed in the response"),
                                ("SUIUSDT", "predictedFundings", "not listed in the response")])
        self.assertTrue(all(u == live.HYPERLIQUID for u, _ in api.calls))
        self.assertEqual(sorted(b["type"] for _, b in api.calls), ["metaAndAssetCtxs", "predictedFundings"])

    def test_failed_fetch_writes_no_data_rows_and_does_not_raise(self):
        out = collector.collect_once(self.archive, UNIVERSE, FakeHL(fail={"metaAndAssetCtxs"}), now=T)
        self.assertEqual(out["sources"]["metaAndAssetCtxs"]["status"], "failed")
        self.assertEqual(out["sources"]["predictedFundings"]["status"], "ok")
        gaps = self.q("SELECT symbol, reason FROM no_data WHERE source='metaAndAssetCtxs' ORDER BY symbol")
        self.assertEqual([g[0] for g in gaps], ["BTCUSDT", "ETHUSDT", "SUIUSDT"])
        self.assertTrue(all(g[1].startswith("failed: FetchError") for g in gaps))
        self.assertEqual(self.q("SELECT status FROM fetches WHERE source='metaAndAssetCtxs'"), [("failed",)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM asset_ctx"), [(0,)])

    def test_missed_slots_are_written_explicitly(self):
        collector.collect_once(self.archive, UNIVERSE, FakeHL(), now=T)
        collector.collect_once(self.archive, UNIVERSE, FakeHL(), now=T + 1800)  # on time: nothing missed
        self.assertEqual(self.q("SELECT COUNT(*) FROM no_data WHERE reason LIKE 'missed%'"), [(0,)])
        out = collector.collect_once(self.archive, UNIVERSE, FakeHL(), now=T + 1800 + 3 * 1800)  # two runs skipped
        self.assertEqual(out["missed_slots"], 2)
        missed = self.q("SELECT DISTINCT event_ts FROM no_data WHERE reason LIKE 'missed%' ORDER BY event_ts")
        self.assertEqual([m[0] for m in missed], [T + 2 * 1800, T + 3 * 1800])
        self.assertEqual(self.q("SELECT COUNT(*) FROM no_data WHERE reason LIKE 'missed%'"), [(2 * 2 * 3,)])  # slots x sources x symbols

    def test_blackout_around_the_daily_run_makes_no_request(self):
        api = FakeHL()
        midnight = (T // 86400 + 1) * 86400
        out = collector.collect_once(self.archive, UNIVERSE, api, now=midnight + 5 * 60)  # 00:05 UTC
        self.assertEqual(api.calls, [])
        self.assertEqual(out["sources"], {s: "skipped" for s in collector.SOURCES})
        self.assertEqual(self.q("SELECT COUNT(*) FROM no_data WHERE reason LIKE 'skipped%'"), [(6,)])
        self.assertTrue(collector._in_blackout(midnight + 19 * 60))
        self.assertFalse(collector._in_blackout(midnight + 25 * 60))

    def test_cron_line_is_offset_from_the_daily_run(self):
        text = (ROOT / "collect.sh").read_text()
        line = re.search(r"^#\s+([\d,*/]+) (\S+) \* \* \*\s+cd .*collect\.sh", text, re.M)
        self.assertIsNotNone(line, "collect.sh documents its cron line")
        minutes = [int(m) for m in line.group(1).split(",")]
        self.assertEqual(len(minutes), 2)  # every 30 minutes
        self.assertEqual(line.group(2), "*")
        midnight = 86400 * 20000
        self.assertTrue(all(not collector._in_blackout(midnight + m * 60) for m in minutes))
        self.assertNotIn(5, minutes)
        self.assertIn("SWARM_COLLECT_ARCHIVE", text)
        self.assertNotIn("scores.db", text.split("set -euo")[1])

    def test_archive_is_append_only(self):
        collector.collect_once(self.archive, UNIVERSE, FakeHL(), now=T)
        db = sqlite3.connect(self.archive)
        try:
            for sql in ("UPDATE asset_ctx SET funding=1", "DELETE FROM no_data", "UPDATE fetches SET status='ok'",
                        "DELETE FROM predicted"):
                with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                    db.execute(sql)
        finally:
            db.close()

    def test_refuses_to_write_into_a_run_database_snapshot_or_scoreboard(self):
        from cipher_swarm.scoreboard import Scoreboard
        from cipher_swarm.snapshot import build_snapshot
        from cipher_swarm.store import Store
        paths = {k: os.path.join(self.dir.name, f"{k}.db") for k in ("run", "snap", "scores")}
        Store(paths["run"])
        build_snapshot(paths["snap"], {"trading": {"t": ["BTCUSDT"]}}, hours=24, as_of=T)
        Scoreboard(paths["scores"]).close()
        for k, p in paths.items():
            with self.subTest(db=k):
                before = os.path.getsize(p)
                with self.assertRaisesRegex(ValueError, "not a collector archive"):
                    collector.collect_once(p, UNIVERSE, FakeHL(), now=T)
                self.assertEqual(os.path.getsize(p), before)

    def test_reuses_the_exporters_fetch_and_retry_settings(self):
        self.assertIs(collector.collect_once.__defaults__[0], live.http_fetch)
        calls = []

        def opener(req, timeout):  # one 429, then the documented shape: the exporter's retry path does the work
            import email.message, io, urllib.error
            calls.append(json.loads(req.data))
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many", email.message.Message(), io.BytesIO())

            class R(io.BytesIO):
                def __enter__(self): return self
                def __exit__(self, *a): return False
            return R(json.dumps(FakeHL()(live.HYPERLIQUID, json.loads(req.data))).encode())

        waits = []
        fetch = lambda url, body: live.http_fetch(url, body, sleep=waits.append, opener=opener)
        out = collector.collect_once(self.archive, UNIVERSE, fetch, now=T)
        self.assertEqual(out["sources"]["metaAndAssetCtxs"]["status"], "ok")
        self.assertTrue(waits and waits[0] >= live.BACKOFF_START_S * 0.99)


class TestSnapshotLog(Base):
    def export(self, now_s, **kw):
        from test_live import FakeAPI
        p = os.path.join(self.dir.name, f"snap-{int(now_s)}.db")
        live.export_snapshot(p, UNIVERSE, hours=300, fetch=FakeAPI(400), now_ms=int(now_s * 1000), pause=0, **kw)
        return p

    def fill_archive(self, start, n):
        for k in range(n):
            collector.collect_once(self.archive, UNIVERSE, FakeHL(), now=start + k * 1800)

    def test_export_copies_only_rows_fetched_by_as_of(self):
        from test_live import NOW
        as_of = (NOW // 3_600_000) * 3600
        self.fill_archive(as_of - 6 * 3600 + 60, 14)  # the last two runs are after as_of (during the export hour)
        p = self.export(NOW / 1000, archive=self.archive)
        snap = Snapshot(p)
        try:
            self.assertEqual(snap.as_of, as_of)
            n = snap._db.execute("SELECT COUNT(*), MAX(fetched_at) FROM log_asset_ctx").fetchone()
            self.assertEqual(n[0], 12 * 2)
            self.assertLessEqual(n[1], as_of)
            self.assertEqual(json.loads(snap.meta["log_counts"])["asset_ctx"], 24)
            ev = events_since(snap, "BTCUSDT", 24)
            self.assertEqual(ev["observations"], 12)
            self.assertEqual(ev["no_data_rows"], 0)
            self.assertLessEqual(ev["last_fetched_at"], as_of)
            self.assertTrue(ev["rows"][0].startswith("log_asset_ctx:"))
            sui = events_since(snap, "SUIUSDT", 24)
            self.assertEqual((sui["observations"], sui["no_data_rows"]), (0, 24))  # a hole is reported, not hidden
            self.assertEqual(sui["no_data_reasons"], ["not listed in the response"])
        finally:
            snap.close()

    def test_live_and_cutoff_views_agree_and_earlier_cutoffs_see_less(self):
        from test_live import NOW
        as_of = (NOW // 3_600_000) * 3600
        self.fill_archive(as_of - 6 * 3600 + 60, 14)
        p = self.export(NOW / 1000, archive=self.archive)
        full, cut, early = Snapshot(p), Snapshot(p, cutoff=as_of), Snapshot(p, cutoff=as_of - 3 * 3600)
        try:
            for s in ("BTCUSDT", "SUIUSDT"):
                self.assertEqual(events_since(full, s, 24), events_since(cut, s, 24))
            self.assertEqual(events_since(early, "BTCUSDT", 24)["observations"], 6)
            self.assertTrue(all(r[3] <= early.as_of for r in early.log("log_asset_ctx", "BTCUSDT", 0)))
        finally:
            for s in (full, cut, early):
                s.close()

    def test_without_archive_or_calendar_the_tools_refuse(self):
        from test_live import NOW
        snap = Snapshot(self.export(NOW / 1000))
        try:
            with self.assertRaisesRegex(ToolError, "no collector log"):
                events_since(snap, "BTCUSDT")
            with self.assertRaisesRegex(ToolError, "no calendar"):
                calendar_ahead(snap, "BTCUSDT")
            self.assertNotIn("log_counts", snap.meta)
        finally:
            snap.close()

    def test_old_snapshot_without_the_new_tables_still_opens(self):
        p = os.path.join(self.dir.name, "old.db")
        db = sqlite3.connect(p)
        db.executescript(SCHEMA.split("CREATE TABLE log_asset_ctx")[0])
        db.executemany("INSERT INTO meta VALUES (?,?)", [("snapshot_id", "old"), ("as_of", str(T))])
        db.commit()
        db.close()
        snap = Snapshot(p)
        try:
            self.assertEqual(snap.log("log_asset_ctx", "BTCUSDT", 0), [])
            self.assertFalse(snap.has_log() or snap.has_calendar())
            with self.assertRaises(ToolError):
                events_since(snap, "BTCUSDT")
        finally:
            snap.close()

    def test_tools_are_registered_but_given_to_no_role(self):
        from cipher_swarm.rules import TOPIC_TOOL
        self.assertIn("events_since", REGISTRY)
        self.assertIn("calendar_ahead", REGISTRY)
        self.assertNotIn("events_since", TOPIC_TOOL.values())
        self.assertNotIn("calendar_ahead", TOPIC_TOOL.values())


class TestCalendar(Base):
    def test_rows_are_deterministic_and_carry_source_and_known_since(self):
        rows = econ_calendar.rows()
        self.assertEqual(rows, econ_calendar.rows())
        self.assertEqual(len({r[0] for r in rows}), len(rows))
        for r in rows:
            row = dict(zip(econ_calendar.COLUMNS, r))
            self.assertIn(row["status"], ("sourced", "sourced_by_rule"))
            self.assertTrue(row["source"])
            self.assertEqual(row["known_since"], utc(econ_calendar.RETRIEVED + "T00:00"))
            if row["status"] == "sourced":
                self.assertIn("https://www.", row["source"])
        kinds = {r[1] for r in rows}
        self.assertEqual(kinds, {"fomc", "cpi", "opex_m", "opex_q"})
        self.assertTrue(all(r[6] == "sourced_by_rule" for r in rows if r[1].startswith("opex")))  # a rules page, not dates

    def test_dates_match_the_primary_pages(self):
        ids = {r[0]: r for r in econ_calendar.rows()}
        self.assertEqual(ids["fomc:2026-10"][3], utc("2026-10-28T00:00"))
        self.assertEqual(ids["fomc:2026-10"][4], "day")
        self.assertIn("tentative", ids["fomc:2027-06"][8])
        self.assertEqual(ids["fomc:2027-06"][3], utc("2027-06-09T00:00"))
        self.assertEqual(ids["cpi:2026-10"][3], utc("2026-11-10T13:30"))  # 08:30 EST
        self.assertEqual(ids["cpi:2026-09"][3], utc("2026-10-14T12:30"))  # 08:30 EDT
        self.assertEqual(sum(1 for r in ids if r.startswith("fomc:2026")), 8)

    def test_options_expiry_rule(self):
        self.assertEqual(econ_calendar.last_friday(2026, 12), dt.date(2026, 12, 25))
        self.assertEqual(econ_calendar.last_friday(2026, 10), dt.date(2026, 10, 30))
        self.assertEqual(econ_calendar.last_friday(2027, 4), dt.date(2027, 4, 30))
        ids = {r[0] for r in econ_calendar.rows()}
        self.assertIn("opex_q:2026-12-25", ids)
        self.assertIn("opex_m:2026-10-30", ids)

    def calendar_snapshot(self, as_of):
        p = os.path.join(self.dir.name, f"cal-{int(as_of)}.db")
        db = sqlite3.connect(p)
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO meta VALUES (?,?)", [("snapshot_id", "cal"), ("as_of", str(as_of))])
        db.executemany(f"INSERT INTO calendar VALUES ({','.join('?' * len(econ_calendar.COLUMNS))})", econ_calendar.rows())
        db.commit()
        db.close()
        return Snapshot(p)

    def test_calendar_ahead_is_point_in_time_sourced_and_scoped(self):
        snap = self.calendar_snapshot(utc("2026-10-26T00:00"))
        try:
            out = calendar_ahead(snap, "BTCUSDT", 168)
            self.assertEqual([e["id"] for e in out["events"]], ["fomc:2026-10", "opex_m:2026-10-30"])
            self.assertEqual([e["basis"] for e in out["events"]], ["page", "rule"])
            self.assertEqual(out["unsourced_skipped"], 0)
            self.assertEqual([e["id"] for e in calendar_ahead(snap, "SUIUSDT", 168)["events"]], ["fomc:2026-10"])  # opex scope is BTC, ETH
            self.assertEqual(calendar_ahead(snap, "BTCUSDT", 168), calendar_ahead(snap, "BTCUSDT", 168))
        finally:
            snap.close()
        snap = self.calendar_snapshot(utc("2026-10-28T10:00"))  # during the decision day: still ahead
        try:
            self.assertEqual([e["id"] for e in calendar_ahead(snap, "ETHUSDT", 24)["events"]], ["fomc:2026-10"])
        finally:
            snap.close()
        snap = self.calendar_snapshot(utc("2026-10-10T00:00"))  # before the rows were known: nothing shows
        try:
            out = calendar_ahead(snap, "BTCUSDT", 168)
            self.assertEqual((out["n"], out["unsourced_skipped"]), (0, 0))
        finally:
            snap.close()

    def test_export_includes_calendar_on_request(self):
        from test_live import FakeAPI, NOW
        p = os.path.join(self.dir.name, "s.db")
        live.export_snapshot(p, UNIVERSE, hours=300, fetch=FakeAPI(400), now_ms=NOW, pause=0, calendar=True)
        snap = Snapshot(p)
        try:
            self.assertEqual(snap.meta["calendar_digest"], econ_calendar.digest())
            self.assertTrue(snap.has_calendar())
        finally:
            snap.close()


def planted_snapshot(path, as_of, hours=24 * 230, shocks=12, seed=3):
    """Two symbols of calm hourly bars; on BTC, `shocks` 1-hour jumps each followed by 24h of tripled volatility."""
    rng = random.Random(seed)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    shock_at = set(rng.sample(range(400, hours - 30), shocks))
    for sym in ("BTCUSDT", "ETHUSDT"):
        p, rows, hot = 100.0, [], 0
        for i in range(hours):
            sd = 0.004 * (3 if hot else 1)
            hot = max(0, hot - 1)
            r = rng.gauss(0, sd)
            if sym == "BTCUSDT" and i in shock_at:
                r, hot = 0.06, 24
            o, p = p, p * math.exp(r)
            rows.append((sym, int(as_of - (hours - i) * 3600), o, max(o, p), min(o, p), p, 1000.0))
        db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO meta VALUES (?,?)", [("snapshot_id", "planted"), ("as_of", str(as_of))])
    db.commit()
    db.close()
    return len(shock_at)


class TestWatcherDryRun(Base):
    def setUp(self):
        super().setUp()
        self.snap = os.path.join(self.dir.name, "planted.db")
        self.as_of = 1_800_000_000.0
        self.shocks = planted_snapshot(self.snap, self.as_of)

    def run_dry(self, **over):
        rules = watcher.load_rules()
        rules.update(over)
        return watcher.dry_run(self.snap, ["BTCUSDT", "ETHUSDT"], rules, 200)

    def test_rules_file_is_versioned_and_digested(self):
        rules = watcher.load_rules()
        self.assertIsInstance(rules["version"], int)
        for k in ("cooldown_h", "daily_cap", "outcome", "kill", "rules"):
            self.assertIn(k, rules)
        rep = self.run_dry()
        self.assertEqual(rep["rules_digest"], watcher.rules_digest(rules))
        self.assertEqual(rep["rules_version"], rules["version"])
        self.assertIs(rep["starts_runs"], False)
        self.assertIn("oi_jump", rep["not_evaluated"])

    def test_planted_shocks_fire_and_beat_the_base_rate(self):
        rep = self.run_dry()
        self.assertEqual(rep, self.run_dry())  # deterministic
        self.assertGreaterEqual(rep["by_rule"]["ret1h_z"]["triggers"], 0.6 * self.shocks * 200 / 230)
        self.assertGreater(rep["lift"], 3)
        self.assertGreater(rep["precision_wilson95"][0], rep["base_rate"])
        self.assertFalse(rep["kill"]["triggered"], rep["kill"])
        self.assertEqual(rep["per_symbol"]["ETHUSDT"]["triggers"], 0)

    def test_cooldown_and_daily_cap_hold(self):
        rules = watcher.load_rules()
        loose = [dict(r, z=1.0) if r["kind"] == "abs_return_z" else r for r in rules["rules"]]
        rep = self.run_dry(rules=loose, cooldown_h=3, daily_cap=4)
        self.assertGreater(rep["dropped_by_cooldown"] + rep["dropped_by_daily_cap"], 0)
        self.assertLessEqual(rep["triggers"], 4 * 200)
        self.assertTrue(rep["kill"]["triggered"])  # fires on most days: the kill rule says so
        self.assertTrue(any("of days" in r for r in rep["kill"]["reasons"]))
        # re-derive the fire times and check cooldown per symbol and cap per day directly
        trig = rep["trigger_log"]
        by_sym = {}
        for x in trig:
            by_sym.setdefault(x["symbol"], []).append(x["t"])
        for ts in by_sym.values():
            self.assertTrue(all(b - a >= 3 * 3600 for a, b in zip(ts, ts[1:])))
        days = {}
        for x in trig:
            days[int(x["t"] // 86400)] = days.get(int(x["t"] // 86400), 0) + 1
        self.assertLessEqual(max(days.values()), 4)

    def test_dry_run_loads_no_model_code(self):
        code = ("import sys, json; from cipher_swarm import watcher; "
                f"watcher.dry_run({self.snap!r}, ['BTCUSDT'], None, 30); "
                "print(json.dumps(sorted(m for m in sys.modules if m.startswith('cipher_swarm'))))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        mods = json.loads(out.stdout.strip().splitlines()[-1])
        for banned in ("cipher_swarm.llm", "cipher_swarm.agent", "cipher_swarm.worker", "cipher_swarm.supervisor",
                       "cipher_swarm.roles"):
            self.assertNotIn(banned, mods)

    def test_cli_entry(self):
        from cipher_swarm.cli import main
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(main(["watch-dryrun", "--snapshot", self.snap, "--symbols", "BTCUSDT,ETHUSDT"]), 0)
        self.assertEqual(json.loads(buf.getvalue())["kind"], "watcher_dry_run")


if __name__ == "__main__":
    unittest.main()
