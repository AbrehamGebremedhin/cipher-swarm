"""Run lifecycle helpers shared by the CLI, eval and tests."""
from __future__ import annotations

from typing import Optional, Sequence

from .rules import TOPICS
from .store import Store


def submit_run(store: Store, run_id: str, symbols: Sequence[str], topics: Sequence[str] = TOPICS,
               token_cap: int = 2_000_000, call_cap: int = 5_000, allocate: bool = True,
               ledger: bool = False, forecast: bool = False, stability: bool = False,
               cutoff: Optional[float] = None, prompt_extra: Optional[list] = None, sceptic: bool = False,
               hcs10: bool = False) -> None:
    """ledger=True adds anchoring plus challenge/defense; the supervisor must then be given a ledger spec."""
    store.create_run(run_id, token_cap=token_cap, call_cap=call_cap,
                     meta={"symbols": list(symbols), "topics": list(topics), "allocate": allocate, "ledger": ledger,
                           "forecast": forecast, "stability": stability, "cutoff": cutoff,
                           "prompt_extra": list(prompt_extra or []), "sceptic": sceptic, "hcs10": hcs10})
    store.submit(run_id, "plan", "plan", {"symbols": list(symbols), "topics": list(topics), "allocate": allocate,
                                          "ledger": ledger, "forecast": forecast, "stability": stability,
                                          "cutoff": cutoff, "prompt_extra": list(prompt_extra or []),
                                          "sceptic": sceptic, "hcs10": hcs10}, max_attempts=3, priority=9)


def get_brief(store: Store, run_id: str) -> Optional[dict]:
    synth = [t for t in store.tasks(run_id, "synth") if t["status"] == "done"]
    return synth[0]["result"]["brief"] if synth else None


def get_refuted(store: Store, run_id: str) -> dict:
    synth = [t for t in store.tasks(run_id, "synth") if t["status"] == "done"]
    return synth[0]["result"]["refuted"] if synth else {}


def get_allocation(store: Store, run_id: str) -> Optional[dict]:
    t = [x for x in store.tasks(run_id, "alloc_report") if x["status"] == "done"]
    return t[0]["result"]["report"] if t else None


def get_defense(store: Store, run_id: str) -> Optional[dict]:
    t = [x for x in store.tasks(run_id, "defense_report") if x["status"] == "done"]
    return t[0]["result"]["report"] if t else None


def get_forecasts(store: Store, run_id: str) -> Optional[dict]:
    t = [x for x in store.tasks(run_id, "forecast_report") if x["status"] == "done"]
    return t[0]["result"]["report"] if t else None


def get_stability(store: Store, run_id: str) -> dict:
    return {t["result"]["symbol"]: t["result"]["cells"] for t in store.tasks(run_id, "stability") if t["status"] == "done"}


def get_sceptic(store: Store, run_id: str) -> Optional[dict]:
    t = [x for x in store.tasks(run_id, "sceptic") if x["status"] == "done"]
    return t[0]["result"]["report"] if t else None


def get_hcs10(store: Store, run_id: str) -> Optional[dict]:
    t = [x for x in store.tasks(run_id, "hcs10") if x["status"] == "done"]
    return t[0]["result"] if t else None
