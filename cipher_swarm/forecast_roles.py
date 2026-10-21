"""Forecast agents: probability forecasts per coin and question, scored later on what happens.

Per (symbol, question):
  * code computes the quant baseline probability (forecasting.py), always;
  * the router decides whether AI forecasters are consulted: by default only when the baseline is
    uncertain (|p - 0.5| < ROUTE_BAND), following the finding that selective spending beats more calls;
  * every consulted model adds a member forecast; members are combined in log-odds, weighted by each
    agent's scored track record (scoreboard), then optionally extremized.

The forecast report's digest goes into the final ledger anchor, so the forecasts are pre-registered:
the scoreboard refuses to record a report that does not match its committed digest.
"""
from __future__ import annotations

import hashlib
import json
import os

from . import forecasting as F
from . import quant as q
from .agent import AgentError, run_agent
from .guards import LoopGuard
from .tools import ToolError

FORECAST = {"route_band": 0.2, "extremize": 1.0}


def _r():
    from . import roles
    return roles


def plan_children(symbols, qtypes=None) -> list:
    qtypes = list(qtypes or F.QTYPES)
    kids, keys = [], []
    for s in symbols:
        for qt in qtypes:
            k = f"forecast:{s}:{qt}"
            kids.append({"idem_key": k, "role": "forecast", "payload": {"symbol": s, "qtype": qt}, "deps": ["synth"],
                         "dep_policy": "all_terminal", "priority": 3})
            keys.append(k)
    kids.append({"idem_key": "forecast_report", "role": "forecast_report", "payload": {}, "deps": keys,
                 "dep_policy": "all_terminal", "priority": 4})
    return kids


def _board():
    path = os.environ.get("SWARM_SCOREBOARD")
    if not path or not os.path.exists(path):
        return None
    from .scoreboard import Scoreboard
    return Scoreboard(path)


SYSTEM_FORECAST = (
    "You are a forecaster in a research swarm with no authority over orders. Call `context` once to see the "
    "question, the data and a quantitative baseline. Then answer ONLY with JSON {\"p\": <probability between 0.01 "
    "and 0.99>, \"why\": \"<one sentence>\"}. Be calibrated: a 0.7 should come true about 70% of the time."
)


def ask_model(ctx, claim, rec: dict) -> float:
    from .defense import FuncBox
    r = _r()

    def context(qid):
        if qid != rec["qid"]:
            raise ToolError("this task may only look at its own question")
        return {k: rec[k] for k in ("qid", "text", "p_quant", "context", "horizon_h")}

    box = FuncBox({"context": (context, ["qid"], "The question, its data context and the quant baseline.")})
    task = {"task": "forecast", "qid": rec["qid"], "text": rec["text"]}
    try:
        text = run_agent(ctx.llm, box, SYSTEM_FORECAST, json.dumps(task), loop_guard=LoopGuard(max_total=4),
                         on_tool=lambda d: ctx.store.log(claim.run_id, "tool_call", claim.task_id, ctx.worker, d))
        out = json.loads(text)
        p = out["p"]
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0.0 < p < 1.0:
            raise ValueError(f"p={p!r} is not a probability")
        return min(0.99, max(0.01, float(p)))
    except AgentError as e:
        raise r.TaskFailure(str(e), retryable=True)
    except (ValueError, KeyError, TypeError) as e:
        raise r.TaskFailure(f"malformed forecast: {e}", retryable=True)


def forecast(claim, ctx):
    r = _r()
    sym, qt = claim.payload["symbol"], claim.payload["qtype"]
    board = _board()
    rm = board.rm_offset() if board else 0.0
    try:
        rec = F.quant_forecast(ctx.snap, sym, qt, rm_offset=rm)
    except (F.NotEnoughData, ToolError, ValueError) as e:
        raise r.TaskFailure(f"no forecast: {e}", retryable=False)
    members = [{"agent": "quant", "p": rec["p_quant"]}]
    if board:
        members.append({"agent": "base_rate", "p": round(board.base_rate(qt, rec["t0"]), 6)})
    if board and os.environ.get("SWARM_META") == "1":
        from . import metalabel as ML
        model = ML.model_for(board, qt)
        if model:
            members.append({"agent": "meta", "p": round(ML.predict(model, rec), 6)})
    mode = os.environ.get("SWARM_ROUTE", "uncertain")
    ask = mode == "all" or (mode == "uncertain" and abs(rec["p_quant"] - 0.5) < FORECAST["route_band"])
    if ask:
        for llm in getattr(ctx, "llm_pool", None) or [ctx.llm]:
            ctx_llm, ctx.llm = ctx.llm, llm
            try:
                members.append({"agent": getattr(llm, "agent", "unknown"), "p": round(ask_model(ctx, claim, rec), 6)})
            finally:
                ctx.llm = ctx_llm
    weights = [board.weight(m["agent"], qt) if board else 1.0 for m in members]
    rec["members"] = members
    rec["weights"] = [round(w, 4) for w in weights]
    rec["p_final"] = round(q.aggregate_logodds([m["p"] for m in members], weights, FORECAST["extremize"]), 6)
    rec["routed_to_ai"] = ask
    if board:
        board.close()
    return r.Outcome(rec)


def forecast_report(claim, ctx):
    r = _r()
    fs = sorted((d["result"] for k, d in claim.deps.items() if d["status"] == "done"), key=lambda f: f["qid"])
    missing = sorted(k.split(":", 1)[1] for k, d in claim.deps.items() if d["status"] != "done")
    doc = {"schema_version": 1, "authority": "research_only", "run_id": claim.run_id, "snapshot_id": ctx.snap.id,
           "as_of": ctx.snap.as_of, "venue": ctx.snap.venue, "forecasts": fs, "missing": missing,
           "routing": {"asked_ai": sum(1 for f in fs if f["routed_to_ai"]), "total": len(fs)}}
    doc["digest"] = hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return r.Outcome({"report": doc})


HANDLERS = {"forecast": forecast, "forecast_report": forecast_report}
