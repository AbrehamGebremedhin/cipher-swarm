"""Run the forecasting path of ONE code tree and dump everything deterministic about it. Not a test: it is run by
test_forecast_equivalence.py once with the tree of main (506a9f9) and once with this branch, as a subprocess, so that
each side imports its own `cipher_swarm`.

  equivalence_driver.py <tree root> build-synth <out.db>              synthetic snapshot, fixed seed
  equivalence_driver.py <tree root> build-real <fixture.gz> <out.db>   the real Hyperliquid cut, with THIS tree's schema
  equivalence_driver.py <tree root> data-digest <snapshot.db>          sha256 of every data table, in key order
  equivalence_driver.py <tree root> run <snapshot.db> <out.json> [perturb]
"""
import gzip
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import types

ROOT = os.path.abspath(sys.argv[1])
sys.path.insert(0, ROOT)
os.environ["SWARM_ROUTE"] = "none"  # no model is ever consulted
for k in ("SWARM_SCOREBOARD", "SWARM_META"):
    os.environ.pop(k, None)

import cipher_swarm  # noqa: E402
from cipher_swarm import forecast_roles as FR  # noqa: E402
from cipher_swarm import forecasting as F  # noqa: E402
from cipher_swarm import snapshot as S  # noqa: E402
from cipher_swarm import walkforward as W  # noqa: E402
from cipher_swarm.scoreboard import Scoreboard  # noqa: E402

assert os.path.dirname(os.path.dirname(os.path.abspath(cipher_swarm.__file__))) == ROOT, cipher_swarm.__file__
H = 3600
SYNTH = {"trading": {"t1": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT"]}}
DATA_TABLES = ("candles", "funding", "funding_hl", "premium", "oi", "predicted_funding", "taker")


def dumps(x):
    return json.dumps(x, sort_keys=True, allow_nan=False)


def build_synth(out):
    S.build_snapshot(out, SYNTH, seed=7, as_of=1_800_000_000.0, hours=24 * 80)


def build_real(fixture, out):
    fx = json.loads(gzip.open(fixture).read())
    if os.path.exists(out):
        os.remove(out)
    db = sqlite3.connect(out)
    db.executescript(S.SCHEMA)  # this tree's own schema
    for t, spec in fx["tables"].items():
        db.executemany(f"INSERT INTO {t} ({','.join(spec['columns'])}) VALUES ({','.join('?' * len(spec['columns']))})", spec["rows"])
    db.executemany("INSERT INTO meta VALUES (?,?)", [("snapshot_id", "equiv-real-cut"), ("as_of", str(fx["as_of"])),
                                                      ("source", fx["source"]), ("venue", fx["venue"])])
    db.commit()
    db.close()


def data_digest(path):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    h = hashlib.sha256()
    for t in DATA_TABLES:
        h.update(f"\x00{t}\x00".encode())
        for row in db.execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3"):
            h.update(dumps(list(row)).encode() + b"\n")
    return h.hexdigest()


def board_dump(board):
    db = board.db
    return {"forecasts": db.execute("SELECT fid, run_id, symbol, qtype, t0, horizon_h, params, record, p_final, members, "
                                    "committed, resolved, y, outcome, brier FROM forecasts ORDER BY fid").fetchall(),
            "agent_stats": db.execute("SELECT agent, metric, n, total FROM agent_stats ORDER BY agent, metric").fetchall(),
            "state": db.execute("SELECT k, v FROM state ORDER BY k").fetchall(), "report": board.report()}


def perturb_funding():
    """Self-check only: scale the newest funding rate of every coin by 1.5 on this side."""
    orig = S.Snapshot.funding

    def funding(self, symbol, n):
        rows = orig(self, symbol, n)
        return rows[:-1] + [(rows[-1][0], rows[-1][1] * 1.5)] if rows else rows
    S.Snapshot.funding = funding


def run(snap_path, out_path, perturb):
    if perturb == "funding":
        perturb_funding()
    full = S.Snapshot(snap_path)
    symbols = [r[0] for r in full._db.execute("SELECT DISTINCT symbol FROM candles ORDER BY symbol")]
    as_of = full.as_of
    cutoffs = [None, as_of - 24 * H, as_of - 300 * H]
    out = {"snapshot": {"id": full.id, "as_of": as_of, "venue": full.venue, "symbols": symbols}, "quant": {}}

    # A. the quant forecasts themselves, with and without predicted funding, at three views
    for cut in cutoffs:
        view = full if cut is None else S.Snapshot(snap_path, cutoff=cut)
        for sym in symbols:
            for qt in F.QTYPES:
                for use_pred in (True, False):
                    try:
                        res = F.quant_forecast(view, sym, qt, rm_offset=0.0125, use_predicted=use_pred)
                    except Exception as e:  # recorded, so an error that appears or disappears also counts
                        res = f"error:{type(e).__name__}:{e}"
                    out["quant"][f"{cut}|{sym}|{qt}|{use_pred}"] = res
        if cut is not None:
            view.close()

    # B. the role handlers: forecast, report and digest at the earlier cut-off, scored against the full snapshot
    view = S.Snapshot(snap_path, cutoff=as_of - 300 * H)
    ctx = types.SimpleNamespace(snap=view, llm=None, llm_pool=None, store=None, worker="w")
    deps, errors = {}, {}
    for sym in symbols:
        for qt in F.QTYPES:
            claim = types.SimpleNamespace(payload={"symbol": sym, "qtype": qt}, run_id="equiv", task_id="t", deps={})
            try:
                deps[f"forecast:{sym}:{qt}"] = {"status": "done", "result": FR.forecast(claim, ctx).result}
            except Exception as e:
                errors[f"{sym}:{qt}"] = f"{type(e).__name__}:{e}"
    report = FR.forecast_report(types.SimpleNamespace(run_id="equiv", deps=deps), ctx).result["report"]
    out["report"], out["report_digest"], out["forecast_errors"] = report, report["digest"], errors
    with tempfile.TemporaryDirectory() as d:
        board = Scoreboard(os.path.join(d, "report.db"))
        board.record_run(report)
        out["resolve_summary"] = board.resolve_all(full)
        out["board_after_report"] = board_dump(board)
        board.close()

        # C. a walk-forward over the whole snapshot: forecast, resolve, weigh, score
        board = Scoreboard(os.path.join(d, "wf.db"))
        start_day, step_h = (22, 24) if len(symbols) <= 3 else (30, 48)
        out["walkforward"] = W.run(snap_path, board, symbols, start_day=start_day, step_h=step_h, personas=[])
        out["board_after_walkforward"] = board_dump(board)
        board.close()
    view.close()
    full.close()
    with open(out_path, "w") as f:
        f.write(dumps(out))


if __name__ == "__main__":
    mode = sys.argv[2]
    if mode == "build-synth":
        build_synth(sys.argv[3])
    elif mode == "build-real":
        build_real(sys.argv[3], sys.argv[4])
    elif mode == "data-digest":
        print(data_digest(sys.argv[3]))
    elif mode == "run":
        run(sys.argv[3], sys.argv[4], sys.argv[5] if len(sys.argv) > 5 else None)
    else:
        raise SystemExit(f"unknown mode {mode}")
