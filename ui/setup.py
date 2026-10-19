"""One-command setup for the Swarm Ledger UI. Stdlib only, so it runs the same on Linux, macOS, WSL and Windows.

    python ui/setup.py                 check tools, install, seed demo data if runs/ is empty, test, build
    python ui/setup.py --serve         ... then serve the built app (http://127.0.0.1:8765)
    python ui/setup.py --dev           ... then run the API server and the Vite dev server (hot reload)
    python ui/setup.py --demo-live     start a slowed mock swarm in the background to watch in Live (no keys)

It never reads .env or any key: the UI only reads the swarm's SQLite files, read-only. Safe to re-run.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

UI = Path(__file__).resolve().parent
REPO = UI.parent
PY = sys.executable


def say(msg: str):
    print(f"\033[1m==>\033[0m {msg}" if sys.stdout.isatty() else f"==> {msg}", flush=True)


def fail(msg: str, fix: str) -> None:
    print(f"\nerror: {msg}\n  fix: {fix}", file=sys.stderr)
    sys.exit(1)


def run(cmd: list, cwd: Path = REPO, env: dict | None = None, quiet: bool = False) -> None:
    say(" ".join(str(c) for c in cmd))
    r = subprocess.run(cmd, cwd=cwd, env={**os.environ, **(env or {})},
                       stdout=subprocess.DEVNULL if quiet else None)
    if r.returncode:
        fail(f"command failed ({r.returncode}): {' '.join(str(c) for c in cmd)}", "see the output above")


def npm() -> str:
    exe = shutil.which("npm") or shutil.which("npm.cmd")
    if not exe:
        fail("npm not found", "install Node.js 18 or newer from https://nodejs.org (npm comes with it)")
    return exe


def check_tools() -> None:
    if sys.version_info < (3, 11):
        fail(f"Python {sys.version.split()[0]} is too old", "use Python 3.11 or newer (the swarm itself needs it)")
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        fail("node not found", "install Node.js 18 or newer from https://nodejs.org")
    v = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v")
    if int(v.split(".")[0] or 0) < 18:
        fail(f"Node {v} is too old", "install Node.js 18 or newer")
    npm()
    say(f"python {sys.version.split()[0]}, node {v}")


def install(force: bool = False) -> None:
    nm, lock = UI / "node_modules", UI / "package-lock.json"
    if not force and nm.exists() and lock.exists() and nm.stat().st_mtime >= lock.stat().st_mtime:
        say("node_modules is up to date (skipping npm install)")
        return
    run([npm(), "ci" if lock.exists() else "install", "--no-audit", "--no-fund"], cwd=UI)
    nm.touch()


def has_runs(root: Path) -> bool:
    sys.path.insert(0, str(UI))
    import serve  # noqa: E402
    cat = serve.Catalog(root)
    cat.scan(force=True)
    found = bool(cat.swarm)
    cat.close()
    return found


def seed_demo(root: Path) -> None:
    """A fast mock run (about 6 s) and a synthetic walk-forward scoreboard, so a fresh clone has something to show."""
    demo, hist = root / "ui-demo", root / "ui-demo-hist"
    demo.mkdir(parents=True, exist_ok=True)
    hist.mkdir(parents=True, exist_ok=True)
    # hallucinate_p: the mock researcher sometimes misreports, so verifiers refute and stage 2 re-researches
    mock = {"SWARM_MOCK": json.dumps({"latency_s": 0, "hallucinate_p": 0.15}), "SWARM_LLM": "mock"}
    if not (demo / "swarm.db").exists():
        say("no runs found: seeding a mock demo run (synthetic data, mock model, local ledger)")
        run([PY, "-m", "cipher_swarm", "snapshot", "--out", str(demo / "snap.db")], quiet=True)
        run([PY, "-m", "cipher_swarm", "run", "--db", str(demo / "swarm.db"), "--snapshot", str(demo / "snap.db"),
             "--workers", "4", "--run-id", "demo1", "--llm", "mock", "--out", str(demo / "brief.json"),
             "--alloc-out", str(demo / "alloc.json"), "--defense-out", str(demo / "defense.json")], env=mock, quiet=True)
    if not (hist / "scores.db").exists():
        say("building a synthetic forecast history for the calibration panel (about a minute)")
        run([PY, "-m", "cipher_swarm", "snapshot", "--out", str(hist / "long.db"), "--hours", "4320"], quiet=True)
        run([PY, "-m", "cipher_swarm", "walkforward", "--snapshot", str(hist / "long.db"), "--scores", str(hist / "scores.db")],
            quiet=True)


def demo_live(root: Path, latency: float) -> Path:
    """Start a slowed mock swarm in the background: same task graph as a real run, one model call per `latency` s."""
    rid = f"live-{time.strftime('%H%M%S')}"
    d = root / "ui-live" / rid
    d.mkdir(parents=True, exist_ok=True)
    snap = root / "ui-demo" / "snap.db"
    if not snap.exists():
        snap.parent.mkdir(parents=True, exist_ok=True)
        run([PY, "-m", "cipher_swarm", "snapshot", "--out", str(snap)], quiet=True)
    log = open(d / "run.log", "w")
    kw = {"start_new_session": True} if os.name != "nt" else {"creationflags": 0x00000200}  # detach (new process group on Windows)
    subprocess.Popen([PY, "-m", "cipher_swarm", "run", "--db", str(d / "swarm.db"), "--snapshot", str(snap),
                      "--workers", "4", "--run-id", rid, "--llm", "mock", "--out", str(d / "brief.json")],
                     cwd=REPO, env={**os.environ, "SWARM_MOCK": json.dumps({"latency_s": latency, "hallucinate_p": 0.15}), "SWARM_LLM": "mock"},
                     stdout=log, stderr=subprocess.STDOUT, **kw)
    say(f"live demo run {rid} started in {d} (log: run.log); it appears in Live within a few seconds")
    return d


def shown(p: Path) -> str:
    """A path as the user would type it: relative inside the repo, absolute outside."""
    try:
        return str(p.relative_to(REPO))
    except ValueError:
        return str(p)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ui/setup.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=str(REPO / "runs"), help="directory with your runs (default: runs/)")
    ap.add_argument("--scores", default=None, help="scoreboard for the calibration panel (default: the largest found)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--skip-install", action="store_true")
    ap.add_argument("--skip-tests", action="store_true")
    ap.add_argument("--no-seed", action="store_true", help="do not create demo runs when the root has none")
    ap.add_argument("--serve", action="store_true", help="serve the built app afterwards")
    ap.add_argument("--dev", action="store_true", help="run the API server and the Vite dev server afterwards")
    ap.add_argument("--demo-live", action="store_true", help="start a slowed mock run in the background to watch")
    ap.add_argument("--demo-latency", type=float, default=0.8, help="seconds per mock model call for --demo-live")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    root.mkdir(parents=True, exist_ok=True)

    if a.demo_live and not (a.serve or a.dev):
        demo_live(root, a.demo_latency)
        print(f"\nWatch it: python ui/serve.py --root {shown(root)}   then open http://127.0.0.1:{a.port}/#/live")
        return 0

    check_tools()
    if not a.skip_install:
        install()
    if not a.no_seed and not has_runs(root):
        seed_demo(root)
    if not a.skip_tests:
        run([PY, "-I", "-m", "unittest", "discover", "-s", str(UI / "test")])
        run([npm(), "test", "--silent"], cwd=UI)
    run([npm(), "run", "build", "--silent"], cwd=UI)
    if a.demo_live:
        demo_live(root, a.demo_latency)

    server = [PY, str(UI / "serve.py"), "--root", str(root), "--port", str(a.port)] + (["--scores", a.scores] if a.scores else [])
    if a.dev:
        say("starting the API server and the Vite dev server (Ctrl+C stops both)")
        api = subprocess.Popen(server, cwd=REPO)
        try:
            subprocess.run([npm(), "run", "dev", "--", "--host", "127.0.0.1"], cwd=UI,
                           env={**os.environ, "SWARM_UI_API": f"http://127.0.0.1:{a.port}"})
        except KeyboardInterrupt:
            pass
        finally:
            api.terminate()
        return 0
    if a.serve:
        say(f"serving http://127.0.0.1:{a.port} (Ctrl+C to stop)")
        try:
            subprocess.run(server, cwd=REPO)
        except KeyboardInterrupt:
            pass
        return 0
    print(f"""
Ready. Next:
  python ui/serve.py --root {shown(root)}          then open http://127.0.0.1:{a.port}
  python ui/setup.py --demo-live                 start a mock swarm to watch in Live (no keys)
  python ui/setup.py --dev                       hot-reload development
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
