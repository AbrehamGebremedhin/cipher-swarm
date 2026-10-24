"""Experiment 3 (scheduled-event study): the power gate runs before any event outcome is read, placebo matching obeys its
constraints, the bootstrap is deterministic, and the one-shot guards hold. Offline, on synthetic hourly bars pinned to the
protocol's as_of, so the real calendar dates fall inside the data."""
import datetime as dt
import gc
import json
import math
import os
import random
import sqlite3
import statistics
import tempfile
import unittest
from unittest import mock

from cipher_swarm import econ_calendar as E
from cipher_swarm import events_study as ES
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, SCHEMA, trading_symbols
from cipher_swarm.watcher import ProtocolError

H = 3600
PROTOCOL = json.load(open(ES.PROTOCOL_PATH))
AS_OF = int(PROTOCOL["data"]["as_of"])
HOURS = 4900
COINS = trading_symbols(DEFAULT_UNIVERSE)[:8]


def utc(iso):
    return int(dt.datetime.fromisoformat(iso).replace(tzinfo=dt.timezone.utc).timestamp())


def make_snapshot(path, mode, seed=11, coins=COINS, hours=HOURS):
    """Hourly bars ending at AS_OF. 'quiet': near-constant volatility with tiny noise (the gate passes) and, when
    `effect` events are scaled, volatility x1.5 inside every event window. 'noisy': a market-wide daily volatility
    factor, so a day's log volatility ratio swings widely (the gate fails)."""
    rng = random.Random(seed)
    protocol = dict(PROTOCOL)
    events, _ = ES.calendar_events(protocol)
    scale = {}
    if mode == "quiet_with_effect":
        for e in events:
            for k in range(24):
                scale[e["start"] + k * H] = 1.5
    day_factor = {}
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    for sym in coins:
        price, rows = 100.0, []
        for i in range(hours):
            ts = AS_OF - (hours - i) * H
            if mode == "noisy":
                f = day_factor.setdefault(ts // 86400, math.exp(0.6 * rng.gauss(0, 1)))
                mag = 0.004 * f * math.exp(0.1 * rng.gauss(0, 1))
            else:
                mag = 0.004 * (1 + 0.1 * rng.uniform(-1, 1)) * scale.get(ts, 1.0)
            o, price = price, price * math.exp(rng.choice((-1, 1)) * mag)
            rows.append((sym, ts, o, max(o, price), min(o, price), price, 1000.0))
        db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO meta VALUES (?,?)", [("snapshot_id", f"events-{mode}"), ("as_of", str(float(AS_OF)))])
    db.commit()
    db.close()


class Base(unittest.TestCase):
    mode = "noisy"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.snap = os.path.join(self.dir.name, "s.db")
        make_snapshot(self.snap, self.mode)
        self.protocol = json.loads(json.dumps(PROTOCOL))
        self.protocol["data"]["min_coins"] = 6  # the synthetic snapshot has 8 coins, not 24
        self.ppath = os.path.join(self.dir.name, "protocol.json")
        json.dump(self.protocol, open(self.ppath, "w"))
        self.out = os.path.join(self.dir.name, "events_v1_2026-01-01.json")

    def tearDown(self):
        gc.collect()
        self.dir.cleanup()

    def run_study(self, **kw):
        return ES.run(self.snap, self.out, self.ppath, enforce_commit=False, **kw)


class TestProtocolFile(unittest.TestCase):
    def test_constants_match_the_committed_protocol(self):
        text = json.dumps(PROTOCOL)
        self.assertAlmostEqual(ES.MIN_EFFECT, math.log(1.2))
        self.assertIn("ln(1.2)", text)
        self.assertEqual(ES.Z_POWER, 2.8)
        self.assertIn("2.8 * SD", text)
        self.assertEqual((ES.WINDOW_H, ES.REF_H), (24, 168))
        self.assertEqual(ES.SEPARATION_S, 3 * 86400)
        self.assertEqual(PROTOCOL["placebo"]["per_event"], 3)
        self.assertEqual(PROTOCOL["power_gate"]["minimum_groups"], 10)
        self.assertEqual(PROTOCOL["events"]["lead_time_assumption_days"], 30)
        self.assertEqual(set(PROTOCOL["events"]["kinds"]), {"fomc", "cpi", "opex_m"})
        iv = PROTOCOL["evaluation_if_the_gate_passes"]["interval"]
        self.assertEqual((iv["draws"], iv["seed"]), (2000, 20261024))
        self.assertEqual(PROTOCOL["data"]["as_of"], 1792785600.0)


class TestEvents(unittest.TestCase):
    def test_events_come_from_the_calendar_under_the_labelled_lead_time(self):
        events, times = ES.calendar_events(PROTOCOL)
        self.assertEqual({e["kind"] for e in events}, {"fomc", "cpi", "opex_m"})
        self.assertEqual(sum(1 for e in events if e["kind"] == "fomc"), 16)
        self.assertEqual(sum(1 for e in events if e["kind"] == "cpi"), 24)
        self.assertEqual(sum(1 for e in events if e["kind"] == "opex_m"), 16)  # 8 non-quarterly months in each of 2026 and 2027
        self.assertTrue(all(e["start"] % H == 0 and 0 <= e["event_ts"] - e["start"] < H for e in events))
        self.assertEqual(events, sorted(events, key=lambda e: (e["event_ts"], e["id"])))
        self.assertTrue(any(t in times for t in (e["event_ts"] for e in events)))
        quarterly = [r[3] for r in E.rows(None) if r[1] == "opex_q"]
        self.assertTrue(quarterly and set(quarterly) <= set(times))  # opex_q is no event of the study, but it keeps placebos away
        self.assertFalse({e["event_ts"] for e in events} & set(quarterly))

    def test_events_whose_date_changed_are_excluded(self):
        import copy
        third = copy.deepcopy(E.RETRIEVALS[-1])
        third.update(seq=3, retrieved="2026-11-02")
        third["events"]["fomc:2026-10"] = "2026-10-29T00:00"
        events, times = ES.calendar_events(PROTOCOL, E.RETRIEVALS + [third])
        self.assertNotIn("fomc:2026-10", {e["id"] for e in events})
        self.assertIn(utc("2026-10-29T00:00:00"), times)  # but its new date still keeps placebos away


class TestPlaceboMatching(Base):
    def setUp(self):
        super().setUp()
        self.bars = ES.Bars(self.snap, trading_symbols(DEFAULT_UNIVERSE), 6)
        self.events, self.times = ES.calendar_events(self.protocol)
        self.eligible = [e for e in self.events if self.bars.covers(e["start"])]
        self.pools = ES.placebo_pools(self.bars, {ES.slot_class(e["start"]) for e in self.eligible}, self.times)
        self.placebos, self.dropped = ES.assign_placebos(self.eligible, self.pools, 3)

    def test_the_data_holds_real_events(self):
        self.assertGreaterEqual(len(self.eligible), 12)  # the real calendar dates inside 4,900 hours to 2026-10-23
        self.assertTrue(all(self.bars.first <= e["start"] <= self.bars.last for e in self.eligible))

    def test_every_placebo_obeys_the_constraints(self):
        ev = {e["id"]: e for e in self.eligible}
        seen = set()
        for eid, starts in self.placebos.items():
            e = ev[eid]
            self.assertTrue(2 <= len(starts) <= 3)
            for s in starts:
                self.assertEqual(ES.slot_class(s), ES.slot_class(e["start"]))      # same UTC weekday and hour
                self.assertNotEqual(s, e["start"])
                self.assertGreaterEqual(min(abs(s - t) for t in self.times), 3 * 86400)  # >= 3 days from ANY calendar event
                self.assertTrue(self.bars.covers(s))                                  # reference and window inside the data
                self.assertNotIn(s, seen)                                             # used by one event only
                seen.add(s)

    def test_placebos_are_the_nearest_eligible_ones(self):
        first = {}
        for e in self.eligible:  # the first event of each class sees the whole pool
            first.setdefault(ES.slot_class(e["start"]), e)
        for cls, e in first.items():
            if e["id"] not in self.placebos:
                continue
            brute = sorted(self.pools[cls], key=lambda s: (abs(s - e["start"]), s))[:3]
            self.assertEqual(self.placebos[e["id"]], sorted(brute))

    def test_an_event_with_too_few_placebos_is_dropped(self):
        events = [{"id": "x", "kind": "cpi", "event_ts": 5 * H, "start": 5 * H}]
        placebos, dropped = ES.assign_placebos(events, {ES.slot_class(5 * H): [5 * H + 7 * 86400]}, 3)
        self.assertEqual((placebos, dropped), ({}, ["x"]))

    def test_pseudo_groups_use_each_slot_once_and_only_eligible_ones(self):
        for cls, pool in self.pools.items():
            groups = ES.pseudo_groups(pool, 3)
            used = [s for p, mine in groups for s in [p, *mine]]
            self.assertEqual(len(used), len(set(used)))
            self.assertTrue(set(used) <= set(pool))
            self.assertTrue(all(len(mine) == 3 for _, mine in groups))
            self.assertEqual([p for p, _ in groups], sorted(p for p, _ in groups))  # the earliest unused slot leads each group
        self.assertEqual(ES.pseudo_groups([1, 2, 3], 3), [])


class TestGateBeforeOutcomes(Base):
    mode = "noisy"

    def test_underpowered_run_never_touches_event_outcomes(self):
        calls = {"placebo": 0}

        class Guarded(ES.Outcomes):
            def placebo(self, start):
                calls["placebo"] += 1
                return super().placebo(start)

            def event(self, start):
                raise AssertionError("an event outcome was read while the study is underpowered")

        bars = ES.Bars(self.snap, trading_symbols(DEFAULT_UNIVERSE), 6)
        rep = self.run_study(outcomes=Guarded(bars))
        self.assertTrue(rep["verdict"].startswith("UNDERPOWERED: outcomes not read."), rep["verdict"])
        self.assertIs(rep["event_outcomes_read"], False)
        self.assertGreater(calls["placebo"], 0)  # the gate did use placebo outcomes
        self.assertNotIn("per_event", rep)
        self.assertNotIn("interval", rep)
        g = rep["gate"]
        self.assertGreater(g["minimum_detectable_difference"], ES.MIN_EFFECT)
        self.assertAlmostEqual(g["minimum_detectable_difference"], 2.8 * g["sd_of_difference"] / math.sqrt(g["events_used"]))
        self.assertEqual(rep["events_needed"], math.ceil((2.8 * g["sd_of_difference"] / ES.MIN_EFFECT) ** 2))
        self.assertGreater(rep["events_needed"], g["events_used"])
        self.assertEqual(rep["lead_time_assumption"], "lead_time_assumption_days=30")
        self.assertIn("lead_time_assumption_days=30", rep["verdict"])
        self.assertGreater(rep["events"]["eligible_inside_the_data"], 10)
        self.assertEqual(json.load(open(self.out))["verdict"], rep["verdict"])
        self.assertEqual(list(rep)[0], "verdict")

    def test_the_report_gives_the_date_the_needed_events_are_reachable_and_its_assumptions(self):
        rep = self.run_study()
        r = rep["reachable"]
        self.assertEqual(r["events_still_needed"], rep["events_needed"] - rep["gate"]["events_used"])
        self.assertRegex(r["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertGreater(r["date"], "2026-10-24")
        self.assertEqual(r["calendar_year_used_for_the_rate"], 2027)
        self.assertEqual(r["study_events_per_year_in_calendar"], 8 + 12 + 8)
        self.assertIn("5000 hourly candles", rep["assumptions_of_the_date"])
        self.assertIn("SD stays as estimated", rep["assumptions_of_the_date"])

    def test_reachable_date_arithmetic(self):
        future = [utc("2026-11-10T13:30:00"), utc("2026-11-25T00:00:00"), utc("2026-12-10T13:30:00")]
        self.assertEqual(ES.reachable(10, 10, future, 28, 0)["date"], "already reached")
        self.assertEqual(ES.reachable(10, 12, future, 28, 0), {"events_still_needed": 2, "date": "2026-11-26", "within_calendar": True})
        beyond = ES.reachable(10, 13 + 28, future, 28, 0)  # 3 from the calendar, then 28 more at 28 a year: one year after
        self.assertFalse(beyond["within_calendar"])
        self.assertEqual(beyond["date"], "2027-12-11")
        none = ES.reachable(0, 28, [], 28, utc("2026-10-23T20:00:00"))
        self.assertEqual(none["date"], "2027-10-25")  # no calendar events left: as_of + 24 h + 28 events at 28 a year
        self.assertAlmostEqual(ES.events_needed(0.25), math.ceil((2.8 * 0.25 / math.log(1.2)) ** 2))

    def test_too_few_placebo_groups_is_underpowered_too(self):
        with mock.patch.object(ES, "gate_sd", return_value=(None, 3, 0)):
            rep = self.run_study()
        self.assertTrue(rep["verdict"].startswith("UNDERPOWERED"))
        self.assertIsNone(rep["events_needed"])
        self.assertIsNone(rep["reachable"])
        self.assertIs(rep["event_outcomes_read"], False)


class TestGatePassesAndEvaluates(Base):
    mode = "quiet_with_effect"

    def test_event_outcomes_are_read_once_each_and_the_interval_is_reported(self):
        reads = []

        class Counting(ES.Outcomes):
            def event(self, start):
                reads.append(start)
                return super().event(start)

        bars = ES.Bars(self.snap, trading_symbols(DEFAULT_UNIVERSE), 6)
        rep = self.run_study(outcomes=Counting(bars))
        self.assertTrue(rep["verdict"].startswith("EVALUATED"), rep["verdict"])
        self.assertIs(rep["event_outcomes_read"], True)
        n = rep["gate"]["events_used"]
        self.assertEqual(len(reads), n)            # once per event: no second pass
        self.assertEqual(len(set(reads)), n)
        self.assertEqual(len(rep["per_event"]), n)  # one observation per event, not per coin
        self.assertLessEqual(rep["gate"]["minimum_detectable_difference"], ES.MIN_EFFECT)
        iv = rep["interval"]
        self.assertAlmostEqual(iv["mean_d"], math.log(1.5), delta=0.05)  # the planted effect: volatility x1.5 in event windows
        self.assertLessEqual(iv["lo95"], iv["mean_d"])
        self.assertLessEqual(iv["mean_d"], iv["hi95"])
        self.assertGreater(iv["lo95"], 0)
        self.assertIn("the interval excludes 0", rep["verdict"])
        self.assertIn("lead_time_assumption_days=30", rep["verdict"])
        self.assertEqual(rep["lead_time_assumption"], "lead_time_assumption_days=30")

    def test_the_number_of_observations_does_not_depend_on_the_number_of_coins(self):
        small = self.run_study()["gate"]["events_used"]
        other = os.path.join(self.dir.name, "wide.db")
        make_snapshot(other, "quiet_with_effect", coins=trading_symbols(DEFAULT_UNIVERSE)[:12])
        out = os.path.join(self.dir.name, "events_v1_wide.json")
        os.remove(self.out)
        wide = ES.run(other, out, self.ppath, enforce_commit=False)
        self.assertEqual(wide["gate"]["events_used"], small)  # 12 coins instead of 8: the same events, one number each


class TestBootstrapAndGuards(Base):
    mode = "noisy"

    def test_bootstrap_is_deterministic_under_the_seed(self):
        ds = [0.3, -0.1, 0.5, 0.2, 0.0, 0.4, 0.1]
        a, b = ES.bootstrap(ds, 2000, 20261024), ES.bootstrap(ds, 2000, 20261024)
        self.assertEqual(a, b)
        self.assertNotEqual(a, ES.bootstrap(ds, 2000, 1))
        self.assertAlmostEqual(a["mean_d"], statistics.fmean(ds), places=6)
        self.assertLess(a["lo95"], a["mean_d"])
        self.assertGreater(a["hi95"], a["mean_d"])
        self.assertEqual(ES.bootstrap([0.2, 0.2, 0.2], 50, 3)["lo95"], 0.2)  # resampling a constant

    def test_protocol_is_read_first_and_outcomes_after_the_gate(self):
        order = []
        wrap = lambda name: mock.patch.object(ES, name, side_effect=lambda *a, _n=name, _f=getattr(ES, name), **k:
                                              (order.append(_n), _f(*a, **k))[1])
        with wrap("load_protocol"), wrap("build_bars"), wrap("assign_placebos"), wrap("gate_sd"):
            self.run_study()
        self.assertEqual(order[0], "load_protocol")
        self.assertLess(order.index("assign_placebos"), order.index("gate_sd"))
        self.assertLess(order.index("load_protocol"), order.index("build_bars"))

    def test_one_shot_and_pin_guards(self):
        with self.assertRaisesRegex(ProtocolError, "not committed"):
            ES.run(self.snap, self.out, self.ppath)  # enforcement on: a temp file is not committed
        self.assertFalse(os.path.exists(self.out))
        self.run_study()
        other = os.path.join(self.dir.name, "events_v1_other.json")
        with self.assertRaisesRegex(ProtocolError, "run once"):
            ES.run(self.snap, other, self.ppath, enforce_commit=False)
        self.assertFalse(os.path.exists(other))
        self.protocol["data"]["as_of"] = float(AS_OF - 3600)
        json.dump(self.protocol, open(self.ppath, "w"))
        os.remove(self.out)
        with self.assertRaisesRegex(ProtocolError, "different study"):
            self.run_study()

    def test_coins_with_gaps_are_left_out_and_too_few_coins_is_refused(self):
        db = sqlite3.connect(self.snap)
        db.execute("DELETE FROM candles WHERE symbol = ? AND ts = ?", (COINS[0], AS_OF - 100 * H))
        db.commit()
        db.close()
        rep = self.run_study()
        left = rep["data"]["coins_left_out"]
        self.assertEqual({k: v for k, v in left.items() if v != "no bars"}, {COINS[0]: "gap in the hourly series"})
        self.assertEqual(sum(1 for v in left.values() if v == "no bars"), 24 - len(COINS))  # coins not in this snapshot
        self.assertEqual(rep["data"]["coins"], 7)
        self.protocol["data"]["min_coins"] = 8
        json.dump(self.protocol, open(self.ppath, "w"))
        os.remove(self.out)
        with self.assertRaisesRegex(ProtocolError, "usable coins"):
            self.run_study()

    def test_cli_returns_2_on_refusal(self):
        from cipher_swarm.cli import main
        self.assertEqual(main(["events-study", "--snapshot", self.snap, "--out", self.out, "--protocol", self.ppath]), 2)


if __name__ == "__main__":
    unittest.main()
