"""Tests for the read-only UI server (ui/serve.py). Stdlib only:

    python -I -m unittest discover -s ui/test
"""
import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

UI = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI.parent))
sys.path.insert(0, str(UI))

import serve  # noqa: E402
from cipher_swarm import ledger as L  # noqa: E402
from cipher_swarm.runtime import submit_run  # noqa: E402
from cipher_swarm.scoreboard import Scoreboard  # noqa: E402
from cipher_swarm.snapshot import DEFAULT_UNIVERSE, build_snapshot, trading_symbols  # noqa: E402
from cipher_swarm.store import GENESIS, Store, event_hash  # noqa: E402
from cipher_swarm.supervisor import run_swarm  # noqa: E402


def tiny_run(store, run_id, n=4, finish=True, clock_shift=0.0):
    """A small DAG through the real Store: n tasks, task i depends on i-1, all completed with results."""
    store.create_run(run_id, meta={"symbols": ["BTCUSDT"], "topics": ["funding"]})
    for i in range(n):
        store.submit(run_id, f"t{i}", "research", {"symbol": "BTCUSDT", "topic": "funding", "stage": 1},
                     deps=[f"t{i - 1}"] if i else [])
    if not finish:
        return
    for i in range(n):
        c = store.claim("w1", run_id=run_id)
        store.log(run_id, "tool_call", c.task_id, "w1", {"name": "funding_stats", "args": {"symbol": "BTCUSDT"},
                                                         "source_id": f"s{i}", "note": "café → ok"})
        store.complete(c.task_id, "w1", c.fence, {"i": i})


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def db(self, rel):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return str(p)


class TestReadOnly(Base):
    def test_rostore_reads_like_store_and_refuses_writes(self):
        path = self.db("a/swarm.db")
        s = Store(path)
        tiny_run(s, "r1")
        ro = serve.ROStore(path)
        self.addCleanup(s.close)
        self.addCleanup(ro.close)
        self.assertEqual(ro.raw_events("r1"), s.raw_events("r1"))
        self.assertEqual(ro.tasks("r1"), s.tasks("r1"))
        with self.assertRaises(sqlite3.OperationalError):
            ro._conn().execute("INSERT INTO runs(id, created, token_cap, call_cap) VALUES ('x', 0, 1, 1)")
        with self.assertRaises(sqlite3.OperationalError):
            ro.kill("r1")  # Store's own write path fails too
        self.assertFalse(s.is_killed("r1"))


class TestDiscovery(Base):
    def test_classifies_runs_and_ignores_other_databases(self):
        a = Store(self.db("a/swarm.db"))
        self.addCleanup(a.close)
        tiny_run(a, "done1")
        tiny_run(a, "killed1")
        a.kill("killed1", "operator")
        tiny_run(a, "live1", finish=False)
        old = Store(self.db("b/c/other.db"), clock=lambda: time.time() - 1000)
        self.addCleanup(old.close)
        tiny_run(old, "stalled1", finish=False)
        Scoreboard(self.db("hist/scores.db")).close()
        c = sqlite3.connect(self.db("a/snap.db"))
        c.execute("CREATE TABLE bars(x)")
        c.close()
        Path(self.db("a/notes.db")).write_text("not sqlite")
        cat = serve.Catalog(self.root)
        self.addCleanup(cat.close)
        doc = cat.listing()
        status = {r["run_id"]: (r["db"], r["status"]) for r in doc["runs"]}
        self.assertEqual(status, {"done1": ("a/swarm.db", "done"), "killed1": ("a/swarm.db", "killed"),
                                  "live1": ("a/swarm.db", "live"), "stalled1": ("b/c/other.db", "stalled")})
        self.assertEqual([s["key"] for s in doc["scoreboards"]], ["hist/scores.db"])
        r = next(x for x in doc["runs"] if x["run_id"] == "done1")
        self.assertEqual((r["tasks"], r["counts"], r["events"]), (4, {"done": 4}, len(a.raw_events("done1"))))

    def test_new_database_appears_without_restart(self):
        cat = serve.Catalog(self.root, rescan_s=0)
        self.assertEqual(cat.listing()["runs"], [])
        late = Store(self.db("late/swarm.db"))
        self.addCleanup(late.close)
        tiny_run(late, "late1")
        self.assertEqual([r["run_id"] for r in cat.listing()["runs"]], ["late1"])

    def test_unknown_db_is_not_found(self):
        s = Store(self.db("a/swarm.db"))
        self.addCleanup(s.close)
        tiny_run(s, "r1")
        cat = serve.Catalog(self.root)
        for bad in ("../a/swarm.db", "a/snap.db", str(self.root / "a/swarm.db"), "/etc/passwd"):
            with self.assertRaises(serve.NotFound):
                cat.store(bad)


