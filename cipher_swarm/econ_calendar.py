"""Scheduled-event calendar: deterministic rows, each with a source and the date it was known by.

Scheduled events carry no lookahead as long as a row is only shown once it was known: every row has
`known_since` (epoch seconds), and tools show it only when known_since <= as_of.

Row status:
  sourced          the date was read from a primary page that lists dates (RETRIEVALS says when).
  sourced_by_rule  the date is derived here from a rule a primary page states. The Deribit support page gives
                   rules, not a date list; this module computes the dates from the rule. See OPEX_RULE.
  unsourced        anything else; tools skip it. There are none at the moment.

known_since: none of the pages consulted says when it was first published, and an archived copy could not be
fetched, so by default a row's known_since is the date of the first retrieval at which its CURRENT date was seen
(RETRIEVALS). That is conservative: the dates were public earlier, and past events are not visible to replays
before that date. Supply a sourced publication date to move it earlier; never guess one.

lead_time_assumption_days (default None): a replay that needs these events before the retrieval date can ASSUME a
lead time. Every row's known_since becomes min(its retrieval-based date, event time - N days) and every row, the
snapshot meta and every tool result built from it carries the label "lead_time_assumption_days=N". It is an
assumption about how early the dates were public, not a publication date. Events whose date changed between
retrievals are excluded when it is used: their earlier date was different, so no lead time can be assumed for them.

Rows:
  fomc       FOMC rate decision on the meeting's second day, key fomc:YYYY-MM. The page gives dates, not a time of
             day, so precision is "day" (event_ts = 00:00 UTC of that date). 2027 dates are tentative per the page.
  cpi        US CPI release, 08:30 ET as listed by BLS, converted to UTC (precision "minute"), key cpi:<reference month>.
  opex_m/q   Monthly / quarterly crypto options expiry, derived from OPEX_RULE, key opex_*:<date>.
"""
from __future__ import annotations

import calendar as _cal
import datetime as dt
import hashlib
import json
from typing import Optional

RETRIEVED = "2026-10-23"
FED_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_2026_URL = "https://www.bls.gov/schedule/2026/home.htm"
BLS_CPI_URL = "https://www.bls.gov/schedule/news_release/cpi.htm"
DERIBIT_URL = "https://support.deribit.com/hc/en-us/articles/25944688876957-Contract-Introduction-Policy"
OPEX_RULE = ("all expiries 08:00 UTC; monthly and quarterly expiries on the last Friday of the month or quarter "
             "(quarterly: March, June, September, December)")
OPEX_SOURCE = (f"{DERIBIT_URL}: the page gives rules, not a date list; dates are derived by rule in this module. The page "
               f"was seen only as a search-result summary on {RETRIEVED}; a direct fetch returned HTTP 403")
OPEX_SCOPE = ("BTCUSDT", "ETHUSDT")  # [Likely] the coins with a deep listed options market; a judgment, not sourced

# FOMC decision days (second day of each meeting), as listed on FED_URL.
FOMC = {
    2026: ["01-28", "03-18", "04-29", "06-17", "07-29", "09-16", "10-28", "12-09"],
    2027: ["01-27", "03-17", "04-28", "06-09", "07-28", "09-15", "10-27", "12-08"],
}
FOMC_TENTATIVE = {2027}
# CPI releases (reference month -> UTC release time of 08:30 ET) and the page each came from.
CPI = [
    ("2025-12", "2026-01-13T13:30", BLS_2026_URL), ("2026-01", "2026-02-13T13:30", BLS_2026_URL),
    ("2026-02", "2026-03-11T12:30", BLS_2026_URL), ("2026-03", "2026-04-10T12:30", BLS_2026_URL),
    ("2026-04", "2026-05-12T12:30", BLS_2026_URL), ("2026-05", "2026-06-10T12:30", BLS_2026_URL),
    ("2026-06", "2026-07-14T12:30", BLS_2026_URL), ("2026-07", "2026-08-12T12:30", BLS_2026_URL),
    ("2026-08", "2026-09-11T12:30", BLS_2026_URL), ("2026-09", "2026-10-14T12:30", BLS_2026_URL),
    ("2026-10", "2026-11-10T13:30", BLS_CPI_URL), ("2026-11", "2026-12-10T13:30", BLS_CPI_URL),
    ("2026-12", "2027-01-13T13:30", BLS_CPI_URL), ("2027-01", "2027-02-11T13:30", BLS_CPI_URL),
    ("2027-02", "2027-03-10T13:30", BLS_CPI_URL), ("2027-03", "2027-04-13T12:30", BLS_CPI_URL),
    ("2027-04", "2027-05-12T12:30", BLS_CPI_URL), ("2027-05", "2027-06-10T12:30", BLS_CPI_URL),
    ("2027-06", "2027-07-14T12:30", BLS_CPI_URL), ("2027-07", "2027-08-11T12:30", BLS_CPI_URL),
    ("2027-08", "2027-09-14T12:30", BLS_CPI_URL), ("2027-09", "2027-10-14T12:30", BLS_CPI_URL),
    ("2027-10", "2027-11-10T13:30", BLS_CPI_URL), ("2027-11", "2027-12-10T13:30", BLS_CPI_URL),
]
OPEX_YEARS = (2026, 2027)

