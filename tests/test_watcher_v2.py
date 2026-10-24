"""Rules v2 trial (experiment 1, trial 2): split, baseline, bootstrap, protocol order and the one-shot guards.
Offline: synthetic hourly bars only. The real protocol file is read for its structure; runs use a copy pinned to the
synthetic snapshot's as_of."""
import gc
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from cipher_swarm import watcher as W
from cipher_swarm.snapshot import SCHEMA, Snapshot

H = 3600
AS_OF = 1_800_000_000
PROTOCOL = json.load(open(W.PROTOCOL_PATH))


def make_snapshot(path, mode="plain", hours=24 * 232, seed=5):
    """Hourly bars for BTC and ETH ending at AS_OF. mode 'precursor': a volume spike is followed by 24 hours of
    tripled volatility (a real burst); a one-hour 12% jump with no aftermath is a decoy that fools persistence.
    mode 'plain': random volume and a premium series, so every feature can fire."""
    rng = random.Random(seed)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    for sym in ("BTCUSDT", "ETHUSDT"):
        events = {}
        if mode == "precursor":
            base = 24 * 10
            for _ in range(24):  # ~12 per half-window per symbol pair
                events[rng.randrange(base, hours - 60)] = "precursor"
            for _ in range(24):
                events.setdefault(rng.randrange(base, hours - 60), "decoy")
        price, rows, prem, hot = 100.0, [], [], 0
        for i in range(hours):
            sd, vol = 0.004 * (3 if hot else 1), 1000.0
            hot = max(0, hot - 1)
            r = rng.gauss(0, sd)
            if events.get(i) == "precursor":
                vol, hot = 100_000.0, 24
            elif events.get(i) == "decoy":
                r = 0.12
            if mode == "plain":
                vol = rng.lognormvariate(6.9, 0.8)
            o, price = price, price * math.exp(r)
            ts = AS_OF - (hours - i) * H
            rows.append((sym, ts, o, max(o, price), min(o, price), price, vol))
            if mode == "plain":
                prem.append((sym, ts, rng.gauss(0, 0.001)))
        db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?)", rows)
        db.executemany("INSERT INTO premium VALUES (?,?,?)", prem)
    db.executemany("INSERT INTO meta VALUES (?,?)", [("snapshot_id", f"syn-{mode}"), ("as_of", str(float(AS_OF)))])
    db.commit()
    db.close()


class Base(unittest.TestCase):
    mode = "plain"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.snap = os.path.join(self.dir.name, "s.db")
        make_snapshot(self.snap, self.mode)
        self.protocol = json.loads(json.dumps(PROTOCOL))
        self.protocol["data"]["as_of"] = float(AS_OF)
        self.ppath = os.path.join(self.dir.name, "protocol.json")
        with open(self.ppath, "w") as f:
            json.dump(self.protocol, f)
        self.rules = os.path.join(self.dir.name, "rules.json")
        self.out = os.path.join(self.dir.name, "watcher_v2_2026-01-01.json")

    def tearDown(self):
        gc.collect()
        self.dir.cleanup()

    def rows(self, halves=("tuning", "evaluation")):
        snap = Snapshot(self.snap)
        try:
            return W.build_rows(snap, ["BTCUSDT", "ETHUSDT"], self.protocol, halves)[0]
        finally:
            snap.close()


