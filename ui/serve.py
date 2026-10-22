"""Swarm Ledger UI server: read-only HTTP + SSE over the swarm's SQLite files.

    python ui/serve.py --root runs/ [--scores runs/hist/scores.db] [--port 8765]
    python ui/serve.py export --root runs/ --out ui/public/data [--db REL --run ID]

Watch-only by construction: every database is opened `mode=ro` with `query_only`, so a bug here can
never write to a run, even one that is still in progress. Runs are found by scanning --root for SQLite
files that carry the swarm schema (runs/tasks/events); scoreboards by the forecasts/agent_stats tables.
A `db` request parameter must name a file the scan found, so the server cannot be used to read anything else.

Live mode is an SSE stream that polls a run's events table by seq. Each poll reads events, new tasks and
new anchors in one read transaction, so a task always arrives no later than the first event that names it.
Stdlib only, like the rest of the repo.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from cipher_swarm import ledger as L  # noqa: E402
from cipher_swarm import runtime  # noqa: E402
from cipher_swarm.store import GENESIS, Store  # noqa: E402

DIST = Path(__file__).resolve().parent / "dist"
SKIP_DIRS = {"node_modules", ".git", ".venv", "__pycache__", "dist"}
PAYLOAD_KEYS = ("symbol", "topic", "stage", "qtype", "method", "cell", "kind")
LIVE_WINDOW_S = 120.0
POLL_S = 0.25
HEARTBEAT_S = 10.0
BATCH = 2000


def ro_uri(path) -> str:
    return Path(path).resolve().as_uri() + "?mode=ro"


def ro_connect(path) -> sqlite3.Connection:
    c = sqlite3.connect(ro_uri(path), uri=True, timeout=30, isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    c.execute("PRAGMA query_only=1")
    return c


class ROStore(Store):
    """Store whose every connection is read-only. Reuses all of Store's read methods unchanged."""

    def __init__(self, path):
        self.path = str(path)
        self.clock = time.time
        self._local = threading.local()

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = self._local.c = ro_connect(self.path)
        return c


def doc_digest(doc: dict) -> str:
    """Every report (brief, allocation, defense, forecasts) digests the canonical JSON of itself minus `digest`."""
    return hashlib.sha256(L.canonical({k: v for k, v in doc.items() if k != "digest"})).hexdigest()


def _tables(path) -> set:
    try:
        c = ro_connect(path)
        try:
            return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            c.close()
    except sqlite3.Error:
        return set()


def _mtime(path) -> float:
    return max((os.path.getmtime(p) for p in (path, f"{path}-wal") if os.path.exists(p)), default=0.0)


