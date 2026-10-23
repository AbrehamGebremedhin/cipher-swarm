# Method and source review (2026-10-17)

An audit of every model, formula, decision rule, data source and integration in `cipher_swarm`, against current documentation and research. Each item is marked **keep** (fine as is), **fixed** (changed in this pass, with a test) or **limit** (a known limitation, documented, not blocking a test).

Confidence tags: [Certain] = documented or tested, [Likely] = strong inference, [Guessing] = gap-filling.

## 1. Data sources

| Source | What we use | Finding | Status |
|---|---|---|---|
| Binance `GET /fapi/v1/fundingRate` | Funding history | [Certain] The interval is **per symbol** (`/fapi/v1/fundingInfo` lists `fundingIntervalHours` for adjusted symbols). The code assumed 8h everywhere, so carry on 4h or 1h symbols would have been mis-annualized. Max 1000 rows per call, so 60 days of a 1h symbol needs paging. | **fixed**: the interval is inferred per symbol from timestamps (median gap); exporter pages; tests cover 8h, 4h and 1h giving identical APR and break-even |
| Binance `GET /futures/data/openInterestHist` | OI vs volume check | [Certain] Only the latest ~1 month, max 500 rows, and periods with no trades are omitted (not backfilled). | keep (the join skips gaps); **limit**: start storing it daily if you want history |
| Binance `GET /fapi/v1/klines`, `premiumIndexKlines` | Candles, premium | [Certain] Max 1500 bars per call, which covers 60 days hourly in one call. | keep; **limit**: longer history (for ES) needs paging |
| Binance access from servers | All Binance calls | [Likely] Binance blocks some regions (notably the US), and many VPS data centers are in the US. | **limit**: `preflight` checks reachability; export from a non-blocked machine if needed |
| Hyperliquid `fundingHistory` | Cross-venue funding | [Certain] At most 500 rows per call, oldest first, paged by advancing `startTime`. Rates are decimal strings. | keep (paging matches the docs; floats are fine at this precision) |
| Open interest quality | `oi_check` | [Certain] Research found OI misreported on some exchanges; the \|ΔOI\| ≤ volume test comes from that paper. | keep |

## 2. Maths

| Formula | Finding | Status |
|---|---|---|
| Variance ratio (regime) | [Certain] The homoskedastic z assumes constant volatility. Crypto volatility clusters, and under a GARCH null our test showed the homoskedastic z rejecting "random walk" more often than the Lo–MacKinlay heteroskedasticity-robust z*. | **fixed**: `vr_z` is now the robust z*; tests check size under GARCH and agreement on iid data |
| Liquidation touch probability | [Certain] Crypto tail indices are roughly 1.5–3, so a normal model understates far-tail risk. At equal variance, though, a fat-tailed law puts *less* weight on moderate moves. | **fixed**: added a Student-t(3) version (`touch_prob_168h_fat`); the label uses the **max** of normal and fat, conservative in both regions. Still a heuristic (reflection applied to a t endpoint), not an exact first-passage law |
| Funding annualization, break-even, half-life | Depended on the 8h assumption. | **fixed**: per-symbol interval; break-even and half-life are now reported in **hours** (`breakeven_h`, `half_life_h`) |
| Yang–Zhang, GARCH(1,1), HAR | [Certain] GARCH(1,1) beat implied vol for BTC in one horse race; HAR-family is hard to beat in a 2026 comparison against foundation models. Yang–Zhang reads low with coarsely sampled highs/lows. | keep (the risk tool already takes the pessimistic estimator) |
| Expected Shortfall | [Certain] 59 days of history means ES99 is a single day. | **limit**: noisy; extend history when the exporter pages klines |
| Risk parity | The fixed-point iteration converges in tests (equal risk contributions to 1e-4). [Likely] Spinu's convex formulation is more robust for many assets. | keep for now |
| Covariance shrinkage | Fixed 30% toward the diagonal. [Likely] Ledoit–Wolf would pick the intensity from data. | **limit** |
| Quarter-Kelly | Standard way to absorb estimation error in μ. Capped at the sleeve budget, never scaled up. | keep |
| Stress scenarios | Fixed shocks; the liquidation model (margin lost, spot left unhedged) is tested by hand. | **limit**: no paths, no margin top-ups, no venue failure |

## 3. ML and forecasting

