"""LLM interface, a deterministic mock with fault injection, a replay LLM, and the guard wrapper.

The mock is a stand-in for a competent model: it picks the right tool, reads the
result and writes findings. With fault injection on, it also misbehaves in the
ways real models do (wrong number, wrong label, invented evidence, wrong symbol,
non-JSON output, tool-call loops). Faults are keyed on (seed, task, attempt), so
runs are reproducible and a retry can succeed. Because it is a mock, evals using
it measure the *runtime* (coordination, recovery, verification), not research quality.
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

from .guards import BudgetExceeded, Cancelled, Killed, TaskBudget, Unrecoverable
from .rules import ALL_LABELERS, ALL_LABELS, ALL_TOPIC_METRICS, ALL_TOPIC_TOOL
from .store import Claim, Store


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class LLMResponse:
    text: Optional[str]
    tool_calls: list = field(default_factory=list)
    tokens: int = 0

    def to_dict(self) -> dict:
        return {"text": self.text, "tokens": self.tokens,
                "tool_calls": [{"id": t.id, "name": t.name, "args": t.args} for t in self.tool_calls]}

    @staticmethod
    def from_dict(d: dict) -> "LLMResponse":
        return LLMResponse(d["text"], [ToolCall(**t) for t in d["tool_calls"]], d["tokens"])


def _est_tokens(*parts) -> int:
    return max(1, sum(len(json.dumps(p, default=str)) for p in parts) // 4)


# ---------------------------------------------------------------- mock
class MockLLM:
    def __init__(self, latency_s: float = 0.0, hallucinate_p: float = 0.0, loop_p: float = 0.0,
                 malformed_p: float = 0.0, seed: int = 0, decoy_symbol: str = "AXSUSDT", name: str = "mock",
                 forecast_bias: float = 0.04, forecast_noise: float = 0.08):
        self.latency_s, self.seed, self.decoy = latency_s, seed, decoy_symbol
        self.p = {"hallucinate": hallucinate_p, "loop": loop_p, "malformed": malformed_p}
        self.agent = name
        self.f_bias, self.f_noise = forecast_bias, forecast_noise

    def complete(self, messages, tools, meta) -> LLMResponse:
        if self.latency_s:
            time.sleep(self.latency_s)
        task = json.loads(messages[1]["content"])
        if task.get("task") in ("challenge", "defend"):
            out = self._debate(task, messages, meta)
            out.tokens = _est_tokens(messages, out.to_dict())
            return out
        if task.get("task") == "forecast":
            out = self._forecast(task, messages, meta)
            out.tokens = _est_tokens(messages, out.to_dict())
            return out
        topic = task["topic"]
        if task.get("task") == "risk":
            skey, subject, args, decoy = "subject", task["subject"], task["args"], "decoy_method"
        else:
            skey, subject, args, decoy = "symbol", task["symbol"], {"symbol": task["symbol"]}, self.decoy
        rng = random.Random(f"{self.seed}:{meta['idem_key']}:{meta['attempt']}")
        loop = rng.random() < self.p["loop"]
        malformed = rng.random() < self.p["malformed"]
        halluc = rng.random() < self.p["hallucinate"]
        mode = rng.choice(["bad_value", "bad_label", "fake_evidence", "wrong_symbol"])
        tool = ALL_TOPIC_TOOL[topic]
        tool_msgs = [m for m in messages if m["role"] == "tool"]

        if loop or not tool_msgs:
            out = LLMResponse(None, [ToolCall(f"c{len(tool_msgs)}", tool, args)])
            out.tokens = _est_tokens(messages, out.to_dict())
            return out

        res = json.loads(tool_msgs[-1]["content"])
        if "error" in res:
            out = LLMResponse("I could not retrieve data.", [])
        elif malformed:
            out = LLMResponse("Here are my findings: funding looks fine, trend unclear.", [])
        else:
            data, sid = res["data"], res["source_id"]
            label = ALL_LABELERS[topic](data)
            findings = [{skey: subject, "topic": topic, "metric": m, "value": data[m], "label": label,
                         "evidence": [sid], "claim": f"{subject} {topic}: {m}={data[m]} -> {label}"}
                        for m in ALL_TOPIC_METRICS[topic]]
            if halluc:
                f = findings[0]
                if mode == "bad_value":
                    f["value"] = round(f["value"] * 1.35 + 0.01, 6)
                elif mode == "bad_label":
                    f["label"] = next(l for l in ALL_LABELS[topic] if l != label)
                elif mode == "fake_evidence":
                    f["evidence"] = [f"{tool}:{subject}@deadbeef0000"]
                else:
                    f[skey] = decoy
            out = LLMResponse(json.dumps({"findings": findings}), [])
        out.tokens = _est_tokens(messages, out.to_dict())
        return out


    def _forecast(self, task, messages, meta) -> "LLMResponse":
        """Forecaster persona: baseline plus a fixed lean toward 'yes' (LLMs show acquiescence bias) and noise.
        Faults: an invalid probability, which the forecast role rejects and retries."""
        rng = random.Random(f"{self.seed}:{self.agent}:{meta['idem_key']}:{meta['attempt']}")
        tool_msgs = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if not tool_msgs:
            return LLMResponse(None, [ToolCall("c0", "context", {"qid": task["qid"]})])
        base = tool_msgs[0]["data"]["p_quant"]
        if rng.random() < self.p["hallucinate"]:
            return LLMResponse(json.dumps({"p": 1.7, "why": "very likely"}), [])
        p = min(0.99, max(0.01, base + self.f_bias + rng.gauss(0, self.f_noise)))
        return LLMResponse(json.dumps({"p": round(p, 4), "why": "baseline adjusted for recent context"}), [])

    def _debate(self, task, messages, meta) -> "LLMResponse":
        """Challenger and defender behaviour. Faults: off-list challenge, fake citation (wrong event or wrong
        ledger reference), false sensitivity claim, and over-claiming (defending a label that flips)."""
        rng = random.Random(f"{self.seed}:{meta['idem_key']}:{meta['attempt']}")
        bad = rng.random() < self.p["hallucinate"]
        mode = rng.choice(["fake_event", "fake_anchor", "false_sensitivity", "overclaim"])
        tool_msgs = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        cell = task["cell"]
        if task["task"] == "challenge":
            if not tool_msgs:
                return LLMResponse(None, [ToolCall("c0", "perturbations", {"cell": cell})])
            allowed = tool_msgs[0]["data"]["allowed"]
            param = sorted(allowed)[rng.randrange(len(allowed))]
            value = allowed[param][rng.randrange(len(allowed[param]))]
            if bad:
                value = 99999  # not on the allowlist; the handler rejects it and the task is retried
            return LLMResponse(json.dumps({"cell": cell, "param": param, "value": value,
                                           "reason": f"label may depend on the {param} choice"}), [])
        ch = task["challenge"]
        if not tool_msgs:
            return LLMResponse(None, [ToolCall("c0", "cite_steps", {"cell": cell})])
        if len(tool_msgs) == 1:
            return LLMResponse(None, [ToolCall("c1", "sensitivity", {"cell": cell, "param": ch["param"], "value": ch["value"]})])
        steps, sens = tool_msgs[0]["data"], tool_msgs[1]["data"]
        cites = [{"event_seq": x["event_seq"], "topic_id": x["anchor"]["topic_id"],
                  "hcs_sequence": x["anchor"]["hcs_sequence"]}
                 for x in steps["steps"] if x["anchor"] and x["kind"] in ("tool_call", "completed")]
        holds = sens["label"] == steps["label"]
        out = {"cell": cell, "position": "defend" if holds else "concede", "citations": cites,
               "sensitivity": [{"param": sens["param"], "value": sens["value"], "label": sens["label"]}],
               "argument": "label holds under the challenge" if holds else "label changes; conceding"}
        if bad and cites:
            if mode == "fake_event":
                cites[0]["event_seq"] += 100000
            elif mode == "fake_anchor":
                cites[0]["hcs_sequence"] += 7
            elif mode == "false_sensitivity":
                out["sensitivity"][0]["label"] = "made_up_label"
            elif not holds:
                out["position"] = "defend"  # overclaim
        return LLMResponse(json.dumps(out), [])


# ---------------------------------------------------------------- replay
class ReplayLLM:
    """Serves recorded responses. `recording` maps (idem_key, call_idx) -> response dict."""

    def __init__(self, recording: dict):
        self.rec = recording

    def complete(self, messages, tools, meta) -> LLMResponse:
        key = (meta["idem_key"], meta["idx"])
        if key not in self.rec:
            raise Unrecoverable(f"no recorded response for {key}")
        return LLMResponse.from_dict(self.rec[key])


# ---------------------------------------------------------------- DeepSeek (OpenAI-compatible)
class DeepSeekLLM:
    """Minimal client for DeepSeek's OpenAI-compatible chat API.
    NOT exercised in this build: the sandbox has no network. Treat as a starting point."""

    def __init__(self, model: Optional[str] = None, base_url: str = "https://api.deepseek.com", timeout: float = 120.0):
        # As of Oct 2026 DeepSeek's pricing page lists `deepseek-flash` (V4.1-Flash) and `deepseek-v4-pro`;
        # both support tool calls and default to thinking mode. Override with SWARM_DEEPSEEK_MODEL.
        self.model = model or os.environ.get("SWARM_DEEPSEEK_MODEL", "deepseek-flash")
        self.agent = f"deepseek:{self.model}"
        self.url, self.timeout = base_url.rstrip("/") + "/chat/completions", timeout
        self.key = os.environ["DEEPSEEK_API_KEY"]

    def complete(self, messages, tools, meta) -> LLMResponse:
        wire = []
        for m in messages:
            if m["role"] == "assistant" and m.get("tool_calls"):
                wire.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": [
                    {"id": t["id"], "type": "function", "function": {"name": t["name"], "arguments": json.dumps(t["args"])}}
                    for t in m["tool_calls"]]})
            elif m["role"] == "tool":
                wire.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            else:
                wire.append({"role": m["role"], "content": m["content"]})
        body = {"model": self.model, "messages": wire, "temperature": 0}
        if tools:
            body["tools"] = tools
        req = urllib.request.Request(self.url, json.dumps(body).encode(), {
            "Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = json.loads(r.read())
        msg = data["choices"][0]["message"]
        calls = [ToolCall(t["id"], t["function"]["name"], json.loads(t["function"]["arguments"] or "{}"))
                 for t in (msg.get("tool_calls") or [])]
        usage = data.get("usage", {})
        return LLMResponse(msg.get("content"), calls, usage.get("total_tokens") or _est_tokens(wire, msg))


def make_llm() -> object:
    """Worker-side factory driven by env, so the supervisor can configure faults."""
    kind = os.environ.get("SWARM_LLM", "mock")
    if kind == "deepseek":
        return DeepSeekLLM()
    return MockLLM(**json.loads(os.environ.get("SWARM_MOCK", "{}")))


# ---------------------------------------------------------------- guard
class GuardedLLM:
    """Every model call passes here: kill switch, lease-loss cancel, per-task and per-run budgets, trace."""

    @property
    def agent(self) -> str:
        return getattr(self.llm, "agent", "unknown")

    def __init__(self, llm, store: Store, claim: Claim, worker: str, budget: TaskBudget, cancel: threading.Event):
        self.llm, self.store, self.claim, self.worker = llm, store, claim, worker
        self.budget, self.cancel = budget, cancel
        self.calls = 0
        self.tokens = 0
        self.t0 = time.time()

    def complete(self, messages, tools) -> LLMResponse:
        if self.cancel.is_set():
            raise Cancelled("lease lost")
        if self.store.is_killed(self.claim.run_id):
            raise Killed("run killed")
        if self.calls >= self.budget.max_calls:
            raise BudgetExceeded(f"max_calls={self.budget.max_calls}")
        if time.time() - self.t0 > self.budget.max_wall_s:
            raise BudgetExceeded(f"max_wall_s={self.budget.max_wall_s}")
        meta = {"idem_key": self.claim.idem_key, "attempt": self.claim.attempt, "idx": self.calls,
                "agent": getattr(self.llm, "agent", "unknown")}
        resp = self.llm.complete(messages, tools, meta)
        self.calls += 1
        self.tokens += resp.tokens
        killed = self.store.record_llm(self.claim.run_id, self.claim.task_id, self.worker, resp.tokens,
                                       {**meta, "response": resp.to_dict()})
        if killed:
            raise Killed("run killed (budget or operator)")
        if self.tokens > self.budget.max_tokens:
            raise BudgetExceeded(f"max_tokens={self.budget.max_tokens}")
        return resp