# ---------------------------------------------------------------- discovery
class Catalog:
    """What lives under --root: swarm databases (with their runs) and scoreboards. Rescanned lazily."""

    def __init__(self, root, scores=None, rescan_s: float = 3.0, live_window_s: float = LIVE_WINDOW_S):
        self.root = Path(root).resolve()
        self.default_scores = Path(scores).resolve() if scores else None
        self.rescan_s, self.live_window_s = rescan_s, live_window_s
        self._lock = threading.Lock()
        self._scanned = 0.0
        self._kind: dict[str, tuple[float, str]] = {}  # abs path -> (size-ish mtime, 'swarm'|'scores'|'')
        self.swarm: dict[str, Path] = {}
        self.scores: dict[str, Path] = {}
        self._runs_cache: dict[str, tuple[float, list]] = {}
        self._stores: dict[str, ROStore] = {}

    def key(self, p: Path) -> str:
        try:
            return p.relative_to(self.root).as_posix()
        except ValueError:
            return p.as_posix()  # --scores outside the root

    def scan(self, force: bool = False):
        with self._lock:
            if not force and time.time() - self._scanned < self.rescan_s:
                return
            swarm, scores = {}, {}
            for dirpath, dirnames, filenames in os.walk(self.root):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for fn in filenames:
                    if not fn.endswith(".db"):
                        continue
                    p = Path(dirpath, fn).resolve()
                    kind = self._classify(p)
                    if kind == "swarm":
                        swarm[self.key(p)] = p
                    elif kind == "scores":
                        scores[self.key(p)] = p
            if self.default_scores and self.default_scores.exists() and self._classify(self.default_scores) == "scores":
                scores[self.key(self.default_scores)] = self.default_scores
            self.swarm, self.scores, self._scanned = swarm, scores, time.time()

    def _classify(self, p: Path) -> str:
        m = os.path.getmtime(p)
        hit = self._kind.get(str(p))
        if hit and hit[0] == m:
            return hit[1]
        t = _tables(p)
        kind = "swarm" if {"runs", "tasks", "events"} <= t else "scores" if {"forecasts", "agent_stats"} <= t else ""
        self._kind[str(p)] = (m, kind)
        return kind

    def store(self, db_key: str) -> ROStore:
        self.scan()
        p = self.swarm.get(db_key)
        if p is None:
            raise NotFound(f"unknown db {db_key!r}")
        with self._lock:
            st = self._stores.get(db_key)
            if st is None:
                st = self._stores[db_key] = ROStore(p)
        return st

    def close(self):
        """Close this thread's connections (each store keeps one per thread)."""
        for st in list(self._stores.values()):
            st.close()

    def scores_path(self, key=None) -> Path:
        self.scan()
        if key:
            if key not in self.scores:
                raise NotFound(f"unknown scoreboard {key!r}")
            return self.scores[key]
        if self.default_scores and self.key(self.default_scores) in self.scores:
            return self.default_scores
        best = max(self.scores.values(), key=_resolved_count, default=None)
        if best is None:
            raise NotFound("no scoreboard under the root")
        return best

    def runs(self, db_key: str) -> list:
        p = self.swarm[db_key]
        m = _mtime(p)
        hit = self._runs_cache.get(db_key)
        if hit and hit[0] == m:
            rows = hit[1]
        else:
            rows = _list_runs(ro_connect(p))
            self._runs_cache[db_key] = (m, rows)
        now = time.time()
        out = []
        for r in rows:
            if r["killed"]:
                status = "killed"
            elif r["terminal"]:
                status = "done"
            else:
                status = "live" if now - (r["last_ts"] or r["created"]) < self.live_window_s else "stalled"
            out.append({**r, "db": db_key, "status": status})
        return out

    def listing(self) -> dict:
        self.scan()
        runs = [r for k in sorted(self.swarm) for r in self.runs(k)]
        runs.sort(key=lambda r: r["last_ts"] or r["created"], reverse=True)
        return {"root": str(self.root), "now": time.time(), "runs": runs,
                "scoreboards": [{"key": k, "resolved": _resolved_count(p)} for k, p in sorted(self.scores.items())],
                "default_scores": self.key(self.scores_path()) if self.scores else None}


def _resolved_count(p: Path) -> int:
    try:
        c = ro_connect(p)
        try:
            return c.execute("SELECT COUNT(*) FROM forecasts WHERE resolved=1").fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error:
        return 0


