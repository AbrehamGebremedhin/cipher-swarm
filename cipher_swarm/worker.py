"""Worker process: claim -> heartbeat -> run role -> fenced complete/fail.

Run as a subprocess (python -m cipher_swarm.worker ...) so a SIGKILL is a real
crash, or instantiate Worker in-process for tests and replay.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import threading
import time
import traceback
import zlib
from typing import Callable, Optional

from . import roles
from .guards import BudgetExceeded, Cancelled, Killed, LoopDetected, TaskBudget, Unrecoverable
from .ledger import ledger_from_env
from .llm import GuardedLLM, SinglePool, make_llm, make_pool
from .snapshot import Snapshot, load_universe
from .store import Claim, StaleLease, Store


class CrashLLM:
    """Test hook (env SWARM_CRASH_P): on a deterministic subset of tasks, hard-kill the process
    on the second model call of the first attempt, i.e. after work was recorded but before completion."""

    def __init__(self, inner, p: float):
        self.inner, self.p = inner, p
        self.agent = getattr(inner, "agent", "unknown")

    def complete(self, messages, tools, meta):
        if meta["idx"] == 1 and meta["attempt"] == 1 and zlib.crc32(meta["idem_key"].encode()) % 100 < self.p * 100:
            os._exit(137)
        return self.inner.complete(messages, tools, meta)


class Worker:
    def __init__(self, db: str, worker_id: str, run_id: str, snapshot_path: str, universe: dict,
                 llm_factory: Callable[[], object] = make_llm, lease_s: float = 10.0, poll_s: float = 0.05,
                 budget: Optional[TaskBudget] = None, roles_filter: Optional[list] = None, ledger=None,
                 cutoff: Optional[float] = None, pool=None):
        self.store = Store(db)
        self.roles_filter = roles_filter
        self.ledger = ledger if ledger is not None else ledger_from_env()
        self.id, self.run_id = worker_id, run_id
        self.snap = Snapshot(snapshot_path, cutoff=cutoff)
        self.universe = universe
        self.llm_factory = llm_factory
        self.pool = pool or (make_pool() if llm_factory is make_llm else SinglePool(llm_factory))
        self.lease_s, self.poll_s = lease_s, poll_s
        self.budget = budget or TaskBudget()

    def run(self):
        while not self.store.run_terminal(self.run_id):
            claim = self.store.claim(self.id, roles=self.roles_filter, run_id=self.run_id, lease_s=self.lease_s)
            if claim is None:
                time.sleep(self.poll_s)
                continue
            self._execute(claim)

    def _heartbeat(self, claim: Claim, cancel: threading.Event, stop: threading.Event):
        while not stop.wait(self.lease_s / 3):
            try:
                if self.store.heartbeat(claim.task_id, self.id, claim.fence, self.lease_s):
                    cancel.set()
                    return
            except StaleLease:
                cancel.set()
                return
            except sqlite3.OperationalError:
                continue  # transient lock contention; try again next tick

    def _execute(self, claim: Claim):
        cancel, stop = threading.Event(), threading.Event()
        threading.Thread(target=self._heartbeat, args=(claim, cancel, stop), daemon=True).start()
        llms = self.pool.select(claim, self.store)
        p = float(os.environ.get("SWARM_CRASH_P", "0") or 0)
        if p > 0:
            llms = [CrashLLM(x, p) for x in llms]
        guarded = [GuardedLLM(x, self.store, claim, self.id, self.budget, cancel) for x in llms]
        ctx = roles.Ctx(self.store, claim, self.id, guarded[0], self.snap, self.universe, cancel, self.ledger, guarded)
        try:
            out = roles.handle(claim, ctx)
            self.store.complete(claim.task_id, self.id, claim.fence, out.result, out.children)
        except (Killed, Cancelled, StaleLease):
            pass  # run killed or lease lost: nothing valid to record (store already logged stale attempts)
        except BudgetExceeded as e:
            self._fail(claim, f"budget: {e}", retryable=False)
        except roles.TaskFailure as e:
            self._fail(claim, str(e), retryable=e.retryable)
        except Unrecoverable as e:
            self._fail(claim, f"unrecoverable: {e}", retryable=False)
        except LoopDetected as e:
            self._fail(claim, f"loop: {e}", retryable=True)
        except Exception as e:  # unexpected: record and let the retry policy decide
            self._fail(claim, f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}", retryable=True)
        finally:
            stop.set()

    def _fail(self, claim: Claim, error: str, retryable: bool):
        try:
            self.store.fail(claim.task_id, self.id, claim.fence, error, retryable)
        except StaleLease:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--run", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--universe", default=None)
    ap.add_argument("--lease", type=float, default=10.0)
    ap.add_argument("--roles", default=None, help="comma list of roles this worker may claim (default: all but anchor)")
    ap.add_argument("--cutoff", type=float, default=None, help="point-in-time view of the snapshot (epoch seconds)")
    a = ap.parse_args(argv)
    rf = a.roles.split(",") if a.roles else roles.WORKER_ROLES
    Worker(a.db, a.id, a.run, a.snapshot, load_universe(a.universe), lease_s=a.lease, roles_filter=rf,
           cutoff=a.cutoff).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