| Item | Finding | Status |
|---|---|---|
| Time-series foundation models | [Certain] Gains over a random walk are tiny (~10⁻³ skill) for returns; for volatility only a tiny model beat Log-HAR, narrowly. | not used; keep GARCH + HAR |
| LLM sentiment | [Certain] Lookahead bias inflates LLM forecasts on data the model may have seen. | not used; LLMs only report tool outputs, and every number is recomputed |

## 4. Decision logic

| Rule | Finding | Status |
|---|---|---|
| Verify-then-escalate | Model numbers never flow downstream; only the verifier's recomputed values do. | keep |
| Challenge and defense | [Certain] A 2026 study found more debate rounds among same-model agents mostly *recalibrate* rather than add evidence. Our design does not rely on persuasion: the challenger's change and every defender claim are recomputed by code, and citations must resolve on the ledger. | keep. **limit**: challenger and defender share one model, so the challenge choice may be predictable; a different model for the challenger would add diversity |
| Eligibility and allocation | One coin per sleeve, missing data means ineligible, caps never redistribute. Tested, including mutations. | keep |

## 5. Integrations

| Integration | Finding | Status |
|---|---|---|
| DeepSeek | [Certain] The official pricing page (checked today) lists model IDs `deepseek-flash` (V4.1-Flash) and `deepseek-v4-pro`, both with tool calls and thinking mode on by default. `deepseek-chat`, our old default, is not listed there. | **fixed**: default is `deepseek-flash`, overridable with `SWARM_DEEPSEEK_MODEL`; `preflight --llm deepseek` checks the model exists for your key. **untested live** |
| Hedera (hiero_sdk_python) | [Certain] Checked against the SDK source: `TopicCreateTransaction(memo, admin_key, submit_key)`, `receipt.topic_id`, `receipt.topic_sequence_number`, `Client(Network("testnet"))`. HCS messages max 1 KB. | **fixed**: explicit network, receipt status check, sequence number from the receipt with the mirror node for the consensus timestamp. **untested live** |

## Ready-for-test matrix

| Area | Offline (tests) | Live |
|---|---|---|
| Swarm runtime, store, fencing, crash recovery, replay | tested | n/a |
| All 9 research tools on synthetic data | tested | needs real data (stage 3) |
| Live exporter parsing and paging | tested with API-shaped fakes | **first run tomorrow** |
| Allocation and risk agents | tested | follows stage 3 |
| Ledger (local look-alike), proofs, tamper detection | tested | n/a |
| Hedera adapter | parsing tested with fakes; SDK calls construct | **first run tomorrow** |
| DeepSeek client | not run | **first run tomorrow** |

## Sources