def _list_runs(c: sqlite3.Connection) -> list:
    try:
        ev = {r["run_id"]: r for r in c.execute(
            "SELECT run_id, COUNT(*) AS n, MAX(seq) AS last_seq, MAX(ts) AS last_ts, MIN(ts) AS first_ts FROM events GROUP BY run_id")}
        st: dict = {}
        for r in c.execute("SELECT run_id, status, COUNT(*) AS n FROM tasks GROUP BY run_id, status"):
            st.setdefault(r["run_id"], {})[r["status"]] = r["n"]
        anchors: dict = {}
        has_anchors = c.execute("SELECT 1 FROM sqlite_master WHERE name='anchors'").fetchone()
        if has_anchors:
            for r in c.execute("SELECT run_id, COUNT(*) AS n, MAX(topic_id) AS topic FROM anchors GROUP BY run_id"):
                anchors[r["run_id"]] = r
        models: dict = {}
        for r in c.execute("SELECT DISTINCT run_id, json_extract(data, '$.agent') AS a FROM events WHERE kind='llm_call'"):
            if r["a"]:
                models.setdefault(r["run_id"], []).append(r["a"])
        out = []
        for r in c.execute("SELECT * FROM runs ORDER BY created"):
            counts = st.get(r["id"], {})
            e = ev.get(r["id"])
            a = anchors.get(r["id"])
            meta = json.loads(r["meta"] or "{}")
            out.append({
                "run_id": r["id"], "created": r["created"], "killed": bool(r["killed"]), "kill_reason": r["kill_reason"],
                "tokens_used": r["tokens_used"], "token_cap": r["token_cap"],
                "calls_used": r["calls_used"], "call_cap": r["call_cap"],
                "symbols": meta.get("symbols", []), "topics": meta.get("topics", []),
                "ledger": bool(meta.get("ledger")), "forecast": bool(meta.get("forecast")),
                "counts": counts, "tasks": sum(counts.values()),
                "terminal": bool(counts) and not any(v for k, v in counts.items() if k not in ("done", "dead", "skipped")),
                "events": e["n"] if e else 0, "last_seq": e["last_seq"] if e else 0,
                "first_ts": e["first_ts"] if e else None, "last_ts": e["last_ts"] if e else None,
                "anchors": a["n"] if a else 0, "topic_id": a["topic"] if a else None,
                "models": sorted(models.get(r["id"], [])),
            })
        return out
    finally:
        c.close()


class NotFound(Exception):
    pass


# ---------------------------------------------------------------- serializers
def _task_row(r) -> dict:
    p = json.loads(r["payload"])
    return {"id": r["id"], "idem_key": r["idem_key"], "role": r["role"], "status": r["status"],
            "attempts": r["attempts"], "max_attempts": r["max_attempts"], "dep_policy": r["dep_policy"],
            "priority": r["priority"], "error": (r["error"] or "")[:200] or None,
            **{k: p[k] for k in PAYLOAD_KEYS if k in p and isinstance(p[k], (str, int, float))}}


def _tasks(c, run_id: str, after_id: int = 0) -> list:
    rows = c.execute("SELECT id, idem_key, role, status, attempts, max_attempts, dep_policy, priority, error, payload "
                     "FROM tasks WHERE run_id=? AND id>? ORDER BY id", (run_id, after_id)).fetchall()
    if not rows:
        return []
    out = [_task_row(r) for r in rows]
    deps: dict = {}
    for d in c.execute("SELECT d.task_id, d.dep_id FROM deps d JOIN tasks t ON t.id=d.task_id "
                       "WHERE t.run_id=? AND t.id>? ORDER BY d.task_id, d.dep_id", (run_id, after_id)):
        deps.setdefault(d["task_id"], []).append(d["dep_id"])
    for t in out:
        t["deps"] = deps.get(t["id"], [])
    return out


def _r6(v):
    return round(v, 6) if isinstance(v, float) else v


def digest(role: str, status: str, result, error) -> dict:
    """The few numbers an animation needs from a finished task's result (the drawer still fetches it in full)."""
    if status == "dead":
        return {"error": (error or "").strip().split("\n")[0][:160]}
    r = result if isinstance(result, dict) else {}
    if r.get("noop"):
        return {"noop": True}
    if role in ("research", "riskres"):
        return {"calls": r.get("calls"), "f": [[f.get("metric"), _r6(f.get("value")), f.get("label")] for f in r.get("findings", [])[:8]]}
    if role in ("verify", "riskver"):
        out = {"ok": bool(r.get("ok")), "cell": r.get("cell")}
        if r.get("ok"):
            out["metrics"] = {k: _r6(v) for k, v in (r.get("metrics") or {}).items()}
            out["label"] = r.get("label")
        else:
            out["refuted"] = [[x.get("metric"), x.get("reasons", [])] for x in r.get("refuted", [])]
            out["missing"] = r.get("missing", [])
        return out
    if role == "forecast":
        return {"p": r.get("p_final"), "m": [[x["agent"], x["p"]] for x in r.get("members", [])], "w": r.get("weights"),
                "q": r.get("qtype"), "ai": bool(r.get("routed_to_ai"))}
    if role == "challenge":
        return {"cell": r.get("cell"), "param": r.get("param"), "value": r.get("value")}
    if role == "defend":
        return {"cell": r.get("cell"), "position": r.get("position"), "citations": len(r.get("citations") or [])}
    if role == "judge":
        return {"cell": r.get("cell"), "verdict": r.get("verdict"), "from": r.get("original_label"), "to": r.get("perturbed_label")}
    if role == "allocate":
        p = r.get("proposal") or {}
        return {"method": p.get("method"), "deployed": _r6(p.get("deployed")), "n": len(p.get("weights") or {})}
    if role == "synth":
        cov = (r.get("brief") or {}).get("coverage") or {}
        return {"verified": cov.get("verified_cells"), "expected": cov.get("expected_cells"), "escalated": r.get("escalated_cells")}
    if role == "anchor":
        a = r.get("anchor") or {}
        return {"topic": a.get("topic_id"), "hcs_seq": a.get("hcs_sequence"), "consensus_ts": a.get("consensus_timestamp")}
    if isinstance(r.get("report"), dict):
        return {"report": True, "digest": r["report"].get("digest")}
    if role == "plan":
        return {"cells": r.get("cells")}
    return {}


