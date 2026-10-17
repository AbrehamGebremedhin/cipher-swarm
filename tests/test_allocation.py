import copy
import math
import os
import random
import statistics
import tempfile
import unittest

from cipher_swarm import allocation as al
from cipher_swarm.brief import BriefRejected, accept_brief
from cipher_swarm.roles import reference_brief
from cipher_swarm.rules import ALLOC, ALLOC_METHODS, LIQ, RISK_LABELERS, RISK_TOPICS, STRESS, TOPICS
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols

TRADING = trading_symbols(DEFAULT_UNIVERSE)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        p = os.path.join(cls.dir.name, "s.db")
        build_snapshot(p, DEFAULT_UNIVERSE, as_of=1_800_000_000)
        cls.snap = Snapshot(p)
        cls.brief = reference_brief(cls.snap, DEFAULT_UNIVERSE, TRADING, list(TOPICS))
        cls.props = {m: al.propose(m, cls.brief, cls.snap) for m in ALLOC_METHODS}

    @classmethod
    def tearDownClass(cls):
        cls.snap.close()
        cls.dir.cleanup()


class TestEligibility(Base):
    def test_sleeves_are_disjoint_and_rules_hold(self):
        e = al.eligible(self.brief)
        b_syms = {s for s, _ in e["B"]}
        self.assertFalse(set(e["A"]) & b_syms)  # no opposing positions on one coin
        self.assertTrue(e["A"] or e["B"])
        for s in e["A"]:
            c = self.brief["symbols"][s]
            self.assertGreater(c["carry"]["metrics"]["net_apr_pct"], 0)
            self.assertNotEqual(c["liq"]["label"], "unsafe")
            self.assertNotEqual(c["oi_check"]["label"], "unreliable")
        for s, d in e["B"]:
            c = self.brief["symbols"][s]
            self.assertEqual(d, 1 if c["trend"]["label"] == "trend_up" else -1)
            self.assertNotEqual(c["regime"]["label"], "mean_reverting")

    def test_a_coin_that_qualifies_for_both_sleeves_goes_to_carry_only(self):
        b = copy.deepcopy(self.brief)
        a_coin = al.eligible(b)["A"][0]
        cells = b["symbols"][a_coin]
        cells["trend"]["label"] = "trend_up"
        cells["regime"]["label"] = "trending"
        e = al.eligible(b)
        self.assertIn(a_coin, e["A"])
        self.assertNotIn(a_coin, [s for s, _ in e["B"]])

    def test_missing_cells_make_a_coin_ineligible(self):
        b = copy.deepcopy(self.brief)
        for s in b["symbols"]:
            b["symbols"][s].pop("liq", None)
            b["symbols"][s].pop("regime", None)
        self.assertEqual(al.eligible(b), {"A": [], "B": []})
        p = al.propose("risk_parity", b, self.snap)
        self.assertEqual(p["deployed"], 0)
        self.assertEqual(RISK_LABELERS["conc"](al.risk_conc(p, self.snap)), "empty")


class TestSizing(Base):
    def test_budgets_caps_and_no_over_deployment(self):
        for m, p in self.props.items():
            self.assertLessEqual(p["deployed"], 1.0, m)
            for sleeve, budget in ALLOC["sleeve_budget"].items():
                self.assertLessEqual(sum(v["weight"] for v in p["weights"].values() if v["sleeve"] == sleeve), budget + 1e-6, m)
            for v in p["weights"].values():
                self.assertLessEqual(v["weight"], ALLOC["coin_cap"] + 1e-9, m)

    def test_risk_parity_equalizes_risk_contributions(self):
        rng = random.Random(1)
        series = {f"s{i}": [rng.gauss(0, 0.01 * (i + 1)) + (0.5 * rng.gauss(0, 0.01) if i < 2 else 0) for _ in range(300)]
                  for i in range(4)}
        names = sorted(series)
        cov = al.shrunk_cov(series, names)
        w = al._risk_parity(cov)
        rc = al.risk_contributions(w, cov)
        self.assertAlmostEqual(sum(w), 1.0)
        for x in rc:
            self.assertAlmostEqual(x, 0.25, places=4)

    def test_inverse_vol_proportional(self):
        p = self.props["inv_vol"]
        a = [s for s, v in p["weights"].items() if v["sleeve"] == "A" and v["weight"] < ALLOC["coin_cap"]]
        if len(a) >= 2:
            sd = {s: statistics.stdev([al.notional_per_capital() * x for x in al.carry_daily_pnl(self.snap, s)]) for s in a}
            r1 = p["weights"][a[0]]["weight"] * sd[a[0]]
            r2 = p["weights"][a[1]]["weight"] * sd[a[1]]
            self.assertAlmostEqual(r1, r2, delta=1e-6 + 1e-3 * r1)

    def test_kelly_never_exceeds_budget_and_is_zero_for_no_edge(self):
        p = self.props["kelly_carry"]
        self.assertLessEqual(sum(v["weight"] for v in p["weights"].values() if v["sleeve"] == "A"), ALLOC["sleeve_budget"]["A"] + 1e-6)
        b = copy.deepcopy(self.brief)
        for s in al.eligible(b)["A"]:
            b["symbols"][s]["carry"]["metrics"]["net_apr_pct"] = 1e-9  # practically no edge
        p0 = al.propose("kelly_carry", b, self.snap)
        self.assertLess(sum(v["weight"] for v in p0["weights"].values() if v["sleeve"] == "A"), 1e-3)

    def test_deterministic(self):
        for m in ALLOC_METHODS:
            self.assertEqual(al.propose(m, self.brief, self.snap), self.props[m])


