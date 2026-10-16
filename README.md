# cipher_swarm

An **advisory research swarm** for Cipher v2. Workers research market conditions in parallel; a deterministic verifier checks every claim; the output is a signed, schema-locked *brief* that the risk kernel may read, validate and ignore. The swarm holds no credentials and can express no orders.

Built as a learning project: the point is the coordination substrate, not the market research. Stdlib-only Python 3.11+, no dependencies.

## Quick start

```bash
python -m cipher_swarm snapshot --out snap.db                 # synthetic data; replace with a real exporter
python -m cipher_swarm run --db swarm.db --snapshot snap.db --workers 4 --out brief.json
python -m cipher_swarm gate --brief brief.json                # what the risk kernel runs before trusting it
python -m cipher_swarm replay --db swarm.db --run-id <id> --snapshot snap.db
python -m cipher_swarm kill --db swarm.db --run-id <id>       # kill switch
python -m cipher_swarm eval --workers 1,4 --profiles clean,faulty
python -W ignore -m unittest discover -s tests                # 66 tests, ~17s
```

## How it works

```
plan -> [ research a1 -> verify a1 -> research a2 -> verify a2 ] x (symbol, topic) -> synth -> brief
```

Stage 2 only does real work if stage 1 was refuted or lost; otherwise both stage-2 tasks no-op. `synth` runs once every verify task is terminal and builds a (possibly degraded) brief from verified cells only.

| Component | File | What it teaches |
|---|---|---|
| Task store: leases, heartbeats, **fencing tokens**, attempts counted at claim time, atomic complete+spawn, skip cascade, per-run budget, event log | `store.py` | Why a stalled worker must never overwrite its replacement; why poison tasks must dead-letter |
| Guards: per-task budget, loop detector, kill switch, lease-loss cancel | `guards.py`, `llm.GuardedLLM` | Runaway-cost control belongs outside the prompt |
| Read-only snapshot + allowlisted deterministic tools | `snapshot.py`, `tools.py` | Least privilege enforced in code; every claim cites a `source_id` |
| Verifier: recomputes every number and label from the snapshot | `roles.verify_findings` | Model output is a claim, never a fact. Only recomputed values reach the brief |
| Brief gate (the Cipher v2 contract) | `brief.py` | Strict schema, trading-universe-only symbols, freshness, digest, deny-list for order/credential keys |
| Deterministic replay from the trace | `replay.py` | Debugging and auditing agent runs without network or model |
| Supervisor with real SIGKILL chaos | `supervisor.py` | Crash recovery is only believable if processes actually die |

Cipher-1 failure modes mapped: *training/trading symbol mismatch* is refused at plan time, in the tools, in the verifier and in the brief gate.

## Eval (24 symbols x 3 topics, 290 tasks, mock model with 0.1 s latency)

| config | wall s | done | dead | retries | SIGKILLs | coverage | wrong results | caught | missed |
|---|---|---|---|---|---|---|---|---|---|
| clean, 1 worker | 15.0 | 290 | 0 | 0 | 0 | 72/72 | 0 | 0 | 0 |
| clean, 4 workers | 3.9 | 290 | 0 | 0 | 0 | 72/72 | 0 | 0 | 0 |
| faulty, 1 worker | 24.3 | 288 | 1 | 26 | 10 | 71/72 | 13 | 13 | 0 |
| faulty, 4 workers | 9.0 | 288 | 1 | 17 | 5 | 71/72 | 12 | 12 | 0 |

Faulty = 15% hallucination, 10% malformed output, 5% tool loops per attempt, plus SIGKILLs of random workers about every 3 s. No duplicate completions and no wrong value leaked into any brief in any run. Speedup: 3.8x clean, 2.7x faulty (4 workers on a 2-core box).

## What these numbers do and do not show

- The model is a **mock**. This measures the runtime (parallelism, crash recovery, claim verification), not research quality. It cannot answer whether N agents beat one agent on real work.
- The verifier recomputes with the same tool code the agents use. It catches wrong numbers, wrong labels, invented evidence and wrong symbols. It does **not** catch a logic bug inside a tool.
- For these deterministic topics the swarm is an auditable layer around a script; the LLM adds no numbers. Its value would come from unstructured sources (news, on-chain, announcements), which need a different verifier (for example, quote-exists-in-source checks). That is the open problem.

## Not done / placeholders

- `DeepSeekLLM` is written but **never run** (no network in the build sandbox).
- Universe (24 + 4 symbols), thresholds in `rules.py`, and the snapshot are **synthetic placeholders**. Replace with Cipher v2's real tiers and a real exporter filling `meta`, `candles`, `funding`.
- SQLite = single host. For multi-host, swap `store.py` for Postgres (`SELECT ... FOR UPDATE SKIP LOCKED` replaces `BEGIN IMMEDIATE`).
- No UI yet. The `events` table is already the feed for one: every claim, heartbeat-loss, retry, tool call, LLM call, kill and completion is a row with a timestamp, worker and task id.
