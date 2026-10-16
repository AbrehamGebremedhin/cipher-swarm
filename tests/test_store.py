import os
import sqlite3
import tempfile
import threading
import unittest

from cipher_swarm.store import Store, StaleLease


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.db = os.path.join(self.dir.name, "s.db")
        self.s = Store(self.db, clock=self.clock, backoff_base=1.0)
        self.s.create_run("r", token_cap=1000, call_cap=100)

    def tearDown(self):
        self.s.close()
        self.dir.cleanup()

    def claim(self, w="w1", lease=10, **kw):
        return self.s.claim(w, run_id="r", lease_s=lease, **kw)


class TestSubmitAndDeps(StoreCase):
    def test_submit_is_idempotent(self):
        a = self.s.submit("r", "k", "research", {"x": 1})
        b = self.s.submit("r", "k", "research", {"x": 2})
        self.assertEqual(a, b)
        self.assertEqual(len(self.s.tasks("r")), 1)
        self.assertEqual(self.s.tasks("r")[0]["payload"], {"x": 1})  # first write wins

    def test_dependency_blocks_until_done(self):
        self.s.submit("r", "a", "research", {})
        self.s.submit("r", "b", "verify", {}, deps=["a"])
        c1 = self.claim()
        self.assertEqual(c1.idem_key, "a")
        self.assertIsNone(self.claim("w2"))  # b blocked while a is leased
        self.s.complete(c1.task_id, "w1", c1.fence, {"v": 1})
        c2 = self.claim("w2")
        self.assertEqual(c2.idem_key, "b")
        self.assertEqual(c2.deps["a"]["result"], {"v": 1})

    def test_unknown_dependency_rejected(self):
        with self.assertRaises(KeyError):
            self.s.submit("r", "b", "verify", {}, deps=["nope"])

    def test_priority_orders_ready_tasks(self):
        self.s.submit("r", "lo", "x", {}, priority=0)
        self.s.submit("r", "hi", "x", {}, priority=5)
        self.assertEqual(self.claim().idem_key, "hi")


class TestLeases(StoreCase):
    def test_expired_lease_is_reclaimed_with_higher_fence(self):
        self.s.submit("r", "a", "x", {})
        c1 = self.claim("w1", lease=10)
        self.clock.advance(11)  # w1 "crashed"
        self.assertIsNone(self.claim("w2"))  # reaped, but backoff not yet elapsed
        self.clock.advance(1.5)
        c2 = self.claim("w2")
        self.assertEqual(c2.task_id, c1.task_id)
        self.assertGreater(c2.fence, c1.fence)
        self.assertEqual(c2.attempt, 2)

    def test_stale_worker_cannot_complete_after_takeover(self):
        self.s.submit("r", "a", "x", {})
        c1 = self.claim("w1", lease=10)
        self.clock.advance(12)
        self.assertIsNone(self.claim("w2"))
        self.clock.advance(2)
        c2 = self.claim("w2")
        with self.assertRaises(StaleLease):
            self.s.complete(c1.task_id, "w1", c1.fence, {"from": "w1"})
        self.s.complete(c2.task_id, "w2", c2.fence, {"from": "w2"})
        self.assertEqual(self.s.get_task(c1.task_id)["result"], {"from": "w2"})
        self.assertTrue(any(e["kind"] == "stale_rejected" for e in self.s.events("r")))

    def test_fence_rejects_stale_execution_of_the_same_worker_id(self):
        """Owner check alone is not enough: the same worker id can hold two leases in sequence
        (restart with a reused id, or an execution that stalled past its lease and resumed)."""
        self.s.submit("r", "a", "x", {})
        old = self.claim("w1", lease=10)
        self.clock.advance(12)
        self.assertIsNone(self.claim("w1"))  # reaped; in backoff
        self.clock.advance(2)
        new = self.claim("w1")  # same worker id, new lease
        self.assertGreater(new.fence, old.fence)
        with self.assertRaises(StaleLease):
            self.s.complete(old.task_id, "w1", old.fence, {"from": "stale execution"})
        with self.assertRaises(StaleLease):
            self.s.heartbeat(old.task_id, "w1", old.fence, 10)
        with self.assertRaises(StaleLease):
            self.s.fail(old.task_id, "w1", old.fence, "stale")
        self.s.complete(new.task_id, "w1", new.fence, {"from": "current"})
        self.assertEqual(self.s.get_task(new.task_id)["result"], {"from": "current"})

    def test_heartbeat_extends_lease_and_detects_loss(self):
        self.s.submit("r", "a", "x", {})
        c1 = self.claim("w1", lease=10)
        self.clock.advance(8)
        self.s.heartbeat(c1.task_id, "w1", c1.fence, 10)
        self.clock.advance(8)  # past original expiry, but extended
        self.assertIsNone(self.claim("w2"))
        self.clock.advance(5)
        self.assertIsNone(self.claim("w2"))  # reaped, in backoff
        self.clock.advance(2)
        self.claim("w2")
        with self.assertRaises(StaleLease):
            self.s.heartbeat(c1.task_id, "w1", c1.fence, 10)

    def test_heartbeat_reports_kill(self):
        self.s.submit("r", "a", "x", {})
        c1 = self.claim()
        self.s.kill("r")
        self.assertTrue(self.s.heartbeat(c1.task_id, "w1", c1.fence, 10))


