# cipher_swarm

An **advisory research swarm** for Cipher v2. Workers research market conditions in parallel. A deterministic verifier recomputes every claim. The output is a schema-locked, digest-signed *brief* that the risk kernel may read, validate and ignore. The swarm holds no credentials and has no way to express an order.

This is a learning project: the point is the coordination substrate and verifiable tools, not alpha. Stdlib-only Python 3.11+, no dependencies.

## Quick start

```bash
python -m cipher_swarm snapshot --out snap.db                       # synthetic data
python -m cipher_swarm snapshot --out snap.db --source live         # Binance + Hyperliquid public APIs (untested, see below)
python -m cipher_swarm run --db swarm.db --snapshot snap.db --workers 4 --out brief.json --alloc-out allocation.json
python -m cipher_swarm gate --brief brief.json                      # what the risk kernel runs before trusting a brief
python -m cipher_swarm replay --db swarm.db --run-id <id> --snapshot snap.db
python -m cipher_swarm kill --db swarm.db --run-id <id>             # kill switch
python -m cipher_swarm eval --workers 1,4 --profiles clean,faulty
python -W ignore -m unittest discover -s tests                      # 127 tests, ~75s
```

## How it works

```
plan -> [ research a1 -> verify a1 -> research a2 -> verify a2 ] x (symbol, topic) -> synth -> brief
```

After `synth`, the same swarm runs the allocation track (switch it off with `--no-allocate`):

```
synth -> allocate:<method> -> [ riskres a1 -> riskver a1 -> riskres a2 -> riskver a2 ] x (method, risk topic) -> alloc_report
```

Stage 2 only does real work if stage 1 was refuted or lost; otherwise both stage-2 tasks finish without doing anything. `synth` runs once every verify task has finished, succeeded or not, and builds a brief from verified cells only. Missing cells are listed and the brief is marked `degraded`.

| Component | File | What it teaches |
|---|---|---|
| Task store: leases, heartbeats, **fencing tokens**, attempts counted at claim time, atomic complete+spawn, skip cascade, per-run budget, event log | `store.py` | Why a stalled worker must never overwrite its replacement, and why poison tasks must dead-letter |
| Guards: per-task budget, loop detector, kill switch, lease-loss cancel | `guards.py`, `llm.GuardedLLM` | Runaway-cost control belongs outside the prompt |
| Read-only snapshot + allowlisted deterministic tools | `snapshot.py`, `tools.py` | Least privilege enforced in code; every claim cites a `source_id` |
| Quant library | `quant.py` | The maths behind the tools, each formula tested against a known answer |
| Verifier: recomputes every number and label | `roles.verify_findings` | Model output is a claim, never a fact. Only recomputed values reach the brief |
| Brief gate (the Cipher v2 contract) | `brief.py` | Strict schema, trading-universe-only symbols, value ranges, freshness, digest, deny-list for order and credential keys |
| Deterministic replay from the trace | `replay.py` | Debugging and auditing agent runs without network or model |
| Supervisor with real SIGKILL chaos | `supervisor.py` | Crash recovery is only believable if processes actually die |
| Live exporter | `live.py` | Turning public APIs into a frozen, auditable snapshot |
| Allocation and risk agents | `allocation.py`, `alloc_roles.py` | Sizing as research: deterministic proposals, verified risk claims, a separate research-only output |

## Research topics (tools)

Nine topics. Each tool is a pure function of the snapshot, so the verifier can recompute it exactly.

