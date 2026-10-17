"""Batch 2: label stability by resampling, uncertainty-ranked defense, model pools, reputation."""
import json
import os
import random
import statistics
import tempfile
import unittest
from unittest import mock

from cipher_swarm import allocation as al
from cipher_swarm import ledger as L
from cipher_swarm import quant as q
from cipher_swarm import rules
from cipher_swarm.defense import rank_cells
from cipher_swarm.llm import ModelPool, parse_model
from cipher_swarm.roles import reference_brief
from cipher_swarm.rules import ALLOC_METHODS, LABEL_MARGIN, TOPICS
from cipher_swarm.scoreboard import Scoreboard, publish_reputation
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols
from cipher_swarm.stability import ResampledSnapshot, stability
from cipher_swarm.store import Claim
from cipher_swarm.tools import compute_cell

TRADING = trading_symbols(DEFAULT_UNIVERSE)
AS_OF = 1_800_000_000.0


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.dir.name, "s.db")
        build_snapshot(cls.path, DEFAULT_UNIVERSE, hours=1440, as_of=AS_OF)
        cls.snap = Snapshot(cls.path)

    @classmethod
    def tearDownClass(cls):
        cls.snap.close()
        cls.dir.cleanup()


class TestBootstrap(unittest.TestCase):
    def test_stationary_bootstrap_indices_and_block_length(self):
        rng = random.Random(1)
        idx = q.stationary_bootstrap(5000, 24, rng)
        self.assertEqual(len(idx), 5000)
        self.assertTrue(all(0 <= i < 5000 for i in idx))
        runs, cur = [], 1
        for a, b in zip(idx, idx[1:]):
            if b == (a + 1) % 5000:
                cur += 1
            else:
                runs.append(cur)
                cur = 1
        self.assertAlmostEqual(statistics.fmean(runs), 24, delta=4)  # geometric blocks with mean 24


class TestResampledSnapshot(Base):
    def test_ohlc_consistent_history_untouched_and_deterministic(self):
        sym = TRADING[0]
        base = self.snap.candles(sym, 10**6)
        a = ResampledSnapshot(self.snap, sym, "x", 720, 24).candles(sym, 10**6)
        b = ResampledSnapshot(self.snap, sym, "x", 720, 24).candles(sym, 10**6)
        c = ResampledSnapshot(self.snap, sym, "y", 720, 24).candles(sym, 10**6)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), len(base))
        self.assertEqual(a[:-720], base[:-720])  # older history is left alone
        self.assertEqual([r[0] for r in a], [r[0] for r in base])  # timestamps unchanged
        for ts, o, h, l, cl, v in a[-720:]:
            self.assertGreaterEqual(h, max(o, cl) * (1 - 1e-12))
            self.assertLessEqual(l, min(o, cl) * (1 + 1e-12))
        # other coins are passed through untouched
        self.assertEqual(ResampledSnapshot(self.snap, sym, "x", 720, 24).candles(TRADING[1], 50), self.snap.candles(TRADING[1], 50))

    def test_segments_only_mix_hours_within_themselves(self):
        sym = TRADING[2]
        base = self.snap.candles(sym, 10**6)
        rets = lambda rows: sorted(round(rows[i][4] / rows[i][1], 12) for i in range(len(rows)))  # close/open
        rs = ResampledSnapshot(self.snap, sym, "z", 720, 24, segments=(24, 144)).candles(sym, 10**6)
        last24, prev144 = set(rets(base[-24:])), set(rets(base[-168:-24]))
        self.assertTrue(set(rets(rs[-24:])) <= last24)
        self.assertTrue(set(rets(rs[-168:-24])) <= prev144)
        self.assertEqual(rs[:-168], base[:-168])


class TestStability(Base):
    def test_deterministic_and_bounded(self):
        a = stability(self.snap, TRADING, TRADING[0], resamples=10)
        b = stability(self.snap, TRADING, TRADING[0], resamples=10)
        self.assertEqual(a, b)
        for t, v in a.items():
            self.assertIn(t, rules.STABILITY["topics"])
            self.assertTrue(0.0 <= v["stability"] <= 1.0)

    def test_labels_near_their_threshold_are_less_stable(self):
        near, far = [], []
        for sym in TRADING[:8]:
            st = stability(self.snap, TRADING, sym, topics=("trend", "funding", "carry", "regime"), resamples=12)
            for t, v in st.items():
                m = LABEL_MARGIN[t](compute_cell(self.snap, TRADING, t, sym))
                (near if m < 0.25 else far if m > 0.75 else []).append(v["stability"])
        self.assertTrue(near and far)
        self.assertLess(statistics.fmean(near), statistics.fmean(far))
        self.assertGreater(statistics.fmean(far), 0.85)


class TestStabilityGate(Base):
    def test_fragile_labels_exclude_coins_only_when_enabled(self):
        brief = reference_brief(self.snap, DEFAULT_UNIVERSE, TRADING, list(TOPICS))
        e0 = al.eligible(brief)
        fragile = {s: {t: {"stability": 0.2} for t in ("carry", "liq", "trend", "regime")} for s in TRADING}
        self.assertEqual(al.eligible(brief, fragile), e0)  # default threshold 0: report only
        with mock.patch.dict(rules.STABILITY, {"min_for_allocation": 0.6}):
            e1 = al.eligible(brief, fragile)
            self.assertEqual(e1, {"A": [], "B": []})
            robust = {s: {t: {"stability": 0.9} for t in ("carry", "liq", "trend", "regime")} for s in TRADING}
            self.assertEqual(al.eligible(brief, robust), e0)


