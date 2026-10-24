# Swarm 2.0: phase 1 (archive and dry-run)

Phase 1 of "Swarm 2.0: research and plan". It adds a data layer and an offline experiment. It does not change
the brief, the Cipher v2 gate, `daily.sh`, or any role. Nothing here starts a swarm run or calls a model.

## Status (updated 2026-10-24)

The daily forward test restarted on 2026-10-24 and runs 14 days (so to about 2026-11-07 [Likely]); `forecasting.py`,
`scoreboard.py` and `snapshot.py` are frozen on `main` until it ends (`docs/REVIEW.md`). This branch changes
`snapshot.py`, so it cannot merge before then, and not until the forecast equivalence test below keeps passing.

| Item | State | Notes |
|---|---|---|
| Collector (`collector.py`, `collect.sh`) | **built, not installed by me** | cron line documented (`25,55 * * * *`), never added to a crontab here |
| Calendar (FOMC, CPI, Deribit expiries), `lead_time_assumption_days` | **built** | Deribit rows are `sourced_by_rule`; no publication dates invented |
| Tools `events_since`, `calendar_ahead` | **built, given to no role** | an `events` topic in `roles.py` is not built |
| Snapshot log and calendar tables, `--archive`, `--calendar`, `--predicted-from-archive` | **built, blocked from merging** | `snapshot.py` freeze (until the 14-day test ends) |
| Forecast equivalence test (`tests/test_forecast_equivalence.py`) | **built, passing** | branch and main (`506a9f9`) forecast byte-identically on a synthetic snapshot and a real Hyperliquid cut; needs git history |
| Collector health, morning check, daily batch digests (`tools/`) | **built (read-only)** | see the tools section |
| Watcher dry-run v1 and the v2 runner | **built, closed** | experiment 1 is closed: v1 and v2 failed, no v3 (`eval_results/TRIALS.md`) |
| Paired Brier SD / minimum detectable difference (`power.py`) | **built, run once** | the restarted 14-day test is underpowered by this measure |
| Experiment 3, scheduled-event study | **built, run once: underpowered, outcomes not read** | 15 events found, about 68 needed, reachable around 2028-08-15 [Likely]; see the events section |
| Predicted funding on Hyperliquid | **blocked: finding** | `nextFundingTime` is the start of the current hour (past), so `predicted_next` never uses it; fixing it touches a frozen file and needs a decision |
| Token unlock calendar | **blocked** | needs a sourced unlock schedule; the plan names none |
| `events` role/topic, event-triggered runs, a ledger anchor for collector batches | **not built** | no triggered runs exist; nothing is anchored |
| Trial 3 of any volatility trigger | **blocked** | needs at least 90 days of fresh forward data, a new protocol and a power-set floor (`eval_results/TRIALS.md`) |

## Collector (`cipher_swarm/collector.py`, `collect.sh`)

Every 30 minutes the collector appends to its own SQLite file (default `archive/collector.db`, gitignored).
It never writes to a run database, a snapshot or `scores.db`, and it refuses to open one.

| Request (Hyperliquid `POST /info`) | Stored | Table |
|---|---|---|
| `metaAndAssetCtxs` | open interest, current funding, premium, mark and oracle price | `asset_ctx` |
| `predictedFundings` (HlPerp entry) | predicted rate, interval, next settlement time | `predicted` |
| a failed request, a coin missing from the response, a run in the blackout, a slot with no run | the reason | `no_data` |

- Every row has `event_ts` and `fetched_at`. Neither endpoint returns a timestamp, so `event_ts` is the
  observation time.
- Every table is append-only: SQLite triggers refuse UPDATE and DELETE.
- Requests go through `live.http_fetch`, so they use the exporter's retry, backoff and Hyperliquid pause
  settings.
- No Binance requests, and no keyed or paid feed.

**Schedule.** Install this as its own cron entry. Do not change the daily one.

```
25,55 * * * *  cd /path/to/cipher-swarm-v2 && ./collect.sh >> archive/collect.log 2>&1
```

Crontab uses the host's time zone, and these minutes assume UTC. Between 00:00 and 00:20 UTC the collector
also refuses to fetch and writes `skipped` rows instead, so a wrong schedule cannot collide with the 00:05
daily run.

## Calendar (`cipher_swarm/econ_calendar.py`)

The calendar is a set of deterministic rows. Each row has a `source`, a `known_since` date and a `status`.

