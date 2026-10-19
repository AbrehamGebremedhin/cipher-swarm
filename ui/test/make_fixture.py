"""Write ui/src/engine/__fixtures__/run.json: a small run that exercises every event kind the UI handles,
hashed by the real Store, so the TypeScript tests check their hashing against Python's.

    python -I ui/test/make_fixture.py
"""
import json
import sys
import tempfile
from pathlib import Path

UI = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI.parent))
sys.path.insert(0, str(UI))

import serve  # noqa: E402
from cipher_swarm import ledger as L  # noqa: E402
from cipher_swarm.store import StaleLease, Store  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0  # whole number: repr gives "1000.0", which JS String() would not

    def __call__(self):
        return self.t

    def step(self, dt):
        self.t = round(self.t + dt, 6)


def build(path: str) -> None:
    clk = Clock()
    s = Store(path, clock=clk, backoff_base=0.0)
    rid = "fx1"
    s.create_run(rid, meta={"symbols": ["BTCUSDT", "ETHUSDT"], "topics": ["funding", "trend"]})
    s.submit(rid, "plan", "plan", {"symbols": ["BTCUSDT", "ETHUSDT"]})
    c = s.claim("w1", run_id=rid)
    clk.step(0.25)
    kids = [{"idem_key": f"research:{sym}:{top}:a1", "role": "research",
             "payload": {"symbol": sym, "topic": top, "stage": 1}, "deps": ["plan"]}
            for sym in ("BTCUSDT", "ETHUSDT") for top in ("funding", "trend")]
    kids += [{"idem_key": "verify:ETHUSDT:trend:a1", "role": "verify",
              "payload": {"symbol": "ETHUSDT", "topic": "trend", "stage": 1}, "deps": ["research:ETHUSDT:trend:a1"]},
             {"idem_key": "synth", "role": "synth", "payload": {"cells": 4}, "dep_policy": "all_terminal",
              "deps": [k["idem_key"] for k in kids]}]
    s.complete(c.task_id, "w1", c.fence, {"planned": len(kids)}, kids)

    # BTC funding: clean, with an LLM call (non-ASCII text) and a tool call
    clk.step(0.5)
    c = s.claim("w1", roles=["research"], run_id=rid)
    s.record_llm(rid, c.task_id, "w1", 120, {"agent": "mock", "idx": 0, "response": {
        "text": "funding ↑ café \U0001F680 \"quoted\" \\ back\nline\ttab \x7f", "tokens": 120, "tool_calls": []}})
    clk.step(0.1)
    s.log(rid, "tool_call", c.task_id, "w1", {"name": "funding_stats", "args": {"symbol": "BTCUSDT"},
                                               "source_id": "funding_stats:BTCUSDT@abc"})
    clk.step(0.3)
    s.complete(c.task_id, "w1", c.fence, {"finding": {"label": "positive"}})

    # BTC trend: fails once (retry), then succeeds on w2
    c = s.claim("w2", roles=["research"], run_id=rid)
    clk.step(0.2)
    s.fail(c.task_id, "w2", c.fence, "parse error: bad json", retryable=True)
    clk.step(0.1)
    c = s.claim("w2", roles=["research"], run_id=rid)
    clk.step(0.4)
    s.complete(c.task_id, "w2", c.fence, {"finding": {"label": "up"}})

    # ETH funding: w3's lease expires (crash), w1 takes over, then w3's late completion is rejected as stale
    c3 = s.claim("w3", roles=["research"], run_id=rid, lease_s=1.0)
    clk.step(2.0)
    c1 = s.claim("w1", roles=["research"], run_id=rid)  # reaps the expired lease first
    assert c1.task_id == c3.task_id, (c1, c3)
    try:
        s.complete(c3.task_id, "w3", c3.fence, {"late": True})
    except StaleLease:
        pass
    clk.step(0.3)
    s.complete(c1.task_id, "w1", c1.fence, {"finding": {"label": "flat"}})

    # ETH trend: dies (non-retryable), so its verifier is skipped; synth (all_terminal) still runs
    c = s.claim("w2", roles=["research"], run_id=rid)
    clk.step(0.2)
    s.fail(c.task_id, "w2", c.fence, "unrecoverable: tool missing", retryable=False)
    clk.step(0.1)
    c = s.claim("w1", roles=["synth"], run_id=rid)
    assert c is not None
    clk.step(0.2)
    s.complete(c.task_id, "w1", c.fence, {"brief": {"cells": 3}})

    led = L.LocalLedger(str(Path(path).with_name("ledger.db")))
    L.anchor_run(s, rid, led, led.create_topic("fixture"), "research")
    clk.step(0.1)
    s.log(rid, "note", None, None, {"after": "anchor", "unicode": "é"})
    clk.step(0.1)
    s.kill(rid, "operator")
    led.db.close()
    s.close()


def main():
    out = UI / "src" / "engine" / "__fixtures__" / "run.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as d:
        build(str(Path(d) / "swarm.db"))
        cat = serve.Catalog(d)
        snap = serve.snapshot(cat.store("swarm.db"), "fx1")
        cat.close()
    snap["db"] = "swarm.db"
    kinds = set(snap["kinds"])
    need = {"run_created", "task_submitted", "claimed", "completed", "llm_call", "tool_call", "failed_retry",
            "lease_expired", "stale_rejected", "dead", "skipped", "killed"}
    assert need <= kinds, need - kinds
    out.write_text(json.dumps(snap, indent=1) + "\n")
    print(f"{len(snap['events']['seq'])} events, {len(snap['tasks'])} tasks, kinds={sorted(kinds)} -> {out}")


if __name__ == "__main__":
    main()