def _digests(c, run_id: str, task_ids=None) -> dict:
    q = "SELECT id, role, status, result, error FROM tasks WHERE run_id=? AND status IN ('done','dead')"
    params: list = [run_id]
    if task_ids is not None:
        if not task_ids:
            return {}
        q += " AND id IN (%s)" % ",".join("?" * len(task_ids))
        params += list(task_ids)
    return {str(r["id"]): digest(r["role"], r["status"], json.loads(r["result"]) if r["result"] else None, r["error"])
            for r in c.execute(q, params)}


class Tables:
    """String tables for the columnar event encoding; indexes are stable for the life of a stream."""

    def __init__(self):
        self.kinds: list = []
        self.workers: list = []
        self._k: dict = {}
        self._w: dict = {}

    def kind(self, k: str) -> int:
        if k not in self._k:
            self._k[k] = len(self.kinds)
            self.kinds.append(k)
        return self._k[k]

    def worker(self, w) -> int:
        if w is None:
            return -1
        if w not in self._w:
            self._w[w] = len(self.workers)
            self.workers.append(w)
        return self._w[w]


def encode_events(rows: list, tables: Tables) -> dict:
    """Columnar events. `ts` is repr(float(ts)) exactly as event_hash saw it, `data` the stored JSON text, so the
    browser can recompute every hash; `prev` is sent rather than inferred so link checks test the stored value."""
    return {"seq": [r["seq"] for r in rows], "ts": [repr(float(r["ts"])) for r in rows],
            "task": [r["task_id"] for r in rows], "worker": [tables.worker(r["worker"]) for r in rows],
            "kind": [tables.kind(r["kind"]) for r in rows], "data": [r["data"] for r in rows],
            "prev": [r["prev"] for r in rows], "h": [r["h"] for r in rows]}


def _anchor(a: dict, events: list | None) -> dict:
    out = {k: a[k] for k in ("anchor_no", "kind", "from_seq", "to_seq", "n", "root", "head", "topic_id", "hcs_seq",
                             "consensus_ts")}
    out["message"] = json.loads(a["message"])
    if events is not None:
        covered = [e["h"] for e in events if a["from_seq"] < e["seq"] <= a["to_seq"]]
        out["root_ok"] = bool(covered) and L.merkle_root(covered) == a["root"]
    network = os.environ.get("SWARM_UI_HEDERA_NETWORK", "testnet")
    out["mirror_url"] = (None if a["topic_id"].startswith("local.")
                         else f"{L.MIRROR.get(network, L.MIRROR['testnet'])}/api/v1/topics/{a['topic_id']}/messages/{a['hcs_seq']}")
    return out


def _run_row(c, run_id: str):
    r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if r is None:
        raise NotFound(f"unknown run {run_id!r}")
    return r


def _anchors(c, run_id: str, after_no: int = 0) -> list:
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='anchors'").fetchone():
        return []
    return [dict(r) for r in c.execute("SELECT * FROM anchors WHERE run_id=? AND anchor_no>? ORDER BY anchor_no",
                                       (run_id, after_no))]


