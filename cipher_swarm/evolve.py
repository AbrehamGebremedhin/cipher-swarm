"""Reflective prompt evolution for the research agents (a small version of GEPA, Agrawal et al. 2025).

The research prompt is the fixed SYSTEM_RESEARCH text plus an evolvable list of extra instructions.
Each round:
  1. pick a parent from the Pareto front: candidates that score best on at least one validation cell,
     chosen in proportion to how many cells they win (keeps diverse strategies alive);
  2. run it on a small minibatch of training cells, collect the verifier's refutation reasons;
  3. a reflector model reads the prompt and those reasons and proposes ONE new instruction;
  4. the child (parent + instruction) runs on the same minibatch with the same random draws; it is
     kept only if it does strictly better there, and then scored on the whole validation set.
The best candidate by mean validation score wins. Scores come from the code verifier, never from a model.

Common random numbers: a cell's model call is seeded by (cell, round) and not by the candidate, so two
prompts face the same draws and differences come from the prompts.

With the mock model this only rediscovers the cues the mock was programmed to respond to (MOCK_CUES):
it tests the loop, not the idea. Use a real model (`--llm deepseek`) to test the idea.
"""
from __future__ import annotations

import hashlib
import json
import random
from typing import Callable, Optional

from .agent import AgentError, run_agent
from .guards import LoopDetected, LoopGuard
from .roles import SYSTEM_RESEARCH, TaskFailure, parse_findings, verify_findings
from .rules import TOPIC_METRICS, TOPIC_TOOL, rules_text
from .snapshot import Snapshot, trading_symbols
from .tools import ToolBox

SYSTEM_REFLECT = (
    "You improve the instructions of a research agent. You get its current extra instructions and a list of "
    "its recent mistakes, each with the reasons a code verifier refuted it. Propose ONE short new instruction "
    "that would prevent the most common mistake. Answer ONLY with JSON {\"instruction\": \"...\", \"why\": \"...\"}."
)


def build_prompt(topic: str, extra: list) -> str:
    base = SYSTEM_RESEARCH.format(metrics=list(TOPIC_METRICS[topic]), rules=rules_text(topic))
    return base + ("" if not extra else " Additional instructions: " + " ".join(extra))


def prompt_digest(extra: list) -> str:
    return hashlib.sha256(json.dumps(extra).encode()).hexdigest()[:16]


class _Meta:
    """Gives a bare model the per-call meta that GuardedLLM normally supplies (used to seed the mock)."""

    def __init__(self, llm, key: str):
        self.llm, self.key, self.idx = llm, key, 0

    def complete(self, messages, tools):
        meta = {"idem_key": self.key, "attempt": 1, "idx": self.idx, "agent": getattr(self.llm, "agent", "?")}
        self.idx += 1
        return self.llm.complete(messages, tools, meta)


def rollout(llm, extra: list, snap: Snapshot, universe: dict, symbol: str, topic: str, key: str) -> dict:
    """One research attempt on one cell, scored by the verifier: {'ok': bool, 'reasons': [...]}."""
    box = ToolBox(snap, trading_symbols(universe), {TOPIC_TOOL[topic]})
    user = json.dumps({"task": "research", "symbol": symbol, "topic": topic, "snapshot_id": snap.id})
    try:
        text = run_agent(_Meta(llm, key), box, build_prompt(topic, extra), user, loop_guard=LoopGuard())
        findings = parse_findings(text)
    except (AgentError, LoopDetected):
        return {"ok": False, "reasons": ["loop"]}
    except TaskFailure:
        return {"ok": False, "reasons": ["malformed"]}
    v = verify_findings(findings, symbol, topic, snap, universe)
    reasons = sorted({r for x in v["refuted"] for r in x["reasons"]} | ({"missing"} if v["missing"] else set()))
    return {"ok": v["ok"], "reasons": reasons}


def reflect(reflector, extra: list, failures: list, key: str) -> Optional[str]:
    task = {"task": "reflect", "prompt": " ".join(extra), "failures": failures[:20]}
    try:
        resp = _Meta(reflector, key).complete(
            [{"role": "system", "content": SYSTEM_REFLECT}, {"role": "user", "content": json.dumps(task)}], [])
        text = (resp.text or "").strip()
        if "{" in text and "}" in text:  # real models often wrap JSON in prose or code fences
            text = text[text.index("{"):text.rindex("}") + 1]
        out = json.loads(text)
        ins = out["instruction"]
        if not isinstance(ins, str) or not 3 <= len(ins) <= 300:
            return None
        return ins.strip()
    except (ValueError, KeyError, TypeError):
        return None


