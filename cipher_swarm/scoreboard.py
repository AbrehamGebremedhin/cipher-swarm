"""Scoreboard: pre-registered forecasts, their outcomes, and per-agent track records.

A forecast enters the scoreboard only together with the run's forecast report. The report's digest is
recomputed from its content and must match the `digest` field, ledger or not; when a ledger was used it
must also match the one committed in the run's final ledger anchor. Resolution is
recomputed from snapshot data, never typed in. Agent statistics (verifier pass rate, defense
verdicts, forecast Brier scores) accumulate here and feed reputation weights.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import math
import sqlite3
import time
from typing import Optional

from . import forecasting as F
from . import quant as q

SCHEMA = """
CREATE TABLE IF NOT EXISTS forecasts(
  fid TEXT PRIMARY KEY, run_id TEXT, symbol TEXT, qtype TEXT, t0 REAL, horizon_h INTEGER, params TEXT,
  record TEXT, p_final REAL, members TEXT, committed TEXT, resolved INTEGER DEFAULT 0, y INTEGER,
  outcome TEXT, brier REAL, resolved_at REAL);
CREATE TABLE IF NOT EXISTS agent_stats(agent TEXT, metric TEXT, n INTEGER, total REAL, PRIMARY KEY(agent, metric));
CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v TEXT);
"""
PRIOR_N = 10          # shrink sparse track records toward a coin-flip forecaster
PRIOR_BRIER = 0.25
RM_GAMMA0, RM_LAMBDA, RM_BETA = 0.05, 0.05, 0.6


def report_digest(doc: dict) -> str:
    """sha256 of the canonical JSON of a forecast report minus its own `digest` field: the bytes forecast_report
    hashed before the field existed."""
    body = {k: v for k, v in doc.items() if k != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def causal_counts(rows: list, at: Optional[list] = None) -> list:
    """rows: (t0, horizon_h, y). For each time in `at` (default: each row's own t0), the pair (n, positives) over
    the rows whose horizon had ended at or before that time. This is the only definition of "known at t0"."""
    ends = sorted((t0 + h * 3600, y) for t0, h, y in rows)
    times, cum, tot = [e for e, _ in ends], [], 0
    for _, y in ends:
        tot += y
        cum.append(tot)
    out = []
    for t in [r[0] for r in rows] if at is None else at:
        k = bisect.bisect_right(times, t)
        out.append((k, cum[k - 1] if k else 0))
    return out


def causal_base_rates(rows: list, min_n: int) -> list:
    """For each row, the mean y of the outcomes known at its t0, or None while fewer than min_n are known."""
    return [pos / n if n >= max(1, min_n) else None for n, pos in causal_counts(rows)]


class Scoreboard:
    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    # -------------------------------------------------------------- stats
    def add_stat(self, agent: str, metric: str, value: float, n: int = 1):
        self.db.execute("""INSERT INTO agent_stats(agent, metric, n, total) VALUES (?,?,?,?)
                           ON CONFLICT(agent, metric) DO UPDATE SET n=n+excluded.n, total=total+excluded.total""",
                        (agent, metric, n, value))

    def stat(self, agent: str, metric: str) -> tuple[int, float]:
        r = self.db.execute("SELECT n, total FROM agent_stats WHERE agent=? AND metric=?", (agent, metric)).fetchone()
        return (r[0], r[1]) if r else (0, 0.0)

    def agents(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT agent FROM agent_stats ORDER BY agent")]

    def shrunk_brier(self, agent: str, qtype: Optional[str] = None) -> float:
        n, tot = self.stat(agent, "brier" if qtype is None else f"brier:{qtype}")
        return (tot + PRIOR_N * PRIOR_BRIER) / (n + PRIOR_N)

    def weight(self, agent: str, qtype: Optional[str] = None) -> float:
        """Forecast aggregation weight: better (lower) shrunk Brier gets more say; a new agent starts at 1.
        With a qtype the Brier is that question type's own: Brier scores of a rare-event question and of a coin-flip
        question are not comparable, so an agent is weighed against the others on the same kind of question."""
        return PRIOR_BRIER / max(0.02, self.shrunk_brier(agent, qtype))

    def base_rate(self, qtype: str, t0: float) -> float:
        """(positives + 1) / (n + 2) over this question type's outcomes already known at t0 (Laplace's rule).
        With no outcomes yet it is 0.5. Causal: it counts only forecasts whose horizon had ended by t0."""
        rows = self.db.execute("SELECT t0, horizon_h, y FROM forecasts WHERE resolved=1 AND qtype=?", (qtype,)).fetchall()
        n, pos = causal_counts(rows, [t0])[0]
        return (pos + 1) / (n + 2)

    def pass_rate(self, agent: str) -> float:
        n, tot = self.stat(agent, "verified")
        return (tot + 1) / (n + 2)

    # -------------------------------------------------------------- TCP-RM offset (shared across runs)
    def get_state(self, k: str, default=None):
        r = self.db.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_state(self, k: str, v):
        self.db.execute("INSERT INTO state(k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))

    def ensure_venue(self, venue: str):
        """Claim an unknown database once; never mix venue-specific scores or reputation."""
        self.db.execute("INSERT OR IGNORE INTO state(k, v) VALUES ('venue', ?)", (json.dumps(venue),))
        stored = self.get_state("venue")
        if stored != venue:
            raise ValueError(f"scoreboard venue is {stored}; refusing {venue} data; use a separate scores.db")

    def rm_offset(self, kind: str = "vol24") -> float:
        return self.get_state(f"rm:{kind}", {"c": 0.0})["c"]

    def _rm_update(self, kind: str, covered: int, nominal: float):
        st = self.get_state(f"rm:{kind}", {"c": 0.0, "t": 0})
        t = st.get("t", 0) + 1
        gamma = RM_GAMMA0 / (1 + RM_LAMBDA * t) ** RM_BETA
        st = {"c": st["c"] + gamma * ((0 if covered else 1) - (1 - nominal)), "t": t}
        self.set_state(f"rm:{kind}", st)

    # -------------------------------------------------------------- forecasts
    def record_run(self, doc: dict, committed: Optional[dict] = None, require_commit: bool = False) -> int:
        """Store a run's forecast report. Its digest is recomputed from the content and must match the stored field;
        with require_commit, the committed digest must match too."""
        if not doc.get("digest") or report_digest(doc) != doc["digest"]:
            raise ValueError("forecast report digest does not match its content; refusing to record")
        if require_commit and (not committed or committed.get("forecast_digest") != doc["digest"]):
            raise ValueError("forecast report is not committed on the ledger with this digest; refusing to record")
        self.ensure_venue(doc.get("venue", "Binance"))
        n = 0
        for f in doc["forecasts"]:
            fid = f"{doc['run_id']}|{f['qid']}"
            self.db.execute("""INSERT OR IGNORE INTO forecasts(fid, run_id, symbol, qtype, t0, horizon_h, params, record, p_final,
                               members, committed) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (fid, doc["run_id"], f["symbol"], f["qtype"], f["t0"], f["horizon_h"], json.dumps(f["params"]),
                             json.dumps(f), f["p_final"], json.dumps(f["members"]), json.dumps(committed) if committed else None))
            n += 1
        return n

    def due(self, as_of: float) -> list[dict]:
        rows = self.db.execute("SELECT fid, record FROM forecasts WHERE resolved=0 AND t0 + horizon_h*3600 <= ?", (as_of,))
        return [{"fid": r[0], **json.loads(r[1])} for r in rows]

    def resolve_all(self, full_snapshot) -> dict:
        """Score every due forecast. Censored ones are stored as unresolvable (resolved=-1); retryable ones stay
        open for the next snapshot and are counted under "retry", a key present only when some were retried."""
        self.ensure_venue(full_snapshot.venue)
        done = unresolvable = retry = 0
        for f in self.due(full_snapshot.as_of):
            out = F.resolve(full_snapshot, f)
            if out is None:
                continue
            if "retry" in out:
                retry += 1
                continue
            if "unresolvable" in out:
                self.db.execute("UPDATE forecasts SET resolved=-1, outcome=?, resolved_at=? WHERE fid=?",
                                (json.dumps(out), time.time(), f["fid"]))
                unresolvable += 1
                continue
            y = out["y"]
            b = q.brier(f["p_final"], y)
            self.db.execute("UPDATE forecasts SET resolved=1, y=?, outcome=?, brier=?, resolved_at=? WHERE fid=?",
                            (y, json.dumps(out), b, time.time(), f["fid"]))
            for m in f["members"]:
                self.add_stat(m["agent"], "brier", q.brier(m["p"], y))
                self.add_stat(m["agent"], f"brier:{f['qtype']}", q.brier(m["p"], y))
            self.add_stat("ensemble", "brier", b)
            self.add_stat("ensemble", f"brier:{f['qtype']}", b)
            if "covered" in out:
                self.add_stat("interval:vol24", "covered", out["covered"])
                self._rm_update("vol24", out["covered"], f["interval"]["nominal"])
            done += 1
        return {"resolved": done, "unresolvable": unresolvable, **({"retry": retry} if retry else {})}

    def report(self) -> dict:
        out = {"agents": {}, "by_qtype": {}, "coverage": None, "counts": {}}
        for r in self.db.execute("SELECT resolved, COUNT(*) FROM forecasts GROUP BY resolved"):
            out["counts"][{0: "open", 1: "resolved", -1: "unresolvable"}[r[0]]] = r[1]
        for a in self.agents():
            n, tot = self.stat(a, "brier")
            vn, vt = self.stat(a, "verified")
            if a.startswith("interval:"):
                continue
            out["agents"][a] = {"forecasts": n, "brier": round(tot / n, 4) if n else None,
                                "weight": round(self.weight(a), 3), "verified_rate": round(vt / vn, 3) if vn else None,
                                "claims": vn}
        for qt in F.QTYPES:
            n, tot = self.stat("ensemble", f"brier:{qt}")
            base = self.db.execute("SELECT AVG(y) FROM forecasts WHERE resolved=1 AND qtype=?", (qt,)).fetchone()[0]
            out["by_qtype"][qt] = {"n": n, "brier": round(tot / n, 4) if n else None,
                                   "base_rate": round(base, 3) if base is not None else None,
                                   # in-sample oracle: uses the outcomes it is compared against
                                   "climatology_brier": round(base * (1 - base), 4) if base is not None else None,
                                   "causal_climatology_brier": self._causal_climatology(qt)}
        n, tot = self.stat("interval:vol24", "covered")
        out["coverage"] = {"vol24": {"n": n, "coverage": round(tot / n, 3) if n else None, "nominal": 1 - F.VOL_ALPHA,
                                     "rm_offset": round(self.rm_offset(), 4)}}
        return out

    def _causal_climatology(self, qtype: str, min_n: int = 100) -> Optional[float]:
        """Brier of 'predict the base rate of outcomes already known at t0', over the forecasts that have
        at least min_n such outcomes. Compare it with the ensemble Brier on the same forecasts, not on all."""
        rows = self.db.execute("SELECT t0, horizon_h, y FROM forecasts WHERE resolved=1 AND qtype=?", (qtype,)).fetchall()
        losses = [(p - y) ** 2 for (_, _, y), p in zip(rows, causal_base_rates(rows, min_n)) if p is not None]
        return round(sum(losses) / len(losses), 4) if losses else None

    def reputation(self) -> dict:
        """Per-agent reputation from everything the scoreboard has seen: verifier pass rate (Laplace-smoothed),
        defense success, forecast Brier and the derived aggregation weight. `digest` commits to the whole table."""
        rows = {}
        for a in self.agents():
            if a.startswith("interval:") or a == "ensemble":
                continue
            vn, vt = self.stat(a, "verified")
            dn, dt = self.stat(a, "defense_ok")
            bn, bt = self.stat(a, "brier")
            rows[a] = {"claims": vn, "pass_rate": round(self.pass_rate(a), 4),
                       "defenses": dn, "defense_ok_rate": round(dt / dn, 4) if dn else None,
                       "forecasts": bn, "brier": round(bt / bn, 4) if bn else None,
                       "forecast_weight": round(self.weight(a), 4),
                       "selection_weight": round(self.pass_rate(a) ** 4, 4)}
        doc = {"schema_version": 1, "authority": "research_only", "agents": rows}
        doc["digest"] = hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return doc

    def close(self):
        self.db.close()


