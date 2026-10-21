"""Manually check the Hyperliquid regressions: python tools/check_hyperliquid_mutations.py."""
import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cipher_swarm import live, roles
from cipher_swarm.scoreboard import Scoreboard


def check(name, pattern, changes):
    suite = unittest.defaultTestLoader.discover("tests", pattern=pattern)
    with contextlib.ExitStack() as stack, contextlib.redirect_stdout(io.StringIO()):
        for target, attribute, replacement in changes:
            stack.enter_context(patch.object(target, attribute, replacement))
        result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
    if result.wasSuccessful():
        raise AssertionError(f"SURVIVED: {name}")
    print(f"KILLED: {name}")


def main():
    source = Path(live.__file__).read_text(encoding="utf-8")
    for name, old, new in [
        ("candle cap", "cursor + 5000 * HOUR_MS - 1", "cursor + 6000 * HOUR_MS - 1"),
        ("funding cap", "len(page) < 500:", "len(page) < 501:"),
        ("funding endTime", '"endTime": now_ms - 1', '"endTime": now_ms + HOUR_MS'),
        ("candle endTime", "min(now_ms - 1, cursor", "min(now_ms + HOUR_MS, cursor"),
        ("funding cutoff", 'int(r["time"]) < now_ms', 'int(r["time"]) <= now_ms'),
        ("candle cutoff", 'int(r["t"]) + HOUR_MS <= now_ms and int(r["T"]) < now_ms', "True"),
        ("premium proxy", 'float(r["premium"]) for r in rows', "0.0 for r in rows"),
        ("HlPerp prediction", "if coin in hl_pred:", "if False:"),
    ]:
        assert old in source, name
        namespace = dict(vars(live))
        exec(compile(source.replace(old, new), live.__file__, "exec"), namespace)
        check(name, "test_live.py", [(live, key, namespace[key]) for key in
                                    ("fetch_hyperliquid_symbol", "export_snapshot")])
    check("venue guard", "test_venue_guard.py", [(Scoreboard, "ensure_venue", lambda *args: None)])
    source = Path(roles.__file__).read_text(encoding="utf-8")
    for name, old in [("unavailable planning", "if t in ctx.snap.unavailable_topics:"),
                      ("unavailable synthesis", "if t in ctx.snap.unavailable_topics:")]:
        namespace = dict(vars(roles))
        # Each branch must independently prevent unavailable topics becoming failed research.
        position = source.index(old) if name.endswith("planning") else source.index(old, source.index("def synth"))
        mutated = source[:position] + source[position:].replace(old, "if False:", 1)
        exec(compile(mutated, roles.__file__, "exec"), namespace)
        function = "plan" if name.endswith("planning") else "synth"
        with patch.dict(roles.HANDLERS, {function: namespace[function]}):
            check(name, "test_missing_topics.py", [])


if __name__ == "__main__":
    main()