class TestRetriesAndDeadLetter(StoreCase):
    def test_retry_with_backoff_then_dead(self):
        self.s.submit("r", "a", "x", {}, max_attempts=2)
        c = self.claim()
        self.s.fail(c.task_id, "w1", c.fence, "boom")
        self.assertIsNone(self.claim())  # backoff 1s
        self.clock.advance(1.1)
        c = self.claim()
        self.assertEqual(c.attempt, 2)
        self.s.fail(c.task_id, "w1", c.fence, "boom again")
        self.assertEqual(self.s.get_task(c.task_id)["status"], "dead")

    def test_non_retryable_failure_is_dead_immediately(self):
        self.s.submit("r", "a", "x", {}, max_attempts=5)
        c = self.claim()
        self.s.fail(c.task_id, "w1", c.fence, "budget", retryable=False)
        self.assertEqual(self.s.get_task(c.task_id)["status"], "dead")

    def test_task_that_kills_its_worker_dead_letters(self):
        """Crash-looping poison task: attempts are counted at claim time, not at failure time."""
        self.s.submit("r", "poison", "x", {}, max_attempts=3)
        for _ in range(3):
            c = None
            for _ in range(10):
                c = self.claim("w", lease=5)
                if c:
                    break
                self.clock.advance(5)
            self.assertIsNotNone(c)
            self.clock.advance(6)  # worker dies silently
        self.clock.advance(60)
        self.assertIsNone(self.claim())
        self.assertEqual(self.s.tasks("r")[0]["status"], "dead")
        self.assertEqual(self.s.tasks("r")[0]["error"], "lease_expired_max_attempts")


class TestSkipCascade(StoreCase):
    def build(self):
        self.s.submit("r", "research", "x", {}, max_attempts=1)
        self.s.submit("r", "verify", "x", {}, deps=["research"])
        self.s.submit("r", "synth", "x", {}, deps=["verify"], dep_policy="all_terminal")

    def test_dead_dep_skips_dependents_but_all_terminal_still_runs(self):
        self.build()
        c = self.claim()
        self.s.fail(c.task_id, "w1", c.fence, "x", retryable=False)
        synth = self.claim("w2")  # settle() skipped verify; synth now ready
        self.assertEqual(synth.idem_key, "synth")
        self.assertEqual(synth.deps["verify"]["status"], "skipped")
        self.s.complete(synth.task_id, "w2", synth.fence, {})
        self.assertTrue(self.s.run_terminal("r"))

    def test_run_terminal_only_when_nothing_open(self):
        self.build()
        self.assertFalse(self.s.run_terminal("r"))


class TestAtomicChildren(StoreCase):
    def test_complete_with_children_is_atomic_and_idempotent(self):
        self.s.submit("r", "plan", "plan", {})
        c = self.claim()
        kids = [{"idem_key": "a", "role": "x", "payload": {}}, {"idem_key": "b", "role": "x", "payload": {}, "deps": ["a"]}]
        self.s.complete(c.task_id, "w1", c.fence, {}, children=kids)
        self.assertEqual(len(self.s.tasks("r")), 3)
        self.s.submit("r", "a", "x", {})  # same key again: no duplicate
        self.assertEqual(len(self.s.tasks("r")), 3)

    def test_stale_complete_spawns_no_children(self):
        self.s.submit("r", "plan", "plan", {})
        c1 = self.claim("w1", lease=5)
        self.clock.advance(6)
        self.claim("w2")
        self.clock.advance(5)
        self.claim("w2")
        with self.assertRaises(StaleLease):
            self.s.complete(c1.task_id, "w1", c1.fence, {}, children=[{"idem_key": "a", "role": "x", "payload": {}}])
        self.assertEqual(len(self.s.tasks("r")), 1)

    def test_bad_child_rolls_back_the_whole_completion(self):
        self.s.submit("r", "plan", "plan", {})
        c = self.claim()
        with self.assertRaises(KeyError):
            self.s.complete(c.task_id, "w1", c.fence, {},
                            children=[{"idem_key": "a", "role": "x", "payload": {}, "deps": ["ghost"]}])
        t = self.s.get_task(c.task_id)
        self.assertEqual(t["status"], "leased")  # still ours, nothing half-applied
        self.assertEqual(len(self.s.tasks("r")), 1)


class TestBudgetAndKill(StoreCase):
    def test_token_cap_kills_run_and_blocks_claims(self):
        self.s.submit("r", "a", "x", {})
        self.s.submit("r", "b", "x", {})
        c = self.claim()
        self.assertFalse(self.s.record_llm("r", c.task_id, "w1", 600, {}))
        self.assertTrue(self.s.record_llm("r", c.task_id, "w1", 600, {}))  # 1200 > 1000
        self.assertTrue(self.s.is_killed("r"))
        self.assertIsNone(self.claim("w2"))
        self.assertTrue(self.s.run_terminal("r"))
        self.assertEqual(self.s.run_state("r")["kill_reason"], "budget")

    def test_manual_kill(self):
        self.s.submit("r", "a", "x", {})
        self.s.kill("r", "operator")
        self.assertIsNone(self.claim())


class TestConcurrency(unittest.TestCase):
    def test_each_task_claimed_exactly_once_under_contention(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "s.db")
            s = Store(db)
            s.create_run("r")
            n = 60
            for i in range(n):
                s.submit("r", f"t{i}", "x", {})
            got, lock = [], threading.Lock()

            def work(name):
                st = Store(db)  # own connection per thread
                while True:
                    c = st.claim(name, run_id="r", lease_s=60)
                    if c is None:
                        return
                    st.complete(c.task_id, name, c.fence, {"by": name})
                    with lock:
                        got.append(c.task_id)

            ts = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(8)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(len(got), n)
            self.assertEqual(len(set(got)), n)
            self.assertTrue(all(t["attempts"] == 1 for t in s.tasks("r")))


if __name__ == "__main__":
    unittest.main()
