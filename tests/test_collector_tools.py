"""tools/collector_check.py, tools/collector_digest.py and tools/morning_check.py, on hand-built archives with known gaps.
They must be read-only: every test that runs one compares the whole directory tree (names, sizes, mtimes, hashes)
before and after, which also catches a stray -shm or -wal file."""
import ast
import contextlib
import datetime as dt
import gc
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import collector_check as cc  # noqa: E402
import collector_digest as cd  # noqa: E402
import morning_check as mc  # noqa: E402

from cipher_swarm import collector  # noqa: E402  (only to build archives with the real schema and triggers)
from cipher_swarm.scoreboard import Scoreboard  # noqa: E402


def ts(iso):
    d = dt.datetime.fromisoformat(iso)
    return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp()


def slot(day, hh, mm):
    return ts(f"{day}T{hh:02d}:{mm:02d}:00+00:00") + 3  # cron fires at the slot; the run records its time 3 s later


def tree(root):
    out = {}
    for p in sorted(Path(root).rglob("*")):
        if p.is_file():
            st = p.stat()
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def build_archive(path, runs, no_data=()):
    """runs: [(fetched_at, status)]; each run writes a fetches row per source, and for an ok run two asset_ctx rows."""
    db = collector.open_archive(path)
    for t, status in runs:
        for src in collector.SOURCES:
            cur = db.execute("INSERT INTO fetches(source, fetched_at, status, detail) VALUES (?,?,?,?)",
                             (src, t, status, "boom" if status == "failed" else None))
            if status == "ok" and src == "metaAndAssetCtxs":
                for sym in ("BTCUSDT", "ETHUSDT"):
                    db.execute("INSERT INTO asset_ctx(fetch_id, symbol, event_ts, fetched_at, open_interest, funding, premium, "
                               "mark_px, oracle_px) VALUES (?,?,?,?,?,?,?,?,?)", (cur.lastrowid, sym, t, t, 1.0, 1e-5, 0.0, 1.0, 1.0))
    for t, sym, src, reason in no_data:
        db.execute("INSERT INTO no_data(fetch_id, symbol, source, event_ts, fetched_at, reason) VALUES (1,?,?,?,?,?)",
                   (sym, src, t, t, reason))
    db.close()


D1, D2, D3 = "2026-10-20", "2026-10-21", "2026-10-22"


