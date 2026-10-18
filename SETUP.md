# Setup: run it on your laptop

Goal: from clone to a full swarm run in about 10 minutes, with no API keys and no cost. Keys (DeepSeek, Hedera) are optional extras at the end.

## 1. Requirements

- Python 3.11 or newer (developed on 3.13). Check: `python3 --version`
- Git
- Nothing to `pip install`. The code uses only the standard library. The one exception is Hedera: `hiero_sdk_python`, needed only if you use `--ledger hedera:testnet`.
- Windows: use WSL2, or replace `python3` with `python` and `export` with `set`. Examples below are for Linux/macOS.

## 2. Get the code

```bash
git clone git@github.com:AbrehamGebremedhin/cipher-swarm.git
cd cipher-swarm
```
The repo is private, so this needs your GitHub SSH key (or use the HTTPS URL with a token).

Run every command below from this folder.

## 3. Check the install (about 1 min)

```bash
python3 -W ignore -m unittest discover -s tests
```
Expect `Ran 226 tests ... OK`. If it fails, stop here: it is almost always the Python version.

## 4. First run: offline, mock model, local ledger (about 1 min)

This uses synthetic market data and a fake model, so it needs no network and no keys.

```bash
mkdir -p runs/offline
python3 -m cipher_swarm snapshot --out runs/offline/snap.db

SWARM_MOCK='{"latency_s":0}' python3 -m cipher_swarm run \
  --db runs/offline/swarm.db --snapshot runs/offline/snap.db \
  --workers 4 --run-id offline1 \
  --out runs/offline/brief.json --alloc-out runs/offline/alloc.json --defense-out runs/offline/defense.json

python3 -m cipher_swarm status --db runs/offline/swarm.db --run-id offline1
python3 -m cipher_swarm verify-ledger --db runs/offline/swarm.db --run-id offline1 --ledger local:runs/offline/ledger.db
```

What you should see:
- the run finishes with `ledger: OK`;
- `verify-ledger` prints `"ok": true`;
- `runs/offline/brief.json` is the research brief, `alloc.json` the capital allocation, `defense.json` the defended and challenged findings.

Check the safety gate (the brief is accepted, the allocation report is rejected by design, because it is research-only):

```bash
python3 -m cipher_swarm gate --brief runs/offline/brief.json --max-age 1e9    # ACCEPT
python3 -m cipher_swarm gate --brief runs/offline/alloc.json --max-age 1e9    # REJECT
```

## 5. See what the extras do (about 3 min)

```bash
python3 -m cipher_swarm lab --out lab/       # every experiment on synthetic data
```
Open `lab/results.md`. Add `--quick` for a smaller, faster version.

Swarm run with the experimental mechanisms switched on:
```bash
SWARM_MOCK='{"latency_s":0}' python3 -m cipher_swarm run \
  --db runs/offline/x.db --snapshot runs/offline/snap.db --workers 4 --run-id x1 \
  --out runs/offline/x-brief.json --stability --sceptic --hcs10 --hcs10-out runs/offline/hcs10.json
```

## 6. Real market data (free, no keys)

```bash
python3 -m cipher_swarm preflight                  # PASS for python, disk, binance, hyperliquid
mkdir -p runs/live
python3 -m cipher_swarm snapshot --source live --out runs/live/snap.db
```
Takes 2 to 4 minutes. If Binance fails with 403 or 451, that network is region-blocked. Your laptop in Addis may be fine; if not, build the snapshot on a machine that works and copy `snap.db` over. Everything after the snapshot works offline.

Then rerun the section 4 command with `runs/live/` paths. The mock model still answers, so it stays free; the market data is real.

Useful next: `python3 -m cipher_swarm sceptic --snapshot runs/live/snap.db` checks whether the carry rule survives a deflated-Sharpe and overfitting test on real funding history.

## 7. Optional: a real model (DeepSeek, a few cents)

```bash
export DEEPSEEK_API_KEY=your_key
python3 -m cipher_swarm preflight --llm deepseek      # must PASS
python3 -m cipher_swarm run --llm deepseek --db runs/live/ds.db --snapshot runs/live/snap.db \
  --workers 2 --run-id ds1 --symbols BTCUSDT,ETHUSDT --topics funding,carry,liq \
  --no-allocate --no-ledger --token-cap 300000 --out runs/live/ds-brief.json
```
Start with this small slice. Some refuted findings are normal: that is the verifier doing its job.

## 8. Optional: Hedera testnet (free)

1. Make a testnet account at portal.hedera.com. Note the account ID and the DER-encoded ECDSA private key.
2. ```bash
   pip install hiero_sdk_python        # in a venv if you prefer
   export HEDERA_OPERATOR_ID=0.0.xxxxx
   export HEDERA_OPERATOR_KEY=302e...
   python3 -m cipher_swarm preflight --ledger hedera:testnet
   ```
3. Add `--ledger hedera:testnet` to a `run`, and verify with `--ledger hedera:testnet` on `verify-ledger`. Look up the topic ID in `defense.json` on hashscan.io (testnet).

Keep the key in your shell or a local file outside the repo. Never commit it.

## Environment variables

Put them in a `.env` file in the repo root (`cp .env.example .env`); it is git-ignored and loaded automatically. Real shell variables override it.

| Variable | Purpose |
|---|---|
| `SWARM_MOCK` | Mock model settings, e.g. `'{"latency_s":0}'` |
| `DEEPSEEK_API_KEY` | DeepSeek key (only with `--llm deepseek`) |
| `SWARM_DEEPSEEK_MODEL` | Override the DeepSeek model name |
| `HEDERA_OPERATOR_ID`, `HEDERA_OPERATOR_KEY` | Hedera testnet account (only with `--ledger hedera:testnet`) |
| `SWARM_LEDGER_TOPIC` | Reuse one Hedera topic across runs |
| `SWARM_MODELS` | Comma list of models for the forecaster pool |
| `SWARM_ROUTE`, `SWARM_META` | Forecast routing and meta-labeling switches |

## Housekeeping

- `runs/` and `lab/` hold generated data. `*.db` files are already git-ignored; add `runs/` and `lab/` to `.gitignore` if you want them out of `git status`.
- Wipe a run by deleting its `.db` files (and the `-wal` / `-shm` siblings).
- Stop a run: `python3 -m cipher_swarm kill --db <db> --run-id <id>`.

## Before you trust any output

Fees, leverage, limits and the coin list in `cipher_swarm/rules.py` are placeholders. Set real values first. Known limits are in `docs/REVIEW.md`; the staged live test plan is `TESTING.md`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Ran 226 tests` fails at import | Python older than 3.11 |
| Binance 403 / 451 in preflight | Region block. Build the snapshot elsewhere and copy it |
| `database is locked` | A previous run is still alive. Check with `status`, then `kill`, or delete the run's `.db` files |
| Hedera preflight fails on SDK | `pip install hiero_sdk_python` |
| Many `malformed model output` with DeepSeek | Prompt or format mismatch for that model; see `TESTING.md` stage 4 |
