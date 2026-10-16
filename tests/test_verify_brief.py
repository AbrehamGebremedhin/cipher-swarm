import copy
import json
import os
import tempfile
import unittest

from cipher_swarm.brief import BriefRejected, accept_brief, brief_digest, validate_brief, write_brief
from cipher_swarm.roles import reference_brief, verify_findings
from cipher_swarm.rules import LABELERS, TOPIC_METRICS, TOPIC_TOOL
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, Snapshot, build_snapshot, trading_symbols, universe_digest
from cipher_swarm.tools import ToolBox, compute_cell

AS_OF = 1_800_000_000
NOW = AS_OF + 120
TRADING = trading_symbols(DEFAULT_UNIVERSE)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = os.path.join(self.dir.name, "snap.db")
        build_snapshot(path, DEFAULT_UNIVERSE, as_of=AS_OF)
        self.snap = Snapshot(path)

    def tearDown(self):
        self.snap.close()
        self.dir.cleanup()

    def honest(self, symbol="BTCUSDT", topic="funding"):
        truth = compute_cell(self.snap, TRADING, topic, symbol)
        sid = ToolBox(self.snap, TRADING, {TOPIC_TOOL[topic]}).source_id(TOPIC_TOOL[topic], symbol)
        label = LABELERS[topic](truth)
        return [{"symbol": symbol, "topic": topic, "metric": m, "value": truth[m], "label": label,
                 "evidence": [sid], "claim": "x"} for m in TOPIC_METRICS[topic]]

    def verify(self, findings, symbol="BTCUSDT", topic="funding"):
        return verify_findings(findings, symbol, topic, self.snap, DEFAULT_UNIVERSE)


class TestVerifier(Base):
    def test_honest_findings_verified_with_recomputed_values(self):
        r = self.verify(self.honest())
        self.assertTrue(r["ok"])
        self.assertEqual(set(r["metrics"]), set(TOPIC_METRICS["funding"]))

    def test_small_rounding_is_tolerated_and_output_uses_recomputed_value(self):
        f = self.honest()
        truth = f[0]["value"]
        f[0]["value"] = round(truth, 3)  # model rounded
        r = self.verify(f)
        self.assertTrue(r["ok"])
        self.assertEqual(r["metrics"][f[0]["metric"]], truth)  # not the model's number

    def test_wrong_value_refuted(self):
        f = self.honest()
        f[0]["value"] = f[0]["value"] * 1.35 + 0.01
        r = self.verify(f)
        self.assertFalse(r["ok"])
        self.assertIn("value_mismatch", r["refuted"][0]["reasons"])
        self.assertNotIn("metrics", r)

    def test_wrong_label_refuted(self):
        f = self.honest()
        bad = next(l for l in ("candidate", "neutral", "avoid") if l != f[0]["label"])
        for x in f:
            x["label"] = bad
        self.assertIn("label_mismatch", self.verify(f)["refuted"][0]["reasons"])

    def test_fabricated_evidence_refuted(self):
        f = self.honest()
        f[0]["evidence"] = ["funding_stats:BTCUSDT@deadbeef0000"]
        self.assertIn("evidence_mismatch", self.verify(f)["refuted"][0]["reasons"])

    def test_training_only_symbol_refuted(self):
        f = self.honest()
        f[0]["symbol"] = "AXSUSDT"
        reasons = self.verify(f)["refuted"][0]["reasons"]
        self.assertIn("symbol_not_in_trading_universe", reasons)
        self.assertIn("symbol_mismatch", reasons)

    def test_missing_metric_means_not_ok(self):
        r = self.verify(self.honest()[:1])
        self.assertFalse(r["ok"])
        self.assertEqual(len(r["missing"]), 1)

    def test_nan_and_bool_values_refuted(self):
        for bad in (float("nan"), True, "1.0", None):
            f = self.honest()
            f[0]["value"] = bad
            self.assertFalse(self.verify(f)["ok"], msg=repr(bad))

    def test_duplicate_metric_refuted(self):
        f = self.honest()
        self.assertFalse(self.verify(f + [copy.deepcopy(f[0])])["ok"])