def known_gaps_runs():
    runs = [(slot(D1, h, m), "ok") for h in range(24) for m in (25, 55)]
    missing = {(10, 25), (10, 55), (11, 25), (11, 55)}
    runs += [(slot(D2, h, m), "failed" if (h, m) == (15, 25) else "ok") for h in range(24) for m in (25, 55)
             if (h, m) not in missing]
    runs += [(slot(D3, h, m), "ok") for h in range(14) for m in (25, 55)]  # 00:25 .. 13:55
    no_data = [(slot(D2, 15, 25), s, "metaAndAssetCtxs", "failed: FetchError: x") for s in ("BTCUSDT", "ETHUSDT", "SUIUSDT")]
    no_data += [(slot(D2, 20, 25), "SUIUSDT", "predictedFundings", "not listed in the response")] * 5
    return runs, no_data


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.archive = str(self.root / "archive" / "collector.db")
        os.makedirs(self.root / "archive")

    def tearDown(self):
        gc.collect()
        self.dir.cleanup()

    def known(self):
        runs, no_data = known_gaps_runs()
        build_archive(self.archive, runs, no_data)

    def run_main(self, module, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = module.main(argv)
        return code, buf.getvalue()


class TestCollectorCheck(Base):
    NOW = ts(f"{D3}T14:50:00+00:00")

    def test_known_gaps_are_found_exactly(self):
        self.known()
        rep = cc.analyse(self.archive, self.NOW)
        days = {d["day"]: d for d in rep["days"]}
        self.assertEqual((days[D1]["fetches"], days[D1]["expected"], days[D1]["missed"]), (48, 48, 0))
        self.assertEqual((days[D2]["fetches"], days[D2]["failed"], days[D2]["expected"], days[D2]["missed"]), (44, 1, 48, 4))
        self.assertEqual((days[D3]["fetches"], days[D3]["expected"], days[D3]["missed"]), (28, 29, 1))  # slots 00:25 .. 14:25
        self.assertEqual([cc.utc(s) for s in rep["missed"]],
                         [f"{D2} 10:25Z", f"{D2} 10:55Z", f"{D2} 11:25Z", f"{D2} 11:55Z", f"{D3} 14:25Z"])
        self.assertEqual([(cc.utc(g["from"]), cc.utc(g["to"]), g["minutes"]) for g in rep["gaps"]],
                         [(f"{D2} 09:55Z", f"{D2} 12:25Z", 150)])
        self.assertAlmostEqual(rep["age_s"], self.NOW - slot(D3, 13, 55))
        self.assertEqual(rep["failed"], 1)
        nd = {(x["source"], x["kind"]): x["n"] for x in rep["no_data"]}
        self.assertEqual(nd, {("metaAndAssetCtxs", "failed"): 3, ("predictedFundings", "not listed in the response"): 5})
        self.assertEqual(rep["rows"]["fetches"], 2 * (48 + 44 + 28))
        self.assertGreater(rep["size_bytes"], 10_000)
        self.assertGreater(rep["size_per_day_bytes"], 0)
        self.assertEqual(rep["verdict"], cc.WARN)

    def test_verdicts_and_exit_codes(self):
        self.known()
        code, text = self.run_main(cc, ["--archive", self.archive, "--now", "2026-10-22T14:50:00Z"])
        self.assertEqual(code, 1)
        self.assertIn("collector check: WARN", text)
        self.assertIn("5 missed slot(s)", text)
        self.assertIn("1 gap(s) over 45 minutes", text)
        self.assertIn("2026-10-21 09:55Z -> 2026-10-21 12:25Z  (150 min)", text)
        self.assertRegex(text, r"2026-10-21 +44 \(1\) / +48 +skipped 0 +missed 4")
        self.assertIn("metaAndAssetCtxs/failed=3", text)
        self.assertIn("MB per day", text)
        code, text = self.run_main(cc, ["--archive", self.archive, "--now", "2026-10-22T17:30:00Z"])  # 3.5 h without a fetch
        self.assertEqual(code, 2)
        self.assertIn("collector check: FAIL", text)
        self.assertIn("over 2 h", text)

    def test_a_clean_day_passes(self):
        build_archive(self.archive, [(slot(D1, h, m), "ok") for h in range(24) for m in (25, 55)])
        code, text = self.run_main(cc, ["--archive", self.archive, "--now", f"{D1}T23:59:00Z"])
        self.assertEqual(code, 0, text)
        self.assertIn("collector check: PASS", text)
        self.assertIn("missed slots: 0", text)

    def test_blackout_skips_are_subtracted_from_the_expected_count(self):
        runs = [(slot(D1, 0, 5), "skipped")] + [(slot(D1, h, m), "ok") for h in range(24) for m in (5, 35) if (h, m) != (0, 5)]
        build_archive(self.archive, runs)
        rep = cc.analyse(self.archive, ts(f"{D1}T23:59:00+00:00"), minutes=(5, 35))
        day = rep["days"][0]
        self.assertEqual((day["fetches"], day["skipped"], day["expected"], day["missed"]), (47, 1, 47, 0))  # 48 slots - 1 skip
        self.assertEqual(rep["verdict"], cc.PASS)
        self.assertEqual(rep["gaps"], [])  # a skipped run is not a fetch, and the slot it covered is not missed

    def test_last_fetch_age_thresholds(self):
        build_archive(self.archive, [(slot(D1, h, m), "ok") for h in range(24) for m in (25, 55)])
        last = slot(D1, 23, 55)
        for age_min, verdict in ((20, cc.PASS), (46, cc.WARN), (119, cc.WARN), (121, cc.FAIL)):
            with self.subTest(age_min=age_min):
                self.assertEqual(cc.analyse(self.archive, last + age_min * 60)["verdict"], verdict)

    def test_unjudgeable_archives_fail(self):
        for name, make in (("missing", lambda p: None), ("not sqlite", lambda p: Path(p).write_text("hello")),
                           ("other db", lambda p: sqlite3.connect(p).executescript("CREATE TABLE t(x);")),
                           ("empty collector archive", lambda p: collector.open_archive(p).close())):
            with self.subTest(name):
                p = str(self.root / f"{name.replace(' ', '_')}.db")
                make(p)
                code, text = self.run_main(cc, ["--archive", p, "--now", f"{D1}T12:00:00Z"])
                self.assertEqual(code, 2, text)
                self.assertIn("FAIL", text)

    def test_it_writes_nothing_and_creates_no_sidecar_file(self):
        self.known()
        before = tree(self.root)
        self.run_main(cc, ["--archive", self.archive, "--now", "2026-10-22T14:50:00Z"])
        self.run_main(cc, ["--archive", str(self.root / "nope.db")])
        self.assertEqual(tree(self.root), before)
        self.assertFalse([n for n in tree(self.root) if n.endswith(("-shm", "-wal", "-journal"))])


class TestDigest(Base):
    NOW = ts(f"{D3}T14:50:00+00:00")

    def independent(self, day):
        """The documented algorithm, written again with plain sqlite and no shared code."""
        lo = ts(f"{day}T00:00:00+00:00")
        h, n = hashlib.sha256(), 0
        db = sqlite3.connect(self.archive)
        for t in ("fetches", "asset_ctx", "predicted", "no_data"):
            rows = db.execute(f"SELECT * FROM {t} WHERE fetched_at >= ? AND fetched_at < ? ORDER BY id", (lo, lo + 86400)).fetchall()
            if rows:
                h.update(f"\x00{t}\x00".encode())
            for r in rows:
                h.update(json.dumps(list(r), separators=(",", ":")).encode() + b"\n")
                n += 1
        db.close()
        return h.hexdigest(), n

    def test_digests_match_the_documented_algorithm_and_mark_the_open_day(self):
        self.known()
        out = {d["day"]: d for d in cd.digests(self.archive, self.NOW)}
        self.assertEqual(sorted(out), [D1, D2, D3])
        for day in (D1, D2, D3):
            self.assertEqual((out[day]["sha256"], out[day]["rows"]), self.independent(day), day)
        self.assertEqual([out[d]["open"] for d in (D1, D2, D3)], [False, False, True])
        self.assertEqual(cd.digests(self.archive, self.NOW), cd.digests(self.archive, self.NOW))  # stable

    def mutate(self, sql, *args):
        db = sqlite3.connect(self.archive)
        for t in ("fetches", "asset_ctx", "predicted", "no_data"):  # the archive forbids edits: drop its triggers, as an attacker would
            for op in ("update", "delete"):
                db.execute(f"DROP TRIGGER IF EXISTS {t}_no_{op}")
        db.execute(sql, args)
        db.commit()
        db.close()

    def test_a_change_to_one_day_changes_only_that_day(self):
        self.known()
        base = {d["day"]: d["sha256"] for d in cd.digests(self.archive, self.NOW)}
        self.mutate("UPDATE asset_ctx SET funding = 0.5 WHERE fetched_at >= ? AND fetched_at < ? AND symbol = 'BTCUSDT' AND id = "
                    "(SELECT MIN(id) FROM asset_ctx WHERE fetched_at >= ?)", ts(f"{D2}T00:00:00+00:00"),
                    ts(f"{D3}T00:00:00+00:00"), ts(f"{D2}T00:00:00+00:00"))
        after = {d["day"]: d["sha256"] for d in cd.digests(self.archive, self.NOW)}
        self.assertEqual((after[D1], after[D3]), (base[D1], base[D3]))
        self.assertNotEqual(after[D2], base[D2])

    def test_deleting_or_adding_a_row_changes_the_day_and_appending_a_later_day_changes_no_earlier_one(self):
        self.known()
        base = {d["day"]: d for d in cd.digests(self.archive, self.NOW)}
        self.mutate("DELETE FROM no_data WHERE fetched_at >= ? AND fetched_at < ?", ts(f"{D2}T00:00:00+00:00"), ts(f"{D3}T00:00:00+00:00"))
        d2 = {d["day"]: d for d in cd.digests(self.archive, self.NOW)}[D2]
        self.assertNotEqual(d2["sha256"], base[D2]["sha256"])
        self.assertEqual(d2["rows"], base[D2]["rows"] - 8)
        db = sqlite3.connect(self.archive)
        db.execute("INSERT INTO fetches(source, fetched_at, status) VALUES ('metaAndAssetCtxs', ?, 'ok')", (ts("2026-10-23T00:30:00+00:00"),))
        db.commit()
        db.close()
        later = {d["day"]: d for d in cd.digests(self.archive, self.NOW)}
        self.assertEqual((later[D1]["sha256"], later[D3]["sha256"]), (base[D1]["sha256"], base[D3]["sha256"]))
        self.assertEqual(sorted(later), [D1, D2, D3, "2026-10-23"])

    def test_the_day_boundary_is_utc_midnight(self):
        db = collector.open_archive(self.archive)
        for t in (ts(f"{D1}T23:59:59+00:00"), ts(f"{D2}T00:00:00+00:00")):
            db.execute("INSERT INTO fetches(source, fetched_at, status) VALUES ('metaAndAssetCtxs', ?, 'ok')", (t,))
        db.close()
        self.assertEqual({d["day"]: d["rows"] for d in cd.digests(self.archive, self.NOW)}, {D1: 1, D2: 1})

    def test_cli_prints_one_line_per_day_and_is_read_only(self):
        self.known()
        before = tree(self.root)
        code, text = self.run_main(cd, ["--archive", self.archive, "--now", "2026-10-22T14:50:00Z"])
        self.assertEqual(code, 0)
        lines = text.strip().splitlines()
        self.assertEqual([l.split()[0] for l in lines], [D1, D2, D3])
        self.assertTrue(lines[2].endswith("open") and not lines[0].endswith("open"))
        self.assertRegex(lines[0], r"^2026-10-20  [0-9a-f]{64}  rows=\d+$")
        _, one = self.run_main(cd, ["--archive", self.archive, "--day", D2, "--now", "2026-10-22T14:50:00Z"])
        self.assertEqual(one.strip(), lines[1])
        self.assertEqual(self.run_main(cd, ["--archive", str(self.root / "nope.db")])[0], 2)
        self.assertEqual(tree(self.root), before)


def make_repo(root, now_iso, brief_mtime_iso):
    daily = Path(root) / "repo" / "runs" / "daily"
    daily.mkdir(parents=True)
    b = Scoreboard(str(daily / "scores.db"))
    rows = [("daily-20261021", "fund_hi", ts(f"{D2}T00:00:00+00:00"), 1)] * 3 + \
           [("daily-20261021", "vol_up_24h", ts(f"{D2}T00:00:00+00:00"), 1)] * 2 + \
           [("daily-20261022", "up_7d", ts(f"{D3}T00:00:00+00:00"), 0)] * 4 + \
           [("daily-20261022", "liq_touch_7d", ts(f"{D3}T00:00:00+00:00"), -1)]
    for i, (run, qt, t0, resolved) in enumerate(rows):
        b.db.execute("INSERT INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, params, record, p_final, members, resolved) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (f"{run}|{i}", run, "BTCUSDT", qt, t0, 24, "{}", "{}", 0.5, "[]", resolved))
    b.close()
    (daily / "cron.log").write_text("\n".join(f"line {i:02d}" for i in range(20)) + "\n")
    for name in ("brief-daily-20261022.json", "daily-20261022.db"):
        (daily / name).write_text("{}")
        t = ts(brief_mtime_iso)
        os.utime(daily / name, (t, t))
    return str(Path(root) / "repo")


class TestMorningCheck(Base):
    def setUp(self):
        super().setUp()
        self.known()

    def test_one_screen_with_every_part(self):
        repo = make_repo(self.root, None, f"{D3}T00:09:00+00:00")
        code, text = self.run_main(mc, ["--repo", repo, "--archive", self.archive, "--now", f"{D3}T14:50:00Z"])
        self.assertIn("last daily run: daily-20261022", text)
        self.assertIn(f"forecasts as of {D3} 00:00Z; output written {D3} 00:09Z", text)
        self.assertIn(f"run after 00:05 UTC today: YES  (", text)
        self.assertIn("line 19", text)
        self.assertIn("line 08", text)
        self.assertNotIn("line 07", text)  # the last 12 of 20 lines
        for pattern in (r"fund_hi +3 / +0 / +0", r"up_7d +0 / +4 / +0", r"vol_up_24h +2 / +0 / +0", r"liq_touch_7d +0 / +0 / +1"):
            self.assertRegex(text, pattern)
        self.assertIn("collector: WARN", text)
        self.assertIn("5 missed slot(s)", text)
        self.assertEqual(code, 1)  # the collector warns; the daily run is fine

    def test_no_run_after_0005_utc_is_a_failure_but_not_before_0035(self):
        repo = make_repo(self.root, None, f"{D2}T00:09:00+00:00")  # only yesterday's output exists
        code, text = self.run_main(mc, ["--repo", repo, "--archive", self.archive, "--now", f"{D3}T14:50:00Z"])
        self.assertIn("run after 00:05 UTC today: NO", text)
        self.assertEqual(code, 2)
        code, text = self.run_main(mc, ["--repo", repo, "--archive", self.archive, "--now", f"{D3}T00:20:00Z"])
        self.assertIn("not yet (it is before 00:35 UTC)", text)
        self.assertNotIn("run after 00:05 UTC today: NO", text)

    def test_missing_pieces_are_reported_not_raised(self):
        code, text = self.run_main(mc, ["--repo", str(self.root / "empty"), "--archive", str(self.root / "no.db"),
                                        "--now", f"{D3}T14:50:00Z"])
        self.assertEqual(code, 2)
        self.assertIn("no scores.db", text)
        self.assertIn("cannot read", text)
        self.assertIn("collector: FAIL", text)

    def test_it_writes_nothing_anywhere_in_the_repo_or_the_archive_directory(self):
        repo = make_repo(self.root, None, f"{D3}T00:09:00+00:00")
        before = tree(self.root)
        self.run_main(mc, ["--repo", repo, "--archive", self.archive, "--now", f"{D3}T14:50:00Z"])
        self.assertEqual(tree(self.root), before)
        self.assertFalse([n for n in tree(self.root) if n.endswith(("-shm", "-wal", "-journal"))])

    def test_the_tools_cannot_write_by_construction(self):
        allowed = {"__future__", "argparse", "datetime", "glob", "os", "sqlite3", "sys", "collector_check", "hashlib", "json",
                   "urllib.parse", "time"}
        forbidden_calls = {"write", "writelines", "touch", "executescript", "commit", "rmtree", "Popen", "check_output",
                           "check_call"}
        for name in ("morning_check.py", "collector_check.py", "collector_digest.py"):
            tree_ = ast.parse((REPO / "tools" / name).read_text())
            for node in ast.walk(tree_):
                if isinstance(node, ast.Import):
                    self.assertTrue({a.name for a in node.names} <= allowed, (name, [a.name for a in node.names]))
                if isinstance(node, ast.ImportFrom):
                    self.assertIn(node.module, allowed, (name, node.module))
                if isinstance(node, ast.Call):
                    fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                    self.assertNotIn(fn, forbidden_calls, (name, fn))
                    owner = node.func.value.id if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) else ""
                    if owner == "os":  # os.path.* has an Attribute owner and is fine; of os itself only stat is used
                        self.assertIn(fn, {"stat"}, (name, f"os.{fn}"))
                    self.assertNotIn(owner, {"shutil", "subprocess"}, (name, owner))
                    if fn == "open" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                        self.assertNotRegex(node.args[1].value, r"[wax+]", (name, "open mode"))
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotRegex(node.value, r"^\s*(INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|REPLACE)\b", (name, node.value[:40]))
            self.assertNotIn("cipher_swarm", {getattr(n, "module", None) or "" for n in ast.walk(tree_) if isinstance(n, ast.ImportFrom)})
        self.assertIn("mode=ro&immutable=1", (REPO / "tools" / "collector_check.py").read_text())


if __name__ == "__main__":
    unittest.main()
