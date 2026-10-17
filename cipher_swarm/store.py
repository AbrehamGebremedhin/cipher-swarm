"""Task store: the coordination substrate of the swarm.

Everything the swarm needs to survive failure lives here, in one SQLite file:

* idempotent task submission (UNIQUE(run_id, idem_key))
* dependency graph with two policies: all_done (skip if a dep dies) and
  all_terminal (run once every dep is done/dead/skipped, e.g. the synthesizer)
* leases + heartbeats + fencing tokens, so a worker that lost its lease can
  never overwrite the result of the worker that replaced it
* attempts counted at claim time, so a task that kills its worker still
  dead-letters instead of crash-looping forever
* atomic "complete + spawn children" so a crash cannot leave half a task graph
* per-run token/call budget and a kill switch
* an append-only event log (the trace used for replay and debugging)
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence

TERMINAL = ("done", "dead", "skipped")
_TERMINAL_SQL = "('done','dead','skipped')"


GENESIS = "0" * 64


def event_hash(prev: str, ts: float, run_id: str, task_id, worker, kind: str, data_json: str) -> str:
    body = json.dumps([prev, repr(float(ts)), run_id, task_id, worker, kind, data_json], separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


class StaleLease(Exception):
    """The caller no longer holds the lease it is acting on."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY,
  created REAL NOT NULL,
  killed INTEGER NOT NULL DEFAULT 0,
  kill_reason TEXT,
  token_cap INTEGER NOT NULL,
  tokens_used INTEGER NOT NULL DEFAULT 0,
  call_cap INTEGER NOT NULL,
  calls_used INTEGER NOT NULL DEFAULT 0,
  meta TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(id),
  idem_key TEXT NOT NULL,
  role TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  dep_policy TEXT NOT NULL DEFAULT 'all_done',
  priority INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  available_at REAL NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_expires REAL,
  fence INTEGER NOT NULL DEFAULT 0,
  result TEXT,
  error TEXT,
  done_attempt INTEGER,
  UNIQUE(run_id, idem_key)
);
CREATE TABLE IF NOT EXISTS deps(
  task_id INTEGER NOT NULL,
  dep_id INTEGER NOT NULL,
  PRIMARY KEY(task_id, dep_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_claim ON tasks(run_id, status, role);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  run_id TEXT NOT NULL,
  task_id INTEGER,
  worker TEXT,
  kind TEXT NOT NULL,
  data TEXT NOT NULL DEFAULT '{}',
  prev TEXT NOT NULL,
  h TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, seq);
CREATE TABLE IF NOT EXISTS anchors(
  run_id TEXT NOT NULL,
  anchor_no INTEGER NOT NULL,
  kind TEXT NOT NULL,
  from_seq INTEGER NOT NULL,
  to_seq INTEGER NOT NULL,
  n INTEGER NOT NULL,
  root TEXT NOT NULL,
  head TEXT NOT NULL,
  topic_id TEXT NOT NULL,
  hcs_seq INTEGER NOT NULL,
  consensus_ts TEXT NOT NULL,
  message TEXT NOT NULL,
  PRIMARY KEY(run_id, anchor_no)
);
"""


@dataclass
class Claim:
    task_id: int
    run_id: str
    idem_key: str
    role: str
    payload: dict
    attempt: int
    max_attempts: int
    fence: int
    lease_expires: float
    deps: dict = field(default_factory=dict)  # dep idem_key -> {"status", "result"}


def result_hash(result) -> str:
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()


class Store:
    def __init__(self, path, clock: Callable[[], float] = time.time, backoff_base: float = 0.5, backoff_cap: float = 30.0):
        self.path = str(path)
        self.clock = clock
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._local = threading.local()
        c = self._conn()
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)

    # -- plumbing ---------------------------------------------------------
    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
        return c

    def close(self):
        c = getattr(self._local, "c", None)
        if c is not None:
            c.close()
            self._local.c = None

    @contextmanager
    def _tx(self):
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def _event(self, c, run_id, kind, task_id=None, worker=None, data=None):
        """Append to the run's hash chain: h = sha256(prev_h || canonical(fields)).
        Runs inside the caller's write transaction, so the chain can't fork."""
        row = c.execute("SELECT h FROM events WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
        prev = row["h"] if row else GENESIS
        ts, d = self.clock(), json.dumps(data or {}, sort_keys=True)
        c.execute(
            "INSERT INTO events(ts, run_id, task_id, worker, kind, data, prev, h) VALUES (?,?,?,?,?,?,?,?)",
            (ts, run_id, task_id, worker, kind, d, prev, event_hash(prev, ts, run_id, task_id, worker, kind, d)),
        )

    def _backoff(self, attempts: int) -> float:
        return min(self.backoff_cap, self.backoff_base * (2 ** max(0, attempts - 1)))

    # -- runs -------------------------------------------------------------
    def create_run(self, run_id: str, token_cap: int = 2_000_000, call_cap: int = 5_000, meta: Optional[dict] = None):
        with self._tx() as c:
            c.execute(
                "INSERT INTO runs(id, created, token_cap, call_cap, meta) VALUES (?,?,?,?,?)",
                (run_id, self.clock(), token_cap, call_cap, json.dumps(meta or {}, sort_keys=True)),
            )
            self._event(c, run_id, "run_created", data={"token_cap": token_cap, "call_cap": call_cap})

    def kill(self, run_id: str, reason: str = "manual"):
        with self._tx() as c:
            c.execute("UPDATE runs SET killed=1, kill_reason=? WHERE id=?", (reason, run_id))
            self._event(c, run_id, "killed", data={"reason": reason})

    def is_killed(self, run_id: str) -> bool:
        r = self._conn().execute("SELECT killed FROM runs WHERE id=?", (run_id,)).fetchone()
        return bool(r and r["killed"])

    def run_terminal(self, run_id: str) -> bool:
        c = self._conn()
        r = c.execute("SELECT killed FROM runs WHERE id=?", (run_id,)).fetchone()
        if r is None or r["killed"]:
            return True
        row = c.execute(
            f"SELECT COUNT(*) AS total, SUM(status NOT IN {_TERMINAL_SQL}) AS open FROM tasks WHERE run_id=?",
            (run_id,),
        ).fetchone()
        return bool(row["total"]) and not row["open"]

    def run_state(self, run_id: str) -> dict:
        c = self._conn()
        r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        counts = {row["status"]: row["n"] for row in c.execute(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE run_id=? GROUP BY status", (run_id,))}
        att = c.execute("SELECT COALESCE(SUM(attempts),0) AS a FROM tasks WHERE run_id=?", (run_id,)).fetchone()["a"]
        return {
            "killed": bool(r["killed"]), "kill_reason": r["kill_reason"],
            "tokens_used": r["tokens_used"], "calls_used": r["calls_used"],
            "counts": counts, "attempts": att, "terminal": self.run_terminal(run_id),
        }

    # -- submission -------------------------------------------------------
    def _submit(self, c, run_id, idem_key, role, payload, deps: Sequence[str] = (),
                dep_policy: str = "all_done", priority: int = 0, max_attempts: int = 3) -> int:
        row = c.execute("SELECT id FROM tasks WHERE run_id=? AND idem_key=?", (run_id, idem_key)).fetchone()
        if row:
            return row["id"]
        cur = c.execute(
            "INSERT INTO tasks(run_id, idem_key, role, payload, dep_policy, priority, max_attempts) VALUES (?,?,?,?,?,?,?)",
            (run_id, idem_key, role, json.dumps(payload, sort_keys=True), dep_policy, priority, max_attempts),
        )
        tid = cur.lastrowid
        for dk in deps:
            d = c.execute("SELECT id FROM tasks WHERE run_id=? AND idem_key=?", (run_id, dk)).fetchone()
            if d is None:
                raise KeyError(f"unknown dependency {dk!r} for task {idem_key!r}")
            c.execute("INSERT INTO deps(task_id, dep_id) VALUES (?,?)", (tid, d["id"]))
        self._event(c, run_id, "task_submitted", tid, data={"idem_key": idem_key, "role": role})
        return tid

    def submit(self, run_id: str, idem_key: str, role: str, payload: dict, **kw) -> int:
        with self._tx() as c:
            return self._submit(c, run_id, idem_key, role, payload, **kw)

    # -- scheduling internals --------------------------------------------
    def _reap(self, c, now: float):
        rows = c.execute(
            "SELECT id, run_id, attempts, max_attempts, lease_owner, fence FROM tasks WHERE status='leased' AND lease_expires < ?",
            (now,),
        ).fetchall()
        for r in rows:
            if r["attempts"] >= r["max_attempts"]:
                c.execute(
                    "UPDATE tasks SET status='dead', error='lease_expired_max_attempts', lease_owner=NULL, lease_expires=NULL WHERE id=?",
                    (r["id"],),
                )
                self._event(c, r["run_id"], "dead", r["id"], r["lease_owner"], {"error": "lease_expired_max_attempts"})
            else:
                c.execute(
                    "UPDATE tasks SET status='pending', available_at=?, lease_owner=NULL, lease_expires=NULL WHERE id=?",
                    (now + self._backoff(r["attempts"]), r["id"]),
                )
                self._event(c, r["run_id"], "lease_expired", r["id"], r["lease_owner"], {"fence": r["fence"]})

    def _settle(self, c):
        """Skip pending all_done tasks whose dependency died or was skipped (cascades)."""
        while True:
            rows = c.execute(
                """SELECT id, run_id FROM tasks WHERE status='pending' AND dep_policy='all_done' AND EXISTS (
                     SELECT 1 FROM deps d JOIN tasks p ON p.id=d.dep_id
                     WHERE d.task_id=tasks.id AND p.status IN ('dead','skipped'))"""
            ).fetchall()
            if not rows:
                return
            for r in rows:
                c.execute("UPDATE tasks SET status='skipped', error='dep_failed' WHERE id=?", (r["id"],))
                self._event(c, r["run_id"], "skipped", r["id"], data={"error": "dep_failed"})

    # -- claim / heartbeat / finish --------------------------------------
    def claim(self, worker: str, roles: Optional[Sequence[str]] = None, run_id: Optional[str] = None,
              lease_s: float = 30.0) -> Optional[Claim]:
        with self._tx() as c:
            now = self.clock()
            self._reap(c, now)
            self._settle(c)
            q = f"""SELECT t.* FROM tasks t JOIN runs r ON r.id=t.run_id
                    WHERE t.status='pending' AND t.available_at<=? AND r.killed=0
                    AND NOT EXISTS (SELECT 1 FROM deps d JOIN tasks p ON p.id=d.dep_id
                                    WHERE d.task_id=t.id AND p.status NOT IN {_TERMINAL_SQL})"""
            params: list[Any] = [now]
            if roles:
                q += " AND t.role IN (%s)" % ",".join("?" * len(roles))
                params += list(roles)
            if run_id:
                q += " AND t.run_id=?"
                params.append(run_id)
            q += " ORDER BY t.priority DESC, t.id LIMIT 1"
            row = c.execute(q, params).fetchone()
            if row is None:
                return None
            fence, attempts = row["fence"] + 1, row["attempts"] + 1
            expires = now + lease_s
            c.execute(
                "UPDATE tasks SET status='leased', lease_owner=?, lease_expires=?, fence=?, attempts=? WHERE id=?",
                (worker, expires, fence, attempts, row["id"]),
            )
            deps = {}
            for d in c.execute(
                "SELECT p.idem_key, p.status, p.result FROM deps d JOIN tasks p ON p.id=d.dep_id WHERE d.task_id=?",
                (row["id"],),
            ):
                deps[d["idem_key"]] = {"status": d["status"], "result": json.loads(d["result"]) if d["result"] else None}
            self._event(c, row["run_id"], "claimed", row["id"], worker, {"attempt": attempts, "fence": fence})
            return Claim(row["id"], row["run_id"], row["idem_key"], row["role"], json.loads(row["payload"]),
                         attempts, row["max_attempts"], fence, expires, deps)

    @staticmethod
    def _holds(row, worker: str, fence: int) -> bool:
        return row is not None and row["status"] == "leased" and row["lease_owner"] == worker and row["fence"] == fence

    def heartbeat(self, task_id: int, worker: str, fence: int, lease_s: float) -> bool:
        """Extend the lease. Returns True if the run has been killed. Raises StaleLease if the lease is lost."""
        with self._tx() as c:
            row = c.execute("SELECT t.*, r.killed AS killed FROM tasks t JOIN runs r ON r.id=t.run_id WHERE t.id=?",
                            (task_id,)).fetchone()
            if not self._holds(row, worker, fence):
                raise StaleLease(f"task {task_id}: lease lost")
            c.execute("UPDATE tasks SET lease_expires=? WHERE id=?", (self.clock() + lease_s, task_id))
            return bool(row["killed"])

    def complete(self, task_id: int, worker: str, fence: int, result: dict, children: Sequence[dict] = ()):
        stale = None
        with self._tx() as c:
            row = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not self._holds(row, worker, fence):
                stale = row["fence"] if row else None
                if row:
                    self._event(c, row["run_id"], "stale_rejected", task_id, worker,
                                {"op": "complete", "fence": fence, "current_fence": row["fence"]})
            else:
                c.execute(
                    "UPDATE tasks SET status='done', result=?, done_attempt=attempts, lease_owner=NULL, lease_expires=NULL, error=NULL WHERE id=?",
                    (json.dumps(result, sort_keys=True), task_id),
                )
                for ch in children:
                    self._submit(c, row["run_id"], **ch)
                self._event(c, row["run_id"], "completed", task_id, worker,
                            {"attempt": row["attempts"], "children": len(children),
                             "result_h": result_hash(result)})  # anchoring this event commits to the result
        if stale is not None:
            raise StaleLease(f"task {task_id}: complete rejected (fence {fence} != {stale})")

    def fail(self, task_id: int, worker: str, fence: int, error: str, retryable: bool = True):
        stale = None
        with self._tx() as c:
            row = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not self._holds(row, worker, fence):
                stale = row["fence"] if row else None
                if row:
                    self._event(c, row["run_id"], "stale_rejected", task_id, worker,
                                {"op": "fail", "fence": fence, "current_fence": row["fence"]})
            elif retryable and row["attempts"] < row["max_attempts"]:
                c.execute(
                    "UPDATE tasks SET status='pending', available_at=?, lease_owner=NULL, lease_expires=NULL, error=? WHERE id=?",
                    (self.clock() + self._backoff(row["attempts"]), error[:500], task_id),
                )
                self._event(c, row["run_id"], "failed_retry", task_id, worker,
                            {"attempt": row["attempts"], "error": error[:500]})
            else:
                c.execute(
                    "UPDATE tasks SET status='dead', lease_owner=NULL, lease_expires=NULL, error=? WHERE id=?",
                    (error[:500], task_id),
                )
                self._event(c, row["run_id"], "dead", task_id, worker, {"attempt": row["attempts"], "error": error[:500]})
        if stale is not None:
            raise StaleLease(f"task {task_id}: fail rejected")

    # -- budget / trace ---------------------------------------------------
    def record_llm(self, run_id: str, task_id: int, worker: str, tokens: int, data: dict) -> bool:
        """Charge one LLM call to the run and log it. Returns True if the run is (now) killed."""
        with self._tx() as c:
            c.execute("UPDATE runs SET tokens_used=tokens_used+?, calls_used=calls_used+1 WHERE id=?", (tokens, run_id))
            r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            killed = bool(r["killed"])
            if not killed and (r["tokens_used"] > r["token_cap"] or r["calls_used"] > r["call_cap"]):
                c.execute("UPDATE runs SET killed=1, kill_reason='budget' WHERE id=?", (run_id,))
                self._event(c, run_id, "budget_kill", task_id, worker,
                            {"tokens_used": r["tokens_used"], "calls_used": r["calls_used"]})
                killed = True
            self._event(c, run_id, "llm_call", task_id, worker, data)
            return killed

    def log(self, run_id: str, kind: str, task_id: Optional[int] = None, worker: Optional[str] = None,
            data: Optional[dict] = None):
        with self._tx() as c:
            self._event(c, run_id, kind, task_id, worker, data)

    # -- reads ------------------------------------------------------------
    def events(self, run_id: str, kinds: Optional[Sequence[str]] = None) -> list[dict]:
        q = "SELECT * FROM events WHERE run_id=?"
        p: list[Any] = [run_id]
        if kinds:
            q += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            p += list(kinds)
        q += " ORDER BY seq"
        return [{**dict(r), "data": json.loads(r["data"])} for r in self._conn().execute(q, p)]

    def raw_events(self, run_id: str, from_seq: int = 0, to_seq: Optional[int] = None) -> list[dict]:
        q, p = "SELECT * FROM events WHERE run_id=? AND seq>?", [run_id, from_seq]
        if to_seq is not None:
            q += " AND seq<=?"
            p.append(to_seq)
        return [dict(r) for r in self._conn().execute(q + " ORDER BY seq", p)]

    def add_anchor(self, rec: dict):
        with self._tx() as c:
            c.execute("""INSERT INTO anchors(run_id, anchor_no, kind, from_seq, to_seq, n, root, head, topic_id,
                         hcs_seq, consensus_ts, message) VALUES (:run_id,:anchor_no,:kind,:from_seq,:to_seq,:n,:root,
                         :head,:topic_id,:hcs_seq,:consensus_ts,:message)""", rec)

    def anchors(self, run_id: str) -> list[dict]:
        return [dict(r) for r in self._conn().execute(
            "SELECT * FROM anchors WHERE run_id=? ORDER BY anchor_no", (run_id,))]

    def get_task(self, task_id: int) -> dict:
        r = self._conn().execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._row(r)

    def tasks(self, run_id: str, role: Optional[str] = None) -> list[dict]:
        q, p = "SELECT * FROM tasks WHERE run_id=?", [run_id]
        if role:
            q += " AND role=?"
            p.append(role)
        return [self._row(r) for r in self._conn().execute(q + " ORDER BY id", p)]

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        d["result"] = json.loads(d["result"]) if d["result"] else None
        return d