class TestDefenseRanking(Base):
    def setUp(self):
        self.brief = reference_brief(self.snap, DEFAULT_UNIVERSE, TRADING, list(TOPICS))
        self.report = {"proposals": {m: al.propose(m, self.brief, self.snap) for m in ALLOC_METHODS}}

    def test_ranking_orders_by_weight_times_risk_and_respects_budget(self):
        rows = rank_cells(self.brief, self.report, None, budget=3)
        self.assertTrue(rows)
        self.assertEqual([r["priority"] for r in rows], sorted((r["priority"] for r in rows), reverse=True))
        self.assertEqual(sum(r["selected"] for r in rows), min(3, len(rows)))
        self.assertTrue(all(r["selected"] for r in rows[:3]))

    def test_instability_raises_priority(self):
        rows = rank_cells(self.brief, self.report, None, budget=100)
        last = rows[-1]
        sym, topic = last["cell"].split(":")
        stab = {sym: {topic: {"stability": 0.0}}}
        rows2 = rank_cells(self.brief, self.report, stab, budget=100)
        moved = next(r for r in rows2 if r["cell"] == last["cell"])
        self.assertGreater(moved["priority"], last["priority"])
        self.assertEqual(moved["stability"], 0.0)

    def test_no_report_no_cells(self):
        self.assertEqual(rank_cells(self.brief, None), [])


class FakeStore:
    def __init__(self, events):
        self._e = events

    def events(self, run_id, kinds):
        return self._e


def claim(role, key, attempt=1):
    return Claim(1, "r", key, role, {}, attempt, 3, 1, 0.0)


class TestModelPool(unittest.TestCase):
    def setUp(self):
        self.a, self.b = parse_model("mock:a"), parse_model("mock:b?h=0.5")
        self.pool = ModelPool([self.a, self.b], None, explore=0.15)

    def test_parse_model_specs(self):
        self.assertEqual(self.a.agent, "mock:a")
        self.assertEqual(parse_model("mock:x?b=0.1&n=0.02").f_bias, 0.1)
        with self.assertRaises(ValueError):
            parse_model("gpt:whatever")

    def test_forecast_asks_every_model(self):
        self.assertEqual(self.pool.select(claim("forecast", "forecast:BTCUSDT:up_7d"), FakeStore([])), [self.a, self.b])

    def test_challenger_never_uses_the_researchers_model(self):
        for res_agent, other in (("mock:a", self.b), ("mock:b", self.a)):
            st = FakeStore([{"data": {"agent": res_agent, "idem_key": "research:BTCUSDT:carry:x"}}])
            for att in range(1, 30):
                self.assertEqual(self.pool.select(claim("challenge", f"challenge:BTCUSDT:carry", att), st), [other])

    def test_selection_is_seeded_and_follows_reputation(self):
        st = FakeStore([])
        picks = [self.pool.select(claim("research", f"research:S{i}:carry"), st)[0].agent for i in range(50)]
        again = [self.pool.select(claim("research", f"research:S{i}:carry"), st)[0].agent for i in range(50)]
        self.assertEqual(picks, again)
        with tempfile.TemporaryDirectory() as d:
            sb = os.path.join(d, "s.db")
            b = Scoreboard(sb)
            b.add_stat("mock:a", "verified", 95.0, 100)
            b.add_stat("mock:b", "verified", 40.0, 100)
            b.close()
            pool = ModelPool([self.a, self.b], sb, explore=0.15)
            picks = [pool.select(claim("research", f"research:S{i}:carry"), st)[0].agent for i in range(400)]
            share_a = picks.count("mock:a") / len(picks)
            # (0.95^4) / (0.95^4 + 0.4^4) ~ 0.97, diluted by 15% uniform exploration -> ~0.90
            self.assertGreater(share_a, 0.8)
            self.assertGreater(picks.count("mock:b"), 0)  # exploration keeps the weaker model sampled


class TestReputation(unittest.TestCase):
    def test_reputation_doc_and_ledger_publication(self):
        with tempfile.TemporaryDirectory() as d:
            b = Scoreboard(os.path.join(d, "s.db"))
            for i in range(30):
                b.add_stat(f"mock:m{i}", "verified", 0.8 * 10, 10)
                b.add_stat(f"mock:m{i}", "brier", 0.2 * 5, 5)
            b.add_stat("ensemble", "brier", 0.1)
            doc = b.reputation()
            b.close()
            self.assertNotIn("ensemble", doc["agents"])
            self.assertEqual(doc["agents"]["mock:m0"]["claims"], 10)
            self.assertAlmostEqual(doc["agents"]["mock:m0"]["pass_rate"], 9 / 12, places=4)
            led = L.LocalLedger(os.path.join(d, "l.db"))
            topic = led.create_topic("rep")
            pub = publish_reputation(doc, led, topic)
            got = led.get(topic, pub["hcs_seq"])
            msg = json.loads(L.canonical(pub["message"]))
            self.assertEqual(msg["digest"], doc["digest"])
            self.assertLessEqual(len(L.canonical(pub["message"])), L.MAX_MESSAGE)
            self.assertEqual(json.loads(got["message"])["digest"], doc["digest"])


if __name__ == "__main__":
    unittest.main()
