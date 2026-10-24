"""Phase 1 must not change a single forecast.

The forecasting path of main (MAIN_REF, the tree the daily forward test runs) and of this branch are each run, in their
own subprocess, on the same fixed snapshots: the role handlers (forecast, forecast report, digest), scoreboard recording
and resolution, and a walk-forward. Everything deterministic is dumped as canonical JSON and compared byte for byte:
quant forecasts, report, digest, scoreboard rows (all columns but the wall-clock resolved_at), agent stats, state and
the scoreboard report. A self-check perturbs one input on the branch side only and requires the comparison to fail.

Snapshots: a synthetic one with a fixed seed, and a cut of the real Hyperliquid snapshot (tests/fixtures). Both are
built by main's own code, so main sees exactly what it always sees; the branch only reads them.

Needs git history with MAIN_REF (a clean `git archive` export has none: the tests skip there; use a clone).
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MAIN_REF = "506a9f9"  # main when the forward test restarted; the tree the daily run uses
DRIVER = REPO / "tests" / "equivalence_driver.py"
FIXTURE = REPO / "tests" / "fixtures" / "hl_cut_3coins_1000h.json.gz"


def git(*args, **kw):
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, **kw)


def main_ref_available() -> bool:
    return (REPO / ".git").exists() and git("rev-parse", "--verify", "-q", f"{MAIN_REF}^{{commit}}").returncode == 0


def diff_paths(a, b, path="", limit=40):
    """Where two JSON-like values differ: [(path, a, b)]."""
    out = []
    if type(a) is not type(b):
        return [(path, a, b)]
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append((f"{path}/{k}", a.get(k, "<absent>"), b.get(k, "<absent>")))
            else:
                out += diff_paths(a[k], b[k], f"{path}/{k}", limit)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append((f"{path}[len]", len(a), len(b)))
        for i, (x, y) in enumerate(zip(a, b)):
            out += diff_paths(x, y, f"{path}[{i}]", limit)
    elif a != b:
        out.append((path, a, b))
    return out[:limit]


@unittest.skipUnless(main_ref_available(), f"git history with {MAIN_REF} not available (use a clone, not git archive)")
class TestForecastEquivalence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        cls.main_root = t / "main"
        cls.main_root.mkdir()
        archive = git("archive", MAIN_REF, "cipher_swarm")
        assert archive.returncode == 0, archive.stderr
        subprocess.run(["tar", "-x", "-C", str(cls.main_root)], input=archive.stdout, check=True)
        cls.snaps = {"synthetic": t / "synthetic.db", "real_cut": t / "real_cut.db"}
        cls.run_driver(cls.main_root, "build-synth", cls.snaps["synthetic"])
        cls.run_driver(cls.main_root, "build-real", FIXTURE, cls.snaps["real_cut"])  # main's schema, main's code
        cls.out = {}
        for side, root in (("main", cls.main_root), ("branch", REPO)):
            for name, snap in cls.snaps.items():
                cls.out[(side, name)] = cls.run_side(side, root, name, snap)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def run_driver(cls, root, *args):
        env = {**os.environ, "PYTHONHASHSEED": "0", "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
        res = subprocess.run([sys.executable, "-W", "ignore", str(DRIVER), str(root), *map(str, args)], cwd=root, env=env,
                             capture_output=True, text=True, timeout=1800)
        assert res.returncode == 0, f"driver failed ({root}, {args}):\n{res.stderr[-3000:]}"
        return res.stdout.strip()

    @classmethod
    def run_side(cls, side, root, name, snap, perturb=None):
        out = Path(cls.tmp.name) / f"{side}-{name}{'-' + perturb if perturb else ''}.json"
        cls.run_driver(root, "run", snap, out, *([perturb] if perturb else []))
        return out.read_bytes()

    # ------------------------------------------------------------------ the equivalence
    def assert_same(self, name):
        a, b = self.out[("main", name)], self.out[("branch", name)]
        if a != b:
            diffs = diff_paths(json.loads(a), json.loads(b))
            self.fail(f"{name}: main and branch forecasts differ in {len(diffs)}+ field(s):\n" +
                      "\n".join(f"  {p}: main={x!r} branch={y!r}" for p, x, y in diffs[:15]))
        self.assertEqual(hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest())

    def test_synthetic_snapshot_forecasts_reports_digests_and_scoreboard_rows_are_byte_identical(self):
        self.assert_same("synthetic")
        d = json.loads(self.out[("branch", "synthetic")])
        self.assertEqual(len(d["quant"]), 3 * 6 * 4 * 2)
        self.assertEqual(len(d["report"]["forecasts"]), 24)  # every symbol and question produced a forecast
        self.assertEqual(d["report"]["digest"], d["report_digest"])
        self.assertGreater(len(d["board_after_walkforward"]["forecasts"]), 400)  # a real walk-forward, not an empty one
        self.assertTrue(d["board_after_report"]["forecasts"] and d["resolve_summary"]["resolved"] > 0)
        sources = {v["context"]["source"] for k, v in d["quant"].items() if "|fund_hi|" in k and isinstance(v, dict)}
        self.assertEqual(sources, {"ar1", "predicted+ar1"})  # the synthetic Binance-style rows exercise the predicted path

    def test_real_hyperliquid_cut_forecasts_reports_digests_and_scoreboard_rows_are_byte_identical(self):
        self.assert_same("real_cut")
        d = json.loads(self.out[("branch", "real_cut")])
        self.assertEqual(d["snapshot"]["venue"], "Hyperliquid")
        self.assertEqual(len(d["report"]["forecasts"]), 12)
        self.assertGreater(len(d["board_after_walkforward"]["forecasts"]), 100)
        # FINDING (docs/SWARM2.md): Hyperliquid reports predicted funding with a nextFundingTime that is the START of the
        # current hour, i.e. already past, so forecasting.predicted_next (which needs next_ts > as_of) never uses it on this
        # venue, on main or on the branch. The cut keeps those real rows, so that is what is compared here.
        fund = {k: v for k, v in d["quant"].items() if "|fund_hi|" in k and isinstance(v, dict)}
        self.assertTrue(fund)
        self.assertEqual({v["context"]["source"] for v in fund.values()}, {"ar1"})
        pred = json.load(__import__("gzip").open(FIXTURE))["tables"]["predicted_funding"]["rows"]
        self.assertTrue(pred and all(r[5] <= d["snapshot"]["as_of"] for r in pred))  # next_ts not in the future

    def test_both_sides_build_the_same_synthetic_data(self):
        digests = {side: self.run_driver(root, "data-digest", self.build_own(side, root))
                   for side, root in (("main", self.main_root), ("branch", REPO))}
        self.assertEqual(digests["main"], digests["branch"])
        self.assertRegex(digests["main"], r"^[0-9a-f]{64}$")

    def build_own(self, side, root):
        p = Path(self.tmp.name) / f"own-{side}.db"
        self.run_driver(root, "build-synth", p)
        return p

    def test_the_forecasting_modules_are_byte_identical_to_main(self):
        for rel in ("forecasting.py", "scoreboard.py", "forecast_roles.py", "walkforward.py", "quant.py", "rules.py"):
            main_src = (self.main_root / "cipher_swarm" / rel).read_bytes()
            self.assertEqual(main_src, (REPO / "cipher_swarm" / rel).read_bytes(), f"{rel} differs from main")

    # ------------------------------------------------------------------ it bites
    def test_a_perturbed_input_on_the_branch_side_makes_the_comparison_fail(self):
        for name in ("synthetic", "real_cut"):
            with self.subTest(snapshot=name):
                perturbed = self.run_side("branch", REPO, name, self.snaps[name], perturb="funding")
                self.assertNotEqual(self.out[("main", name)], perturbed)
                diffs = diff_paths(json.loads(self.out[("main", name)]), json.loads(perturbed))
                self.assertTrue(diffs)
                self.assertTrue(any("fund_hi" in p for p, _, _ in diffs), [p for p, _, _ in diffs[:5]])
                # and the failure message names the fields, as assert_same would
                self.assertIn("main=", "\n".join(f"  {p}: main={x!r} branch={y!r}" for p, x, y in diffs))

    def test_diff_paths_finds_every_kind_of_difference(self):
        self.assertEqual(diff_paths({"a": [1, 2], "b": 1}, {"a": [1, 3], "b": 1}), [("/a[1]", 2, 3)])
        self.assertEqual(diff_paths({"a": 1}, {"b": 1}), [("/a", 1, "<absent>"), ("/b", "<absent>", 1)])
        self.assertEqual(diff_paths([1], [1, 2]), [("[len]", 1, 2)])
        self.assertEqual(diff_paths({"a": 1}, {"a": 1.0}), [("/a", 1, 1.0)])  # an int is not a float: bytes would differ


if __name__ == "__main__":
    unittest.main()
