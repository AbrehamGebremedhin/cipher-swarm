# Test results: TESTING.md run

Run on 2026-10-19 (UTC date used by the tools: 2026-10-18) from `main` at `9a3f4dd`, Windows 11 with uv; stage 0 in WSL (Ubuntu, Python 3). All output was written under `runs/testing/` (git-ignored), so earlier results in `runs/live` and `runs/hist` were not touched.

| Stage | What | Result |
|---|---|---|
| 0 | Offline suite | **PASS**: 237 tests, OK, 398 s (WSL) |
| 1 | Preflight | **PASS** |
| 2 | Offline full run, local ledger | **PASS** (one doc number is stale, see notes) |
| 3 | Live market data, mock model | **PASS** |
| 4 | DeepSeek, small slice | **PASS** |
| 5 | Hedera testnet | **PASS** |
| 6 | Full run (all coins, DeepSeek, Hedera) | **PASS** |
| 7 | Experiments | **PASS**: lab, sceptic, DeepSeek evolve, HCS-10 run and verify |
| 8 | Forward test and calibration | **PASS** |

## Stage 0: offline suite
`python3 -W ignore -m unittest discover -s tests` in WSL: `Ran 237 tests in 398.322s`, `OK`. The suite cannot pass natively on Windows (the chaos tests need `SIGKILL`).

## Stage 1: preflight
PASS python 3.13.7, disk, Binance futures (470 symbols on a non-8h funding interval, handled), Hyperliquid (234 perps).

## Stage 2: offline run with local ledger
- Coverage **258/264**, `ledger: OK`, anchors=2, 4860/4861 events anchored.
- `gate` on `brief.json`: **ACCEPT**. `gate` on `alloc.json`: **REJECT** (top-level keys mismatch), as designed.
- `verify-ledger`: `"ok": true`, 4861 events, no problems.
- Defense: 10 upheld, 2 fragile. Allocation ranking: kelly_carry, equal, inv_vol, risk_parity (research only).

## Stage 3: live data
- Snapshot of 24 symbols. Per symbol: candles 1440, premium 1440, open interest 500, taker flow 500, Hyperliquid funding 1442. Binance funding rows 180 (8h interval) up to 361 (4h interval).
- Mock-model run: coverage **264/264**, `ledger: OK`, 1264 tasks done, 5.7 s. Defense: 11 upheld, 1 fragile.
- The brief carries no `funding.interval_h` field; the interval shows up only as the row counts above, so the "look at funding.interval_h" instruction can't be followed literally.

## Stage 4: DeepSeek (BTCUSDT, ETHUSDT; funding, carry, liq)
- Preflight: key works, `deepseek-flash` available.
- 6 of 6 cells verified, none missing, none refuted. 18 model calls, 13,488 tokens, 28 s (about a cent or less).
- Labels: carry `skip` x2, funding `neutral` x2, liq `safe` x2.

## Stage 5: Hedera testnet
- Preflight: SDK installed, operator 0.0.10774586 has 999.0 HBAR on testnet.
- Run `hd1` (4 symbols, mock model): coverage 44/44, `ledger: OK`, 1138/1139 events anchored.
- `verify-ledger --ledger hedera:testnet`: `"ok": true`, no problems. Defense: 8 upheld.

## Stage 6: full run (all 24 coins, DeepSeek, Hedera testnet)
- Run `full1`: coverage **264/264**, all 264 cells verified, none missing. `ledger: OK`, 4876/4877 events anchored; `verify-ledger --ledger hedera:testnet` ok, no problems.
- 713 model calls, 536,642 tokens (cap 2M), 1264 tasks done.
- Refutations: 25 `label_mismatch`, no `value_mismatch`, `evidence_mismatch` or malformed output. They were retried and every cell ended verified.
- Defense: 12 upheld, 0 fragile. Allocation ranking: risk_parity, inv_vol, kelly_carry, equal (research only).

## Stage 7: experiments
- `lab --out runs/testing/lab`: finished, exit 0. Prompt evolution (mock student) held-out pass rate 0.5106 -> 0.7234. Sceptic on the carry rule: "doubtful". Everything-on swarm: ledger OK, HCS-10 10 conversations, 0 problems.
- `sceptic --snapshot runs/testing/s3/snap.db` (44 days, 24 symbols, 36 variants): label **doubtful**. The default variant has a negative annualised Sharpe (-12.5, DSR 0.0), and every variant with a non-zero hurdle makes no trades (Sharpe 0). Short window; read it as "no evidence of an edge", not as a measurement.
- `evolve --model deepseek --reflector deepseek --rounds 8`: finished (rollouts 342). The best candidate is the unmodified base prompt (round 0, no extra instructions): validation 1.0, test 1.0 on 93 cells. DeepSeek already passes everything in this harness, so there was nothing to improve. The first attempt crashed on one `WinError 10060` network timeout (the evolve path has no retry); the second ran clean (~30 min).
- Run `hc1` with `--stability --sceptic --hcs10 --prompt-file` (evolved prompt) on Hedera testnet, mock model: coverage 264/264, `ledger: OK`, 4945/4948 anchored, defense 9 upheld / 3 fragile, sceptic "doubtful", HCS-10 registry 0.0.11077838 with 12 conversations. `verify-hcs10`: ok, 12 conversations, no problems.

## Stage 8: forward test
- `SWARM_DAILY_SOURCE=synthetic ./daily.sh`: ends with `== done`, 96 forecasts recorded.
- `./daily.sh` (live data, mock model): ends with `== done`, coverage 264/264, 96 forecasts recorded.
- `calibration` on the new scoreboard returns an empty report (`qtypes: {}`), correct on day one: nothing has resolved yet and `min_n` is 100. Meaningful output needs about a month of daily runs.

## Notes
- TESTING.md Stage 2 still says "coverage 210/216"; the current number is 258/264. Same for the "never ran" sentence in its header. Not edited, since you asked for results only.
- The three stages that use the network or keys (3, 4, 5) used the keys in your `.env` through the CLI; I never opened that file.