def run_state(c, run_id: str) -> dict:
    r = _run_row(c, run_id)
    counts = {x["status"]: x["n"] for x in c.execute(
        "SELECT status, COUNT(*) AS n FROM tasks WHERE run_id=? GROUP BY status", (run_id,))}
    terminal = bool(r["killed"]) or (bool(counts) and not any(v for k, v in counts.items() if k not in ("done", "dead", "skipped")))
    return {"killed": bool(r["killed"]), "kill_reason": r["kill_reason"], "tokens_used": r["tokens_used"],
            "token_cap": r["token_cap"], "calls_used": r["calls_used"], "call_cap": r["call_cap"],
            "counts": counts, "terminal": terminal}


def snapshot(store: ROStore, run_id: str) -> dict:
    """Everything a view needs up to now, read in one transaction. `cursor` is where a live stream resumes."""
    c = store._conn()
    c.execute("BEGIN")
    try:
        r = _run_row(c, run_id)
        evs = [dict(x) for x in c.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,))]
        tasks = _tasks(c, run_id)
        anchors = _anchors(c, run_id)
        state = run_state(c, run_id)
        digests = _digests(c, run_id)
    finally:
        c.execute("COMMIT")
    tables = Tables()
    problems = L.check_chain(evs, GENESIS)
    last_anchored = anchors[-1]["to_seq"] if anchors else 0
    return {
        "run_id": run_id, "db": store.path, "created": r["created"], "meta": json.loads(r["meta"] or "{}"),
        "state": state, "tasks": tasks, "events": encode_events(evs, tables),
        "kinds": tables.kinds, "workers": tables.workers,
        "anchors": [_anchor(a, evs) for a in anchors],
        "digests": digests,
        "chain": {"ok": not problems, "problems": problems[:20], "checked": len(evs),
                  "unanchored_tail": sum(1 for e in evs if e["seq"] > last_anchored)},
        "cursor": {"seq": evs[-1]["seq"] if evs else 0, "task": tasks[-1]["id"] if tasks else 0,
                   "anchor": anchors[-1]["anchor_no"] if anchors else 0},
    }