class TestSnapshot(Base):
    def setUp(self):
        super().setUp()
        self.path = self.db("swarm.db")
        self.s = Store(self.path)
        self.addCleanup(self.s.close)
        tiny_run(self.s, "r1", n=6)
        led = L.LocalLedger(self.db("ledger.db"))
        self.addCleanup(led.db.close)
        topic = led.create_topic("t")
        L.anchor_run(self.s, "r1", led, topic, "research")
        self.s.log("r1", "tool_call", None, "w1", {"after": "anchor"})  # unanchored tail of 1
        self.cat = serve.Catalog(self.root)
        self.addCleanup(self.cat.close)

    def test_counts_chain_and_anchors_match_the_db(self):
        snap = serve.snapshot(self.cat.store("swarm.db"), "r1")
        evs = self.s.raw_events("r1")
        self.assertEqual(snap["events"]["seq"], [e["seq"] for e in evs])
        self.assertEqual(snap["events"]["h"], [e["h"] for e in evs])
        self.assertEqual(len(snap["tasks"]), len(self.s.tasks("r1")))
        self.assertEqual(sum(len(t["deps"]) for t in snap["tasks"]), 5)
        self.assertEqual(snap["tasks"][1]["deps"], [snap["tasks"][0]["id"]])
        self.assertEqual(snap["tasks"][0]["symbol"], "BTCUSDT")
        self.assertEqual(snap["chain"], {"ok": True, "problems": [], "checked": len(evs), "unanchored_tail": 1})
        (a,) = snap["anchors"]
        self.assertTrue(a["root_ok"])
        self.assertEqual(a["root"], L.merkle_root([e["h"] for e in evs[:-1]]))
        self.assertIsNone(a["mirror_url"])  # local ledger: no mirror node
        self.assertEqual(snap["cursor"], {"seq": evs[-1]["seq"], "task": snap["tasks"][-1]["id"], "anchor": 1})

    def test_columnar_fields_rebuild_each_hash(self):
        snap = serve.snapshot(self.cat.store("swarm.db"), "r1")
        ev, prev = snap["events"], GENESIS
        for i in range(len(ev["seq"])):
            w = ev["worker"][i]
            h = event_hash(ev["prev"][i], float(ev["ts"][i]), "r1", ev["task"][i],
                                 None if w < 0 else snap["workers"][w], snap["kinds"][ev["kind"][i]], ev["data"][i])
            self.assertEqual(h, ev["h"][i])
            self.assertEqual(ev["prev"][i], prev)
            self.assertEqual(repr(float(ev["ts"][i])), ev["ts"][i])  # ts string round-trips exactly
            prev = ev["h"][i]

    def test_tampered_event_is_reported(self):
        c = sqlite3.connect(self.path, isolation_level=None)
        c.execute("UPDATE events SET data='{\"i\": 99}' WHERE seq=(SELECT seq FROM events WHERE kind='completed' LIMIT 1)")
        c.close()
        snap = serve.snapshot(self.cat.store("swarm.db"), "r1")
        self.assertFalse(snap["chain"]["ok"])
        self.assertIn("altered", snap["chain"]["problems"][0])
        self.assertFalse(snap["anchors"][0]["root_ok"] and snap["chain"]["ok"])


