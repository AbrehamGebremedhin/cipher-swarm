import base64
import json
import os
import sqlite3
import tempfile
import unittest

from cipher_swarm import ledger as L
from cipher_swarm.store import Store


def hexes(n):
    import hashlib
    return [hashlib.sha256(str(i).encode()).hexdigest() for i in range(n)]


class TestMerkle(unittest.TestCase):
    def test_every_leaf_proves_for_many_sizes(self):
        for n in range(1, 34):
            leaves = hexes(n)
            root = L.merkle_root(leaves)
            for i in range(n):
                self.assertEqual(L.root_from_proof(leaves[i], L.merkle_proof(leaves, i)), root, (n, i))

    def test_wrong_leaf_or_path_fails(self):
        leaves = hexes(9)
        root = L.merkle_root(leaves)
        p = L.merkle_proof(leaves, 4)
        self.assertNotEqual(L.root_from_proof(leaves[5], p), root)
        p[0][1] = "00" * 32
        self.assertNotEqual(L.root_from_proof(leaves[4], p), root)

    def test_odd_node_is_not_duplicated(self):
        # with duplication, [a,b,c] and [a,b,c,c] would share a root (CVE-2012-2459 style)
        a = hexes(3)
        self.assertNotEqual(L.merkle_root(a), L.merkle_root(a + [a[-1]]))


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.dir.name, "s.db")
        self.store = Store(self.db)
        self.store.create_run("r")
        for i in range(25):
            self.store.log("r", "note", data={"i": i})
        self.ledger = L.LocalLedger(os.path.join(self.dir.name, "ledger.db"))
        self.topic = self.ledger.create_topic("test")

    def tearDown(self):
        self.store.close()
        self.dir.cleanup()


class TestAnchoring(Base):
    def test_anchor_prove_verify(self):
        a1 = L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")
        for i in range(5):
            self.store.log("r", "note", data={"late": i})
        a2 = L.anchor_run(self.store, "r", self.ledger, self.topic, "final", {"brief_digest": "ab" * 32})
        self.assertEqual(a2["from_seq"], a1["to_seq"])
        self.assertLessEqual(len(a2["message"].encode()), L.MAX_MESSAGE)
        for e in self.store.raw_events("r"):
            if e["seq"] <= a2["to_seq"]:
                self.assertEqual(L.verify_proof(L.prove(self.store, "r", e["seq"]), self.ledger), [])
        res = L.verify_run(self.store, "r", self.ledger)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["final"]["brief_digest"], "ab" * 32)

    def test_nothing_new_means_no_anchor(self):
        L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")
        self.assertIsNone(L.anchor_run(self.store, "r", self.ledger, self.topic, "batch"))

    def test_unanchored_event_cannot_be_proved(self):
        L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")
        self.store.log("r", "note", data={"after": 1})
        last = self.store.raw_events("r")[-1]["seq"]
        with self.assertRaises(L.LedgerError):
            L.prove(self.store, "r", last)
        self.assertEqual(L.verify_run(self.store, "r", self.ledger)["unanchored_tail"], 1)


class TestTamper(Base):
    def raw(self):
        return sqlite3.connect(self.db, isolation_level=None)

    def test_edited_event_detected_by_chain_and_proof(self):
        L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")
        victim = self.store.raw_events("r")[10]["seq"]
        proof_before = L.prove(self.store, "r", victim)
        self.raw().execute("UPDATE events SET data='{\"i\": 999}' WHERE seq=?", (victim,))
        res = L.verify_run(self.store, "r", self.ledger)
        self.assertFalse(res["ok"])
        self.assertTrue(any(f"event {victim}" in p for p in res["problems"]))
        self.assertTrue(L.verify_proof(L.prove(self.store, "r", victim), self.ledger))
        self.assertEqual(L.verify_proof(proof_before, self.ledger), [])  # the old proof still checks out on chain

    def test_rehashed_forgery_still_caught_by_anchor(self):
        """An attacker who rewrites an event AND recomputes the whole local chain still can't match the ledger."""
        L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")
        con = self.raw()
        rows = con.execute("SELECT seq, ts, run_id, task_id, worker, kind, data FROM events WHERE run_id='r' ORDER BY seq").fetchall()
        prev = L.GENESIS
        for seq, ts, run, tid, w, kind, data in rows:
            if seq == rows[5][0]:
                data = '{"i": 12345}'
            h = L.event_hash(prev, ts, run, tid, w, kind, data)
            con.execute("UPDATE events SET data=?, prev=?, h=? WHERE seq=?", (data, prev, h, seq))
            prev = h
        res = L.verify_run(self.store, "r", self.ledger)
        self.assertFalse(res["ok"])
        self.assertTrue(any("anchored root" in p for p in res["problems"]))

    def test_local_anchor_record_tampered(self):
        L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")
        self.raw().execute("UPDATE anchors SET root=? WHERE run_id='r'", ("ff" * 32,))
        self.assertFalse(L.verify_run(self.store, "r", self.ledger)["ok"])

    def test_refuses_to_anchor_a_broken_chain(self):
        victim = self.store.raw_events("r")[3]["seq"]
        self.raw().execute("UPDATE events SET kind='forged' WHERE seq=?", (victim,))
        with self.assertRaises(L.LedgerError):
            L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")