class TestRisk(Base):
    def test_expected_shortfall(self):
        pnl = [0.01] * 90 + [-0.05, -0.04, -0.03, -0.02, -0.01, 0.0, 0.0, 0.0, 0.0, 0.0]
        self.assertAlmostEqual(al.expected_shortfall(pnl, 0.99), 0.05)
        self.assertAlmostEqual(al.expected_shortfall(pnl, 0.95), 0.03)
        self.assertEqual(al.expected_shortfall([0.01] * 10, 0.99), 0.0)

    def test_stress_hand_computed(self):
        k = al.notional_per_capital()
        lev, x = LIQ["leverage"], STRESS["squeeze"]
        prop = {"weights": {"X": {"sleeve": "A", "direction": "carry", "weight": 0.1},
                            "Y": {"sleeve": "B", "direction": "long", "weight": 0.05},
                            "Z": {"sleeve": "B", "direction": "short", "weight": 0.05}}}
        out = al.risk_stress(prop, self.snap)
        n = 0.1 * k
        lost = n / lev + n * STRESS["liq_penalty"]
        crash = -n * STRESS["basis_crash"]          # long and short trend legs cancel
        squeeze = n * x - lost                      # 3x short is liquidated at +40%
        self.assertEqual(out["liquidated_legs"], 1)
        self.assertAlmostEqual(out["crash_loss_pct"], max(0, -crash) * 100, places=5)
        self.assertAlmostEqual(out["squeeze_loss_pct"], max(0, -squeeze) * 100, places=5)
        self.assertAlmostEqual(out["squeeze_reversal_loss_pct"], lost * 100, places=5)
        self.assertAlmostEqual(out["flip_loss_pct"], -n * STRESS["flip_rate"] * STRESS["flip_periods"] * 100, places=5)
        adl = n * (STRESS["adl_at"] - STRESS["crash"])                 # spot rides the rest of the crash unhedged
        coll = (n / lev + 0.05 + 0.05) * STRESS["collateral_haircut"]    # carry margin + two 1x trend legs' margin
        exitc = (2 * n + 0.05 + 0.05) * STRESS["exit_cost"]
        self.assertAlmostEqual(out["adl_loss_pct"], adl * 100, places=5)
        self.assertAlmostEqual(out["collateral_loss_pct"], coll * 100, places=5)
        self.assertAlmostEqual(out["exit_cost_pct"], exitc * 100, places=5)
        self.assertAlmostEqual(out["worst_loss_pct"], max(lost, adl, coll, exitc, max(0, -crash)) * 100, places=5)

    def test_squeeze_below_liquidation_stays_hedged(self):
        import cipher_swarm.allocation as mod
        old = dict(STRESS)
        try:
            STRESS["squeeze"] = 0.2
            prop = {"weights": {"X": {"sleeve": "A", "direction": "carry", "weight": 0.1}}}
            out = mod.risk_stress(prop, self.snap)
            self.assertEqual(out["liquidated_legs"], 0)
            self.assertEqual(out["squeeze_reversal_loss_pct"], 0.0)
            self.assertAlmostEqual(out["squeeze_loss_pct"], 0.1 * al.notional_per_capital() * STRESS["basis_squeeze"] * 100, places=5)
        finally:
            STRESS.clear()
            STRESS.update(old)

    def test_long_only_trend_book_crash_loss(self):
        prop = {"weights": {"Y": {"sleeve": "B", "direction": "long", "weight": 0.1}}}
        self.assertAlmostEqual(al.risk_stress(prop, self.snap)["crash_loss_pct"], 3.0, places=6)

    def test_concentration(self):
        prop = {"weights": {s: {"sleeve": "B", "direction": "long", "weight": 0.05} for s in TRADING[:4]}}
        c = al.risk_conc(prop, self.snap)
        self.assertAlmostEqual(c["effective_n"], 4.0)
        self.assertAlmostEqual(c["deployed_pct"], 20.0)
        self.assertGreaterEqual(c["max_cluster_pct"], 25.0)

    def test_all_risk_topics_labelled(self):
        for m, p in self.props.items():
            for t in RISK_TOPICS:
                RISK_LABELERS[t](al.RISK_FUNCS[t](p, self.snap))