def publish_reputation(doc: dict, ledger, topic_id: str) -> dict:
    """Commit a reputation snapshot to the ledger: the digest plus a compact per-agent summary (fits 1 KB)."""
    from .ledger import MAX_MESSAGE, canonical
    summary = {a: [r["pass_rate"], r["brier"]] for a, r in sorted(doc["agents"].items())}
    msg = {"app": "cipher_swarm", "v": 1, "kind": "reputation", "digest": doc["digest"], "n": len(summary),
           "ts": int(time.time()), "agents": summary}
    body = canonical(msg)
    if len(body) > MAX_MESSAGE:
        msg.pop("agents")
        body = canonical(msg)
    ref = ledger.submit(topic_id, body)
    return {"message": json.loads(body), "topic_id": ref["topic_id"], "hcs_seq": ref["sequence_number"],
            "consensus_ts": ref["consensus_timestamp"]}


def record_agent_claims(board: Scoreboard, store, run_id: str):
    """Credit each agent identity with its verifier outcomes and defense verdicts from a finished run."""
    tasks = {t["idem_key"]: t for t in store.tasks(run_id)}
    agent_of = {}
    for e in store.events(run_id, ["llm_call"]):
        agent_of.setdefault(e["task_id"], e["data"].get("agent", "unknown"))
    for t in tasks.values():
        if t["role"] in ("verify", "riskver") and t["status"] == "done" and not (t["result"] or {}).get("noop"):
            src = tasks.get(t["idem_key"].replace("verify:", "research:", 1).replace("riskver:", "riskres:", 1))
            if src:
                board.add_stat(agent_of.get(src["id"], "unknown"), "verified", 1.0 if t["result"]["ok"] else 0.0)
        if t["role"] == "judge" and t["status"] == "done":
            d = tasks.get(t["idem_key"].replace("judge:", "defend:", 1))
            v = (t["result"] or {}).get("verdict")
            if d and v in ("upheld", "fragile", "unproven", "conceded"):
                board.add_stat(agent_of.get(d["id"], "unknown"), "defense_ok", 0.0 if v == "unproven" else 1.0)
