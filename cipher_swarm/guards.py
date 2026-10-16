"""Budget, loop and cancellation guards. Every agent step passes through these."""
from __future__ import annotations

import json
from dataclasses import dataclass


class BudgetExceeded(Exception):
    """Per-task budget hit (calls, tokens, wall-clock). Not retryable: a retry would burn the same budget."""


class Killed(Exception):
    """The run was killed (operator or run-level budget). Workers stop without recording a result."""


class Cancelled(Exception):
    """This worker lost its lease. Whatever it computes will be rejected, so stop spending."""


class LoopDetected(Exception):
    """The agent repeated an identical tool call or exceeded its tool-call cap."""


class Unrecoverable(Exception):
    """Failure no retry can fix (e.g. replay has no recording for this call)."""


@dataclass
class TaskBudget:
    max_calls: int = 8
    max_tokens: int = 20_000
    max_wall_s: float = 90.0
    max_tool_calls: int = 12


class LoopGuard:
    """Raises on the (max_repeat+1)-th identical tool call, or past a total tool-call cap."""

    def __init__(self, max_repeat: int = 2, max_total: int = 12):
        self.max_repeat = max_repeat
        self.max_total = max_total
        self.seen: dict[str, int] = {}
        self.total = 0

    def check(self, name: str, args: dict):
        self.total += 1
        if self.total > self.max_total:
            raise LoopDetected(f"tool-call cap {self.max_total} exceeded")
        key = name + json.dumps(args, sort_keys=True, default=str)
        n = self.seen.get(key, 0)
        if n >= self.max_repeat:
            raise LoopDetected(f"identical call to {name} repeated {n + 1} times")
        self.seen[key] = n + 1