- [Binance: Get Funding Rate History / fundingInfo](https://developers.binance.com/docs/zh-CN/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-History)
- [Binance: Open Interest Statistics and market data limits](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Open-Interest-Statistics)
- [Hyperliquid fundingHistory reference (GoldRush)](https://goldrush.dev/docs/api-reference/hyperliquid-info/funding-history.md)
- [Funding intervals vary per symbol (Sharpe AI docs)](https://www.sharpe.ai/docs/funding-rates)
- [Lo & MacKinlay: size and power of the variance ratio test](https://web.mit.edu/~alo/www/Papers/lo-mackinlay-89.html)
- [Cryptocurrency returns are heavy-tailed (tail index estimates)](https://nbviewer.jupyter.org/github/QBatista/Notebooks/blob/master/Cryptocurrency%20Returns%20Are%20Heavy-Tailed.ipynb)
- [More Debate, Same Evidence (2026)](https://arxiv.org/pdf/2608.00243)
- [DeepSeek API pricing and model IDs](https://api-docs.deepseek.com/quick_start/pricing)
- [Hedera: create a topic](https://docs.hedera.com/native/consensus/create-topic.md) and [submit a message](https://docs.hedera.com/native/consensus/submit-message.md)
- Earlier research behind the tools: [He et al., perpetual futures](https://arxiv.org/pdf/2212.06888v5), [OI vs volume](https://arxiv.org/html/2310.14973v2), [volatility horse race](https://arxiv.org/pdf/2010.07402), [TSFMs for realized vol](https://arxiv.org/html/2607.05291v1), [TSFMs for returns](https://arxiv.org/html/2606.27100), [lookahead bias in LLM forecasts](https://arxiv.org/html/2512.23847v1)

## Addendum: methods added in the experiment batches (2026-10-17)

| Mechanism | Method and reference | Where | Status |
|---|---|---|---|
| Label stability | Politis–Romano stationary bootstrap (1994); segment-preserving for contrast labels | `stability.py` | tested; synthetic only |
| Ranked defense | weight × (exp(−margin) + (1 − stability)) | `defense.rank_cells` | tested |
| Model pool / reputation | pass-rate⁴ selection with 15% exploration; Brier-based forecast weights | `llm.ModelPool`, `scoreboard` | tested with mocks only |
| Predicted funding | Binance `premiumIndex.lastFundingRate`, Hyperliquid `predictedFundings` (HlPerp) | `live.py`, `forecasting.fund_hi` | parsers tested on fakes; live untested |
| Taker flow | Binance `/futures/data/takerlongshortRatio` (1h, ~30 days) | `live.py`, `tools.flow_stats` | parsers tested on fakes; live untested |
| Change points | Adams & MacKay, "Bayesian Online Changepoint Detection" (2007), Normal–Gamma, zero mean | `quant.bocpd_var` | tested |
| Early warning | critical slowing down (rising variance and lag-1 autocorrelation, Kendall τ; Scheffer et al. 2009) | `tools.flow_stats` | context only: weak evidence for crypto |
| Meta-labeling | López de Prado, *Advances in Financial Machine Learning* (2018), ch. 3 | `metalabel.py` | inactive until 50 resolved forecasts per question |
| Prompt evolution | Agrawal et al., "GEPA: Reflective Prompt Evolution Can Outperform Reinforcement Learning" (2025) | `evolve.py` | mechanics tested with a cue-programmed mock |
| Sceptic | Bailey & López de Prado, "The Deflated Sharpe Ratio" (2014); Bailey, Borwein, López de Prado & Zhu, "The Probability of Backtest Overfitting" (2017) | `sceptic.py` | tested; formulas checked by simulation |
| Agent conversations | Hashgraph Online HCS-10 OpenConvAI draft ([spec](https://hol.org/docs/standards/hcs-10/)) | `hcs10.py` | shapes follow the spec page; not checked against another HCS-10 client |

Found and fixed while doing this: the stress-test sum depended on the order of the weights (a JSON round trip
reorders them), which the eval reported as one leaked risk cell on an honest run. Fixed with `math.fsum` in
sorted order and pinned by a test case found by search.

## Addendum: integrity gaps (2026-10-23)

A second review found five gaps; each now has a regression test in `tests/test_integrity.py`.

| # | Gap | Status |
|---|---|---|
| 1 | `Scoreboard.record_run` compared the committed digest with the report's own `digest` field, never with its content | **fixed**: the digest is recomputed from the report (minus `digest`) and a mismatch or missing digest is refused, ledger or not |
| 2 | Live and cutoff views disagreed on predicted funding (stamped at the export moment, after the floored `as_of`) | **fixed**: one availability rule (`ts + KNOWN_AFTER <= as_of`) for every view; export-time observations are stamped at `as_of`, real time in meta `predicted_observed_at`. **limit**: those estimates can include a few minutes of premium samples past `as_of` |
| 3 | Live snapshot id hashed row counts, not content | **fixed**: id = hash of provenance plus every data table's rows; existing snapshots keep their stored ids |
| 4 | A sparse window (2 of 168 candles) resolved a forecast | **fixed**: a label needs a complete window with the right endpoints; otherwise retry (last rows missing, within 72h of the horizon) or censored (stored as unresolvable) |
| 5 | `liq_touch_7d` is a candle-high touch against a level fixed at t0, not a liquidation | **limit**: kept as a barrier-touch target, now named so in its docstring and question text. [Likely] Hyperliquid liquidates on mark price, account equity and margin mode (not checked against Hyperliquid's documentation here) |

### Open: margin-breach target

**TODO (margin-breach)**: a separate margin-breach question type that resolves on the mark-price path,
funding-adjusted equity and the venue's maintenance-margin schedule, scored on its own scoreboard rows and
never merged with `liq_touch_7d`. Not built. It needs mark-price history, which the snapshot does not hold
yet (the Swarm 2.0 collector would be the place to start archiving it). See `forecasting.liq_touch_7d`.

### Forward-test restart and frozen files (2026-10-24)

`Scoreboard.record_run` did not recompute the forecast digest from 2026-10-22 until this fix merged
(gap 1). The daily Hyperliquid forward test therefore restarts on the merge date. Scores recorded before it
are a separate pre-fix window and must not be pooled with the restarted test. The merge commit and date are
in the git history of `main`.

Frozen until the restarted 14-day test ends (changes go on a branch and merge afterwards):
`cipher_swarm/forecasting.py`, `cipher_swarm/scoreboard.py`, `cipher_swarm/snapshot.py`.
