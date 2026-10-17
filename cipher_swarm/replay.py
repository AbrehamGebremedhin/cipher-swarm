"""Deterministic replay: re-run a finished run offline from its own trace.

Every model response of each task's *successful* attempt is in the event log.
Replay builds a fresh store, feeds those responses back through the exact same
roles/tools/verifier/synthesizer code (one in-process worker, no network), and
compares the resulting brief digest with the original. A mismatch means
something non-deterministic or something changed in the code since the run.
Failed or abandoned attempts are ignored, so a run that survived crashes and
retries still replays cleanly.
"""
from __future__ import annotations

import os

from .llm import ReplayPool
from .runtime import get_allocation, get_brief, submit_run
from .store import Store
from .worker import Worker


def load_recording(store: Store, run_id: str) -> dict:
    done = {t["idem_key"]: t["done_attempt"] for t in store.tasks(run_id) if t["status"] == "done"}
    rec: dict = {}
    for e in store.events(run_id, ["llm_call"]):
        d = e["data"]
        if done.get(d["idem_key"]) == d["attempt"]:
            rec[(d["idem_key"], d.get("agent", "unknown"), d["idx"])] = d["response"]
    return rec


def replay_run(src_db: str, run_id: str, snapshot_path: str, universe: dict, workdir: str) -> dict:
    src = Store(src_db)
    rec = load_recording(src, run_id)
    meta = [t for t in src.tasks(run_id, "plan")][0]["payload"]
    meta_run = {"cutoff": meta.get("cutoff")}
    db = os.path.join(workdir, f"replay-{run_id}.db")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db + suffix):
            os.remove(db + suffix)
    dst = Store(db)
    rid = f"replay-{run_id}"
    submit_run(dst, rid, meta["symbols"], meta["topics"], allocate=meta.get("allocate", True),
               forecast=meta.get("forecast", False), stability=meta.get("stability", False), cutoff=meta.get("cutoff"),
               prompt_extra=meta.get("prompt_extra"), sceptic=meta.get("sceptic", False), hcs10=meta.get("hcs10", False))
    Worker(db, "replayer", rid, snapshot_path, universe, pool=ReplayPool(rec), lease_s=60,
           cutoff=meta_run.get("cutoff")).run()
    a, b = get_brief(src, run_id), get_brief(dst, rid)
    src_res = {t["idem_key"]: t["result"] for r in ("research", "riskres") for t in src.tasks(run_id, r) if t["status"] == "done"}
    dst_res = {t["idem_key"]: t["result"] for r in ("research", "riskres") for t in dst.tasks(rid, r) if t["status"] == "done"}
    return {
        "recorded_calls": len(rec),
        "original_digest": a["digest"] if a else None,
        "replay_digest": b["digest"] if b else None,
        "match": bool(a and b and a["digest"] == b["digest"]),
        "allocation_match": (get_allocation(src, run_id) or {}).get("digest") == (get_allocation(dst, rid) or {}).get("digest"),
        "research_results_equal": all(
            (dst_res.get(k) or {}).get("findings") == v.get("findings") for k, v in src_res.items() if "findings" in v),
    }