def evolve(snap: Snapshot, universe: dict, llm_factory: Callable, reflector, train: list, val: list,
           rounds: int = 12, minibatch: int = 8, seed: int = 0, log: Optional[Callable] = None,
           test: Optional[list] = None) -> dict:
    """train/val/test: lists of (symbol, topic). The winner is picked on `val`, so its val score is optimistic;
    `test` (never used for selection) gives the honest before/after comparison."""
    rng = random.Random(seed)
    llm = llm_factory()
    rollouts = 0

    def score(extra, cells, tag):
        nonlocal rollouts
        out = []
        for s, t in cells:
            out.append(rollout(llm, extra, snap, universe, s, t, f"evolve:{s}:{t}:{tag}"))
            rollouts += 1
        return out

    cands = [{"id": 0, "extra": [], "parent": None, "round": 0}]
    cands[0]["val"] = score([], val, "val")
    history = []
    for rnd in range(1, rounds + 1):
        # Pareto front over validation cells
        wins = {c["id"]: 0 for c in cands}
        for i in range(len(val)):
            best = max(int(c["val"][i]["ok"]) for c in cands)
            for c in cands:
                if int(c["val"][i]["ok"]) == best:
                    wins[c["id"]] += 1
        front = [c for c in cands if wins[c["id"]] > 0]
        parent = rng.choices(front, weights=[wins[c["id"]] for c in front])[0]
        batch = rng.sample(train, min(minibatch, len(train)))
        p_res = score(parent["extra"], batch, f"r{rnd}")
        failures = [{"cell": f"{s}:{t}", "reasons": r["reasons"]} for (s, t), r in zip(batch, p_res) if not r["ok"]]
        entry = {"round": rnd, "parent": parent["id"], "parent_minibatch": sum(r["ok"] for r in p_res),
                 "failures": len(failures)}
        if not failures:
            entry["result"] = "parent perfect on minibatch"
            history.append(entry)
            continue
        ins = reflect(reflector, parent["extra"], failures, f"reflect:{rnd}")
        if not ins or ins in parent["extra"]:
            entry["result"] = "no usable instruction"
            history.append(entry)
            continue
        child_extra = parent["extra"] + [ins]
        c_res = score(child_extra, batch, f"r{rnd}")  # same draws as the parent
        entry.update(instruction=ins, child_minibatch=sum(r["ok"] for r in c_res))
        if entry["child_minibatch"] > entry["parent_minibatch"]:
            child = {"id": len(cands), "extra": child_extra, "parent": parent["id"], "round": rnd}
            child["val"] = score(child_extra, val, "val")
            cands.append(child)
            entry["result"] = "accepted"
            entry["child"] = child["id"]
            entry["child_val"] = round(sum(r["ok"] for r in child["val"]) / len(val), 4)
        else:
            entry["result"] = "rejected"
        history.append(entry)
        if log:
            log(entry)
    table = [{"id": c["id"], "parent": c["parent"], "round": c["round"], "extra": c["extra"],
              "digest": prompt_digest(c["extra"]), "val_score": round(sum(r["ok"] for r in c["val"]) / len(val), 4)}
             for c in cands]
    best = max(table, key=lambda c: (c["val_score"], -len(c["extra"]), -c["id"]))
    out = {"best": best, "candidates": table, "history": history, "rollouts": rollouts,
           "val_cells": len(val), "train_cells": len(train)}
    if test:
        frac = lambda res: round(sum(r["ok"] for r in res) / len(res), 4)
        out["test"] = {"cells": len(test), "base": frac(score([], test, "test")),
                       "best": frac(score(best["extra"], test, "test"))}
        out["rollouts"] = rollouts
    return out


def split_cells(snap: Snapshot, universe: dict, symbols: list, topics: list, seed: int = 0,
                fracs: tuple = (0.3, 0.35, 0.35)) -> tuple[list, list, list]:
    """Cells with data, shuffled and split into train / val / test."""
    from .tools import ToolError, compute_cell
    trading = trading_symbols(universe)
    cells = []
    for s in symbols:
        for t in topics:
            try:
                compute_cell(snap, trading, t, s)
                cells.append((s, t))
            except ToolError:
                pass  # no data: every prompt fails it the same way, so it only adds noise
    random.Random(seed).shuffle(cells)
    a = int(len(cells) * fracs[0])
    b = a + int(len(cells) * fracs[1])
    return cells[:a], cells[a:b], cells[b:]