class TestCustody(Base):
    def test_read_only_client_cannot_write(self):
        ro = L.make_ledger("local:" + self.ledger.path, write=False)
        with self.assertRaises(L.LedgerError):
            ro.submit(self.topic, b"{}")
        with self.assertRaises(L.LedgerError):
            ro.create_topic("x")
        L.anchor_run(self.store, "r", self.ledger, self.topic, "batch")
        self.assertTrue(L.verify_run(self.store, "r", ro)["ok"])  # but it can verify

    def test_oversized_message_refused(self):
        with self.assertRaises(L.LedgerError):
            self.ledger.submit(self.topic, b"x" * 1025)


class TestHederaAdapterOffline(unittest.TestCase):
    """The live path is untested here; this checks the mirror-node parsing and the read-back logic."""

    def test_get_and_submit_readback_with_fakes(self):
        posted = []

        class FakeTx:
            def __init__(self, *a, **k): pass
            def set_topic_id(self, t): return self
            def set_message(self, m): posted.append(m if isinstance(m, bytes) else m.encode()); return self
            def freeze_with(self, c): return self
            def sign(self, k): return self
            def execute(self, c): return type("R", (), {"topic_id": "0.0.777", "status": 22, "topic_sequence_number": len(posted)})()

        class FakeSDK:
            AccountId = type("A", (), {"from_string": staticmethod(lambda s: s)})
            PrivateKey = type("K", (), {"from_string_der": staticmethod(lambda s: type("PK", (), {"public_key": lambda self: "pub"})())})
            TopicId = type("T", (), {"from_string": staticmethod(lambda s: s)})
            TopicMessageSubmitTransaction = FakeTx
            TopicCreateTransaction = FakeTx
            ResponseCode = type("RC", (), {"SUCCESS": 22})
            Network = staticmethod(lambda name: name)

            class Client:
                def __init__(self, network=None): self.network = network
                def set_operator(self, a, k): pass

        def fake_get(url):
            msgs = [{"message": base64.b64encode(m).decode(), "sequence_number": i + 1,
                     "consensus_timestamp": f"1800000000.{i:09d}", "running_hash": "aa"} for i, m in enumerate(posted)]
            if url.endswith("/messages/1"):
                return msgs[0]
            return {"messages": list(reversed(msgs))}

        os.environ.setdefault("HEDERA_OPERATOR_ID", "0.0.1")
        os.environ.setdefault("HEDERA_OPERATOR_KEY", "302e")
        led = L.HederaLedger("testnet", read_only=False, http_get=fake_get, sdk=FakeSDK, poll_s=0)
        self.assertEqual(led.create_topic("memo"), "0.0.777")
        ref = led.submit("0.0.777", b'{"root":"x"}')
        self.assertEqual(ref["sequence_number"], 1)
        self.assertEqual(led.get("0.0.777", 1)["message"], b'{"root":"x"}')
        with self.assertRaises(L.LedgerError):
            L.HederaLedger("testnet", read_only=True).submit("0.0.777", b"{}")


if __name__ == "__main__":
    unittest.main()
