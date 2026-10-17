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
# Rigor cues for the prompt-evolution experiment. A cue-sensitive mock makes fewer of the matching mistake when
# its system prompt contains the cue's key phrase (lower-cased substring match). This is a stand-in for the
# real effect of instructions on a model: it lets the evolution loop be tested end to end, but what it "learns"
# is only these programmed phrases. Run `evolve --llm deepseek` to test instructions on a real model.
MOCK_CUES = {
    "values": ("character for character", "Copy each value and the source_id character for character from the tool result."),
    "label": ("check the threshold", "Apply the label rule to the copied numbers and check the threshold before writing the label."),
    "symbol": ("exactly the symbol given", "Use exactly the symbol given in the task in every finding."),
    "json": ("no prose before or after", "Reply with the JSON object only, no prose before or after it."),
    "loop": ("never repeat a tool call", "Call the tool once and never repeat a tool call."),
}
MOCK_DISTRACTORS = ("Be concise.", "Think about the wider market before answering.", "Consider liquidity conditions.")
CUE_FOR_MODE = {"bad_value": "values", "fake_evidence": "values", "bad_label": "label", "wrong_symbol": "symbol"}
CUE_EFFECT = 0.85  # chance a present cue prevents its matching mistake
REASON_TO_CUE = {"value_mismatch": "values", "evidence_mismatch": "values", "label_mismatch": "label",
                 "symbol_mismatch": "symbol", "symbol_not_in_trading_universe": "symbol", "malformed": "json",
                 "loop": "loop"}


class MockLLM:
    def __init__(self, latency_s: float = 0.0, hallucinate_p: float = 0.0, loop_p: float = 0.0,
                 malformed_p: float = 0.0, seed: int = 0, decoy_symbol: str = "AXSUSDT", name: str = "mock",
                 forecast_bias: float = 0.04, forecast_noise: float = 0.08, cue_sensitive: bool = False,
                 distract_p: float = 0.3):
        self.latency_s, self.seed, self.decoy = latency_s, seed, decoy_symbol
        self.p = {"hallucinate": hallucinate_p, "loop": loop_p, "malformed": malformed_p}
        self.agent = name
        self.f_bias, self.f_noise = forecast_bias, forecast_noise
        self.cue_sensitive, self.distract_p = cue_sensitive, distract_p

    def _cued(self, messages, cue: str, rng) -> bool:
        """True if the system prompt carries this cue and it takes effect on this call."""
        if not self.cue_sensitive:
            return False
        return MOCK_CUES[cue][0] in messages[0]["content"].lower() and rng.random() < CUE_EFFECT

    def _reflect(self, task, meta) -> "LLMResponse":
        """Mock reflector: proposes the cue for the most common failure reason not yet addressed by the prompt,
        or (with probability distract_p) an irrelevant instruction, so selection has something to reject."""
        rng = random.Random(f"{self.seed}:reflect:{meta['idem_key']}:{meta['attempt']}")
        prompt = task["prompt"].lower()
        counts: dict = {}
        for f in task["failures"]:
            for r in f["reasons"]:
                c = REASON_TO_CUE.get(r)
                if c and MOCK_CUES[c][0] not in prompt:
                    counts[c] = counts.get(c, 0) + 1
        if not counts or rng.random() < self.distract_p:
            text = rng.choice(MOCK_DISTRACTORS)
        else:
            text = MOCK_CUES[max(sorted(counts), key=counts.get)][1]
        return LLMResponse(json.dumps({"instruction": text, "why": f"addresses {sorted(counts)}"}), [])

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
        if task.get("task") == "reflect":
            out = self._reflect(task, meta)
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
        if self.cue_sensitive:  # separate stream, so cue-insensitive runs draw exactly as before
            crng = random.Random(f"{self.seed}:cue:{meta['idem_key']}:{meta['attempt']}:{len(tool_msgs)}")
            loop = loop and not self._cued(messages, "loop", crng)
            malformed = malformed and not self._cued(messages, "json", crng)
            halluc = halluc and not self._cued(messages, CUE_FOR_MODE[mode], crng)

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
    """Serves recorded responses. `recording` maps (idem_key, agent, call_idx) -> response dict."""

    def __init__(self, recording: dict, agent: str = "unknown"):
        self.rec, self.agent = recording, agent

    def complete(self, messages, tools, meta) -> LLMResponse:
        key = (meta["idem_key"], self.agent, meta["idx"])
        if key not in self.rec:
            raise Unrecoverable(f"no recorded response for {key}")
        return LLMResponse.from_dict(self.rec[key])


class ReplayPool:
    """Replays the exact model choices of the original run, task by task."""

    def __init__(self, recording: dict):
        self.rec = recording
        self.agents: dict = {}
        for (key, agent, idx) in sorted(recording, key=lambda k: (k[0], k[2])):
            self.agents.setdefault(key, [])
            if agent not in self.agents[key]:
                self.agents[key].append(agent)

    def select(self, claim, store) -> list:
        return [ReplayLLM(self.rec, a) for a in self.agents.get(claim.idem_key, ["unknown"])]