class TestProtocolFile(unittest.TestCase):
    def test_grid_and_constants_match_the_committed_protocol(self):
        self.assertEqual(len(W.grid_points(PROTOCOL)), 299)
        text = json.dumps(PROTOCOL)
        self.assertIn("<= 0.15", text)
        self.assertEqual(W.FIRE_DAY_CAP, 0.15)
        self.assertIn("at least 30 kept triggers", text)
        self.assertEqual(W.MIN_KEPT, 30)
        self.assertIn("i >= 192", text)
        self.assertEqual(W.MIN_INDEX, 192)
        self.assertEqual((PROTOCOL["interval"]["draws"], PROTOCOL["interval"]["seed"]), (2000, 20261023))
        self.assertEqual((PROTOCOL["trigger_rules"]["cooldown_h"], PROTOCOL["trigger_rules"]["daily_cap"]), (6, 12))
        self.assertEqual((PROTOCOL["baseline"]["cooldown_h"], PROTOCOL["baseline"]["daily_cap"]), (6, 12))
        self.assertIn("max(3, ceil(0.05", PROTOCOL["baseline"]["tolerance"])
        self.assertIn("ties", PROTOCOL["baseline"]["rule"])  # the amendment is in the file
        self.assertEqual(PROTOCOL["amendments"][0]["date"], "2026-10-23")
        self.assertEqual((W.MATCH_TOL_MIN, W.MATCH_TOL_FRAC), (3, 0.05))
        self.assertIn("5%", PROTOCOL["interval"]["invalid_draws"])
        self.assertEqual(W.INVALID_DRAW_FRAC, 0.05)
        self.assertEqual(PROTOCOL["data"]["as_of"], 1792785600.0)

    def test_wrong_grid_size_is_refused(self):
        bad = json.loads(json.dumps(PROTOCOL))
        bad["trigger_rules"]["grid_points"] = 298
        with self.assertRaises(W.ProtocolError):
            W.grid_points(bad)

    def test_git_commit_of(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            open(f, "w").write("{}")
            self.assertIsNone(W.git_commit_of(f))  # not a work tree
            run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=d,
                                            capture_output=True, text=True, check=True)
            run("init", "-q")
            self.assertIsNone(W.git_commit_of(f))  # untracked
            run("add", "p.json")
            run("commit", "-q", "-m", "x")
            commit = W.git_commit_of(f)
            self.assertEqual(commit, run("rev-parse", "HEAD").stdout.strip())
            open(f, "w").write('{"x":1}')
            self.assertIsNone(W.git_commit_of(f))  # modified since the commit


class TestSplit(Base):
    def test_halves_do_not_overlap_and_the_embargo_holds(self):
        rows = self.rows()
        S = W.split_time(self.protocol)
        tune = [r for r in rows if r[W.HALF] == "tuning"]
        ev = [r for r in rows if r[W.HALF] == "evaluation"]
        self.assertTrue(tune and ev)
        self.assertLessEqual(max(r[W.T] for r in tune) + 24 * H, S)  # outcome windows end by the boundary
        self.assertGreater(min(r[W.T] for r in ev), S)
        self.assertLessEqual(max(r[W.T] for r in ev) + 24 * H, AS_OF)
        self.assertFalse({(r[W.T], r[W.SYM]) for r in tune} & {(r[W.T], r[W.SYM]) for r in ev})
        self.assertFalse({r[W.BLOCK] for r in tune} & {r[W.BLOCK] for r in ev})  # no day block spans the boundary
        self.assertTrue(all(b < 0 for b in {r[W.BLOCK] for r in tune}))
        self.assertTrue(all(b >= 0 for b in {r[W.BLOCK] for r in ev}))
        self.assertLessEqual(W._days(ev), 100)
        self.assertGreaterEqual(W._days(ev), 98)
        self.assertEqual(W.split_time(self.protocol), AS_OF - 100 * 86400)

    def test_building_one_half_never_builds_the_other(self):
        self.assertEqual({r[W.HALF] for r in self.rows(("tuning",))}, {"tuning"})
        self.assertEqual({r[W.HALF] for r in self.rows(("evaluation",))}, {"evaluation"})

    def test_features_are_causal(self):
        """Rewriting every bar after a row's close must not change that row's features (only its outcome)."""
        before = {(r[W.T], r[W.SYM]): r[W.Z1:W.RV + 1] for r in self.rows()}
        cut = AS_OF - 150 * 86400
        db = sqlite3.connect(self.snap)
        db.execute("UPDATE candles SET c = c * 1.7, h = h * 1.7, v = v * 3 WHERE ts >= ?", (cut,))
        db.commit()
        db.close()
        after = {(r[W.T], r[W.SYM]): r[W.Z1:W.RV + 1] for r in self.rows()}
        same = [k for k in before if k[0] <= cut and k in after]
        self.assertGreater(len(same), 1000)
        self.assertTrue(all(before[k] == after[k] for k in same))

    def test_v2_predicates_equal_v1_at_v1_thresholds(self):
        g = (2.5, 2.5, 3.0, 0.002)  # low thresholds so every family fires; same formulas as v1's _fires
        rows = self.rows()
        v2 = {(r[W.T], r[W.SYM]) for r in rows if W.fired_families(r, g)}
        rules = {"version": 1, "cooldown_h": 0, "daily_cap": 10 ** 9,
                 "outcome": {"horizon_h": 24, "ref_h": 168, "mult": 1.5},
                 "kill": {"max_fire_day_share": 1, "min_lift": 0},
                 "rules": [{"id": "a", "kind": "abs_return_z", "bars": 1, "lookback_h": 168, "z": g[0]},
                           {"id": "b", "kind": "abs_return_z", "bars": 4, "lookback_h": 168, "z": g[1]},
                           {"id": "c", "kind": "volume_ratio", "lookback_h": 168, "ratio": g[2]},
                           {"id": "d", "kind": "premium_abs_change", "threshold": g[3]}]}
        rep = W.dry_run(self.snap, ["BTCUSDT", "ETHUSDT"], rules, 220)
        v1 = {(x["t"], x["symbol"]) for x in rep["trigger_log"]}
        keys = {(r[W.T], r[W.SYM]) for r in rows}
        self.assertGreater(len(v2), 500)
        self.assertEqual(v2, v1 & keys)