class TestStream(Base):
    """A writer thread drives a run through the real Store while a client streams it over HTTP."""

    def setUp(self):
        super().setUp()
        self.path = self.db("live/swarm.db")
        self.s = Store(self.path)
        self.addCleanup(self.s.close)
        tiny_run(self.s, "r1", n=8, finish=False)
        self.srv = serve.make_server(self.root, port=0, poll_s=0.02)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def writer(self):
        w = Store(self.path)
        for i in range(8):
            c = w.claim("w2", run_id="r1")
            w.log("r1", "tool_call", c.task_id, "w2", {"name": "x", "args": {}, "source_id": None})
            time.sleep(0.03)
            children = [{"idem_key": f"child{i}", "role": "verify", "payload": {"symbol": "ETHUSDT"},
                         "deps": [c.idem_key]}] if i < 2 else []
            w.complete(c.task_id, "w2", c.fence, {"i": i}, children)
            time.sleep(0.03)
        for _ in range(2):
            c = w.claim("w3", run_id="r1")
            w.complete(c.task_id, "w3", c.fence, {"child": True})
        w.close()

    def read(self, headers=None, query="after=0", stop_after=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", f"/api/stream?db=live/swarm.db&run=r1&{query}", headers=headers or {})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
        msgs, cur = [], {}
        while True:
            line = resp.readline().decode()
            if not line:
                break
            line = line.rstrip("\n")
            if line == "":
                if cur:
                    msgs.append(cur)
                    if cur.get("event") == "end" or (stop_after and sum(m.get("event") == "delta" for m in msgs) >= stop_after):
                        break
                cur = {}
            elif not line.startswith(":"):
                k, _, v = line.partition(": ")
                cur[k] = v
        conn.close()
        return msgs

    def test_every_event_arrives_once_in_order_with_its_tasks_first(self):
        t = threading.Thread(target=self.writer)
        t.start()
        msgs = self.read()
        t.join()
        self.assertEqual(msgs[-1]["event"], "end")
        seqs, known = [], set()
        for m in msgs[:-1]:
            d = json.loads(m["data"])
            known |= {x["id"] for x in d["tasks"]}
            for tid in d["events"]["task"]:
                self.assertTrue(tid is None or tid in known, "event names a task the client has not seen")
            seqs += d["events"]["seq"]
        self.assertEqual(seqs, [e["seq"] for e in self.s.raw_events("r1")])
        self.assertEqual(len(known), 10)  # 8 tasks + 2 children spawned mid-stream
        # a task's digest arrives in the same message as its completion event, and only then
        seen, kinds = {}, []
        for m in msgs[:-1]:
            d = json.loads(m["data"])
            kinds += d["new_kinds"]
            finished = {str(t) for k, t in zip(d["events"]["kind"], d["events"]["task"]) if kinds[k] in ("completed", "dead")}
            self.assertEqual(set(d["digests"]), finished)
            for tid in d["digests"]:
                self.assertNotIn(tid, seen, "digest sent twice")
                seen[tid] = d["digests"][tid]
        self.assertEqual(set(seen), {str(t["id"]) for t in self.s.tasks("r1") if t["status"] == "done"})

    def test_reconnect_with_last_event_id_is_lossless(self):
        t = threading.Thread(target=self.writer)
        t.start()
        first = self.read(stop_after=1)
        last_id = [m for m in first if m.get("event") == "delta"][-1]["id"]
        d0 = json.loads(first[0]["data"])
        rest = self.read(headers={"Last-Event-ID": last_id},
                         query="kinds=" + ",".join(d0["new_kinds"]) + "&workers=" + ",".join(d0["new_workers"]))
        t.join()
        seqs = [s for m in first + rest if m.get("event") == "delta" for s in json.loads(m["data"])["events"]["seq"]]
        self.assertEqual(seqs, [e["seq"] for e in self.s.raw_events("r1")])

    def test_http_api_and_not_found(self):
        def get(path):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", path)
            r = conn.getresponse()
            body = r.read()
            conn.close()
            return r.status, json.loads(body) if r.getheader("Content-Type") == "application/json" else body
        code, doc = get("/api/runs")
        self.assertEqual((code, [r["run_id"] for r in doc["runs"]]), (200, ["r1"]))
        code, snap = get("/api/run?db=live/swarm.db&run=r1")
        self.assertEqual((code, len(snap["tasks"])), (200, 8))
        code, task = get(f"/api/task?db=live/swarm.db&run=r1&id={snap['tasks'][0]['id']}")
        self.assertEqual((code, task["idem_key"], task["payload"]["topic"]), (200, "t0", "funding"))
        self.assertEqual(get("/api/run?db=../live/swarm.db&run=r1")[0], 404)
        self.assertEqual(get("/api/run?db=live/swarm.db&run=nope")[0], 404)
        self.assertEqual(get("/api/task?db=live/swarm.db&run=r1&id=99999")[0], 404)
        self.assertEqual(get("/api/nope?db=live/swarm.db&run=r1")[0], 404)

    def test_missing_asset_is_404_not_index_html(self):
        """A tab opened before dist was rebuilt asks for old asset hashes: those must 404, not come back as HTML."""
        from unittest import mock

        def get(path):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", path)
            r = conn.getresponse()
            body = r.read()
            conn.close()
            return r.status, r.getheader("Content-Type"), body

        with tempfile.TemporaryDirectory() as d:
            dist = Path(d)
            (dist / "assets").mkdir()
            (dist / "index.html").write_text("<!doctype html><title>ui</title>", encoding="utf-8")
            (dist / "assets" / "scene-NEW.js").write_text("export {};", encoding="utf-8")
            with mock.patch.object(serve, "DIST", dist):
                self.assertEqual(get("/assets/scene-NEW.js")[:2], (200, "text/javascript"))
                code, ctype, body = get("/assets/scene-OLD.js")
                self.assertEqual((code, ctype), (404, "text/plain"))
                self.assertIn(b"reload", body)
                self.assertEqual(get("/")[:2], (200, "text/html"))
                self.assertEqual(get("/history")[:2], (200, "text/html"))  # extensionless: SPA fallback
                self.assertEqual(get("/../../etc/passwd")[:2], (200, "text/html"))  # traversal still refused


class TestMockRun(unittest.TestCase):
    """One real swarm run (mock model, local ledger) through every endpoint, plus the static export."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.root = Path(cls.dir.name)
        snap = str(cls.root / "snap.db")
        build_snapshot(snap, DEFAULT_UNIVERSE)
        db = str(cls.root / "run" / "swarm.db")
        os.makedirs(os.path.dirname(db))
        s = Store(db)
        submit_run(s, "m1", trading_symbols(DEFAULT_UNIVERSE)[:3], ["funding", "trend", "vol"], ledger=True,
                   forecast=True)
        Scoreboard(str(cls.root / "run" / "scores.db")).close()
        stats = run_swarm(db, "m1", 3, snap, env_extra={"SWARM_MOCK": json.dumps({"latency_s": 0}),
                                                        "SWARM_SCOREBOARD": str(cls.root / "run" / "scores.db")},
                          timeout_s=120, lease_s=2.0, ledger_spec="local:" + str(cls.root / "run" / "ledger.db"))
        s.close()
        assert stats["terminal"], stats
        cls.cat = serve.Catalog(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.cat.close()
        cls.dir.cleanup()

    def test_report_digests_match_the_final_anchor(self):
        rep = serve.report(self.cat.store("run/swarm.db"), "m1")
        self.assertIsNotNone(rep["brief"])
        self.assertIsNotNone(rep["final_anchor"])
        for name in ("brief", "alloc", "defense", "forecasts"):
            self.assertTrue(rep["digests"][name]["self_ok"], name)
            self.assertTrue(rep["digests"][name]["committed_ok"], name)

    def test_snapshot_and_forecasts(self):
        st = self.cat.store("run/swarm.db")
        snap = serve.snapshot(st, "m1")
        self.assertTrue(snap["chain"]["ok"])
        self.assertTrue(all(a["root_ok"] for a in snap["anchors"]))
        self.assertEqual([a["kind"] for a in snap["anchors"]], ["research", "final"])
        fc = serve.forecasts(st, "m1", serve._scoreboards_for(self.cat, "run/swarm.db"))
        self.assertTrue(fc["complete"])
        self.assertEqual(len(fc["forecasts"]), 3 * 4)
        from cipher_swarm import quant as q
        for f in fc["forecasts"]:
            p = q.aggregate_logodds([m["p"] for m in f["members"]], f["weights"], fc["extremize"])
            self.assertAlmostEqual(round(p, 6), f["p_final"], places=6)

    def test_digests_cover_every_finished_task_by_role(self):
        st = self.cat.store("run/swarm.db")
        snap = serve.snapshot(st, "m1")
        tasks = {str(t["id"]): t for t in st.tasks("m1")}
        dg = snap["digests"]
        self.assertEqual(set(dg), {k for k, t in tasks.items() if t["status"] in ("done", "dead")})
        for k, d in dg.items():
            t = tasks[k]
            r = t["result"] or {}
            if t["status"] == "dead":
                self.assertIn("error", d)
            elif r.get("noop"):
                self.assertEqual(d, {"noop": True})
            elif t["role"] == "research":
                self.assertEqual([x[0] for x in d["f"]], [f["metric"] for f in r["findings"]])
            elif t["role"] == "verify":
                self.assertEqual(d["ok"], r["ok"])
                if r["ok"]:
                    self.assertEqual(set(d["metrics"]), set(r["metrics"]))
            elif t["role"] == "forecast":
                self.assertEqual(d["p"], r["p_final"])
            elif t["role"] == "anchor":
                self.assertEqual(d["hcs_seq"], r["anchor"]["hcs_sequence"])
            elif t["role"] == "judge":
                self.assertEqual(d["verdict"], r["verdict"])
        self.assertLess(len(json.dumps(dg)), 400_000)

    def test_static_export_equals_the_api(self):
        out = self.root / "export"
        doc = serve.export(self.root, out)
        self.assertEqual([r["run_id"] for r in doc["runs"]], ["m1"])
        d = out / doc["runs"][0]["static"]
        snap = json.loads((d / "run.json").read_text())
        live = serve.snapshot(self.cat.store("run/swarm.db"), "m1")
        self.assertEqual({k: v for k, v in snap.items() if k != "db"}, {k: v for k, v in live.items() if k != "db"})
        tasks = json.loads((d / "tasks.json").read_text())
        self.assertEqual(len(tasks), len(live["tasks"]))
        self.assertTrue((out / "runs.json").exists())


if __name__ == "__main__":
    unittest.main()
