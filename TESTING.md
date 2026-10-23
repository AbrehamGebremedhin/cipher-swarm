# Test plan: first live run

Status: **ready for test** (tag `test-ready-2026-10-17`). The stages below bring public market data, the DeepSeek client and the Hedera adapter in one at a time, so a failure points at one thing. Hyperliquid-only tests and runs need no keys or paid models.

Run everything from the repo root. Stop at the first stage that fails, and keep its output.

## Stage 0: install and offline tests (~3 min)

```bash
python3 --version                                   # needs 3.11+
python3 -W ignore -m unittest discover -s tests     # expect: Ran 374 tests ... OK (about 8 min; on Windows use WSL, the chaos tests need SIGKILL)
```
**Pass:** OK. **If not:** don't go further; the failure is environmental (Python version, disk).

## Stage 1: preflight (~10 s)

```bash
python3 -m cipher_swarm preflight
```
**Pass:** PASS for python, disk, binance, hyperliquid. **If Binance fails with 403/451:** that machine's IP is region-blocked. Use `python3 -m cipher_swarm preflight --source hyperliquid`: Binance must say **SKIP**, not FAIL, and Hyperliquid must PASS. Then use the Hyperliquid-only variant of stage 3 below. Everything after the snapshot works offline.

## Stage 2: offline full run with the local ledger (~1 min)

```bash
mkdir -p runs/offline && python3 -m cipher_swarm snapshot --out runs/offline/snap.db
SWARM_MOCK='{"latency_s":0}' python3 -m cipher_swarm run --db runs/offline/swarm.db --snapshot runs/offline/snap.db \
  --workers 4 --run-id offline1 --out runs/offline/brief.json --alloc-out runs/offline/alloc.json \
  --defense-out runs/offline/defense.json
python3 -m cipher_swarm gate --brief runs/offline/brief.json --max-age 1e9          # expect ACCEPT
python3 -m cipher_swarm gate --brief runs/offline/alloc.json --max-age 1e9          # expect REJECT (by design)
python3 -m cipher_swarm verify-ledger --db runs/offline/swarm.db --run-id offline1 --ledger local:runs/offline/ledger.db
```
**Pass:**
- coverage 258/264 (the 6 missing are tier-4 coins not on Hyperliquid in the synthetic data);
- `ledger: OK`;
- the brief is accepted and the allocation report is rejected;
- `verify-ledger` prints `"ok": true`.

## Stage 3: live market data (~2–4 min, no keys needed)

```bash
mkdir -p runs/live && python3 -m cipher_swarm snapshot --source live --out runs/live/snap.db
python3 - <<'PY'
import json, sqlite3
db = sqlite3.connect("runs/live/snap.db")
print(json.dumps(json.loads(dict(db.execute("select k, v from meta"))["counts"]), indent=1))
PY
```
**Pass:** every trading symbol has about 1440 candles, about 1440 premium rows, about 500 OI rows (Binance keeps ~30 days), and funding rows that match its interval (about 180 for 8h, 360 for 4h, 1440 for 1h).

Then run the swarm on live data with the **mock** model (still free):
```bash
SWARM_MOCK='{"latency_s":0}' python3 -m cipher_swarm run --db runs/live/swarm.db --snapshot runs/live/snap.db \
  --workers 4 --run-id live1 --out runs/live/brief.json --alloc-out runs/live/alloc.json --defense-out runs/live/defense.json
```
**Pass:** the run finishes and `ledger: OK`. Missing cells should only be ones with an explanation (e.g. a coin not on Hyperliquid). **Look at:** `funding.interval_h` per coin in `brief.json`, and whether the carry and liquidation labels look plausible against what you know about the market today.

**Likely first-run fixes:** a Hyperliquid coin name that differs from Binance's (`live.HL_COIN_OVERRIDES`), or a symbol in the placeholder universe that Binance has delisted (edit the universe file and pass `--universe`).

### Hyperliquid-only variant (including hosts Binance blocks)

```bash
mkdir -p runs/hyperliquid
python3 -m cipher_swarm snapshot --source hyperliquid --out runs/hyperliquid/snap.db
SWARM_MOCK='{"latency_s":0}' python3 -m cipher_swarm run --db runs/hyperliquid/swarm.db \
  --snapshot runs/hyperliquid/snap.db --workers 4 --run-id hl1 --out runs/hyperliquid/brief.json
```