| Kind | Dates from | Status |
|---|---|---|
| `fomc` | Federal Reserve FOMC calendar page, 2026 and 2027. The page gives no time of day, so precision is a whole day. 2027 dates are tentative, per the page. Key `fomc:YYYY-MM` | `sourced` |
| `cpi` | BLS 2026 release schedule and the BLS CPI release page: 08:30 ET, converted to UTC. Key `cpi:<reference month>` | `sourced` |
| `opex_m`, `opex_q` | Deribit support page, as a rule: all expiries 08:00 UTC; monthly and quarterly expiries on the last Friday of the month or quarter (quarterly: March, June, September, December). Scope is BTC and ETH | `sourced_by_rule` |

- **Deribit rows are `sourced_by_rule`, not `sourced`.** The Deribit page gives rules, not a date list. This
  repository computes the dates from the rule, and each row carries the rule text and the page URL. I could not
  open the page: a direct fetch returned HTTP 403, and the rule text comes from a search-result summary of it
  (so the statement that the page says "08:00 UTC, last Friday" is [Likely], not read from the page). The
  BTC/ETH scope is my judgment, not sourced.
- **known_since:** no page I opened says when its schedule was first published, and archived copies could not
  be fetched. A row's `known_since` is therefore the date of the first retrieval at which its current date was
  seen (`RETRIEVALS` in the module; two retrievals on 2026-10-23, 20:xx and 23:22 UTC, which matched on every
  date). This is conservative: replays before that date see no calendar rows. To move a row's `known_since`
  earlier, give it a sourced publication date. Never guess one.
- **Date changes:** if a later retrieval shows a different date for an event, the event is flagged
  (`date_changed`) and is known only from the retrieval that showed the new date.
- **`lead_time_assumption_days` (default none).** A replay that needs these events before the retrieval date can
  assume a lead time: `known_since` becomes the earlier of the retrieval date and the event time minus N days.
  Everything built with it is labelled: every calendar row (`assumption`), the snapshot meta
  (`calendar_assumption`), and the `assumption` and `assumption_note` fields of `calendar_ahead`. Events whose
  date changed between retrievals are excluded, and their keys are listed in meta
  `calendar_excluded_date_changed`. It is an assumption about how early the dates were public, not a
  publication date. CLI: `snapshot --calendar --lead-time-assumption-days 7`.
- **Tools skip unsourced rows** and report how many they skipped. There are none at the moment.
- **Not included yet:** token unlocks. They need a sourced unlock schedule, and the plan names none.

## Collector health, morning check and daily digests (`tools/`, read-only)

Three stdlib scripts that only read. Databases are opened with SQLite's `mode=ro&immutable=1`: no lock, no
`-shm` file, nothing written anywhere (tests compare the whole directory tree before and after, and scan the source
for any write). One caveat of an immutable reader: rows still sitting in a non-empty `-wal` file are not visible, and
the check warns when that file exists.

```
python3 tools/collector_check.py  --archive archive/collector.db          # exit 0 PASS, 1 WARN, 2 FAIL
python3 tools/collector_digest.py --archive archive/collector.db          # one sha256 per UTC day
python3 tools/morning_check.py --repo /path/to/cipher-swarm --archive /path/to/archive/collector.db
```

- **`collector_check.py`:** fetch runs per UTC day against the expected 48 (cron minutes 25,55) minus the runs the
  collector skipped in its 00:00-00:20 UTC blackout; missed slots; gaps over 45 minutes; the age of the last fetch;
  no-data rows by source and kind; the size and its growth per day. FAIL: unreadable or not a collector archive, no
  fetch, last fetch over 2 hours old, or under 80% of the expected runs in 7 days. WARN: a missed slot, a gap, a
  failed run, a last fetch over 45 minutes old, or under 95% overall.
- **`collector_digest.py`:** a sha256 per UTC day over that day's rows of `fetches`, `asset_ctx`, `predicted` and
  `no_data`, in primary-key order. A day's digest ignores later days and changes if any of its rows is edited,
  deleted or added; a day not yet over is marked `open`. Nothing is posted anywhere: keep the output and compare later.
- **`morning_check.py`:** the last daily run and when its output was written, whether a run exists after 00:05 UTC
  today, the tail of `runs/daily/cron.log`, resolved / open / unresolvable forecasts per question type from
  `scores.db`, and the collector verdict. It imports nothing from `cipher_swarm`, never runs `daily.sh`, and exits 2
  if there is no run after 00:05 UTC once it is past 00:35.

