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

With no keys, `python ui/setup.py --demo-live` starts a slowed mock swarm (same task graph, about two minutes) to watch.

A run shows as **live** while events keep arriving. It shows as **stalled** when it is unfinished and nothing has been written for two minutes, which usually means the supervisor stopped. Scrubbing back during a live run pauses there; **LIVE** (or `L`) returns to the head.

## The views

| View | What it shows |
|---|---|
| Task DAG | Every task on a fixed grid: stage columns in the swarm's own order, one row per symbol. Shape carries the state (pending □, running ■ in the worker's color, done ●, retry ▲, dead ✕, skipped —). Hover traces a task's ancestors and descendants. **Stages** is the same as a table. |
| Workers | One lane per worker. Each attempt is a bar from claim to completion, retry, lease expiry or death, with ticks for model and tool calls. |
| Ledger | Events as hash-linked blocks, grouped under their Merkle anchors. **Verify chain** recomputes every SHA-256 hash, link and anchored root in the browser, using the same encoding as `store.event_hash` and `ledger.merkle_root`. **Tamper** edits one event in memory to show what the check catches. A re-hashed edit in the unanchored tail is not caught, which is why runs are anchored. |
| Forecasts | p_final for every symbol and question. Picking one shows each member's pull on the weighted log-odds pool and recomputes p_final. |
| Final report | The brief, allocation proposals and defense verdicts. Each digest is recomputed and checked against the one the final anchor committed. |

Click any task, worker, lane bar, feed row or block for details: the result, every model response and tool call, attempts and fences, and the ledger events. cipher_swarm records model responses but not prompts, so prompts are not shown.

Keys: `space` play/pause, `1`–`4` views, `L` live, `Esc` close, arrows on the scrubber.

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

## Development

```bash
python ui/setup.py --dev                              # API server + Vite with hot reload
python -I -m unittest discover -s ui/test             # server tests (stdlib)
cd ui && npm test                                     # engine tests, incl. hash parity with cipher_swarm
node ui/scripts/e2e.mjs --live                        # browser checks + screenshots (needs ui/serve.py running)
```

`ui/test/make_fixture.py` rebuilds the engine's test fixture with the real `Store`, so the TypeScript hashing is tested against Python's own output. No code under `cipher_swarm/` is used except through its public functions.