**Pass:** snapshot metadata says `source="hyperliquid"`, `venue="Hyperliquid"`; forecasts and signals name Hyperliquid. Each listed symbol has hourly candles and funding, plus `fundingHistory.premium` as its basis proxy. OI and taker-flow tables stay empty. `oi_check` and `flow` report **no data** with an explanation, and `xvenue` is unavailable without Binance comparison data. These cells are excluded from available coverage, not counted as failures; `daily.sh` must still succeed. Other missing data must also have an explanation.

For historical snapshots, add `--as-of YYYY-MM-DD`: every paged history request carries `endTime`, rows at or after the cutoff are excluded, and current predicted funding is omitted. Hyperliquid retains roughly 5,000 recent hourly candles; paging cannot restore older missing candles.

The offline fake-fetcher tests cover parsing, cap-sized pages, deduplication, strict cutoff filtering, missing topics, venue labels, scoreboard guards in both directions and preflight SKIP. Mutation checks must show failures when paging caps, `endTime` handling or venue guards are broken. Run the full suite before committing; if UI strings change, also run the UI tests and build, then `python3 -m cipher_swarm lab --quick` and a real Hyperliquid snapshot/mock run.

On a laptop that can reach both APIs, `python3 tools/venue_gap.py` prints the last 30 days' mean annualised funding, correlation of daily means and mean absolute APR difference per symbol, and writes `runs/venue_gap.json`. This manual network report is not part of CI.

## Stage 4: DeepSeek on a small slice (~1–2 min, a few cents)

```bash
export DEEPSEEK_API_KEY=...            # optional: export SWARM_DEEPSEEK_MODEL=deepseek-flash
python3 -m cipher_swarm preflight --llm deepseek       # must PASS: key works and model exists
python3 -m cipher_swarm run --llm deepseek --db runs/live/ds.db --snapshot runs/live/snap.db --workers 2 \
  --run-id ds1 --symbols BTCUSDT,ETHUSDT --topics funding,carry,liq --no-allocate --no-ledger \
  --token-cap 300000 --out runs/live/ds-brief.json
python3 -m cipher_swarm status --db runs/live/ds.db --run-id ds1
```
**Pass:** most cells are verified. **If cells are refuted:** read the reasons, which are logged per finding in the verify tasks (`value_mismatch`, `label_mismatch`, `evidence_mismatch`). A real model will make some mistakes; that's what the verifier is for. Many `malformed model output` failures mean the prompt or the response format needs adjusting for this model, for example if thinking mode wraps the JSON in text.

## Stage 5: Hedera testnet (~2 min, free testnet HBAR)

1. Create a testnet account at portal.hedera.com and note the account ID and the DER-encoded ECDSA private key.
2. Run:
```bash
uv sync
export HEDERA_OPERATOR_ID=0.0.x HEDERA_OPERATOR_KEY=302e...
python3 -m cipher_swarm preflight --ledger hedera:testnet                       # SDK, credentials, balance
SWARM_MOCK='{"latency_s":0}' python3 -m cipher_swarm run --ledger hedera:testnet --db runs/live/hd.db \
  --snapshot runs/live/snap.db --workers 3 --run-id hd1 --symbols BTCUSDT,ETHUSDT,SOLUSDT,TRXUSDT \
  --out runs/live/hd-brief.json --alloc-out runs/live/hd-alloc.json --defense-out runs/live/hd-defense.json
python3 -m cipher_swarm verify-ledger --db runs/live/hd.db --run-id hd1 --ledger hedera:testnet
```
**Pass:** `ledger: OK`, and `verify-ledger` is ok. The topic ID appears in `defense.json` under `research_anchor`; look it up on hashscan.io (testnet) to see the two messages. **To reuse one topic across runs:** `export SWARM_LEDGER_TOPIC=0.0.y`.

## Stage 6: full run (all coins, DeepSeek, Hedera)

Only after stages 3–5 pass:
```bash
python3 -m cipher_swarm run --llm deepseek --ledger hedera:testnet --db runs/full/swarm.db --snapshot runs/live/snap.db \
  --workers 4 --run-id full1 --out runs/full/brief.json --alloc-out runs/full/alloc.json --defense-out runs/full/defense.json
```
[Guessing] Cost: about 400–500 model calls. That's a few million tokens at most, likely under a couple of dollars at `deepseek-flash` prices; the `--token-cap` default (2M) stops the run if it overshoots. Hedera testnet is free.

