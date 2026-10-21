"""Batch 3: change points, flow early warning, predicted funding, meta-labeling."""
import json
import math
import os
import random
import tempfile
import unittest

from cipher_swarm import forecasting as F
from cipher_swarm import metalabel as ML
from cipher_swarm import quant as q
from cipher_swarm import walkforward as W
from cipher_swarm.rules import LABELERS, TOPICS
from cipher_swarm.runtime import get_forecasts, submit_run
from cipher_swarm.scoreboard import Scoreboard
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.store import Store
from cipher_swarm.supervisor import run_swarm
from cipher_swarm.tools import ToolError, changepoint_stats, flow_stats

H = 3600
AS_OF = 1_800_000_000.0
SYMS = trading_symbols(DEFAULT_UNIVERSE)


class FakeSnap:
    """Just enough of a Snapshot for the two context tools."""

    def __init__(self, candles=None, taker=None):
        self._c, self._t = candles or [], taker or []

    def candles(self, symbol, n):
        return self._c[-n:]

    def taker(self, symbol, n):
        return self._t[-n:]


def walk(n, sd_fn, seed=1):
    rng, p, out = random.Random(seed), 100.0, []
    for i in range(n):
        o = p
        p *= math.exp(rng.gauss(0, sd_fn(i)))
        out.append((i * H, o, max(o, p), min(o, p), p, 1.0))
    return out


class TestQuant(unittest.TestCase):
    def test_bocpd_finds_a_variance_break_and_stays_quiet_without_one(self):
        rng = random.Random(3)
        x = [rng.gauss(0, 1) for _ in range(300)] + [rng.gauss(0, 3) for _ in range(30)]
        post = q.bocpd_var(x)
        self.assertAlmostEqual(sum(post), 1.0, places=9)
        self.assertLess(abs(max(range(len(post)), key=post.__getitem__) - 30), 6)
        quiet = q.bocpd_var([rng.gauss(0, 1) for _ in range(330)])
        self.assertLess(sum(quiet[:25]), 0.2)
        self.assertGreater(max(range(len(quiet)), key=quiet.__getitem__), 168)

    def test_bocpd_scale_free(self):
        rng = random.Random(4)
        x = [rng.gauss(0, 1) for _ in range(200)]
        a, b = q.bocpd_var(x), q.bocpd_var([v * 1e-3 for v in x])
        self.assertTrue(all(abs(u - v) < 1e-9 for u, v in zip(a, b)))

    def test_kendall_and_autocorr(self):
        self.assertEqual(q.kendall_tau([1, 2, 3, 4], [1, 2, 3, 4]), 1.0)
        self.assertEqual(q.kendall_tau([1, 2, 3, 4], [4, 3, 2, 1]), -1.0)
        self.assertAlmostEqual(q.kendall_tau([1, 2, 3, 4], [1, 3, 2, 4]), 4 / 6)
        rng = random.Random(5)
        x, y = [], 0.0
        for _ in range(4000):
            y = 0.7 * y + rng.gauss(0, 1)
            x.append(y)
        self.assertAlmostEqual(q.lag1_autocorr(x), 0.7, delta=0.04)

    def test_logistic_regression_recovers_coefficients(self):
        rng = random.Random(6)
        X = [[1.0, rng.gauss(0, 1), rng.gauss(0, 1)] for _ in range(3000)]
        y = [int(rng.random() < q.expit(-0.3 + 1.2 * a - 0.8 * b)) for _, a, b in X]
        w = q.logistic_fit(X, y, l2=0.01)
        for got, want in zip(w, (-0.3, 1.2, -0.8)):
            self.assertAlmostEqual(got, want, delta=0.15)
        w_reg = q.logistic_fit(X, y, l2=1000.0)
        self.assertLess(abs(w_reg[1]), abs(w[1]))  # the penalty shrinks slopes


