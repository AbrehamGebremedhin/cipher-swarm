"""CLI: python -m cipher_swarm <command>"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time

from . import eval as eval_mod
from .brief import BriefRejected, accept_brief, coverage_summary, write_brief
from .replay import replay_run
from .rules import TOPICS
from .runtime import get_allocation, get_brief, get_defense, get_forecasts, get_refuted, submit_run
from .snapshot import Snapshot, build_snapshot, load_universe, trading_symbols
from .store import Store
from .supervisor import run_swarm


def _load_dotenv(path=".env"):
    # ponytail: KEY=VALUE lines only; real env vars win. No quoting rules beyond stripping quotes.
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return
    for ln in lines:
        k, sep, v = ln.strip().partition("=")
        if sep and not k.startswith("#"):
            os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


def _ts(v: str) -> float:
    try:
        return float(v)
    except ValueError:
        return datetime.datetime.fromisoformat(v).replace(tzinfo=datetime.timezone.utc).timestamp()


def main(argv=None) -> int:
    first = (sys.argv[1:] if argv is None else argv)[:1]
    if first == ["collect"]:  # the 30-minute collector (collect.sh): needs no keys, so .env is not loaded
        from .collector import main as collect_main
        return collect_main((sys.argv[1:] if argv is None else argv)[1:])
    if first == ["events-study"]:  # experiment 3, power-gated and one-shot: no keys, no model calls
        from .events_study import main as events_main
        return events_main((sys.argv[1:] if argv is None else argv)[1:])
    if first == ["power"]:  # paired Brier SD and minimum detectable difference from a scoreboard: no keys
        from .power import main as power_main
        return power_main((sys.argv[1:] if argv is None else argv)[1:])
    if first == ["watch-v2"]:  # rules v2 trial (tune / evaluate): no keys, no model calls
        from .watcher import main_v2
        return main_v2((sys.argv[1:] if argv is None else argv)[1:])
    if first == ["watch-dryrun"]:  # experiment 1: trigger rules on history, no model calls, no keys
        from .watcher import main as watch_main
        return watch_main((sys.argv[1:] if argv is None else argv)[1:])
    _load_dotenv()
    ap = argparse.ArgumentParser(prog="cipher_swarm")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("snapshot", help="build a snapshot: synthetic (default) or live from Binance + Hyperliquid")
    p.add_argument("--out", required=True)
    p.add_argument("--universe")
    p.add_argument("--source", choices=["synthetic", "live", "hyperliquid"], default="synthetic")
    p.add_argument("--hours", type=int, default=1440)
    p.add_argument("--as-of", type=_ts, default=None,
                   help="fix the end time: epoch seconds or YYYY-MM-DD (UTC). With --source live this builds a "
                        "historical snapshot without open interest, taker flow or predicted funding (those only exist for now)")
    p.add_argument("--archive", default=None, help="live sources: copy collector rows with fetched_at <= as_of from this archive")
    p.add_argument("--calendar", action="store_true", help="live sources: include the scheduled-event calendar")
    p.add_argument("--lead-time-assumption-days", type=float, default=None,
                   help="with --calendar: ASSUME scheduled events were known this many days ahead (labelled as an "
                        "assumption everywhere; events whose date changed between retrievals are excluded)")
    p.add_argument("--predicted-from-archive", action="store_true",
                   help="live sources: take Hyperliquid predicted funding from --archive (fetched_at <= as_of), "
                        "falling back to the export-time value")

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
    p.add_argument("--cutoff", default=None, help="research as of a past moment: epoch seconds or 'hours-ago:N'")
    p.add_argument("--no-forecast", action="store_true", help="skip the scored forecasts")
    p.add_argument("--forecasts-out", default=None, help="where to write the forecast report")
    p.add_argument("--scores", default=None, help="scoreboard file (default: scores.db next to --db)")
    p.add_argument("--route", choices=["uncertain", "all", "none"], default="uncertain",
                   help="when AI forecasters are consulted: only on uncertain questions (default), always, never")
    p.add_argument("--topics", default="all", help="comma list of research topics or 'all'")
    p.add_argument("--sceptic", action="store_true", help="backtest a grid of carry rules: deflated Sharpe and PBO")
    p.add_argument("--sceptic-out", default=None)
    p.add_argument("--hcs10", action="store_true",
                   help="after the final anchor, publish the defense round as HCS-10 agent conversations")
    p.add_argument("--hcs10-out", default=None)
    p.add_argument("--prompt-file", default=None, help="extra research instructions: evolve output JSON or a JSON list")
    p.add_argument("--meta", action="store_true",
                   help="train the meta-labeling models on the scoreboard's resolved forecasts and add them to the ensemble")
    p.add_argument("--stability", action="store_true",
                   help="resample recent data to score how robust each label is; fragile labels get defended first")
    p.add_argument("--models", default=None,
                   help="model pool, comma list: mock:NAME?h=..&b=..&n=.., deepseek[:MODEL], ollama:MODEL[@URL]")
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

    p = sub.add_parser("resolve", help="score every forecast whose horizon has passed, using a newer snapshot")
    p.add_argument("--scores", required=True)
    p.add_argument("--snapshot", required=True)

    p = sub.add_parser("scores", help="track records: forecast accuracy, calibration, agent reputations")
    p.add_argument("--scores", required=True)

    p = sub.add_parser("calibration", help="forecaster vs the causal base rate: paired block bootstrap and calibration buckets")
    p.add_argument("--scores", required=True)
    p.add_argument("--min-n", type=int, default=100, help="resolved outcomes needed before the base rate is used")
    p.add_argument("--block", type=int, default=3, help="bootstrap block length, in cut-offs")
    p.add_argument("--boot", type=int, default=5000)
    p.add_argument("--seed", type=int, default=7)

    p = sub.add_parser("evolve", help="reflective prompt evolution for the research agents (GEPA-style)")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--universe")
    p.add_argument("--model", default="mock:student?h=0.3&m=0.15&l=0.08&c=1",
                   help="model under training (default: a faulty mock that responds to rigor cues)")
    p.add_argument("--reflector", default="mock:reflector", help="model that proposes instructions")
    p.add_argument("--symbols", default="all")
    p.add_argument("--rounds", type=int, default=12)
    p.add_argument("--minibatch", type=int, default=8)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out", required=True)

    p = sub.add_parser("sceptic", help="overfitting checks on the carry rule: deflated Sharpe and PBO (CSCV)")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--universe")

    p = sub.add_parser("verify-hcs10", help="read a run's HCS-10 conversations back and check them against the store")
    p.add_argument("--db", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--ledger", required=True)

    p = sub.add_parser("lab", help="run every experiment on synthetic data and write a results table")
    p.add_argument("--out", required=True, help="directory for results.md and results.json")
    p.add_argument("--days", type=int, default=150)
    p.add_argument("--quick", action="store_true", help="fewer coins and rounds (for tests)")

    p = sub.add_parser("reputation", help="per-agent reputation; --publish commits a snapshot to the ledger")
    p.add_argument("--scores", required=True)
    p.add_argument("--publish", default=None, help="ledger spec, e.g. local:/x/ledger.db or hedera:testnet")
    p.add_argument("--topic", default=None, help="ledger topic (default: SWARM_LEDGER_TOPIC, else a new topic)")
    p.add_argument("--out", default=None)

    p = sub.add_parser("walkforward", help="forecast at past cut-offs of one long snapshot and score them")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--scores", required=True)
    p.add_argument("--symbols", default="all")
    p.add_argument("--universe")
    p.add_argument("--step-h", type=int, default=72)
    p.add_argument("--start-day", type=int, default=60)
    p.add_argument("--meta", action="store_true", help="retrain meta-labeling at each cut-off and add it to the ensemble")
    p.add_argument("--no-predicted", action="store_true", help="ignore predicted funding (for comparison)")
    p.add_argument("--personas", default="mock:optimist:0.08:0.10,mock:sharp:0:0.05",
                   help="simulated AI forecasters name:bias:noise (comma list) or 'none'")

    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "eval":
        eval_mod.main(argv[1:])
        return 0
    if argv and argv[0] == "preflight":
        from .preflight import main as preflight_main
        return preflight_main(argv[1:])

    a = ap.parse_args(argv)
    if a.cmd == "snapshot":
        if a.predicted_from_archive and not a.archive:
            ap.error("--predicted-from-archive needs --archive")
        if a.lead_time_assumption_days is not None and not a.calendar:
            ap.error("--lead-time-assumption-days needs --calendar")
        if a.source in ("live", "hyperliquid"):
            from .live import FetchError, export_snapshot
            try:
                sid = export_snapshot(a.out, load_universe(a.universe), hours=a.hours, historical=a.as_of is not None,
                                      now_ms=None if a.as_of is None else int(a.as_of * 1000), source=a.source,
                                      **({"archive": a.archive} if a.archive else {}),
                                      **({"calendar": True} if a.calendar else {}),
                                      **({"predicted_from_archive": True} if a.predicted_from_archive else {}),
                                      **({"lead_time_assumption_days": a.lead_time_assumption_days}
                                         if a.lead_time_assumption_days is not None else {}))
            except FetchError as e:
                print(f"snapshot failed: {e}", file=sys.stderr)
                return 1
        else:
            sid = build_snapshot(a.out, load_universe(a.universe), hours=a.hours, as_of=a.as_of)
        print(f"snapshot {sid} -> {a.out}")
    elif a.cmd == "run":
        uni = load_universe(a.universe)
        syms = trading_symbols(uni) if a.symbols == "all" else a.symbols.split(",")
        from .scoreboard import Scoreboard
        scores = a.scores or os.path.join(os.path.dirname(os.path.abspath(a.db)), "scores.db")
        venue_snapshot, venue_board = Snapshot(a.snapshot), Scoreboard(scores)
        try:
            venue_board.ensure_venue(venue_snapshot.venue)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        finally:
            venue_snapshot.close()
            venue_board.close()
        store = Store(a.db)
        rid = a.run_id or f"run-{int(time.time())}"
        ledger_spec = None if a.no_ledger else (a.ledger or "local:" + os.path.join(os.path.dirname(os.path.abspath(a.db)), "ledger.db"))
        ledger_env = {k: os.environ[k] for k in ("HEDERA_OPERATOR_ID", "HEDERA_OPERATOR_KEY", "SWARM_LEDGER_TOPIC")
                      if k in os.environ}
        cutoff = None
        if a.cutoff:
            if a.cutoff.startswith("hours-ago:"):
                cutoff = (int(Snapshot(a.snapshot).as_of) // 3600 - int(a.cutoff.split(":")[1])) * 3600.0
            else:
                cutoff = float(a.cutoff)
        topics = list(TOPICS) if a.topics == "all" else a.topics.split(",")
        bad = [t for t in topics if t not in TOPICS]
        if bad:
            print(f"unknown topics {bad}; choose from {list(TOPICS)}", file=sys.stderr)
            return 2
        extra = []
        if a.prompt_file:
            with open(a.prompt_file) as f:
                pf = json.load(f)
            extra = pf["best"]["extra"] if isinstance(pf, dict) else list(pf)
        if a.hcs10 and not ledger_spec:
            print("--hcs10 needs a ledger", file=sys.stderr)
            return 2
        submit_run(store, rid, syms, topics, token_cap=a.token_cap, allocate=not a.no_allocate, ledger=bool(ledger_spec),
                   forecast=not a.no_forecast, stability=a.stability, cutoff=cutoff, prompt_extra=extra,
                   sceptic=a.sceptic, hcs10=a.hcs10)
        if a.models:
            from .llm import parse_model
            [parse_model(x.strip()) for x in a.models.split(",") if x.strip()]  # fail fast on a bad spec
        from .scoreboard import Scoreboard
        sb = Scoreboard(scores)  # create it so workers can read weights and the conformal offset
        if a.meta:
            from . import forecasting as F
            from . import metalabel as ML
            print("meta-labeling:", json.dumps(ML.train_all(sb, list(F.QTYPES))))
        sb.close()
        env_extra = {"SWARM_SCOREBOARD": scores, "SWARM_ROUTE": a.route, **({"SWARM_LLM": a.llm} if a.llm else {}),
                     **({"SWARM_MODELS": a.models} if a.models else {}),
                     **({"SWARM_META": "1"} if a.meta else {})}
        stats = run_swarm(a.db, rid, a.workers, a.snapshot, a.universe, timeout_s=3600,
                          ledger_spec=ledger_spec, ledger_env=ledger_env, env_extra=env_extra, cutoff=cutoff)
        brief = get_brief(store, rid)
        print(json.dumps({"run": rid, **stats, "state": store.run_state(rid)}, indent=2))
        if brief is None:
            print("no brief produced (run killed or synthesizer failed)", file=sys.stderr)
            return 2
        write_brief(brief, a.out)
        print(f"brief -> {a.out}  coverage={coverage_summary(brief)}")
        rep = get_allocation(store, rid)
        if rep and a.alloc_out:
            write_brief(rep, a.alloc_out)  # same atomic writer; the kernel gate rejects this file by schema
            print(f"allocation report (research only) -> {a.alloc_out}  ranking={rep['ranking']}")
        dfn = get_defense(store, rid)
        if dfn and a.defense_out:
            write_brief(dfn, a.defense_out)
            print(f"defense report (research only) -> {a.defense_out}  verdicts={dfn['summary']}")
        res = None
        if ledger_spec:
            from .ledger import make_ledger, verify_run
            res = verify_run(store, rid, make_ledger(ledger_spec))
            print(f"ledger: {'OK' if res['ok'] else 'PROBLEMS'}  anchors={res['anchors']} "
                  f"anchored_events={res['anchored_events']}/{res['events']}")
        from .runtime import get_hcs10, get_sceptic
        sc = get_sceptic(store, rid)
        if sc:
            if a.sceptic_out:
                write_brief(sc, a.sceptic_out)
            print(f"sceptic (research only): {sc['label']}  default DSR={sc['default']['dsr']}  PBO={sc['pbo']['pbo']}")
        hc = get_hcs10(store, rid)
        if hc:
            if a.hcs10_out:
                write_brief(hc, a.hcs10_out)
            print(f"hcs-10: registry {hc['registry']}, {len(hc['conversations'])} conversations")
        fdoc = get_forecasts(store, rid)
        from .scoreboard import Scoreboard, record_agent_claims
        board = Scoreboard(scores)
        record_agent_claims(board, store, rid)
        if fdoc:
            if a.forecasts_out:
                write_brief(fdoc, a.forecasts_out)
            committed = res["final"] if res else None
            n = board.record_run(fdoc, committed, require_commit=bool(ledger_spec))
            print(f"forecasts: {n} recorded in {scores} ({fdoc['routing']['asked_ai']} sent to AI forecasters)"
                  f"{' and committed on the ledger' if committed else ' (not committed: no ledger)'}")
        board.close()
    elif a.cmd == "status":
        print(json.dumps(Store(a.db).run_state(a.run_id), indent=2))
    elif a.cmd == "kill":
        Store(a.db).kill(a.run_id, a.reason)
        print("killed")
    elif a.cmd == "replay":
        res = replay_run(a.db, a.run_id, a.snapshot, load_universe(a.universe), a.workdir)
        print(json.dumps(res, indent=2))
        return 0 if res["match"] else 1
    elif a.cmd == "resolve":
        from .scoreboard import Scoreboard
        b = Scoreboard(a.scores)
        print(json.dumps(b.resolve_all(Snapshot(a.snapshot)), indent=2))
        b.close()
    elif a.cmd == "scores":
        from .scoreboard import Scoreboard
        b = Scoreboard(a.scores)
        print(json.dumps(b.report(), indent=2))
        b.close()
    elif a.cmd == "calibration":
        from .calibration import report as calibration_report
        print(json.dumps(calibration_report(a.scores, a.min_n, a.block, a.boot, a.seed), indent=2))
    elif a.cmd == "evolve":
        from . import evolve as E
        from .llm import parse_model
        uni = load_universe(a.universe)
        snap = Snapshot(a.snapshot)
        syms = trading_symbols(uni) if a.symbols == "all" else a.symbols.split(",")
        train, val, test = E.split_cells(snap, uni, syms, list(TOPICS), seed=a.seed)
        reflector = parse_model(a.reflector)
        out = E.evolve(snap, uni, lambda: parse_model(a.model), reflector, train, val, rounds=a.rounds,
                       minibatch=a.minibatch, seed=a.seed, test=test,
                       log=lambda e: print(json.dumps(e), file=sys.stderr))
        write_brief(out, a.out)
        print(json.dumps({"best": out["best"], "test": out.get("test"), "rollouts": out["rollouts"]}, indent=2))
    elif a.cmd == "sceptic":
        from .sceptic import assess
        print(json.dumps(assess(Snapshot(a.snapshot), trading_symbols(load_universe(a.universe))), indent=2))
    elif a.cmd == "verify-hcs10":
        from .hcs10 import verify_conversations
        from .ledger import make_ledger
        from .runtime import get_hcs10
        st = Store(a.db)
        pub = get_hcs10(st, a.run_id)
        if not pub:
            print("no HCS-10 conversations for this run", file=sys.stderr)
            return 1
        problems = verify_conversations(st, a.run_id, make_ledger(a.ledger), pub)
        print(json.dumps({"ok": not problems, "conversations": len(pub["conversations"]), "problems": problems}, indent=2))
        return 0 if not problems else 1
    elif a.cmd == "lab":
        from .lab import run_lab
        res = run_lab(a.out, days=a.days, quick=a.quick)
        print(f"lab results -> {os.path.join(a.out, 'results.md')}")
        print(json.dumps({k: v for k, v in res.items() if k != "details"}, indent=2)[:4000])
    elif a.cmd == "reputation":
        from .scoreboard import Scoreboard, publish_reputation
        b = Scoreboard(a.scores)
        doc = b.reputation()
        b.close()
        if a.out:
            write_brief(doc, a.out)
        if a.publish:
            from .ledger import make_ledger
            led = make_ledger(a.publish, write=True)
            topic = a.topic or os.environ.get("SWARM_LEDGER_TOPIC") or led.create_topic("cipher_swarm reputation")
            doc["published"] = publish_reputation(doc, led, topic)
        print(json.dumps(doc, indent=2))
    elif a.cmd == "walkforward":
        from . import walkforward as W
        from .scoreboard import Scoreboard
        uni = load_universe(a.universe)
        syms = trading_symbols(uni) if a.symbols == "all" else a.symbols.split(",")
        personas = [] if a.personas == "none" else [
            {"name": f"{x.split(':')[0]}:{x.split(':')[1]}", "bias": float(x.split(":")[2]), "noise": float(x.split(":")[3])}
            for x in a.personas.split(",")]
        b = Scoreboard(a.scores)
        out = W.run(a.snapshot, b, syms, start_day=a.start_day, step_h=a.step_h, personas=personas,
                    use_predicted=not a.no_predicted, meta=a.meta)
        print(json.dumps(out, indent=2))
        b.close()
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
            print(f"ACCEPT  snapshot={b['snapshot_id']} coverage={coverage_summary(b)}")
        except BriefRejected as e:
            print("REJECT")
            for v in e.violations:
                print(" -", v)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