def delta(c, run_id: str, cur: dict, tables: Tables) -> dict | None:
    """New rows since `cur` (mutated to the new cursor), or None when nothing changed."""
    c.execute("BEGIN")
    try:
        evs = [dict(x) for x in c.execute("SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                                          (run_id, cur["seq"], BATCH))]
        tasks = _tasks(c, run_id, cur["task"])
        anchors = _anchors(c, run_id, cur["anchor"])
        state = run_state(c, run_id)
        # digests of the tasks that finished in this batch, read in the same transaction as their events
        finished = sorted({e["task_id"] for e in evs if e["kind"] in ("completed", "dead") and e["task_id"] is not None})
        digests = _digests(c, run_id, finished)
    finally:
        c.execute("COMMIT")
    if not (evs or tasks or anchors) and state == cur.get("state"):
        return None
    k0, w0 = len(tables.kinds), len(tables.workers)
    out = {"events": encode_events(evs, tables), "tasks": tasks, "state": state,
           "anchors": [_anchor(a, None) for a in anchors], "digests": digests}
    out["new_kinds"], out["new_workers"] = tables.kinds[k0:], tables.workers[w0:]
    if evs:
        cur["seq"] = evs[-1]["seq"]
    if tasks:
        cur["task"] = tasks[-1]["id"]
    if anchors:
        cur["anchor"] = anchors[-1]["anchor_no"]
    cur["state"] = state
    out["cursor"] = {k: cur[k] for k in ("seq", "task", "anchor")}
    out["more"] = len(evs) == BATCH
    return out


def task_detail(store: ROStore, run_id: str, task_id: int) -> dict:
    c = store._conn()
    r = c.execute("SELECT * FROM tasks WHERE id=? AND run_id=?", (task_id, run_id)).fetchone()
    if r is None:
        raise NotFound(f"no task {task_id} in run {run_id!r}")
    t = Store._row(r)
    return {k: t[k] for k in ("id", "idem_key", "role", "status", "attempts", "max_attempts", "fence", "payload",
                              "result", "error", "done_attempt", "lease_owner", "dep_policy", "priority")}


def report(store: ROStore, run_id: str) -> dict:
    _run_row(store._conn(), run_id)
    docs = {"brief": runtime.get_brief(store, run_id), "alloc": runtime.get_allocation(store, run_id),
            "defense": runtime.get_defense(store, run_id), "forecasts": runtime.get_forecasts(store, run_id)}
    final = next((a for a in reversed(store.anchors(run_id)) if a["kind"] == "final"), None)
    msg = json.loads(final["message"]) if final else {}
    digests = {}
    for name, d in docs.items():
        if d is None:
            continue
        committed = msg.get(f"{'forecast' if name == 'forecasts' else name}_digest")
        digests[name] = {"digest": d.get("digest"), "self_ok": doc_digest(d) == d.get("digest"),
                         "committed": committed, "committed_ok": committed == d.get("digest") if final else None}
    if docs["forecasts"]:
        docs["forecasts"] = {k: v for k, v in docs["forecasts"].items() if k != "forecasts"}  # served by /api/forecasts
    return {"run_id": run_id, **docs, "refuted": runtime.get_refuted(store, run_id), "digests": digests,
            "final_anchor": _anchor(final, None) if final else None}


def forecasts(store: ROStore, run_id: str, scores_paths: list) -> dict:
    from cipher_swarm.forecast_roles import FORECAST
    doc = runtime.get_forecasts(store, run_id)
    fs = list(doc["forecasts"]) if doc else []
    if not fs:  # no report yet (live run): the forecasts that have completed so far
        fs = sorted((t["result"] for t in store.tasks(run_id, "forecast") if t["status"] == "done" and t["result"]),
                    key=lambda f: f["qid"])
    resolved = {}
    fids = [f"{run_id}|{f['qid']}" for f in fs]
    for p in scores_paths:
        if not fids:
            break
        try:
            c = ro_connect(p)
        except sqlite3.Error:
            continue
        try:
            q = "SELECT fid, resolved, y, brier, outcome, resolved_at FROM forecasts WHERE fid IN (%s)" % ",".join("?" * len(fids))
            for r in c.execute(q, fids):
                if r["fid"] not in resolved or r["resolved"]:
                    resolved[r["fid"]] = {"resolved": r["resolved"], "y": r["y"], "brier": r["brier"],
                                          "outcome": json.loads(r["outcome"]) if r["outcome"] else None,
                                          "resolved_at": r["resolved_at"], "scoreboard": str(p)}
        except sqlite3.Error:
            pass
        finally:
            c.close()
    for f in fs:
        f["score"] = resolved.get(f"{run_id}|{f['qid']}")
    return {"run_id": run_id, "extremize": FORECAST["extremize"], "complete": doc is not None,
            "digest": doc.get("digest") if doc else None, "routing": doc.get("routing") if doc else None,
            "forecasts": fs}


_cal_lock = threading.Lock()
_cal_cache: dict = {}


def calibration(path: Path) -> dict:
    """calibration.report and Scoreboard.report open the file read-write, so they run on a private copy."""
    from cipher_swarm import calibration as C
    from cipher_swarm.scoreboard import Scoreboard
    m = _mtime(path)
    with _cal_lock:
        hit = _cal_cache.get(str(path))
        if hit and hit[0] == m:
            return hit[1]
        tmp = tempfile.mkdtemp(prefix="swarm-ui-")
        try:
            copy = os.path.join(tmp, "scores.db")
            src, dst = ro_connect(path), sqlite3.connect(copy)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()
            cal = C.report(copy)
            b = Scoreboard(copy)
            try:
                board = b.report()
                stats = [{"agent": r[0], "metric": r[1], "n": r[2], "mean": r[3] / r[2] if r[2] else None}
                         for r in b.db.execute("SELECT agent, metric, n, total FROM agent_stats ORDER BY agent, metric")]
                weights = {a: b.weight(a) for a in b.agents() if not a.startswith("interval:")}
            finally:
                b.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        out = {"scoreboard": str(path), "calibration": cal, "board": board, "stats": stats, "weights": weights}
        _cal_cache[str(path)] = (m, out)
        return out


# ---------------------------------------------------------------- HTTP
def _q(qs: dict, k: str, default=None):
    v = qs.get(k)
    return v[0] if v else default


class Handler(BaseHTTPRequestHandler):
    catalog: Catalog = None  # set by make_server
    poll_s = POLL_S
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("SWARM_UI_LOG"):
            super().log_message(fmt, *args)

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        try:
            if u.path.startswith("/api/"):
                self._api(u.path[5:], qs)
            else:
                self._static(u.path)
        except NotFound as e:
            self._json({"error": str(e)}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # keep serving; surface the error to the client
            try:
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            except OSError:
                pass
        finally:
            self.catalog.close()  # thread-local: closes only this request thread's connections

    def _api(self, name: str, qs: dict):
        cat = self.catalog
        if name == "runs":
            return self._json(cat.listing())
        if name == "calibration":
            return self._json(calibration(cat.scores_path(_q(qs, "scores"))))
        db, run = _q(qs, "db"), _q(qs, "run")
        if not db or not run:
            raise NotFound("db and run are required")
        store = cat.store(db)
        if name == "run":
            return self._json(snapshot(store, run))
        if name == "stream":
            return self._stream(store, run, qs)
        if name == "task":
            return self._json(task_detail(store, run, int(_q(qs, "id", "0"))))
        if name == "report":
            return self._json(report(store, run))
        if name == "forecasts":
            return self._json(forecasts(store, run, _scoreboards_for(cat, db)))
        raise NotFound(f"no endpoint {name!r}")

    def _stream(self, store: ROStore, run_id: str, qs: dict):
        """SSE. The event id is 'seq:task:anchor', so EventSource's automatic reconnect resumes losslessly."""
        last = self.headers.get("Last-Event-ID")
        parts = (last or "").split(":") if last else [_q(qs, "after", "0"), _q(qs, "tasks_after", "0"), _q(qs, "anchors_after", "0")]
        cur = {"seq": int(parts[0] or 0), "task": int(parts[1] or 0) if len(parts) > 1 else 0,
               "anchor": int(parts[2] or 0) if len(parts) > 2 else 0}
        c = store._conn()
        _run_row(c, run_id)
        tables = Tables()
        for k in (_q(qs, "kinds", "") or "").split(","):  # the client's tables, so indexes stay consistent
            if k:
                tables.kind(k)
        for w in (_q(qs, "workers", "") or "").split(","):
            if w:
                tables.worker(w)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        beat = time.time()
        while True:
            d = delta(c, run_id, cur, tables)
            if d is not None:
                eid = f"{cur['seq']}:{cur['task']}:{cur['anchor']}"
                self.wfile.write(f"id: {eid}\nevent: delta\ndata: {json.dumps(d, separators=(',', ':'))}\n\n".encode())
                self.wfile.flush()
                beat = time.time()
                if d["more"]:
                    continue
            if cur.get("state", {}).get("terminal") and d is None:
                self.wfile.write(b"event: end\ndata: {}\n\n")
                self.wfile.flush()
                return
            if time.time() - beat > HEARTBEAT_S:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                beat = time.time()
            time.sleep(self.poll_s)

    def _static(self, path: str):
        base = DIST.resolve()
        rel = path.lstrip("/") or "index.html"
        f = (base / rel).resolve()
        inside = base in f.parents or f == base
        if inside and not f.is_file() and Path(rel).suffix:
            # A missing file (an asset hash from before `npm run build` replaced dist, asked for by a tab opened
            # earlier) is a 404, not index.html: served as the script it was asked for, HTML fails as a MIME
            # error the page cannot explain. The page offers a reload instead.
            return self._send(404, b"not found (the UI was rebuilt: reload the page)", "text/plain")
        if not inside or not f.is_file():
            f = base / "index.html"  # SPA fallback; also refuses traversal
        if not f.is_file():
            return self._send(404, b"ui/dist not built: run `npm run build` in ui/ (or use the Vite dev server)",
                              "text/plain")
        ctype = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".json": "application/json",
                 ".svg": "image/svg+xml", ".woff2": "font/woff2", ".woff": "font/woff", ".png": "image/png",
                 ".ico": "image/x-icon"}.get(f.suffix, "application/octet-stream")
        self._send(200, f.read_bytes(), ctype)


def _scoreboards_for(cat: Catalog, db_key: str) -> list:
    """Where a run's forecasts may have been scored: scores.db next to its swarm db first (the CLI default)."""
    here = cat.swarm[db_key].parent / "scores.db"
    paths = [here] if here.exists() else []
    return paths + [p for p in cat.scores.values() if p != here]


def make_server(root, scores=None, host: str = "127.0.0.1", port: int = 8765, poll_s: float = POLL_S,
                live_window_s: float = LIVE_WINDOW_S) -> ThreadingHTTPServer:
    cat = Catalog(root, scores, live_window_s=live_window_s)
    cat.scan(force=True)
    handler = type("BoundHandler", (Handler,), {"catalog": cat, "poll_s": poll_s})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    srv.catalog = cat
    return srv


# ---------------------------------------------------------------- static export
def export(root, out, scores=None, only: list | None = None) -> dict:
    """Write the API's responses as files for the static (server-less) mode: History replay only."""
    cat = Catalog(root, scores)
    cat.scan(force=True)
    outp = Path(out)
    outp.mkdir(parents=True, exist_ok=True)
    listing = cat.listing()
    runs = [r for r in listing["runs"] if r["status"] in ("done", "killed")
            and (not only or (r["db"], r["run_id"]) in only)]
    for r in runs:
        st = cat.store(r["db"])
        d = outp / "runs" / _slug(r["db"], r["run_id"])
        d.mkdir(parents=True, exist_ok=True)
        snap = snapshot(st, r["run_id"])
        snap["db"] = r["db"]
        _write(d / "run.json", snap)
        _write(d / "report.json", report(st, r["run_id"]))
        _write(d / "forecasts.json", forecasts(st, r["run_id"], _scoreboards_for(cat, r["db"])))
        _write(d / "tasks.json", {str(t["id"]): task_detail(st, r["run_id"], t["id"]) for t in snap["tasks"]})
        r["static"] = f"runs/{_slug(r['db'], r['run_id'])}"
    if cat.scores:
        _write(outp / "calibration.json", calibration(cat.scores_path()))
    doc = {**listing, "runs": runs, "static": True}
    _write(outp / "runs.json", doc)
    cat.close()
    return doc


def _slug(db: str, run: str) -> str:
    raw = f"{db}--{run}"
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in raw)


def _write(p: Path, obj):
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":")))
    os.replace(tmp, p)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "export":
        ap = argparse.ArgumentParser(prog="serve.py export")
        ap.add_argument("--root", default=str(REPO / "runs"))
        ap.add_argument("--out", required=True)
        ap.add_argument("--scores", default=None)
        ap.add_argument("--db", default=None, help="export one run: its db path relative to --root (with --run)")
        ap.add_argument("--run", default=None)
        a = ap.parse_args(argv[1:])
        doc = export(a.root, a.out, a.scores, [(a.db, a.run)] if a.db and a.run else None)
        print(f"exported {len(doc['runs'])} run(s) -> {a.out}")
        return 0
    ap = argparse.ArgumentParser(prog="serve.py")
    ap.add_argument("--root", default=str(REPO / "runs"), help="directory scanned for swarm and scoreboard databases")
    ap.add_argument("--scores", default=None, help="scoreboard for the calibration panel (default: the largest found)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args(argv)
    if not Path(a.root).is_dir():
        print(f"--root {a.root} does not exist", file=sys.stderr)
        return 2
    srv = make_server(a.root, a.scores, a.host, a.port)
    n = len(srv.catalog.swarm)
    print(f"swarm ui: http://{a.host}:{a.port}  (watching {a.root}: {n} swarm db{'s' if n != 1 else ''}, read-only)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
