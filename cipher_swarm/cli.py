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
from .runtime import get_allocation, get_brief, get_defense, get_refuted, submit_run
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
    p.add_argument("--ledger", default=None,
                   help="'local:/path/ledger.db' (default: next to --db) or 'hedera:testnet' "
                        "(needs HEDERA_OPERATOR_ID and HEDERA_OPERATOR_KEY, given only to the anchor worker)")
    p.add_argument("--no-ledger", action="store_true", help="skip anchoring and the challenge/defense round")
    p.add_argument("--defense-out", default=None, help="where to write the research-only defense report")
    p.add_argument("--token-cap", type=int, default=2_000_000)
    p.add_argument("--topics", default="all", help="comma list of research topics or 'all'")
    p.add_argument("--llm", choices=["mock", "deepseek"], default=None,
                   help="model behind the agents (default: SWARM_LLM env, else mock)")

    p = sub.add_parser("verify-ledger", help="audit a run: hash chain, every anchor, and the ledger itself")
    p.add_argument("--db", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--ledger", required=True)

    p = sub.add_parser("prove", help="Merkle proof that one step is committed on the ledger")
    p.add_argument("--db", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--event", type=int, required=True)
    p.add_argument("--ledger", required=True)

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

    sub.add_parser("preflight", help="check keys, network and model names before a live test")

    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "eval":
        eval_mod.main(argv[1:])
        return 0
    if argv and argv[0] == "preflight":
        from .preflight import main as preflight_main
        return preflight_main(argv[1:])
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
        ledger_spec = None if a.no_ledger else (a.ledger or "local:" + os.path.join(os.path.dirname(os.path.abspath(a.db)), "ledger.db"))
        ledger_env = {k: os.environ[k] for k in ("HEDERA_OPERATOR_ID", "HEDERA_OPERATOR_KEY", "SWARM_LEDGER_TOPIC")
                      if k in os.environ}
        topics = list(TOPICS) if a.topics == "all" else a.topics.split(",")
        bad = [t for t in topics if t not in TOPICS]
        if bad:
            print(f"unknown topics {bad}; choose from {list(TOPICS)}", file=sys.stderr)
            return 2
        submit_run(store, rid, syms, topics, token_cap=a.token_cap, allocate=not a.no_allocate, ledger=bool(ledger_spec))
        stats = run_swarm(a.db, rid, a.workers, a.snapshot, a.universe, timeout_s=3600,
                          ledger_spec=ledger_spec, ledger_env=ledger_env,
                          env_extra={"SWARM_LLM": a.llm} if a.llm else None)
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
        dfn = get_defense(store, rid)
        if dfn and a.defense_out:
            write_brief(dfn, a.defense_out)
            print(f"defense report (research only) -> {a.defense_out}  verdicts={dfn['summary']}")
        if ledger_spec:
            from .ledger import make_ledger, verify_run
            res = verify_run(store, rid, make_ledger(ledger_spec))
            print(f"ledger: {'OK' if res['ok'] else 'PROBLEMS'}  anchors={res['anchors']} "
                  f"anchored_events={res['anchored_events']}/{res['events']}")
    elif a.cmd == "status":
        print(json.dumps(Store(a.db).run_state(a.run_id), indent=2))
    elif a.cmd == "kill":
        Store(a.db).kill(a.run_id, a.reason)
        print("killed")
    elif a.cmd == "replay":
        res = replay_run(a.db, a.run_id, a.snapshot, load_universe(a.universe), a.workdir)
        print(json.dumps(res, indent=2))
        return 0 if res["match"] else 1
    elif a.cmd == "verify-ledger":
        from .ledger import make_ledger, verify_run
        res = verify_run(Store(a.db), a.run_id, make_ledger(a.ledger))
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1
    elif a.cmd == "prove":
        from .ledger import make_ledger, prove, verify_proof
        pr = prove(Store(a.db), a.run_id, a.event)
        pr["problems"] = verify_proof(pr, make_ledger(a.ledger))
        print(json.dumps(pr, indent=2))
        return 0 if not pr["problems"] else 1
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