| Topic | Sleeve | What it answers | Method | Labels |
|---|---|---|---|---|
| `funding` | A | Is funding high and consistent? | 7-day mean, share positive | candidate / neutral / avoid |
| `carry` | A | Is the carry worth it after costs, and how long does it last? | `net APR = funding APR − round-trip cost amortized over hold`; `break-even = cost ÷ funding per period`; AR(1) half-life `−ln2 ÷ ln b`; mean premium | harvest / marginal / skip |
| `xvenue` | A | Is Hyperliquid paying more or less than Binance? | Both annualized from their own intervals (1h vs 8h) | hl_richer / binance_richer / aligned |
| `liq` | A risk | Chance the short leg hits its liquidation price | `P ≈ 2·(1 − Φ(ln(1+d) ÷ σ√T))`, σ = the larger of Yang–Zhang and close-to-close | safe / caution / unsafe |
| `oi_check` | both | Can this exchange's open interest be trusted? | \|ΔOI\| must not exceed traded volume in the same hour | clean / suspect / unreliable |
| `trend` | B | Is there a move? | 7-day return z-score | trend_up / trend_down / range |
| `vol` | B | Is volatility expanding? | 24h ÷ 7d realized | expanding / contracting / stable |
| `volfc` | B | Where is volatility heading in the next 24h? | GARCH(1,1) (variance targeting, grid MLE) and intraday HAR, vs close-to-close realized; Yang–Zhang reported alongside | rising / falling / flat |
| `regime` | B | Trending, mean-reverting or a random walk? | Lo–MacKinlay variance ratio (q=24) z-stat, R/S Hurst | trending / mean_reverting / random_walk |

All thresholds, the cost model (30 bps round trip, 14-day hold) and the short-leg settings (3x, 0.5% maintenance) are **placeholders** in `rules.py`. Set them from your real fee tier and leverage policy.

Design choices worth knowing:
- The risk tool (`liq`) takes the more pessimistic of two volatility estimators. Yang–Zhang reads low when highs and lows are coarsely sampled (about 10% low at 60 samples per bar in simulation).
- `volfc` compares close-based forecasts with close-based realized volatility, so the label isn't driven by estimator differences.
- A tool that has no data, such as a coin not listed on Hyperliquid, fails without retrying. The cell is reported missing, not wrong.

## Allocation and risk research (research only)

Separate agents and tools in the same swarm and task store. Their output is a **separate file** (`allocation.json`, `authority: "research_only"`) that the risk kernel's gate rejects by schema. It exists to be compared against the kernel's own sizing in paper trading, not to be executed.

| Agent | LLM? | Does |
|---|---|---|
| `allocate:<method>` | no | Builds a sizing proposal from **verified brief cells only**, plus the snapshot |
| `riskres:<method>:<topic>` | yes | Risk analyst. It can only call one method-scoped risk tool and report findings |
| `riskver` | no | Recomputes every risk claim; only recomputed numbers survive |
| `alloc_report` | no | Report with the proposals, verified risk cells, a pass/fail against limits, and a ranking |

