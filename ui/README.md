# Swarm Ledger UI

A mission-control view of cipher_swarm. **Live** attaches to a swarm while it runs. **History** replays any finished run through the same views and adds a cross-run forecast calibration panel. It only reads. Every database is opened `mode=ro` with `query_only`, so watching a run cannot change it, and the UI cannot start or kill runs.

```bash
python ui/setup.py --serve        # check tools, install, test, build, serve http://127.0.0.1:8765
```

`setup.py` needs Python 3.11+ and Node 18+. It never reads `.env`. If `runs/` has no runs yet, it seeds a mock run and a synthetic forecast history, so a fresh clone has something to show.

## Watching a run live

Start a run as usual and open http://127.0.0.1:8765. Live attaches to the newest running swarm within a few seconds.

```bash
python ui/serve.py --root runs/                      # terminal 1: the read-only server
python -m cipher_swarm run --db runs/x/swarm.db ...  # terminal 2: any run under the root
```

With no keys, `python ui/setup.py --demo-live` starts a slowed mock swarm to watch (same task graph, about two minutes). Its mock researcher sometimes misreports, so you also see verifiers refute and a second researcher take over.

A run shows as **live** while events keep arriving. It shows as **stalled** when it is unfinished and nothing has been written for two minutes, which usually means the supervisor stopped. Scrubbing back during a live run pauses there; **LIVE** (or `L`) returns to the head.

## The Swarm stage (3D)

The first tab draws the run as a scene. Tasks wait as cubes in a pool on the floor, and workers stand on stations around it. The hash chain rises as a helix behind them, under the ledger beacon. Every step plays out as it happened:

- a claimed task flies to its worker
- the model thinks (token count rising)
- a tool call orbits with its arguments
- the computed value pops out
- the verifier sets the researcher's number against its own recompute: a match, or a refutation with the reason and a red arc to the second researcher
- every event drops a block onto the chain
- an anchor folds its range into a Merkle tree and flies the root to the beacon, showing the HCS sequence and consensus time

Challenge, defense and judging arc between stations, and forecast members pool into p_final. A narration panel says each step in words (also to screen readers). Click any cube, station or block for details; a task waiting at a worker's station opens too. On a touch screen a tap that moves less than 8px selects (more is an orbit drag), and a fingertip reaches about 22px around it.

**Tasks** (in the stage's toolbar) lists the tasks at the playhead: running, waiting to retry and recently finished, with a search by symbol or topic. Every row opens the same details as the cube. At the end of a finished run, when nothing is waiting or running, a hint points there.

- **Story** (default) gives every step a readable slot, so time is compressed and a 24-coin run takes about ten minutes at 4×. **Real time** keeps true timing and bundles bursts ("+7"). The toggle sits beside the speed control and applies to every view.
- **Live** in story mode runs a little behind the swarm and speeds up to catch up. A "behind by N events" badge shows the lag, and **skip** jumps to now.
- The calculations shown are the ones cipher_swarm records: the researcher's metric and label, the verifier's recompute or refuted reasons, forecast members and p_final, and verdicts. Raw tool output is not recorded, so it can't be shown.
- three.js loads only when this view opens. The scene lowers its resolution on slow GPUs, `prefers-reduced-motion` turns off flights and auto-orbit, and without WebGL the view says so and points to the 2D views.

## The views

| View | What it shows |
|---|---|
| Task DAG | Every task on a fixed grid: stage columns in the swarm's own order, one row per symbol. Shape carries the state (pending □, running ■ in the worker's color, done ●, retry ▲, dead ✕, skipped —). Hover traces a task's ancestors and descendants. **Stages** is the same as a table. |
| Workers | One lane per worker. Each attempt is a bar from claim to completion, retry, lease expiry or death, with ticks for model and tool calls. |
| Ledger | Events as hash-linked blocks, grouped under their Merkle anchors. **Verify chain** recomputes every SHA-256 hash, link and anchored root in the browser, using the same encoding as `store.event_hash` and `ledger.merkle_root`. **Tamper** edits one event in memory to show what the check catches. A re-hashed edit in the unanchored tail is not caught, which is why runs are anchored. |
| Forecasts | p_final for every symbol and question. Picking one shows each member's pull on the weighted log-odds pool and recomputes p_final. |
| Final report | The brief, allocation proposals and defense verdicts. Each digest is recomputed and checked against the one the final anchor committed. |

Click any task, worker, lane bar, feed row or block for details: the result, every model response and tool call, attempts and fences, and the ledger events. cipher_swarm records model responses but not prompts, so prompts are not shown.

Keys: `space` play/pause, `1`–`5` views, `L` live, `Esc` close, arrows on the scrubber.

## On a phone

At 700px and narrower the run view is laid out for a phone. The five views sit in a bottom tab bar, the header shrinks to the run id, its state and a progress bar, and details open as bottom sheets: you can drag them down, close them, or scroll them. Forecasts is a table that scrolls sideways with the symbol column pinned. Swarm opens as a 2D summary: the narration, what each worker is doing, the tasks at the playhead (with search) and the latest ledger blocks, each row opening its details. **Open 3D** loads three.js only when you ask, and the browser remembers whether you last chose 2D or 3D. In 3D on a small screen, labels that would overlap are hidden, most important first. Wider screens look the same as before.

To open the UI from a phone, serve it on your network (`python ui/serve.py --host 0.0.0.0`) and browse to `http://<your-ip>:8765`. Browsers only provide WebCrypto on https or localhost, so on plain http over the network the chain check uses a built-in JavaScript SHA-256 that produces the same hashes. The header shows `Verifying n/N` while it runs and `Verified N/N` when it finishes. If the check cannot run at all, the header says `Not verified` and gives the reason.

## Your real runs

```bash
python ui/serve.py --root runs/ --scores runs/hist/scores.db
```

The server finds every SQLite file under `--root` that has the swarm schema. One database can hold several runs. Scoreboards are found by their tables. The Calibration panel uses `--scores`, or the scoreboard with the most resolved forecasts. Anchors on Hedera link to the mirror node (`SWARM_UI_HEDERA_NETWORK`, default `testnet`).

## Static export (no server)

```bash
python ui/serve.py export --root runs/ --out ui/public/data && (cd ui && npm run build)
```

`ui/dist` then works from any static host, with History replay only. It is the same app: it falls back to `data/` when no server answers.

Rebuilding `ui/dist` in place while a page is open replaces the hashed asset names that page still refers to. `serve.py` answers those with 404 (not with `index.html`), and the Swarm stage then offers a reload instead of failing with a MIME-type error.

## Development

```bash
python ui/setup.py --dev                              # API server + Vite with hot reload
python -I -m unittest discover -s ui/test             # server tests (stdlib)
cd ui && npm test                                     # engine tests, incl. hash parity with cipher_swarm
node ui/scripts/e2e.mjs --live                        # browser checks + screenshots (needs ui/serve.py running)
                                                      # includes phone checks at 360/390/430px; 390px shots go to ui/screenshots/
```

`ui/test/make_fixture.py` rebuilds the engine's test fixture with the real `Store`, so the TypeScript hashing is tested against Python's own output. No code under `cipher_swarm/` is used except through its public functions.