## Snapshot and tools

`snapshot --source live|hyperliquid --archive archive/collector.db --calendar` copies two things into new
snapshot tables:

- **Collector rows:** only those with `as_of - hours < fetched_at <= as_of`, into `log_asset_ctx`,
  `log_predicted` and `log_no_data`.
- **The calendar:** into `calendar`.

The snapshot rules make the log behave like every other table:

- Cutoff views and the live view both show a log row only when `fetched_at <= as_of`, and a calendar row
  only when `known_since <= as_of`.
- These tables are part of the content hash behind the snapshot id.
- Snapshots without these tables still open.
- Without the flags, the export is the same as before.

Two new tools are registered, and no role or topic is given either of them yet:

- **`events_since(symbol, hours=24)`:**
  - counts of observations and of no-data rows, with their reasons
  - open-interest change, plus the last funding, premium and predicted funding values
  - the row ids, so a later `events` topic can cite rows that the verifier checks
- **`calendar_ahead(symbol, hours=168)`:** `sourced` and `sourced_by_rule` events that apply to the symbol in
  the window and were already known at `as_of`. Each event says whether its basis is a page or a rule. If the
  snapshot was built with a lead-time assumption, the result says so.

## Watcher dry-run (`cipher_swarm/watcher.py`, `cipher_swarm/watch_rules.json`)

This is experiment 1:

```
python3 -m cipher_swarm snapshot --source hyperliquid --hours 4900 --out /tmp/hl-long.db
python3 -m cipher_swarm watch-dryrun --snapshot /tmp/hl-long.db --days 200 --out /tmp/dryrun.json
```

- **No LLM.** The dry-run imports no model code, and a test checks this.
- **Rules file.** Thresholds, the per-symbol cooldown, the daily cap, the spike definition and the kill rule
  live in `watch_rules.json`. The file is versioned, and the report carries its sha256.
- **Spike definition.** A spike is a 24h realized volatility more than 1.5 times the trailing 168h realized
  volatility.
- **What the report gives:**
  - triggers per day and the share of days with a trigger
  - precision (the share of triggers followed by a spike), with a Wilson interval
  - the unconditional base rate and the lift
  - a per-rule and per-symbol breakdown, and the full trigger log
  - a kill verdict
- **Open-interest rules** are listed as not evaluated: Hyperliquid keeps no OI history, and the archive starts
  now.
- **Wilson interval:** overlapping outcome windows make it too narrow, so it is a screen for the kill rule,
  not a significance test.

## Gate 1: what is needed before phase 2

1. The collector is installed on the host (a new cron entry) and has run cleanly long enough to trust it. Look
   for `no_data` rows with `failed` or `missed`.
2. The dry-run has been run on real Hyperliquid history, and you have read the report against the kill rule
   (fire-day share at most 50%, lift above 1).
3. The rules file is frozen. Per the evaluation protocol, its hash is anchored on the ledger before the first
   triggered run. Not done yet: no triggered runs exist.

Anything that changes `watch_rules.json` after the dry-run has been seen is a new trial: bump `version` and
log it.

## First dry-run on real data (2026-10-23)

These are rules v1 on a Hyperliquid snapshot: 4900 hourly bars for each of the 24 placeholder-universe coins,
`as_of` 2026-10-23 20:00 UTC, 200 days evaluated. The full report, including the trigger log, is in
`eval_results/watcher_dryrun_v1_2026-10-23.json`.