# snapshot table columns, in order
COLUMNS = ("id", "kind", "scope", "event_ts", "precision", "known_since", "status", "source", "note", "assumption",
           "date_changed")


def _ts(iso: str) -> int:
    return int(dt.datetime.fromisoformat(iso).replace(tzinfo=dt.timezone.utc).timestamp())


def _fomc_events() -> dict:
    """{key: UTC datetime string} for the dated (FOMC and CPI) events as the pages list them now."""
    out = {f"fomc:{year}-{d[:2]}": f"{year}-{d}T00:00" for year, days in FOMC.items() for d in days}
    out.update({f"cpi:{ref}": at for ref, at, _ in CPI})
    return out


# Every retrieval of the primary pages, oldest first. A retrieval lists the dates it saw; the dates in the later
# records are what the rows use, and an event whose date differs between records is flagged. Both retrievals below
# were compared against the page text by hand and matched on every date. Times of day of retrieval 1 were not recorded.
RETRIEVALS = [
    {"seq": 1, "retrieved": "2026-10-23", "retrieved_at": None, "sources": [FED_URL, BLS_2026_URL, BLS_CPI_URL],
     "events": _fomc_events()},
    {"seq": 2, "retrieved": "2026-10-23", "retrieved_at": "2026-10-23T23:22Z", "sources": [FED_URL, BLS_2026_URL, BLS_CPI_URL],
     "events": _fomc_events()},
]


def last_friday(year: int, month: int) -> dt.date:
    last = dt.date(year, month, _cal.monthrange(year, month)[1])
    return last - dt.timedelta(days=(last.weekday() - 4) % 7)


def _history(key: str, retrievals: list) -> tuple:
    """-> (current date string, retrieval date it was first seen at (continuously, to the latest), changed?)."""
    seen = [(r["retrieved"], r["events"][key]) for r in retrievals if key in r["events"]]
    current = seen[-1][1]
    first = next(i for i in range(len(seen)) if all(d == current for _, d in seen[i:]))
    return current, seen[first][0], len({d for _, d in seen}) > 1


def changed_keys(retrievals: Optional[list] = None) -> list:
    """Events whose date differs between retrievals."""
    retrievals = RETRIEVALS if retrievals is None else retrievals
    keys = sorted({k for r in retrievals for k in r["events"]})
    return [k for k in keys if _history(k, retrievals)[2]]


def _check_lead(days) -> Optional[float]:
    if days is None:
        return None
    if isinstance(days, bool) or not isinstance(days, (int, float)) or not 0 < days <= 365:
        raise ValueError("lead_time_assumption_days must be a number in (0, 365], or None")
    return days


def rows(lead_time_assumption_days: Optional[float] = None, retrievals: Optional[list] = None) -> list[tuple]:
    """Every calendar row, sorted by (event_ts, id). Pure: same rows on every call and machine. See the module
    docstring for lead_time_assumption_days; with it, events whose date changed between retrievals are left out."""
    lead = _check_lead(lead_time_assumption_days)
    retrievals = RETRIEVALS if retrievals is None else retrievals
    label = "" if lead is None else f"lead_time_assumption_days={lead:g}"
    default_known = _ts(RETRIEVED + "T00:00")

    def known(event_ts: int, retrieval_known: int) -> int:
        return retrieval_known if lead is None else min(retrieval_known, int(event_ts - lead * 86400))

    out = []
    latest = retrievals[-1]["events"]
    for key in sorted(latest):
        current, first_seen, changed = _history(key, retrievals)
        if changed and lead is not None:
            continue  # its earlier date was different: no lead time can be assumed for it
        kind = key.split(":")[0]
        event_ts = _ts(current)
        if kind == "fomc":
            year = int(key[5:9])
            note = "decision day; time of day not on the page"
            if year in FOMC_TENTATIVE:
                note += "; tentative until confirmed at the preceding meeting (per the page)"
            precision, source = "day", f"{FED_URL} (first seen {first_seen})"
        else:
            ref = key.split(":", 1)[1]
            url = next(u for r, _, u in CPI if r == ref)
            note, precision, source = f"reference month {ref}; 08:30 ET", "minute", f"{url} (first seen {first_seen})"
        if changed:
            note += "; DATE CHANGED between retrievals"
        out.append((key, kind, "all", event_ts, precision, known(event_ts, _ts(first_seen + "T00:00")), "sourced", source,
                    note, label, int(changed)))
    for year in OPEX_YEARS:
        for month in range(1, 13):
            day = last_friday(year, month)
            kind = "opex_q" if month % 3 == 0 else "opex_m"
            event_ts = _ts(f"{day.isoformat()}T08:00")
            out.append((f"{kind}:{day.isoformat()}", kind, ",".join(OPEX_SCOPE), event_ts, "minute",
                        known(event_ts, default_known), "sourced_by_rule", OPEX_SOURCE, OPEX_RULE, label, 0))
    return sorted(out, key=lambda r: (r[3], r[0]))


def digest(lead_time_assumption_days: Optional[float] = None, retrievals: Optional[list] = None) -> str:
    return hashlib.sha256(json.dumps(rows(lead_time_assumption_days, retrievals), separators=(",", ":")).encode()).hexdigest()[:16]


def applies(scope: str, symbol: str) -> bool:
    return scope == "all" or symbol in scope.split(",")
