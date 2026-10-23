# cipher_swarm

An **advisory research swarm** for Cipher v2. Workers research market conditions in parallel. A deterministic verifier recomputes every claim. The output is a schema-locked, digest-signed *brief* that the risk kernel may read, validate and ignore. The swarm holds no credentials and has no way to express an order.

This is a learning project: the point is the coordination substrate and verifiable tools, not alpha. Stdlib-only Python 3.11+, no dependencies (`hiero_sdk_python` only for Hedera).

**Status: ready for test.** See [TESTING.md](TESTING.md) for the staged first live run and [docs/REVIEW.md](docs/REVIEW.md) for the method and source audit.

## Quick start

```bash
python -m cipher_swarm snapshot --out snap.db                       # synthetic data
python -m cipher_swarm snapshot --out snap.db --source live         # Binance + Hyperliquid public APIs
python -m cipher_swarm snapshot --out hl.db --source hyperliquid    # Hyperliquid only; no Binance access or keys
python -m cipher_swarm preflight --source hyperliquid               # Binance check is SKIP
python -m cipher_swarm run --db swarm.db --snapshot snap.db --workers 4 --out brief.json \
    --alloc-out allocation.json --defense-out defense.json            # local ledger by default
python -m cipher_swarm run ... --ledger hedera:testnet               # needs HEDERA_OPERATOR_ID / HEDERA_OPERATOR_KEY
python -m cipher_swarm verify-ledger --db swarm.db --run-id <id> --ledger local:ledger.db
python -m cipher_swarm prove --db swarm.db --run-id <id> --event 42 --ledger local:ledger.db
python -m cipher_swarm gate --brief brief.json                      # what the risk kernel runs before trusting a brief
python -m cipher_swarm replay --db swarm.db --run-id <id> --snapshot snap.db
python -m cipher_swarm kill --db swarm.db --run-id <id>             # kill switch
python -m cipher_swarm eval --workers 1,4 --profiles clean,faulty
python -W ignore -m unittest discover -s tests                      # 295 tests, about 6 min on Linux or WSL
python -m cipher_swarm preflight [--llm deepseek] [--ledger hedera:testnet]   # check keys, network, model names
python -m cipher_swarm snapshot --source live --as-of 2026-05-08 --hours 4488 --out hist.db   # historical window (no OI, taker flow or predicted funding)
python -m cipher_swarm calibration --scores scores.db   # forecaster vs the causal base rate, paired block bootstrap, buckets
./daily.sh                                              # daily forward test: live snapshot, resolve, forecast, calibration (you install the cron entry)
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
| Ledger anchoring | `ledger.py`, `store.py` | Hash-chained event log, Merkle anchors on Hedera, proofs for single steps, full-run audits |
| Challenge and defense | `defense.py` | Agents defend results by citing anchored steps; a code judge decides |

## Research topics (tools)

Eleven topics. Each tool is a pure function of the snapshot, so the verifier can recompute it exactly. The last two (`changepoint`, `flow`) are context: they are researched and verified, but no allocation rule reads them.

| Topic | Sleeve | What it answers | Method | Labels |
|---|---|---|---|---|
| `funding` | A | Is funding high and consistent? | 7-day mean, share positive | candidate / neutral / avoid |
| `carry` | A | Is the carry worth it after costs, and how long does it last? | `net APR = funding APR − round-trip cost amortized over hold`; break-even hours; AR(1) half-life `−ln2 ÷ ln b` in hours; mean premium. The funding interval is inferred per symbol (Binance uses 8h, 4h or 1h) | harvest / marginal / skip |
| `xvenue` | A | Is Hyperliquid paying more or less than Binance? | Both annualized from their own intervals (1h vs 8h) | hl_richer / binance_richer / aligned |
| `liq` | A risk | Chance the short leg hits its liquidation price | `P ≈ 2·(1 − Φ(ln(1+d) ÷ σ√T))` plus a Student-t(3) version for fat tails; the label uses the larger; σ = the larger of Yang–Zhang and close-to-close | safe / caution / unsafe |
| `oi_check` | both | Can this exchange's open interest be trusted? | \|ΔOI\| must not exceed traded volume in the same hour | clean / suspect / unreliable |
| `trend` | B | Is there a move? | 7-day return z-score | trend_up / trend_down / range |
| `vol` | B | Is volatility expanding? | 24h ÷ 7d realized | expanding / contracting / stable |
| `volfc` | B | Where is volatility heading in the next 24h? | GARCH(1,1) (variance targeting, grid MLE) and intraday HAR, vs close-to-close realized; Yang–Zhang reported alongside | rising / falling / flat |
| `regime` | B | Trending, mean-reverting or a random walk? | Lo–MacKinlay variance ratio (q=24) with the heteroskedasticity-robust z*, R/S Hurst | trending / mean_reverting / random_walk |
| `changepoint` | context | Has volatility changed recently? | Bayesian online change-point detection (Adams–MacKay) on 14 days of hourly returns, zero-mean Normal with unknown precision, hazard 1/250h | fresh_break / recent_break / stable |
| `flow` | context | Is taker order flow showing early-warning signs? | Imbalance `(buy − sell) ÷ (buy + sell)`; Kendall τ of rolling 48h variance and lag-1 autocorrelation over 14 days ("critical slowing down") | warning / elevated / calm |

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

## Experiments (research only)

The improvements from the research round are built as experiments. Batch 1 closes the feedback loop.

**Scored forecasts (pre-registered).** Each run also makes probability forecasts per coin:

| Question | Horizon | Baseline (code) |
|---|---|---|
| `fund_hi`: does funding stay above the carry's cost break-even? | 72h | AR(1) on the coin's own funding, at its own interval |
| `up_7d`: is the close higher in 7 days? | 168h | weekly sign persistence, shrunk toward a coin flip |
| `vol_up_24h`: is next-day volatility above last week's? | 24h | HAR forecast against the coin's own recent forecast errors |
| `liq_touch_7d`: does price reach the 3x short's liquidation level? | 168h | worse of the normal and fat-tailed touch probability |

An AI forecaster is consulted only when the baseline is uncertain (`--route uncertain`, the default). Members are combined in log-odds, weighted by their scored track record. The forecast report's digest goes into the final ledger anchor, and the scoreboard refuses any report that doesn't match it.

```bash
python -m cipher_swarm run ... --cutoff hours-ago:168 --forecasts-out fc.json   # research as of 7 days ago
python -m cipher_swarm resolve --scores scores.db --snapshot snap.db             # score what has come due
python -m cipher_swarm scores --scores scores.db                                 # track records and calibration
python -m cipher_swarm walkforward --snapshot long.db --scores wf.db             # many past cut-offs, fast
```

**Point-in-time snapshots.** `Snapshot(path, cutoff=t)` only returns rows that were knowable at `t`. A test deletes everything after the cut-off from a copy and checks every forecast is identical, and it catches even one hour of lookahead.

**Calibrated ranges.** `vol24` is an 80% range for next-day volatility: split-conformal on the coin's own recent HAR errors, plus a Robbins–Monro offset (TCP-RM) the scoreboard learns from past coverage.

**October 2025 stress scenarios.** Added to `stress`:
- `adl_loss_pct`: the hedge is auto-deleveraged mid-crash, so the spot leg rides the rest unhedged;
- `collateral_loss_pct`: one venue marks the margin stablecoin down, by 10% by default (use 0.35 for yield-bearing synthetic stables);
- `exit_cost_pct`: unwinding through a collapsed order book.

**Monte Carlo stress (`mc` risk topic).** Filtered historical simulation: GARCH(1,1) per coin, with whole rows of standardized residuals resampled so coins move together, fat tails included. Liquidation is checked on each path's peak. It reports 7-day VaR/ES at 99% and the liquidation probability, and is deterministic for the verifier.

**Longer history.** The exporter pages klines and premium data, and worst-day risk uses up to 179 days when the snapshot has them.

Walk-forward on 150 synthetic days, 12 coins, 1,344 forecasts:

| Question | Brier (ensemble) | Always guessing the base rate (in-sample, so flattering to it) |
|---|---|---|
| `fund_hi` | 0.080 | 0.247 |
| `up_7d` | 0.232 | 0.223 |
| `vol_up_24h` | 0.252 | 0.247 |

80% volatility ranges covered 78.3% of outcomes. The synthetic generator has persistent funding and near-random-walk prices, so these results only show the scoring works; they say nothing about real markets.

### Batch 2: spending effort where labels are shaky

**Label stability (`--stability`).** One `stability:SYM` agent per coin rebuilds the last 30 days 40 times with a stationary bootstrap (random blocks, average 24h). Each rebuilt hour keeps its own gap, body and wicks, so the candles stay valid. Funding and premium are resampled the same way. A label's stability is the share of rebuilds that give the same label.

Labels that compare a recent stretch with an older one would be wiped out by mixing the two. For those (trend over the last week; last-day vs last-week volatility), each stretch is resampled only from its own hours. That makes stability the bootstrap of the statistic itself.

On synthetic data, labels close to a threshold scored about 0.45–0.65 and labels far from one scored 0.95–1.0. `rules.STABILITY["min_for_allocation"]` (0 by default, so report only) can make fragile labels exclude a coin from allocation.

**Ranked defense.** The defense round no longer challenges every funded cell in a fixed order. Each candidate cell gets a priority: `weight × (exp(−margin) + (1 − stability))`. Here `margin` is the distance to the nearest label threshold, in units set per topic in `rules.LABEL_MARGIN`. The top `rules.DEFENSE["budget"]` cells (12) are challenged. The full ranking goes into the defense report as `selection`.

**Model pool (`--models`).** For example: `--models "deepseek,ollama:qwen3:8b,mock:sharp?b=0&n=0.05"`.
- Forecast tasks ask every model.
- A challenger is always a different model from the one that did the research it attacks.
- Every other task picks one model with odds proportional to its verifier pass rate to the 4th power, with 15% uniform exploration.
- Picks are seeded by task and attempt, so a pool run replays exactly.

**Reputation.**
- `reputation --scores scores.db` shows, per model, the pass rate, defense success, forecast Brier score and both weights.
- `--publish local:ledger.db` (or `hedera:testnet`) commits the table's digest and a compact summary to the ledger.
- The command runs as the operator, outside the swarm, so no worker gains write access.

```bash
python -m cipher_swarm run ... --stability --models "mock:a,mock:b?h=0.3" --defense-out d.json
python -m cipher_swarm reputation --scores scores.db --publish local:ledger.db
```

Caveat: until a model has a few dozen scored claims, its weights stay close to the prior. With little history, the pool mostly explores.

### Batch 3: new signals and a model of the baseline's own mistakes

**Predicted funding.** Snapshots gain a `predicted_funding` table: each venue's running estimate of the next settlement.
- Live exports record Binance `premiumIndex.lastFundingRate` and the `HlPerp` entry of Hyperliquid `predictedFundings`, at the export moment only, since neither venue keeps a history of its predictions.
- Synthetic snapshots simulate a prediction that converges to the settled rate as the interval elapses.
- `fund_hi` treats the first settlement in its window as mostly known. Its uncertainty is the AR innovation scaled by the share of the interval still to go.
- On 150 synthetic days, Brier improved from 0.0728 to 0.0724. Only 1 of the 9 settlements in a 72h window is affected, so the gain is small, as expected. The effect would be larger for a next-settlement question.

**Taker flow.** A `taker` table (Binance `takerlongshortRatio`, 1h, about the last 500 hours) feeds the `flow` topic. Timestamps are stored as bar open times. If Binance stamps the period end instead, the data becomes visible an hour late (conservative), never early.

**Change points.** The `changepoint` topic runs BOCPD on hourly returns. On synthetic data:
- It flags 5 of the 6 coins that had a volatility burst in the last 24h, with a most likely break 24h ago, which is correct.
- It flags none of the 18 coins without a burst.

**Early warning.** The `flow` topic marks all 6 burst coins elevated or warning (the generator ramps flow persistence and variance before the burst) and 1 of 18 other coins. This only shows the mechanics. For real crypto markets, whether rising variance or autocorrelation in order flow warns of crashes is weakly supported, so the label is context only.

**Meta-labeling (`--meta`).** A logistic regression learns when the quant baseline's side (yes or no) tends to be right.
- Inputs: the baseline's confidence `|logit p|` plus the forecast's numeric context.
- Training data: forecasts resolved before the cut-off, with one model per question type.
- Its answer joins the ensemble as the member `meta` and is scored like every other member.
- It stays off until a question type has 50 resolved forecasts. The walk-forward retrains it at every cut-off, so there is no lookahead.

Walk-forward, 150 synthetic days, 12 coins, 2,016 forecasts, AI forecasters off:

| | `fund_hi` | `up_7d` | `vol_up_24h` | `liq_touch_7d` | all |
|---|---|---|---|---|---|
| baseline | 0.0728 | 0.2224 | 0.2543 | 0.0047 | 0.1385 |
| + predicted funding | 0.0724 | 0.2224 | 0.2543 | 0.0047 | 0.1384 |
| + meta-labeling | 0.0714 | 0.2198 | 0.2506 | 0.0043 | 0.1365 |

The gains are small and come from synthetic data. They show that the pieces work without lookahead, not that they help in real markets.

```bash
python -m cipher_swarm walkforward --snapshot long.db --scores wf.db --meta              # with meta-labeling
python -m cipher_swarm walkforward --snapshot long.db --scores wf0.db --no-predicted     # without predicted funding
python -m cipher_swarm run ... --scores scores.db --meta                                 # live: train, then use
```

**Measured more carefully:** 24 coins with cut-offs every 13 hours, so the cut-offs fall at every point in the funding interval (3,864 forecasts). Predicted funding improves `fund_hi` from 0.0756 to 0.0716. The walk-forward table above uses fixed 48h steps, which always land at the same point in the interval and understate the gain.

### Batch 4: a sceptic, prompt evolution, agent conversations, the lab

**Sceptic (`--sceptic`).** Is the carry rule "hold the top N coins by trailing net funding" better than you'd get from trying many settings?
- It backtests 36 settings: lookback 72/168/336h, threshold 0/4/8/12% APR, N 3/6/10.
- The backtest is point in time: each day's choice uses only funding that had settled when the day began. A test changes every rate after a date and checks that no earlier choice moves.
- It reports the Deflated Sharpe Ratio (Bailey & López de Prado) for the default and the best setting, and the Probability of Backtest Overfitting by CSCV (8 blocks, 70 splits).
- The report's digest goes into the final ledger anchor.
- On 150 synthetic days: PBO 0 (the ranking holds out of sample) but the default's DSR is 0.36, labelled doubtful. The default ranks below what the best of 36 random tries would be expected to reach.
- The synthetic carry is close to riskless (annualized Sharpe ratios of 30–60), so only the mechanics are meaningful here, not the numbers.

**Prompt evolution (`evolve`, `run --prompt-file`).** This is a small version of GEPA (reflective prompt evolution):
- A reflector model reads the research agent's refutation reasons and proposes one new instruction.
- The child prompt runs on the same minibatch with the same random draws, and is kept only if it does strictly better.
- Parents are drawn from the Pareto front of validation cells.
- The winner is reported on held-out test cells that played no part in selection.
- The evolved instructions travel in the task payload, so a replay sees them.

With the mock this only rediscovers the 5 rigor cues the mock was programmed to respond to: held-out pass rate went from 0.51 to 0.72, with 6 instructions accepted and 5 rejected (the reflector's distractors). A control test checks the result isn't luck: a mock that ignores instructions gets no instruction accepted. Testing whether instructions help a real model needs `evolve --model deepseek --reflector deepseek` (a few hundred calls).

**HCS-10 conversations (`--hcs10`, `verify-hcs10`).** After the final anchor, the anchor worker publishes the defense round in the message shapes of Hashgraph Online's draft HCS-10 standard:
- **Agents and topics:** a registry topic, and per agent an inbound and an outbound topic.
- **Operations:** a challenger→defender `connection_request` and `connection_created`, then the challenge, the defense and the verdict as `message` operations. Each carries the standard topic and transaction memos.
- **What each message points to:** the hash of the full task result and the ledger anchor that commits it. Task completion events now include that same hash (`result_h`), so a message links to an anchored event.
- **`verify-hcs10`:** reads every message back and checks shape, hash and anchor. A test forges one verdict in the store and the check catches it.
- **Where it departs from the standard, on purpose:**
  - One operator account hosts every agent (agents hold no keys).
  - Topics have a submit key.
  - Content over 1 KB is referenced by hash and anchor instead of being stored as an HCS-1 file.
- The reference SDKs are TypeScript. This writes the same JSON from Python and has not been checked against another HCS-10 client.

**Lab (`lab --out DIR`).** This runs every experiment on synthetic data (≈3 minutes) and writes `results.md`. The 150-day, 12-coin run:

| Mechanism | Result |
|---|---|
| predicted funding (`fund_hi`, fixed 48h steps) | Brier 0.0728 → 0.0724 |
| meta-labeling (all questions) | Brier 0.1384 → 0.1365 |
| track-record weights for AI forecasters | Brier 0.1398 (equal) → 0.1394 (weighted); no forecasters at all: 0.1385 |
| conformal vol24 range (80% nominal) | 80.2% covered |
| label stability | 0.83 near a threshold vs 0.92 far from one |
| prompt evolution (mock) | held-out pass rate 0.51 → 0.72 |
| sceptic (carry rule) | doubtful: default DSR 0.36, best 0.996, PBO 0.0 |
| swarm with everything on | ledger OK; 12 cells defended; 10 HCS-10 conversations, 0 problems |

[Certain] The simulated AI forecasters made things worse than the quant baseline alone. They are the baseline plus bias and noise, so they carry no new information. Reputation weighting reduced the damage but did not remove it. An extra forecaster only helps if it knows something the baseline doesn't. That is the bar a real model has to clear in the scoreboard before its weight should rise.

## First real-data check of the forecasts (Jan–Apr 2026)

**Nothing in this repo proves value on real markets.** This is the one check that has been run on real data, and it did not flatter the forecaster.

The Jan–Apr Binance result is not comparable with the Hyperliquid-only forward test: prices, funding and available topics differ by venue. Applying Hyperliquid results to Binance or Cipher v2 is an untested assumption.

**What was run.** A walk-forward over real Binance and Hyperliquid history: 24 coins, a forecast every 72 hours from 1 January to about 1 May 2026 (41 cut-offs), each scored against what actually happened next. No model was called. The snapshot was built with `snapshot --source live --as-of 2026-05-08 --hours 4488`. That mode leaves out open interest, taker flow and predicted funding, because those endpoints only serve "now" and filling a spring window with October values would be lookahead. So this tested the version of the system with the least information.

**What it found**, comparing the ensemble with a base-rate forecaster that only uses outcomes already known at each cut-off (`python -m cipher_swarm calibration --scores scores.db`):

| Question | Ensemble vs causal base rate (Brier difference, negative = better) | 95% interval | In plain words |
|---|---|---|---|
| `fund_hi` | +0.0088 | +0.005 to +0.013 | worse than always predicting the base rate |
| `liq_touch_7d` | +0.0024 | about +0.0003 to +0.0059, depending on block length | worse, narrowly |
| `up_7d` | −0.0073 | −0.05 to +0.03 | cannot tell |
| `vol_up_24h` | +0.0145 | −0.02 to +0.04 | cannot tell |

- **`fund_hi` was overconfident.** The 85 forecasts at about 27% had no hits at all. The regime matters: BTC paid about 1.6% APR in this window, against the carry rule's 7.8% APR hurdle. A likely reason, not tested, is that funding spikes reverted quickly. This says the model did not work in this window, not that funding never persists.
- **Why a causal base rate.** Comparing with the whole-sample base rate (the `climatology_brier` column) uses the outcomes being scored, which no real forecaster has, so it flatters the benchmark. The interval comes from a block bootstrap over cut-offs, because forecasts at one cut-off share a market and 7-day questions overlap.
- **Rare events cannot be tested yet.** The test had 9 `fund_hi` positives and 7 `liq_touch_7d` positives. With that few, skill is untestable; only calibration can be checked. Expect roughly 7 `fund_hi` positives per month at one cut-off a day, and fewer independent ones, since consecutive days of one funding episode count separately. Rare-event questions need months of forward data.
- **The carry rule's backtest ("doubtful" in the sceptic) looks like a cost story, not a bug.** The funding leg of the carry P&L reconciles to the raw funding rows (checked on BTCUSDT and on TIAUSDT, which settles every 4h). The 7.8% hurdle (30 bps round trip over 14 days) sat far above what funding paid: with a threshold of 4% or more no coin was ever chosen, and at 0% the rotation in and out is the likely loser. That second part was read from the code, not decomposed.
- **One window, one regime.** None of this says the forecaster is useless in other regimes. It says this window gives no reason to trust it.

**What changed because of it.** The ensemble now has a `base_rate` member for every question type: `(positives + 1) / (n + 2)` over the outcomes whose horizon had ended by the forecast's time (0.5 when there are none), scored like any other member. Aggregation weights are now per agent and per question type, since a Brier score on a rare-event question is not comparable with one on a coin-flip question. On synthetic data, where funding persistence is built in, this costs a little: walk-forward Brier 0.1429 → 0.1439 (`fund_hi` 0.0721 → 0.0736, `up_7d` 0.2222 → 0.2297, `vol_up_24h` 0.2530 → 0.2454, `liq_touch_7d` 0.0244 → 0.0268). On the quick lab's 90-day, 6-coin walk-forward the early-history cost is larger for rare events: `liq_touch_7d` goes from 0.001 to 0.006, because the member says 0.5 until it has seen outcomes and starts with the same weight as the quant forecast. The synthetic tables earlier in this README were produced before the member existed and were not regenerated. No claim is made about real data; the forward test below is what will show it.

**Forward test, which is out-of-sample by construction:**

```bash
./daily.sh                                  # live snapshot, resolve what is due, record today's forecasts, write a calibration report
SWARM_DAILY_SOURCE=hyperliquid ./daily.sh   # Hyperliquid-only forward test, including on Binance-blocked hosts
SWARM_DAILY_LLM=deepseek ./daily.sh         # real research model instead of the free mock (about 450k tokens a day)
python -m cipher_swarm calibration --scores runs/daily/scores.db     # causal benchmark, bootstrap interval, calibration buckets
```

`daily.sh` writes to `runs/daily/`. With its default `live` source it stops on a Binance 403/451; `SWARM_DAILY_SOURCE=hyperliquid` selects the Hyperliquid snapshot and skips the Binance preflight check. It finds `uv` even under cron's minimal PATH and gives a same-day rerun its own run id. `SWARM_DAILY_SOURCE=synthetic` runs it with no network (testing only). Use separate `SWARM_DAILY_DIR` directories and scoreboards for each venue. To schedule Hyperliquid yourself (create `runs/daily/` first):

```cron
5 0 * * *  cd <repo> && SWARM_DAILY_SOURCE=hyperliquid ./daily.sh >> runs/daily/cron.log 2>&1
```

The scoreboard stores the venue on its first write and refuses forecasts or signals from a different venue. Legacy scoreboards without a venue accept the first venue they see; their older rows still have unknown provenance. Start a fresh scoreboard when that uncertainty matters.

## Ledger (Hedera) and the defense round

**What goes on chain.** Every event the swarm records (task claimed, tool call, model call and response, completion, failure, retry) is hash-chained per run in the local store: `h = sha256(prev_h || event)`. The dedicated anchor worker posts small messages to a Hedera Consensus Service topic:
- `anchor:research` runs after the brief and allocation. It posts the Merkle root over every new step and the chain head.
- `anchor:final` runs after the defense round. It posts the root over the rest, plus the digests of `brief.json`, `allocation.json` and `defense.json`.

That's two messages per run, each under the 1 KB HCS limit. The full data stays in the files, because the brief alone is about 60 KB.

**What it proves, and what it doesn't.** It proves that a step existed no later than its anchor's consensus time, and that nothing recorded before an anchor has been changed since. It does not prove a step is correct; the verifier and the judge do that. One practical use is a credible track record: research that is timestamped before the market moved can't be rewritten after the fact.

**Checks:**
- `verify-ledger` recomputes the whole chain, every anchor's root, and compares each with the message on the ledger.
- `prove --event N` gives a Merkle path from one step to its on-chain anchor.
- Tests cover an edited event, an attacker who edits an event *and* recomputes the entire local chain (caught by the anchor), and a tampered local anchor record.

**Key custody.** Only the anchor worker gets write access. The supervisor strips `HEDERA_OPERATOR_KEY` from every other worker. Everyone else, including the judge, only reads. Hedera topics are created with a submit key, so only your operator can post.

**Defense round** (agents defend the research the money depends on):

| Step | Who | Does |
|---|---|---|
| `defense_plan` | code | Picks the cells that any allocation proposal's eligibility relied on (max 16) |
| `challenge` | LLM | Picks one parameter change from an allowlist (`rules.PERTURBATIONS`, e.g. trend over 3 or 14 days instead of 7) and says why. Off-list challenges are rejected |
| `defend` | LLM | Calls `cite_steps` (its own anchored steps, with Hedera topic and sequence) and `sensitivity`, then defends or concedes with citations |
| `judge` | code | Every citation must be a step of the task that produced the cell, anchored in exactly the cited ledger message, and provable to it. Must cite the tool call and the completion. Every sensitivity claim and the challenge are recomputed |

Verdicts:
- **upheld:** the result survives the challenge and the citations hold up.
- **conceded:** the defender gave in although the result would have survived.
- **fragile:** the label flips under the challenge. `overclaim` is true if the defender still argued it holds.
- **unproven:** citations are missing, fake, or the defender made a false sensitivity claim.

Nothing in the defense changes a number in the brief. It tells you how much to trust it. Under the allowed parameter changes, about 12% of labels flip on the synthetic data, so "fragile" is a real outcome, not a formality.

**Status:** the local ledger (a SQLite file that mimics HCS) is fully tested. `HederaLedger` (`hiero_sdk_python` for writes, mirror node REST for reads) is **written but has not run against testnet**, because the build sandbox has no network. Its mirror-node parsing is tested with fakes. Replay compares the brief and allocation only. The defense isn't replayed, because its citations point at the original run's ledger; it is verified with `verify-ledger` instead.

To try it on testnet:
1. Create a testnet account at portal.hedera.com.
2. `uv sync`
3. `export HEDERA_OPERATOR_ID=0.0.x HEDERA_OPERATOR_KEY=<DER ECDSA key>`
4. Run with `--ledger hedera:testnet`. Optionally set `SWARM_LEDGER_TOPIC=0.0.y` to reuse a topic.

## Eval (24 symbols x 11 topics = 264 cells, plus 4 methods x risk topics; about 1,100 tasks; mock model at 0.1 s latency)

| config | wall s | dead | retries | SIGKILLs | coverage | wrong results | caught | missed | leaked |
|---|---|---|---|---|---|---|---|---|---|
| clean, 1 worker | 70.3 | 12 | 0 | 0 | 258/264 | 0 | 0 | 0 | 0 |
| clean, 4 workers | 20.1 | 12 | 0 | 0 | 258/264 | 0 | 0 | 0 | 0 |
| faulty, 1 worker | 105.6 | 14 | 74 | 36 | 254/264 | 41 | 41 | 0 | 0 |
| faulty, 4 workers | 29.9 | 13 | 51 | 13 | 254/264 | 38 | 38 | 0 | 0 |

- "Wrong results" covers market and risk agents together (1 risk claim per faulty run). "Leaked" counts brief cells plus allocation weights and risk cells that differ from an independent recomputation.
- The 6 cells missing in clean runs are the tier-4 coins' `xvenue` cells (not listed on Hyperliquid in the synthetic data). The 12 dead tasks are those cells' research attempts, which fail once without retries, as designed.
- Faulty runs inject 15% hallucination, 10% malformed output, 5% tool loops per attempt, plus SIGKILLs of random workers about every 3 s.
- Speedup with 4 workers: 3.5x clean, 3.5x under faults.
- An earlier rerun showed 1 leaked risk cell on a clean run: the stress sum depended on the order the weights arrived in, and the 6th decimal flipped. Stress terms are now summed with `math.fsum` in sorted order, and a test pins the failing case.

## What these numbers do and do not show

- The model is a **mock**, so this measures the runtime (parallelism, crash recovery, claim verification), not research quality.
- The verifier recomputes with the same tool code. It catches wrong numbers, labels, evidence and symbols, but **not** a bug inside a tool. That's why `tests/test_quant.py` checks each formula against a known parameter, closed form or simulation. Mutation checks were run: breaking the reflection factor, half-life formula, OI bound, conservative sigma or Yang–Zhang weight each fails a test.
- Research summary behind these tools (see the chat that produced this): funding-only views miss that most perp-arbitrage profit comes from the price gap closing. Pretrained forecasting models and LLM sentiment showed little or no out-of-sample edge in the studies found. Open interest is misreported on some exchanges.

## Live data (`--source live` or `--source hyperliquid`)

The parse and join layer is tested against API-shaped fixtures (`tests/test_live.py`). `live` uses Binance prices and funding plus Hyperliquid comparison funding. `hyperliquid` uses only public Hyperliquid data, preserves Binance-style IDs such as `BTCUSDT`, and records `source="hyperliquid"`, `venue="Hyperliquid"` in snapshot metadata; forecasts and signals identify their venue. Notes:
- Hyperliquid supplies hourly candles and funding; `fundingHistory.premium` is the basis proxy, and current predicted funding comes from `predictedFundings` (`HlPerp`).
- Hyperliquid has no exported OI history or taker flow. `oi_check` and `flow` report explained **no data**, not failures; `xvenue` is also unavailable without Binance comparison data. Coverage counts available cells separately, and `daily.sh` can succeed with these unavailable topics.
- `--as-of` sets `endTime` on every paged history request and excludes rows at or after the cutoff. Historical snapshots omit current predicted funding. Hyperliquid retains roughly 5,000 recent hourly candles; paging cannot reconstruct older missing candles.
- These results describe Hyperliquid prices and funding. Transfer to Binance/Cipher v2 is an assumption, and the Jan–Apr Binance result is not comparable.
- Binance `openInterestHist` only serves about the last 30 days. Start polling and storing it now if you want history.
- Some Hyperliquid coin names differ from Binance symbols; map them in `live.HL_COIN_OVERRIDES`.
- Only trading-universe symbols are exported. Training-only symbols never enter a snapshot.

`python tools/venue_gap.py` compares the last 30 days of funding on both venues, prints annualised means, daily-mean correlation and absolute APR differences, and writes `runs/venue_gap.json`. Run it manually on a host that can reach both APIs; it is not a CI check.

## UI

`ui/` is a mission-control view of the swarm. Its **Swarm** stage animates the run in 3D: workers claim tasks, models think, tools run, verifiers recompute or refute, blocks land on the hash chain, and anchors fold into Merkle trees that post to the ledger. **Live** attaches to a running swarm and shows this, plus its task graph, worker lanes, hash chain and forecasts, as events arrive. **History** replays any finished run through the same views and adds a cross-run forecast calibration panel. The server opens every database read-only. The browser recomputes each event hash and Merkle root itself, and checks each report's digest against the final anchor.

```bash
python ui/setup.py --serve      # install, test, build, serve http://127.0.0.1:8765 (Python 3.11+, Node 18+)
python ui/setup.py --demo-live  # a slowed mock swarm to watch, no keys
```

See [ui/README.md](ui/README.md).

## Not done

- `DeepSeekLLM` is written but never run (no network in the build sandbox). Default model `deepseek-flash` (override with `SWARM_DEEPSEEK_MODEL`); `preflight --llm deepseek` checks it exists for your key.
- The universe and thresholds are placeholders.
- SQLite means a single host. For several hosts, swap `store.py` for Postgres (`SELECT ... FOR UPDATE SKIP LOCKED`).
- The sceptic covers only the carry selection rule. There are no event flags from announcements or token unlocks (these need a quote-checking verifier).
- No paper-trading harness yet to compare allocation proposals against the kernel's own sizing over time. That's the step that would show whether any of this is worth more than the kernel's defaults.
- Stress is a fixed set of shocks plus a Monte Carlo (filtered historical simulation) topic; there are no margin top-ups and no cross-venue failure modelling.
- The UI (`ui/`) only watches: it cannot start or kill runs, and since prompts are not recorded it shows model responses only.
- The eval harness runs without the ledger; the defense round is covered by `tests/test_e2e_defense.py`.