# ---------------------------------------------------------------- DeepSeek (OpenAI-compatible)
class OpenAICompatLLM:
    """Minimal client for OpenAI-compatible chat APIs (DeepSeek, Ollama, others).
    NOT exercised in this build: the sandbox has no network. Treat as a starting point."""

    def __init__(self, model: str, base_url: str, key: Optional[str] = None, agent_prefix: str = "openai",
                 timeout: float = 120.0):
        self.model, self.key, self.timeout = model, key, timeout
        self.agent = f"{agent_prefix}:{model}"
        self.url = base_url.rstrip("/") + "/chat/completions"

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
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        req = urllib.request.Request(self.url, json.dumps(body).encode(), headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = json.loads(r.read())
        msg = data["choices"][0]["message"]
        calls = [ToolCall(t["id"], t["function"]["name"], json.loads(t["function"]["arguments"] or "{}"))
                 for t in (msg.get("tool_calls") or [])]
        usage = data.get("usage", {})
        return LLMResponse(msg.get("content"), calls, usage.get("total_tokens") or _est_tokens(wire, msg))


class DeepSeekLLM(OpenAICompatLLM):
    def __init__(self, model: Optional[str] = None, base_url: str = "https://api.deepseek.com", timeout: float = 120.0):
        # As of Oct 2026 DeepSeek's pricing page lists `deepseek-flash` (V4.1-Flash) and `deepseek-v4-pro`;
        # both support tool calls and default to thinking mode. Override with SWARM_DEEPSEEK_MODEL.
        super().__init__(model or os.environ.get("SWARM_DEEPSEEK_MODEL", "deepseek-flash"), base_url,
                         os.environ["DEEPSEEK_API_KEY"], "deepseek", timeout)


class OllamaLLM(OpenAICompatLLM):
    """A local model through Ollama's OpenAI-compatible endpoint (e.g. gemma on the RTX 4070 laptop)."""

    def __init__(self, model: str, base_url: Optional[str] = None, timeout: float = 300.0):
        super().__init__(model, base_url or os.environ.get("OLLAMA_URL", "http://localhost:11434/v1"), None, "ollama", timeout)


def make_llm() -> object:
    """Worker-side factory driven by env, so the supervisor can configure faults."""
    kind = os.environ.get("SWARM_LLM", "mock")
    if kind == "deepseek":
        return DeepSeekLLM()
    return MockLLM(**json.loads(os.environ.get("SWARM_MOCK", "{}")))


def parse_model(spec: str):
    """'mock:NAME?h=0.3&b=0.05&n=0.08', 'deepseek[:MODEL]', 'ollama:MODEL[@URL]'."""
    kind, _, rest = spec.partition(":")
    if kind == "mock":
        name, _, qs = rest.partition("?")
        kw = json.loads(os.environ.get("SWARM_MOCK", "{}"))
        keys = {"h": "hallucinate_p", "m": "malformed_p", "l": "loop_p", "b": "forecast_bias", "n": "forecast_noise",
                "c": "cue_sensitive"}
        for pair in filter(None, qs.split("&")):
            k, _, v = pair.partition("=")
            kw[keys[k]] = bool(int(v)) if k == "c" else float(v)
        kw["name"] = f"mock:{name or 'default'}"
        kw.setdefault("seed", 0)
        kw["seed"] = f"{kw['seed']}:{name}"
        return MockLLM(**kw)
    if kind == "deepseek":
        return DeepSeekLLM(rest or None)
    if kind == "ollama":
        model, _, url = rest.partition("@")
        return OllamaLLM(model, url or None)
    raise ValueError(f"unknown model spec {spec!r}")


class SinglePool:
    """One model for everything (the default, and what tests use)."""

    def __init__(self, factory):
        self.factory = factory

    def select(self, claim, store) -> list:
        return [self.factory()]


class ModelPool:
    """Several models. Forecasts ask all of them; a challenger gets a different model than the one that did
    the research it challenges; every other task picks one model in proportion to its verifier pass rate
    (to the 4th power), with some exploration. Choices are seeded by task and attempt, so they replay."""

    def __init__(self, llms: list, scoreboard_path: Optional[str] = None, explore: float = 0.15):
        self.llms, self.explore = llms, explore
        self.board_path = scoreboard_path

    def _pass_rates(self) -> dict:
        if not self.board_path or not os.path.exists(self.board_path):
            return {}
        from .scoreboard import Scoreboard
        b = Scoreboard(self.board_path)
        try:
            return {m.agent: b.pass_rate(m.agent) for m in self.llms}
        finally:
            b.close()

    def select(self, claim, store) -> list:
        if claim.role == "forecast":
            return list(self.llms)
        rng = random.Random(f"select:{claim.idem_key}:{claim.attempt}")
        pool = list(self.llms)
        if claim.role in ("challenge",) and len(pool) > 1:
            sym, topic = claim.idem_key.split(":")[1:3]
            used = {e["data"].get("agent") for e in store.events(claim.run_id, ["llm_call"])
                    if e["data"].get("idem_key", "").startswith(f"research:{sym}:{topic}:")}
            pool = [m for m in pool if m.agent not in used] or pool
        if len(pool) == 1 or rng.random() < self.explore:
            return [pool[rng.randrange(len(pool))]]
        rates = self._pass_rates()
        weights = [rates.get(m.agent, 0.5) ** 4 for m in pool]
        x, acc = rng.random() * sum(weights), 0.0
        for m, w in zip(pool, weights):
            acc += w
            if x <= acc:
                return [m]
        return [pool[-1]]


def make_pool():
    spec = os.environ.get("SWARM_MODELS")
    if not spec:
        return SinglePool(make_llm)
    return ModelPool([parse_model(x.strip()) for x in spec.split(",") if x.strip()], os.environ.get("SWARM_SCOREBOARD"))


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