| | Value |
|---|---|
| Triggers kept | 1568 (7.8 a day). 1004 were dropped by the cooldown and 876 by the daily cap of 12 |
| Days with a trigger | 97.5% |
| Precision for a 24h volatility spike | 0.202 (Wilson 0.183 to 0.223) |
| Base rate | 0.102 over 112,968 symbol-hours |
| Lift | 1.98 |
| By rule | `volume_x5` 1313 triggers, precision 0.20; `ret1h_z` 393, 0.23; `ret4h_z` 121, 0.28; `premium_jump` 12, 0.42 (a rule's count includes triggers it shares with other rules) |
| Kill verdict | **triggered**: fires on 98% of days, above the 50% limit |

The lift is real but modest, and the rules fire far too often to be a rare-event trigger, mostly because of
`volume_x5`. Per the protocol, rules v1 are not tuned on this result. Any new thresholds become version 2,
a new trial that is logged as one. Whether to run that trial is a gate-1 decision for the owner.

## Rules v2 trial (experiment 1, trial 2), 2026-10-23: FAIL at tuning, experiment 1 stops

Pre-registered in `eval_results/watcher_v2_protocol.json` (committed before any v2 code), run once with
`watch-v2 tune` and `watch-v2 evaluate`. The report is `eval_results/watcher_v2_2026-10-23.json`.

- **Result:** no grid point of the 299 met both the 15% firing cap and the 30-trigger minimum on the tuning
  half (54,816 rows, 96 days), so v2 was never compared with the rate-matched baseline. The evaluation half
  was not read. Per the protocol there is no re-tuning and no v3.
- **How close:** the best point under the cap kept 28 triggers (13.5% of days); the sparsest point with 30
  kept 15.6% of days. These are counts only, with no outcome labels, from the tuning half. The 30-trigger
  floor is my own pre-declared number, so this is a near miss on a design choice, not evidence about whether
  volume or return shocks lead volatility spikes.
- **Amendment:** one, before any run on real data: ties in the volatility percentile are broken by raw rv24
  (found by unit tests on synthetic data). It is recorded inside the protocol file.
- **A new trial** with a different floor or grid would be trial 3 and needs its own protocol committed first.
  That is a decision for the owner, not something to do quietly.
- **One regenerated report:** the first run's report mislabeled two diagnostic fields (first and last grid
  point shown as "loosest" and "strictest"). The label fix was committed, the uncommitted report was deleted
  and regenerated. It held no evaluation-half result, and the verdict is unchanged.

## Scheduled-event study (experiment 3), 2026-10-24: underpowered, outcomes not read

Protocol: `eval_results/events_protocol.json` (committed first, `b036512`); report:
`eval_results/events_v1_2026-10-24.json`; code: `cipher_swarm/events_study.py`
(`python3 -m cipher_swarm events-study --snapshot <snapshot> --out eval_results/events_v1_<date>.json`).

**Question.** Do FOMC decision days, BLS CPI releases and Deribit monthly expiries (the non-quarterly ones) move realised
volatility? The unit is the event: the 24 coins at one event are averaged into one observation. The outcome is
`0.5 * ln(F / R)` (F the 24 h volatility variance from the event's hour, R the trailing 168 h reference), the
continuous form of `rv24_spike`. The comparator is 3 placebo windows per event with the same UTC weekday and hour, at
least 3 days from any calendar event. Everything here assumes `lead_time_assumption_days=30` and says so.

**Power gate, before any event outcome.** The SD of the event-minus-placebo difference is estimated from
placebo-vs-placebo groups only; the study stops if `2.8 * SD / sqrt(n_events)` exceeds the minimum worthwhile effect
`ln(1.2) = 0.182`.

| | |
|---|---|
| Events found in the Hyperliquid window (about 204 days) | 15 (4 FOMC, 7 CPI, 4 monthly expiries); the calendar has 56 |
| Placebo-vs-placebo groups | 15 |
| SD of the difference | 0.535 |
| Minimum detectable difference | 0.387 |
| Minimum worthwhile effect | 0.182 |
| Events needed, `ceil((2.8 * SD / 0.182)^2)` | 68 (53 more) |
| Reachable around | 2028-08-15 |

**Result:** underpowered; **the event outcomes were never read** (a test makes that code path raise while the study is
underpowered, and a temporary early read makes the test fail).

- [Likely] The date depends on the SD, which comes from only 15 groups (a standard error of roughly 19%); the number of
  events needed scales with SD squared, so about 45 to 96 events (the SD plus or minus one standard error) is plausible.
- **Assumptions of the date:** the calendar's 34 study events after 2026-10-23, then its 2027 rate of 28 a year
  (8 FOMC, 12 CPI, 8 monthly expiries); every future event's candles are captured in time (Hyperliquid keeps about
  5,000 hourly candles, so an export at least every 150 days); the SD stays as estimated; the same eligibility and
  placebo rules; no date changes; the 24-coin universe unchanged.
- This study is not closed the way experiment 1 is: it has not read an event outcome, so it can be run once, with the
  same protocol, when a longer candle archive passes the gate. It may not be run again after it has read them.

## Paired Brier SD and minimum detectable difference (2026-10-23)

