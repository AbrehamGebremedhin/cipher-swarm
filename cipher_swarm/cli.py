"""CLI: python -m cipher_swarm <command>"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import eval as eval_mod
from .brief import BriefRejected, accept_brief, write_brief
from .replay import replay_run
from .rules import TOPICS
from .runtime import get_allocation, get_brief, get_refuted, submit_run
from .snapshot import Snapshot, build_snapshot, load_universe, trading_symbols
from .store import Store
from .supervisor import run_swarm


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cipher_swarm")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("snapshot", help="build a snapshot: synthetic (default) or live from Binance + Hyperliquid")
    p.add_argument("--out", required=True)
    p.add_argument("--universe")
    p.add_argument("--source", choices=["synthetic", "live"], default="synthetic")
    p.add_argument("--hours", type=int, default=1440)

    p = sub.add_parser("run", help="run a research swarm and write the brief")
    p.add_argument("--db", required=True)
    p.add_argument("--snapshot", required=True)
    p.add_argument("--universe")
    p.add_argument("--run-id", default=None)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--symbols", default="all", help="comma list or 'all'")
    p.add_argument("--out", required=True, help="where to write brief.json")
    p.add_argument("--alloc-out", default=None, help="where to write the research-only allocation report")
    p.add_argument("--no-allocate", action="store_true", help="skip the allocation and risk agents")
    p.add_argument("--token-cap", type=int, default=2_000_000)

    p = sub.add_parser("status")
    p.add_argument("--db", required=True)
    p.add_argument("--run-id", required=True)

    p = sub.add_parser("kill", help="kill switch: stops all work on a run")
    p.add_argument("--db", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--reason", default="operator")

    p = sub.add_parser("replay", help="deterministic offline replay of a finished run")
    p.add_argument("--db", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--snapshot", required=True)
    p.add_argument("--universe")
    p.add_argument("--workdir", default=".")

    p = sub.add_parser("gate", help="what the risk kernel runs on a brief before trusting it")
    p.add_argument("--brief", required=True)
    p.add_argument("--universe")
    p.add_argument("--max-age", type=float, default=3600.0)

    sub.add_parser("eval", help="1 vs N workers, clean vs faulty (extra flags go to the eval harness)")

    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "eval":
        eval_mod.main(argv[1:])
        return 0
    a = ap.parse_args(argv)
    if a.cmd == "snapshot":
        if a.source == "live":
            from .live import export_snapshot
            sid = export_snapshot(a.out, load_universe(a.universe), hours=a.hours)
        else:
            sid = build_snapshot(a.out, load_universe(a.universe), hours=a.hours)
        print(f"snapshot {sid} -> {a.out}")
    elif a.cmd == "run":
        uni = load_universe(a.universe)
        syms = trading_symbols(uni) if a.symbols == "all" else a.symbols.split(",")
        store = Store(a.db)
        rid = a.run_id or f"run-{int(time.time())}"
        submit_run(store, rid, syms, TOPICS, token_cap=a.token_cap, allocate=not a.no_allocate)
        stats = run_swarm(a.db, rid, a.workers, a.snapshot, a.universe, timeout_s=3600)
        brief = get_brief(store, rid)
        print(json.dumps({"run": rid, **stats, "state": store.run_state(rid)}, indent=2))
        if brief is None:
            print("no brief produced (run killed or synthesizer failed)", file=sys.stderr)
            return 2
        write_brief(brief, a.out)
        print(f"brief -> {a.out}  coverage={brief['coverage']['verified_cells']}/{brief['coverage']['expected_cells']}")
        rep = get_allocation(store, rid)
        if rep and a.alloc_out:
            write_brief(rep, a.alloc_out)  # same atomic writer; the kernel gate rejects this file by schema
            print(f"allocation report (research only) -> {a.alloc_out}  ranking={rep['ranking']}")
    elif a.cmd == "status":
        print(json.dumps(Store(a.db).run_state(a.run_id), indent=2))
    elif a.cmd == "kill":
        Store(a.db).kill(a.run_id, a.reason)
        print("killed")
    elif a.cmd == "replay":
        res = replay_run(a.db, a.run_id, a.snapshot, load_universe(a.universe), a.workdir)
        print(json.dumps(res, indent=2))
        return 0 if res["match"] else 1
    elif a.cmd == "gate":
        try:
            b = accept_brief(a.brief, load_universe(a.universe), max_age_s=a.max_age)
            print(f"ACCEPT  snapshot={b['snapshot_id']} coverage={b['coverage']['verified_cells']}/{b['coverage']['expected_cells']}")
        except BriefRejected as e:
            print("REJECT")
            for v in e.violations:
                print(" -", v)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
