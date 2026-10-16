"""Minimal tool-use loop. Deliberately dumb: all the safety is in the guards around it."""
from __future__ import annotations

import json
from typing import Callable, Optional

from .guards import LoopGuard
from .tools import ToolBox, ToolError


class AgentError(Exception):
    pass


def run_agent(llm, box: ToolBox, system: str, user: str, loop_guard: Optional[LoopGuard] = None,
              max_steps: int = 6, on_tool: Optional[Callable[[dict], None]] = None) -> str:
    guard = loop_guard or LoopGuard()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    for _ in range(max_steps):
        resp = llm.complete(messages, box.specs())
        if not resp.tool_calls:
            return resp.text or ""
        messages.append({"role": "assistant", "content": resp.text,
                         "tool_calls": [{"id": t.id, "name": t.name, "args": t.args} for t in resp.tool_calls]})
        for t in resp.tool_calls:
            guard.check(t.name, t.args)
            try:
                out = box.call(t.name, t.args)
                content, sid = json.dumps(out), out["source_id"]
            except ToolError as e:
                content, sid = json.dumps({"error": str(e)}), None
            if on_tool:
                on_tool({"name": t.name, "args": t.args, "source_id": sid})
            messages.append({"role": "tool", "tool_call_id": t.id, "name": t.name, "content": content})
    raise AgentError(f"no final answer within {max_steps} steps")