class TestContextTools(unittest.TestCase):
    def test_changepoint_labels(self):
        broke = changepoint_stats(FakeSnap(walk(400, lambda i: 0.004 if i < 370 else 0.014)), "X")
        self.assertNotEqual(LABELERS["changepoint"](broke), "stable")
        self.assertLess(broke["run_length_map"], 40)
        calm = changepoint_stats(FakeSnap(walk(400, lambda i: 0.004)), "X")
        self.assertEqual(LABELERS["changepoint"](calm), "stable")
        with self.assertRaises(ToolError):
            changepoint_stats(FakeSnap(walk(50, lambda i: 0.004)), "X")

    def flow_rows(self, ramp, seed):
        rng, x, rows = random.Random(seed), 0.0, []
        for i in range(336):
            k = min(1.0, max(0.0, (i - 200) / 100)) if ramp else 0.0
            x = max(-0.95, min(0.95, (0.3 + 0.6 * k) * x + rng.gauss(0, 0.05 * (1 + 2 * k))))
            rows.append((i * H, 100 * (1 + x), 100 * (1 - x)))
        return rows

    def test_flow_warning_on_rising_variance_and_persistence(self):
        hot = [flow_stats(FakeSnap(taker=self.flow_rows(True, s)), "X")["ews_score"] for s in range(5)]
        cold = [flow_stats(FakeSnap(taker=self.flow_rows(False, s)), "X")["ews_score"] for s in range(5)]
        self.assertGreater(min(hot), 0.4)
        self.assertLess(sum(cold) / 5, 0.25)
        with self.assertRaises(ToolError):
            flow_stats(FakeSnap(taker=self.flow_rows(False, 0)[:100]), "X")


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.dir.name, "s.db")
        build_snapshot(cls.path, DEFAULT_UNIVERSE, hours=1440 + 168, as_of=AS_OF)
        cls.snap = Snapshot(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.snap.close()
        cls.dir.cleanup()


class TestPredictedFunding(Base):
    def test_synthetic_prediction_converges_to_the_settled_rate(self):
        for s in SYMS[:6]:
            settled = dict(self.snap.funding(s, 10**6))
            errs_early, errs_late = [], []
            for ts, venue, rate, iv, nxt in self.snap.predicted_funding(s, 10**6):
                frac = (nxt - ts) / (iv * H)
                (errs_late if frac <= 0.25 else errs_early if frac >= 0.75 else []).append(abs(rate - settled[nxt]))
            self.assertLess(sum(errs_late) / len(errs_late), sum(errs_early) / len(errs_early))

    def test_only_unsettled_predictions_are_used_and_visible_at_the_cutoff(self):
        cut = Snapshot(self.path, cutoff=AS_OF - 100 * H + 1800)
        try:
            for s in SYMS[:4]:
                rows = cut.predicted_funding(s, 10**6)
                self.assertLessEqual(rows[-1][0], cut.cutoff)
                pn = F.predicted_next(cut, s)
                self.assertIsNotNone(pn)
                self.assertGreater(pn[1], cut.as_of)
                a = F.quant_forecast(cut, s, "fund_hi")
                b = F.quant_forecast(cut, s, "fund_hi", use_predicted=False)
                self.assertEqual(a["context"]["source"], "predicted+ar1")
                self.assertEqual(b["context"]["source"], "ar1")
        finally:
            cut.close()

    def test_a_high_predicted_rate_moves_the_forecast_up(self):
        class Wrap:
            def __init__(self, base, bump):
                self.b, self.bump = base, bump
                self.as_of = base.as_of
                self.venue = base.venue

            def funding(self, s, n):
                return self.b.funding(s, n)

            def predicted_funding(self, s, n):
                return [(t, v, r + self.bump, iv, nx) for t, v, r, iv, nx in self.b.predicted_funding(s, n)]

        cut = Snapshot(self.path, cutoff=AS_OF - 100 * H + 1800)
        try:
            s = SYMS[0]
            lo, hi = F.fund_hi(Wrap(cut, 0.0), s)["p"], F.fund_hi(Wrap(cut, 0.003), s)["p"]
            self.assertGreater(hi, lo)
        finally:
            cut.close()


class TestMetaLabeling(unittest.TestCase):
    def rows(self, n, seed=0):
        """The baseline is right more often when it is confident; 'noise' carries no information."""
        rng, out = random.Random(seed), []
        for i in range(n):
            p = rng.uniform(0.05, 0.95)
            side = int(p > 0.5)
            right = rng.random() < q.expit(-0.2 + 1.5 * abs(q.logit(p)))
            y = side if right else 1 - side
            out.append(({"qid": f"S:{i}", "qtype": "up_7d", "p_quant": p, "context": {"noise": rng.gauss(0, 1),
                                                                                  "label": "x"}}, y))
        return out

    def test_inactive_until_enough_history(self):
        self.assertIsNone(ML.train(self.rows(ML.MIN_TRAIN - 1), "up_7d"))
        self.assertIsNone(ML.train(self.rows(500), "fund_hi"))  # other question types don't count

    def test_learns_that_confidence_predicts_correctness(self):
        m = ML.train(self.rows(1500), "up_7d")
        self.assertEqual(m["keys"], ["noise"])  # string context values are ignored
        self.assertGreater(m["w"][1], 0.5)       # confidence
        self.assertLess(abs(m["w"][2]), 0.15)    # noise
        sure_yes = {"qtype": "up_7d", "p_quant": 0.9, "context": {"noise": 0.0}}
        sure_no = {"qtype": "up_7d", "p_quant": 0.1, "context": {"noise": 0.0}}
        unsure = {"qtype": "up_7d", "p_quant": 0.52, "context": {}}  # a missing feature falls back to its mean
        self.assertGreater(ML.predict(m, sure_yes), 0.7)
        self.assertLess(ML.predict(m, sure_no), 0.3)
        self.assertAlmostEqual(ML.predict(m, sure_yes), 1 - ML.predict(m, sure_no), places=9)
        self.assertLess(abs(ML.predict(m, unsure) - 0.5), 0.15)

    def test_held_out_brier_beats_the_raw_baseline_on_miscalibrated_input(self):
        train, test = self.rows(1500, 1), self.rows(1000, 2)
        m = ML.train(train, "up_7d")
        raw = sum(q.brier(r["p_quant"], y) for r, y in test) / len(test)
        meta = sum(q.brier(ML.predict(m, r), y) for r, y in test) / len(test)
        self.assertLess(meta, raw)


class TestWalkForwardMeta(unittest.TestCase):
    def test_meta_member_appears_only_after_enough_resolved_history(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "long.db")
            build_snapshot(p, DEFAULT_UNIVERSE, hours=24 * 100, as_of=AS_OF)
            b = Scoreboard(os.path.join(d, "wf.db"))
            out = W.run(p, b, SYMS[:6], personas=[], route="none", step_h=48, meta=True)
            self.assertGreater(out["meta_used"], 0)
            self.assertLess(out["meta_used"], out["forecasts"])
            first = b.db.execute("SELECT MIN(t0) FROM forecasts").fetchone()[0]
            early = [json.loads(r[0]) for r in b.db.execute("SELECT members FROM forecasts WHERE t0=?", (first,))]
            # nothing resolved yet at the first cut-off: no meta model, and the base rate is still the uninformed 0.5
            self.assertTrue(all([x["agent"] for x in m] == ["quant", "base_rate"] and m[1]["p"] == 0.5 for m in early))
            self.assertIn("meta", b.report()["agents"])
            b.close()


class TestSwarmMeta(unittest.TestCase):
    def test_forecast_agents_add_the_meta_member(self):
        with tempfile.TemporaryDirectory() as d:
            sp, db, sb = (os.path.join(d, x) for x in ("s.db", "r.db", "scores.db"))
            build_snapshot(sp, DEFAULT_UNIVERSE, hours=24 * 90, as_of=AS_OF)
            syms = SYMS[:3]
            b = Scoreboard(sb)
            W.run(sp, b, SYMS[:8], personas=[], route="none", step_h=48)
            trained = ML.train_all(b, list(F.QTYPES))
            b.close()
            self.assertTrue(any(trained.values()))
            st = Store(db)
            submit_run(st, "m1", syms, ["funding", "changepoint", "flow"], allocate=False, ledger=False, forecast=True)
            env = {"SWARM_MOCK": json.dumps({"latency_s": 0.0}), "SWARM_META": "1", "SWARM_SCOREBOARD": sb,
                   "SWARM_ROUTE": "none"}
            stats = run_swarm(db, "m1", 3, sp, env_extra=env, timeout_s=300)
            self.assertFalse(stats["timed_out"])
            doc = get_forecasts(st, "m1")
            with_meta = [f for f in doc["forecasts"] if any(m["agent"] == "meta" for m in f["members"])]
            self.assertEqual(len(with_meta), sum(1 for f in doc["forecasts"] if trained.get(f["qtype"])))
            cells = {t["payload"]["topic"] for t in st.tasks("m1", "verify") if t["status"] == "done"}
            self.assertTrue({"changepoint", "flow"} <= cells)


class TestRiskOrderIndependence(Base):
    def test_stress_sum_is_order_independent_on_a_known_bad_case(self):
        """With a plain running sum, these weights give adl_loss_pct 3.642277 in one order and 3.642278 in the
        reverse order (found by search). The eval caught this as a 'leaked' risk cell on an honest run."""
        from cipher_swarm import allocation as al
        raw = [(0.154011, "A", "short"), (0.086937, "B", "short"), (0.1208, "A", "short"), (0.0366, "B", "short"),
               (0.1976, "A", "long"), (0.180779, "A", "long")]
        w = {f"S{i}": {"weight": x, "sleeve": sl, "direction": d} for i, (x, sl, d) in enumerate(raw)}
        fwd = al.risk_stress({"weights": w}, None)
        bwd = al.risk_stress({"weights": dict(reversed(list(w.items())))}, None)
        self.assertEqual(fwd, bwd)

    def test_risk_metrics_do_not_depend_on_weight_order(self):
        """A JSON round trip through the task store can reorder a proposal's weights. Every risk metric must
        come out bit-identical, or the verifier's 6-decimal comparison flags an honest agent."""
        from cipher_swarm import allocation as al
        from cipher_swarm.roles import reference_brief
        from cipher_swarm.rules import ALLOC_METHODS
        brief = reference_brief(self.snap, DEFAULT_UNIVERSE, SYMS, list(TOPICS))
        for m in ALLOC_METHODS:
            prop = al.propose(m, brief, self.snap)
            if len(prop["weights"]) < 2:
                continue
            rev = {**prop, "weights": dict(reversed(list(prop["weights"].items())))}
            shuf = list(prop["weights"].items())
            random.Random(m).shuffle(shuf)
            shuf = {**prop, "weights": dict(shuf)}
            for t, fn in al.RISK_FUNCS.items():
                a = fn(prop, self.snap)
                self.assertEqual(a, fn(rev, self.snap), (m, t))
                self.assertEqual(a, fn(shuf, self.snap), (m, t))


if __name__ == "__main__":
    unittest.main()
