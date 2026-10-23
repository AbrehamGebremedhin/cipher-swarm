# Swarm 2.0: phase 1 (archive and dry-run)

Phase 1 of "Swarm 2.0: research and plan". It adds a data layer and an offline experiment. It does not change
the brief, the Cipher v2 gate, `daily.sh`, or any role. Nothing here starts a swarm run or calls a model.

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