class TestBaseline(Base):
    def test_baseline_firing_count_matches_v2_within_tolerance(self):
        for half in ("tuning", "evaluation"):
            rows = self.rows((half,))
            for target in (1, 5, 20, 60, 150):
                with self.subTest(half=half, target=target):
                    out = W.baseline_match(rows, target, 6, 12)
                    n = len(out["kept"])
                    self.assertLessEqual(abs(n - target), max(W.MATCH_TOL_MIN, math.ceil(W.MATCH_TOL_FRAC * target)))
                    last, per = {}, {}
                    for r, _ in out["kept"]:  # same cooldown and cap as v2
                        self.assertGreaterEqual(r[W.T] - last.get(r[W.SYM], -10 ** 12), 6 * H)
                        last[r[W.SYM]] = r[W.T]
                        per[r[W.BLOCK]] = per.get(r[W.BLOCK], 0) + 1
                    self.assertLessEqual(max(per.values()), 12)
                    self.assertTrue(all(r[W.PCT] >= out["theta"] for r, _ in out["kept"]))

    def test_unreachable_target_takes_everything_it_can(self):
        rows = self.rows(("evaluation",))
        out = W.baseline_match(rows, 10 ** 6, 6, 12)
        everything = W.select_triggers([(r, ()) for r in rows], 6, 12)[0]
        self.assertEqual(len(out["kept"]), len(everything))  # nothing more to take
        self.assertEqual(W.baseline_match(rows, 0, 6, 12)["kept"], [])

    def test_cooldown_then_cap_order(self):
        mk = lambda t, sym, b: ((t, sym, b, 0, 0, 0, 0, 0, 1.0, 1.0, "evaluation"), ())
        cands = [mk(0, "A", 0), mk(H, "A", 0), mk(2 * H, "B", 0), mk(3 * H, "C", 0), mk(7 * H, "A", 0)]  # time order
        kept, cooled, capped = W.select_triggers(cands, 6, 3)
        self.assertEqual([(r[W.T], r[W.SYM]) for r, _ in kept], [(0, "A"), (2 * H, "B"), (3 * H, "C")])
        self.assertEqual((cooled, capped), (1, 1))  # A at 1h is cooled; A at 7h is cut by the cap of 3 in the day block


class TestBootstrap(unittest.TestCase):
    PER = {b: (b % 3 + 1, b % 2, b % 4 + 1, 1 if b % 5 == 0 else 0, 24, b % 7 == 0) for b in range(40)}

    def test_deterministic_under_the_seed_and_seed_matters(self):
        a, b = W.bootstrap(self.PER, 500, 7), W.bootstrap(self.PER, 500, 7)
        self.assertEqual(a, b)
        self.assertNotEqual(a["precision_diff"], W.bootstrap(self.PER, 500, 8)["precision_diff"])
        self.assertEqual(W.bootstrap(self.PER, 500, 7)["draws"], 500)

    def test_resamples_whole_days(self):
        one = {0: (4, 4, 4, 0, 24, 4), 1: (0, 0, 0, 0, 24, 0), 2: (0, 0, 0, 0, 24, 0)}
        out = W.bootstrap(one, 1000, 1)
        # every draw is some number of copies of day 0 plus empty days: precision is always 1.0 vs 0.0
        self.assertEqual(out["precision_diff"]["lo90"], 1.0)
        self.assertEqual(out["precision_diff"]["hi90"], 1.0)
        self.assertGreater(out["dropped_draws"], 0)  # draws that never pick day 0 have no trigger and are dropped

    def test_quantile_type7(self):
        v = [1.0, 2.0, 3.0, 4.0]
        self.assertEqual(W.quantile(v, 0.0), 1.0)
        self.assertEqual(W.quantile(v, 1.0), 4.0)
        self.assertAlmostEqual(W.quantile(v, 0.5), 2.5)
        self.assertAlmostEqual(W.quantile(v, 0.05), 1.15)