**Eligibility** (missing cells mean the coin isn't eligible):
- **Carry (Sleeve A):** carry `harvest`/`marginal` with net APR > 0, liquidation risk not `unsafe`, and open interest not `unreliable`.
- **Trend (Sleeve B):** trend up or down, regime not `mean_reverting`, and open interest not `unreliable`.
- A coin can sit in only one sleeve, so there are no opposing positions (one of Cipher-1's failures).

**Methods:**
- `equal`: baseline.
- `inv_vol`: weights inversely proportional to each position's P&L volatility.
- `risk_parity`: equal risk contribution over a covariance matrix shrunk 30% toward its diagonal.
- `kelly_carry`: ¼ × mean ÷ variance for carry. Kelly needs an expected return, and the trend sleeve has no verified one, so that sleeve falls back to inverse volatility.

Every method respects the 70/30 sleeve budgets and a 15% per-coin cap. Capped excess stays in cash and is never redistributed, and weights round down. So caps and rounding can only reduce deployment.

**Risk topics:**
- `es`: portfolio volatility and historical Expected Shortfall at 95% and 99% from 59 days of P&L.
- `stress`: crash −30%, squeeze +40%, squeeze-then-reversal, and a 7-day funding flip.
- `conc`: deployed share, maximum weight, effective number of positions, and the largest correlated cluster.

The position model is stylized and documented in `allocation.py`. A carry leg is hedged until its isolated short perp is liquidated. After that, the perp's margin is gone and the spot leg is unhedged.

**First finding (synthetic data, but it comes from leverage, not the data):** with the placeholder 3x short perp, a +40% squeeze liquidates every carry leg. If the price then reverts, the lost margin costs 12–16% of capital, breaching the 10% stress limit under **every** method. At 2x or 1.5x nothing is liquidated and the worst scenario loss is under 1%. Leverage on the short leg matters far more than the choice of sizing method.

## Eval (24 symbols x 9 topics = 216 cells, plus 4 methods x 3 risk topics; 919 tasks; mock model at 0.1 s latency)

| config | wall s | dead | retries | SIGKILLs | coverage | wrong results | caught | missed | leaked |
|---|---|---|---|---|---|---|---|---|---|
| clean, 1 worker | 51.7 | 12 | 0 | 0 | 210/216 | 0 | 0 | 0 | 0 |
| clean, 4 workers | 13.4 | 12 | 0 | 0 | 210/216 | 0 | 0 | 0 | 0 |
| faulty, 1 worker | 76.2 | 14 | 58 | 26 | 207/216 | 33 | 33 | 0 | 0 |
| faulty, 4 workers | 20.8 | 13 | 45 | 10 | 206/216 | 37 | 37 | 0 | 0 |

- "Wrong results" covers market and risk agents together (1 risk claim per faulty run). "Leaked" counts brief cells plus allocation weights and risk cells that differ from an independent recomputation.
- The 6 cells missing in clean runs are the tier-4 coins' `xvenue` cells (not listed on Hyperliquid in the synthetic data). The 12 dead tasks are those cells' research attempts, which fail once without retries, as designed.
- Faulty runs inject 15% hallucination, 10% malformed output, 5% tool loops per attempt, plus SIGKILLs of random workers about every 3 s.
- Speedup with 4 workers: 3.9x clean, 3.7x under faults.

## What these numbers do and do not show

- The model is a **mock**, so this measures the runtime (parallelism, crash recovery, claim verification), not research quality.
- The verifier recomputes with the same tool code. It catches wrong numbers, labels, evidence and symbols, but **not** a bug inside a tool. That's why `tests/test_quant.py` checks each formula against a known parameter, closed form or simulation. Mutation checks were run: breaking the reflection factor, half-life formula, OI bound, conservative sigma or Yang–Zhang weight each fails a test.
- Research summary behind these tools (see the chat that produced this): funding-only views miss that most perp-arbitrage profit comes from the price gap closing. Pretrained forecasting models and LLM sentiment showed little or no out-of-sample edge in the studies found. Open interest is misreported on some exchanges.

## Live data (`--source live`)

The parse and join layer is tested against API-shaped fixtures (`tests/test_live.py`). The network path has **never run**: the build sandbox blocks outbound requests. Expect small fixes on first run. Notes:
- Binance `openInterestHist` only serves about the last 30 days. Start polling and storing it now if you want history.
- Some Hyperliquid coin names differ from Binance symbols; map them in `live.HL_COIN_OVERRIDES`.
- Only trading-universe symbols are exported. Training-only symbols never enter a snapshot.

## Not done

- `DeepSeekLLM` is written but never run (no network in the build sandbox).
- The universe and thresholds are placeholders.
- SQLite means a single host. For several hosts, swap `store.py` for Postgres (`SELECT ... FOR UPDATE SKIP LOCKED`).
- No sceptic role yet (walk-forward, Deflated Sharpe Ratio, Probability of Backtest Overfitting), and no event flags from announcements or token unlocks (these need a quote-checking verifier).
- No paper-trading harness yet to compare allocation proposals against the kernel's own sizing over time. That's the step that would show whether any of this is worth more than the kernel's defaults.
- Stress scenarios are a fixed set of shocks; there is no path simulation, no margin top-ups and no cross-venue failure modelling.
- No UI. The `events` table is the feed for one: every claim, retry, tool call, LLM call, kill and completion is a timestamped row with worker and task id.
