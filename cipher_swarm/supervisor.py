"""Supervisor: spawn N worker processes, respawn the dead, optionally SIGKILL them on purpose."""
from __future__ import annotations

import json
import os
import random
import signal
import subprocess
import sys
import time
from typing import Optional

from .store import Store

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _spawn(db, run_id, wid, snapshot, universe_path, lease_s, env, roles=None, cutoff=None):
    cmd = [sys.executable, "-m", "cipher_swarm.worker", "--db", db, "--run", run_id, "--id", wid,
           "--snapshot", snapshot, "--lease", str(lease_s)]
    if cutoff is not None:
        cmd += ["--cutoff", repr(float(cutoff))]
    if roles:
        cmd += ["--roles", roles]
    if universe_path:
        cmd += ["--universe", universe_path]
    return subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def run_swarm(db: str, run_id: str, n_workers: int, snapshot: str, universe_path: Optional[str] = None,
              env_extra: Optional[dict] = None, chaos_kill_mean_s: Optional[float] = None, chaos_seed: int = 0,
              timeout_s: float = 300.0, lease_s: float = 10.0, max_restarts: int = 200,
              ledger_spec: Optional[str] = None, ledger_env: Optional[dict] = None,
              cutoff: Optional[float] = None) -> dict:
    """ledger_spec (e.g. 'local:/x/ledger.db' or 'hedera:testnet') gives every worker read access and starts one
    extra anchor worker with write access. ledger_env (e.g. Hedera operator key) is passed ONLY to that worker."""
    store = Store(db)
    env = {**os.environ, **(env_extra or {})}
    for k in ("HEDERA_OPERATOR_KEY", "SWARM_LEDGER_WRITE"):
        env.pop(k, None)  # ordinary workers never see write credentials
    if ledger_spec:
        env["SWARM_LEDGER"] = ledger_spec
    anchor_env = {**env, "SWARM_LEDGER_WRITE": "1", **(ledger_env or {})}
    procs: dict[str, subprocess.Popen] = {}
    kinds: dict[str, str] = {}
    seq = 0
    rng = random.Random(chaos_seed)
    t0 = time.time()
    stats = {"restarts": 0, "chaos_kills": 0, "timed_out": False, "worker_crash_stderr": []}

    def spawn(kind="work"):
        nonlocal seq
        seq += 1
        wid = f"{'anchor' if kind == 'anchor' else 'w'}{seq}"
        kinds[wid] = kind
        procs[wid] = (_spawn(db, run_id, wid, snapshot, universe_path, lease_s, anchor_env, roles="anchor,hcs10", cutoff=cutoff)
                      if kind == "anchor" else _spawn(db, run_id, wid, snapshot, universe_path, lease_s, env, cutoff=cutoff))

    for _ in range(n_workers):
        spawn()
    if ledger_spec:
        spawn("anchor")
    next_kill = t0 + rng.expovariate(1 / chaos_kill_mean_s) if chaos_kill_mean_s else None
    try:
        while not store.run_terminal(run_id):
            now = time.time()
            if now - t0 > timeout_s:
                stats["timed_out"] = True
                break
            if next_kill and now >= next_kill:
                live = [w for w, p in procs.items() if p.poll() is None]
                if live:
                    procs[rng.choice(live)].send_signal(signal.SIGKILL)
                    stats["chaos_kills"] += 1
                next_kill = now + rng.expovariate(1 / chaos_kill_mean_s)
            for wid, p in list(procs.items()):
                if p.poll() is not None and not store.run_terminal(run_id):
                    code = p.returncode
                    if code not in (-signal.SIGKILL, 137):  # unexpected death: keep the evidence
                        err = (p.stderr.read() or b"").decode()[-400:] if p.stderr else ""
                        stats["worker_crash_stderr"].append({"worker": wid, "code": code, "stderr": err})
                    del procs[wid]
                    if stats["restarts"] < max_restarts:
                        stats["restarts"] += 1
                        spawn(kinds[wid])
            time.sleep(0.05)
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        for p in procs.values():
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
    stats["wall_s"] = round(time.time() - t0, 3)
    stats["terminal"] = store.run_terminal(run_id)
    return stats