**What to look at afterwards:**
- coverage, and the refuted reasons by topic;
- which allocation methods pass the limits (expect the 3x-leverage squeeze finding unless you've changed `rules.LIQ`);
- the defense summary: how many cells are fragile, and which challenges flipped them.

## Stage 7: experiments (optional, ~3 min offline)

```bash
python -m cipher_swarm lab --out lab/                       # every experiment on synthetic data -> lab/results.md
python -m cipher_swarm sceptic --snapshot live.db            # overfitting checks on real funding history
python -m cipher_swarm run --db runs.db --snapshot live.db --out brief.json --ledger hedera:testnet \
    --stability --sceptic --hcs10 --hcs10-out hcs10.json --prompt-file lab/evolved_prompt.json
python -m cipher_swarm verify-hcs10 --db runs.db --run-id <run> --ledger hedera:testnet
```

`--hcs10` creates 7 topics (a registry, and an inbound and an outbound topic for each of the 3 agents) plus one
per defended cell, then 3 registrations and up to 5 messages per cell: around 60–90 testnet transactions for 12 cells. The evolved prompt from the mock lab only contains the mock's cues; evolve against
DeepSeek (`evolve --model deepseek --reflector deepseek --rounds 8`) before using `--prompt-file` with a real model.

## Stage 8: forward test and calibration (no keys, free; run it daily)

The only out-of-sample evidence is forecasts recorded now and scored later. `daily.sh` does the whole loop: preflight, live snapshot, `resolve` what has come due, record today's forecasts, write a calibration report.

```bash
./daily.sh                                       # mock research model, quant and base-rate forecasts only; output in runs/daily/
SWARM_DAILY_SOURCE=hyperliquid ./daily.sh        # Hyperliquid-only snapshot and preflight; Binance check is SKIP
SWARM_DAILY_SOURCE=synthetic ./daily.sh          # same loop with no network (testing the script only)
python -m cipher_swarm calibration --scores runs/daily/scores.db
```
**Pass:** the script ends with `== done`; `scores.db` gains about 96 forecasts a day (24 coins x 4 questions); from the second day on, `resolve` reports resolved forecasts, as the 24h and 72h horizons come due. Install the cron entry yourself (an example line is at the top of `daily.sh`); cron has a minimal PATH, which the script handles.

Use separate `SWARM_DAILY_DIR` directories and `scores.db` files for Binance and Hyperliquid. First write stores the venue; recording forecasts or signals from another venue must fail clearly in both directions. Legacy scoreboards without a venue accept the first venue they see, but older rows retain unknown provenance. For Hyperliquid cron, create `runs/daily/` first:

```cron
5 0 * * *  cd <repo> && SWARM_DAILY_SOURCE=hyperliquid ./daily.sh >> runs/daily/cron.log 2>&1
```

**How to read `calibration`:** for each question type it prints the ensemble's Brier score against a base rate built only from outcomes already known (negative difference = the forecaster is better), a block-bootstrap 95% interval, and a predicted-vs-observed table. A verdict of "cannot tell" means exactly that. Rare-event questions (`fund_hi`, `liq_touch_7d`) need months: the Jan–Apr 2026 check had 9 and 7 positives, which cannot show skill, only calibration. At one cut-off a day expect roughly 7 `fund_hi` positives a month, and fewer independent ones.

**What the Jan–Apr 2026 check found** (details in the README): the quant forecaster was worse than the causal base rate on `fund_hi` and `liq_touch_7d`, and the other two could not be told apart. That is one window and one funding regime; nothing here proves value on real markets. Rebuild such a window with `snapshot --source live --as-of YYYY-MM-DD --hours N` (no open interest, taker flow or predicted funding, since those only exist for now), then `walkforward` and `calibration`.

The Jan–Apr Binance result is not comparable with this Hyperliquid-only forward test. Hyperliquid prices, funding and missing topics describe that venue; applying the result to Binance/Cipher v2 is an assumption, not a demonstrated transfer.

## Before trusting any of it

Set the placeholders in `cipher_swarm/rules.py`: fees (`COSTS`), short-leg leverage (`LIQ`), limits (`ALLOC`) and the universe. See `docs/REVIEW.md` for known limitations.