Evaluation protocol rule 6 needs the SD of the paired Brier difference before any feature test is sized. Report:
`eval_results/paired_brier_sd_2026-10-23.json`; code: `cipher_swarm/power.py`
(`python3 -m cipher_swarm power --scores <scores.db> --data "<what it came from>"`).

**Data.** [Certain] A walk-forward on **real Hyperliquid** hourly history: snapshot `7b17a67d3c5f`, as_of
2026-10-23 20:00 UTC, 4,900 bars, the 24 placeholder-universe coins. 138 daily cut-offs (2026-06-01 to
2026-10-17), step 24 h, no simulated AI forecasters, forecaster = the ensemble of the quant baseline and the causal
base rate (the daily test's `--route none` configuration). 13,248 resolved forecasts, none unresolvable. It is
in-sample as a design check: the walk-forward is causal, but one window of one venue is one sample, and it is not
a forward result. The synthetic lab was not used.

**Resolved forecasts per question type:** 3,312 each (`fund_hi`, `up_7d`, `vol_up_24h`, `liq_touch_7d`); 2,592
each after the first 30 days are dropped.

**Paired difference** d = Brier(ensemble) - Brier(causal base rate); d < 0 means the forecaster is better. The
causal base rate is the `base_rate` member recorded at forecast time, cross-checked against a recomputation from the
resolved rows (largest difference 5e-7).

**Minimum detectable difference** (80% power, 5% two-sided) = 2.8 x SD / sqrt(n_eff), with SD the SD of the daily
mean difference. After dropping the first 30 days (the base rate is 0.5 until outcomes resolve, which flatters the
forecaster early):

| Question | mean d | SD per forecast | SD of daily mean | n_eff at 14 / 30 / 90 days | MDE at 14 / 30 / 90 days |
|---|---|---|---|---|---|
| `fund_hi` | -0.041 | 0.179 | 0.0434 | 4.4 / 9.1 / 26.8 | 0.058 / 0.040 / 0.023 |
| `up_7d` | -0.005 | 0.050 | 0.0187 | 6.7 / 14.7 / 44.7 | 0.020 / 0.014 / 0.008 |
| `vol_up_24h` | -0.011 | 0.090 | 0.0337 | 10.1 / 21.3 / 63.5 | 0.030 / 0.020 / 0.012 |
| `liq_touch_7d` | -0.001 | 0.015 | 0.0030 | 6.2 / 13.1 / 39.1 | 0.0034 / 0.0024 / 0.0014 |

With the warm-up included (a test that starts from a fresh scoreboard looks like this at first) the MDEs are
larger, especially for `liq_touch_7d`, whose SD is 15 times higher in the first days (0.047 vs 0.003): 0.084 /
0.060 / 0.036 at 14 / 30 / 90 days. Both versions, relative MDEs (as a share of the base-rate Brier), and the
other forecaster (quant alone) are in the JSON.

**What n_eff assumes.**
- The unit of independence is the **day**: the 24 coins' forecasts on one day share the market's moves, so they are
  averaged into one daily difference. Counting every coin-day as independent would give MDEs several times too small
  (the JSON shows that figure, labelled naive).
- Across days, a forecast's outcome window overlaps the next (horizon / 24 - 1) days' forecasts, so the daily
  difference is autocorrelated up to that lag and no further: n_eff = n / (1 + 2 sum (1 - k/n) rho_k), rho_k
  estimated from this window and treated as the truth for a test of n days, capped at n.
- [Likely] That overstates n_eff somewhat: the sample autocorrelation at the last assumed lag is still 0.12 for
  `liq_touch_7d` (all days), volatility regimes persist, and rho is estimated from only 138 days (standard error
  about 0.085 per lag).

**What it means.** [Likely] The restarted 14-day forward test cannot detect edges of the size seen here: at 14
days every question type's MDE is larger than its in-sample mean difference (`fund_hi` 0.058 against -0.041,
`vol_up_24h` 0.030 against -0.011, `up_7d` 0.020 against -0.005, `liq_touch_7d` 0.0034 against -0.0007), and
`liq_touch_7d` shows essentially no edge over its base rate once the warm-up is out. At 90 days only `fund_hi`
(-0.041 against an MDE of 0.023) clears its MDE; `vol_up_24h` is borderline (-0.011 against 0.012), and `up_7d`
(-0.005 against 0.008) and `liq_touch_7d` (-0.0007 against 0.0014) do not. The restarted test's causal base rate
also starts at 0.5, so its first days are warm-up in this sense: a win over the base rate in them says little.