class TestBriefGate(Base):
    def brief(self):
        return reference_brief(self.snap, DEFAULT_UNIVERSE, TRADING[:3], ["funding", "trend", "vol"])

    def check(self, brief, **kw):
        return validate_brief(brief, DEFAULT_UNIVERSE, now=kw.pop("now", NOW), **kw)

    def resign(self, b):
        b["digest"] = brief_digest(b)
        return b

    def test_valid_brief_accepted(self):
        self.assertEqual(self.check(self.brief()), [])
        self.assertEqual(accept_brief(self.brief(), DEFAULT_UNIVERSE, now=NOW)["authority"], "advisory")

    def test_tamper_detected_by_digest(self):
        b = self.brief()
        b["symbols"]["BTCUSDT"]["funding"]["label"] = "candidate"
        b["symbols"]["BTCUSDT"]["funding"]["metrics"]["annualized_pct"] = 99.0
        self.assertTrue(any("digest" in v for v in self.check(b)))

    def test_training_only_symbol_rejected_even_if_resigned(self):
        b = self.brief()
        b["symbols"]["AXSUSDT"] = copy.deepcopy(b["symbols"]["BTCUSDT"])
        self.assertTrue(any("not in the trading universe" in v for v in self.check(self.resign(b))))

    def test_order_shaped_keys_rejected_even_if_resigned(self):
        b = self.brief()
        b["symbols"]["BTCUSDT"]["funding"]["order"] = {"side": "BUY", "qty": 5}
        v = self.check(self.resign(b))
        self.assertTrue(any("forbidden key 'order'" in x for x in v))
        self.assertTrue(any("forbidden key 'side'" in x for x in v))

    def test_extra_top_level_key_rejected(self):
        b = self.brief()
        b["leverage"] = 3
        self.assertTrue(self.check(b))

    def test_authority_must_be_advisory(self):
        b = self.brief()
        b["authority"] = "binding"
        self.assertTrue(any("advisory" in v for v in self.check(self.resign(b))))

    def test_stale_and_future_snapshots_rejected(self):
        b = self.brief()
        self.assertTrue(any("stale" in v for v in self.check(b, now=AS_OF + 7200)))
        self.assertTrue(any("future" in v for v in self.check(b, now=AS_OF - 3600)))

    def test_universe_mismatch_rejected(self):
        other = copy.deepcopy(DEFAULT_UNIVERSE)
        other["trading"]["tier1"][0] = "BTCUSDT2"
        self.assertNotEqual(universe_digest(other), universe_digest(DEFAULT_UNIVERSE))
        self.assertTrue(any("universe digest" in v for v in validate_brief(self.brief(), other, now=NOW)))

    def test_bad_numbers_and_labels_rejected(self):
        b = self.brief()
        b["symbols"]["BTCUSDT"]["funding"]["metrics"]["positive_frac"] = 7
        b["symbols"]["BTCUSDT"]["vol"]["label"] = "moon"
        v = self.check(self.resign(b))
        self.assertTrue(any("positive_frac" in x for x in v))
        self.assertTrue(any("invalid label" in x for x in v))

    def test_inconsistent_coverage_rejected(self):
        b = self.brief()
        b["coverage"]["verified_cells"] += 1
        self.assertTrue(self.check(self.resign(b)))

    def test_file_roundtrip_and_garbage(self):
        p = os.path.join(self.dir.name, "brief.json")
        write_brief(self.brief(), p)
        accept_brief(p, DEFAULT_UNIVERSE, now=NOW)
        with open(p, "w") as f:
            f.write("{not json")
        with self.assertRaises(BriefRejected):
            accept_brief(p, DEFAULT_UNIVERSE, now=NOW)


if __name__ == "__main__":
    unittest.main()
