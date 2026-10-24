# Trial log (append-only)

Every trial of a trigger rule, feature or threshold is listed here, with its protocol, its result and what a
further trial would need. **Append-only:** add new entries at the bottom, dated; never edit or reorder an earlier
entry (a correction is a new entry that refers to the old one).

**The rule that applies to every entry:** no trial may be re-run on its own evaluation data. A re-run, a changed
threshold, grid or floor, or a second look at the same evaluation half is a *new* trial, needs its own protocol
committed first, and must use data the earlier trial did not see.

Experiment 1 (volatility triggers for the watcher) is **closed**: rules v1 and v2 both failed, and there is no v3.

## 2026-10-23: trial 1, rules v1 (experiment 1)

- **Protocol:** none separate. The thresholds, the cooldown, the daily cap, the spike definition and the kill rule
  were fixed in `cipher_swarm/watch_rules.json` before the run (version 1); there was no split and no baseline.
  That is a weakness of this trial, not a feature.
- **Data:** Hyperliquid snapshot `7b17a67d3c5f` (as_of 2026-10-23 20:00 UTC), 24 coins, about 200 days.
- **Result:** FAIL on its own kill rule. 1,568 triggers on 97.5% of days (limit 50%); precision 0.202 against a base
  rate of 0.102 (lift 1.98), most triggers from `volume_x5`. Report: `eval_results/watcher_dryrun_v1_2026-10-23.json`.
- **Looks:** the full 200 days were read once, summary and trigger log written together.
- **Trial 3 would need:** see "What a trial 3 needs" below.

## 2026-10-23: trial 2, rules v2 (experiment 1)

- **Protocol:** `eval_results/watcher_v2_protocol.json`, committed before any v2 code (`c22dc03`), with one amendment
  before any run on real data (ties in the volatility percentile; `9b0de8e`).
- **Data:** the same snapshot as trial 1, split into a tuning half and an evaluation half. The evaluation half was
  therefore not fresh: the trial 1 summary on all 200 days had been seen, which the protocol discloses.
- **Result:** FAIL at tuning. None of the 299 grid points met both the 15% firing cap and the 30-trigger minimum
  on the tuning half (best under the cap: 28 triggers on 13.5% of days; sparsest with 30: 15.6% of days). The
  evaluation half was never read. Report: `eval_results/watcher_v2_2026-10-23.json`; tuned rules file
  `cipher_swarm/watch_rules_v2.json` (`selected: null`).
- **Looks:** 299 grid points on the tuning half, counted as 299 comparisons.
- **Trial 3 would need:** see below.

## What a trial 3 needs

1. **Fresh forward data.** Data neither earlier trial saw: collected after 2026-10-23. The collector archive
   (open interest, funding, premium, predicted funding) starts the clock for those series; it does not archive
   candles, so a volatility-trigger trial also needs candles captured going forward (for example a snapshot export
   at least every 150 days, since Hyperliquid keeps only about 5,000 hourly candles).
2. **At least 90 days** of that data before anything is evaluated.
3. **A new protocol committed first**, under a new name (not `watcher_v2_*`), stating the rules, the split, the
   baseline, the metric, the interval and the pass rule before any result exists.
4. **A floor set by a power calculation**, not chosen by hand: the minimum trigger count and the firing cap must
   come from `cipher_swarm/power.py` or an equivalent calculation on data the trial will not be scored on. Trial 2's
   30-trigger floor was a hand-picked number and was the binding constraint.
5. The rule above: never on an earlier trial's own evaluation data.

## 2026-10-24: experiment 3, scheduled-event study (events v1)

- **Protocol:** `eval_results/events_protocol.json`, committed before any code (`b036512`); one shot, power-gated.
- **Data:** the same Hyperliquid snapshot (`7b17a67d3c5f`, as_of 2026-10-23 20:00 UTC), 24 coins, 4,900 hourly bars.
  Events from the calendar under a labelled `lead_time_assumption_days=30`.
- **Result:** UNDERPOWERED, event outcomes not read. 15 usable events (4 FOMC, 7 CPI, 4 monthly expiries); SD of the
  placebo-vs-placebo difference 0.535 over 15 groups; minimum detectable difference 0.387 against a minimum worthwhile
  effect of 0.182 (ln 1.2). About 68 events are needed (53 more), reachable around 2028-08-15 if every future
  event's candles are captured. Report: `eval_results/events_v1_2026-10-24.json`.
- **Looks:** placebo windows only. No event-window outcome was computed.
- **A further trial would need** the same four things as a trial 3 above, and in particular more events, not a
  different threshold: this study may not be re-run on this snapshot's own event windows once they have been read, and
  they have not been read yet, so it can still be run when the gate passes on a longer archive.