class TestRiskVerifier(Base):
    def honest(self, m="equal", t="stress"):
        from cipher_swarm.rules import RISK_TOPIC_METRICS, RISK_TOPIC_TOOL
        p = self.props[m]
        truth = al.RISK_FUNCS[t](p, self.snap)
        sid = f"{RISK_TOPIC_TOOL[t]}:{m}@{self.snap.id}"
        return [{"subject": m, "topic": t, "metric": x, "value": truth[x], "label": RISK_LABELERS[t](truth),
                 "evidence": [sid], "claim": "x"} for x in RISK_TOPIC_METRICS[t]]

    def check(self, f, m="equal", t="stress"):
        from cipher_swarm.alloc_roles import verify_risk_findings
        return verify_risk_findings(f, m, t, self.props[m], self.snap)

    def test_honest_verified(self):
        self.assertTrue(self.check(self.honest())["ok"])

    def test_each_kind_of_wrong_claim_refuted(self):
        cases = {
            "value_mismatch": lambda f: f[0].update(value=f[0]["value"] * 1.35 + 0.01),
            "label_mismatch": lambda f: [x.update(label="within" if x["label"] == "breach" else "breach") for x in f],
            "evidence_mismatch": lambda f: f[0].update(evidence=["risk_stress:equal@deadbeef0000"]),
            "subject_mismatch": lambda f: f[0].update(subject="risk_parity"),
            "topic_mismatch": lambda f: f[0].update(topic="es"),
        }
        for reason, mutate in cases.items():
            f = self.honest()
            mutate(f)
            r = self.check(f)
            self.assertFalse(r["ok"], reason)
            self.assertTrue(any(reason in x["reasons"] for x in r["refuted"]), reason)
            self.assertNotIn("metrics", r)

    def test_missing_metric_not_ok(self):
        self.assertFalse(self.check(self.honest()[:-1])["ok"])


class TestMonteCarlo(Base):
    def test_deterministic_and_bounded(self):
        p = self.props["equal"]
        a, b = al.risk_mc(p, self.snap), al.risk_mc(p, self.snap)
        self.assertEqual(a, b)
        self.assertTrue(0 <= a["mc_liq_prob"] <= 1)
        self.assertGreaterEqual(a["mc_es99_7d_pct"], a["mc_var99_7d_pct"])

    def test_more_leverage_means_more_liquidations(self):
        import cipher_swarm.rules as R
        old = dict(R.LIQ)
        try:
            p = {"weights": {s: {"sleeve": "A", "direction": "carry", "weight": 0.1} for s in TRADING[:4]}}
            R.LIQ["leverage"] = 10.0
            hi = al.risk_mc(p, self.snap)["mc_liq_prob"]
            R.LIQ["leverage"] = 2.0
            lo = al.risk_mc(p, self.snap)["mc_liq_prob"]
            self.assertGreater(hi, lo)
        finally:
            R.LIQ.clear()
            R.LIQ.update(old)

    def test_empty_proposal(self):
        self.assertEqual(al.risk_mc({"weights": {}}, self.snap)["mc_es99_7d_pct"], 0.0)


class TestReport(Base):
    def risk(self):
        return {m: {t: {"metrics": al.RISK_FUNCS[t](p, self.snap), "label": RISK_LABELERS[t](al.RISK_FUNCS[t](p, self.snap))}
                    for t in RISK_TOPICS} for m, p in self.props.items()}

    def test_report_valid_and_ranked(self):
        doc = al.build_report(self.brief, DEFAULT_UNIVERSE, self.props, self.risk())
        self.assertEqual(al.validate_allocation(doc, DEFAULT_UNIVERSE), [])
        self.assertEqual(set(doc["ranking"]), set(ALLOC_METHODS))
        passing = [m for m in doc["ranking"] if doc["proposals"][m]["passes_limits"]]
        self.assertEqual(doc["ranking"][:len(passing)], passing)

    def test_unverified_risk_means_not_passing(self):
        r = self.risk()
        del r["risk_parity"]["stress"]
        doc = al.build_report(self.brief, DEFAULT_UNIVERSE, self.props, r)
        self.assertFalse(doc["proposals"]["risk_parity"]["passes_limits"])
        self.assertEqual(doc["proposals"]["risk_parity"]["unverified"], ["stress"])

    def test_kernel_gate_rejects_the_allocation_report(self):
        doc = al.build_report(self.brief, DEFAULT_UNIVERSE, self.props, self.risk())
        with self.assertRaises(BriefRejected):
            accept_brief(doc, DEFAULT_UNIVERSE, now=self.snap.as_of + 60)

    def test_gate_catches_over_deployment_and_tamper(self):
        doc = al.build_report(self.brief, DEFAULT_UNIVERSE, self.props, self.risk())
        m = next(m for m in ALLOC_METHODS if doc["proposals"][m]["weights"])
        s = next(iter(doc["proposals"][m]["weights"]))
        doc["proposals"][m]["weights"][s]["weight"] = 0.9
        v = al.validate_allocation(doc, DEFAULT_UNIVERSE)
        self.assertTrue(any("digest" in x for x in v))
        self.assertTrue(any("coin_cap" in x for x in v))


if __name__ == "__main__":
    unittest.main()