class TestProtocolOrderAndGuards(Base):
    mode = "precursor"

    def run_trial(self):
        with mock.patch.object(W, "MIN_KEPT", 8):
            rules = W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
            return rules, W.evaluate(self.snap, self.out, self.ppath, self.rules, enforce_commit=False)

    def test_protocol_is_read_before_any_result_is_computed(self):
        order = []
        wrap = lambda name: mock.patch.object(W, name, side_effect=lambda *a, _n=name, _f=getattr(W, name), **k:
                                              (order.append(_n), _f(*a, **k))[1])
        with wrap("load_protocol"), wrap("build_rows"), wrap("select_triggers"), wrap("baseline_match"), wrap("bootstrap"):
            self.run_trial()
        self.assertEqual(order[0], "load_protocol")
        self.assertEqual(order.count("load_protocol"), 2)  # once per verb
        first_work = min(i for i, n in enumerate(order) if n != "load_protocol")
        self.assertEqual(order[:first_work], ["load_protocol"])
        evaluate_start = [i for i, n in enumerate(order) if n == "load_protocol"][1]
        self.assertEqual(order[evaluate_start + 1], "build_rows")  # and again before the evaluation's own work

    def test_tuning_uses_the_first_half_only(self):
        with mock.patch.object(W, "MIN_KEPT", 8):
            first = W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
        self.assertIsNotNone(first["selected"])
        S = W.split_time(self.protocol)
        db = sqlite3.connect(self.snap)  # scramble every bar that opens at or after the boundary
        db.execute("UPDATE candles SET o=o*5, h=h*9, l=l/3, c=c*7, v=v*11 WHERE ts >= ?", (S,))
        db.commit()
        db.close()
        os.remove(self.rules)
        with mock.patch.object(W, "MIN_KEPT", 8):
            second = W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
        for k in ("selected", "rules"):
            self.assertEqual(first[k], second[k])
        self.assertEqual(first["tuning"]["ranked_top"], second["tuning"]["ranked_top"])

    def test_end_to_end_report_shape_and_verdict_first(self):
        rules, rep = self.run_trial()
        self.assertEqual(list(rep)[0], "verdict")
        self.assertRegex(rep["verdict"], r"^(PASS|FAIL): ")
        self.assertEqual(rules["tuning"]["grid_points"], 299)
        ev = rep["evaluation"]
        for k in ("v2", "baseline", "base_rate", "lift_over_base_rate", "lift_over_baseline", "bootstrap_90",
                  "wilson95_reference", "pass_rule", "per_day"):
            self.assertIn(k, ev)
        self.assertEqual(set(ev["v2"]["by_rule"]), set(W.FAMILIES))
        self.assertIn("too narrow", ev["wilson95_reference"]["label"])
        self.assertEqual(ev["bootstrap_90"]["draws"], 2000)
        self.assertEqual(ev["bootstrap_90"]["seed"], 20261023)
        self.assertEqual(rep["protocol"]["sha256"], W.file_sha256(self.ppath))
        self.assertEqual(rep["rules"]["sha256"], W.file_sha256(self.rules))
        self.assertEqual(rep["trial_log"]["evaluations_of_evaluation_half"], 1)
        self.assertTrue(ev["baseline"]["count_matched"])
        self.assertEqual(json.load(open(self.out))["verdict"], rep["verdict"])

    def test_a_signal_the_baseline_cannot_see_passes_and_it_says_so_first(self):
        rules, rep = self.run_trial()
        self.assertEqual({r["id"] for r in rules["rules"]} & {"volume_x"}, {"volume_x"})
        ev = rep["evaluation"]
        self.assertGreater(ev["v2"]["precision"], ev["baseline"]["precision"])
        self.assertLessEqual(ev["v2"]["fire_day_share"], W.FIRE_DAY_CAP)
        if ev["pass_rule"]["satisfied"]:
            self.assertTrue(rep["verdict"].startswith("PASS"))
        else:
            self.assertTrue(rep["verdict"].startswith("FAIL"))
        self.assertGreater(ev["bootstrap_90"]["precision_diff"]["lo90"], 0)
        self.assertTrue(rep["verdict"].startswith("PASS"), rep["verdict"])

    def test_firing_cap_failure_is_reported_first_and_needs_no_retuning(self):
        rules, _ = None, None
        with mock.patch.object(W, "MIN_KEPT", 8):
            W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
        with mock.patch.object(W, "FIRE_DAY_CAP", 0.0):
            rep = W.evaluate(self.snap, self.out, self.ppath, self.rules, enforce_commit=False)
        self.assertTrue(rep["verdict"].startswith("FAIL: v2 fires on"), rep["verdict"])
        self.assertIn("no v3", rep["verdict"])
        self.assertFalse(rep["evaluation"]["pass_rule"]["satisfied"])

    def test_none_feasible_fails_without_looking_at_the_evaluation_half(self):
        with mock.patch.object(W, "MIN_KEPT", 10 ** 6):
            rules = W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
        self.assertIsNone(rules["selected"])
        real, halves = W.build_rows, []
        with mock.patch.object(W, "build_rows", side_effect=lambda *a, **k: (halves.append(a[3]), real(*a, **k))[1]):
            rep = W.evaluate(self.snap, self.out, self.ppath, self.rules, enforce_commit=False)
        self.assertTrue(rep["verdict"].startswith("FAIL: no grid point"))
        self.assertIsNone(rep["evaluation"])
        self.assertEqual(halves, [("tuning",)])  # only the counts-only diagnostic ran, and only on the tuning half
        d = rep["diagnostics_tuning_half_counts_only"]
        self.assertEqual(d["grid_points"], 299)
        self.assertEqual(d["meet_both"], 0)
        self.assertEqual(d["all_families_on_loosest"]["thresholds"], {"ret1h_z": 6, "ret4h_z": 6, "volume_x": 20, "premium_jump": 0.002})
        self.assertEqual(d["all_families_on_strictest"]["thresholds"], {"ret1h_z": 12, "ret4h_z": 12, "volume_x": 80, "premium_jump": 0.004})
        self.assertGreaterEqual(d["all_families_on_loosest"]["kept"], d["all_families_on_strictest"]["kept"])
        self.assertNotIn("precision", json.dumps(d))  # counts only: no outcome labels reach the diagnostic

    def test_one_shot_guards(self):
        with mock.patch.object(W, "MIN_KEPT", 8):
            W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
            with self.assertRaisesRegex(W.ProtocolError, "tunes once"):
                W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
        W.evaluate(self.snap, self.out, self.ppath, self.rules, enforce_commit=False)
        other = os.path.join(self.dir.name, "watcher_v2_2026-02-02.json")
        with self.assertRaisesRegex(W.ProtocolError, "evaluated once"):
            W.evaluate(self.snap, other, self.ppath, self.rules, enforce_commit=False)
        self.assertFalse(os.path.exists(other))

    def test_refusals(self):
        with mock.patch.object(W, "MIN_KEPT", 8):
            with self.assertRaisesRegex(W.ProtocolError, "not committed"):
                W.tune(self.snap, self.ppath, self.rules)  # enforce_commit defaults on: a temp file is not committed
            self.assertFalse(os.path.exists(self.rules))
            W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)
        with self.assertRaisesRegex(W.ProtocolError, "not committed"):
            W.evaluate(self.snap, self.out, self.ppath, self.rules)
        self.protocol["data"]["note"] = "edited after tuning"
        json.dump(self.protocol, open(self.ppath, "w"))
        with self.assertRaisesRegex(W.ProtocolError, "different protocol"):
            W.evaluate(self.snap, self.out, self.ppath, self.rules, enforce_commit=False)
        self.assertFalse(os.path.exists(self.out))

    def test_a_different_snapshot_is_a_different_trial(self):
        self.protocol["data"]["as_of"] = float(AS_OF - 3600)
        json.dump(self.protocol, open(self.ppath, "w"))
        with self.assertRaisesRegex(W.ProtocolError, "different trial"):
            W.tune(self.snap, self.ppath, self.rules, enforce_commit=False)

    def test_cli_returns_2_on_refusal_and_loads_no_model_code(self):
        from cipher_swarm.cli import main
        argv = ["watch-v2", "evaluate", "--snapshot", self.snap, "--protocol", self.ppath, "--rules", self.rules,
                "--out", self.out]
        self.assertEqual(main(argv), 2)  # not committed
        code = ("import sys; from cipher_swarm import watcher as W; print(sorted(m for m in sys.modules "
                "if m in ('cipher_swarm.llm','cipher_swarm.agent','cipher_swarm.worker','cipher_swarm.roles')))")
        res = subprocess.run([__import__("sys").executable, "-c", code], cwd=os.path.dirname(os.path.dirname(__file__)),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(res.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
