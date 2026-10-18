import { useMemo, useState } from "react";
import { href } from "../App";
import { fmtAgo, fmtDate, fmtDuration, fmtNum } from "../engine/format";
import type { Source } from "../engine/source";
import type { RunSummary } from "../engine/types";
import { usePoll } from "../hooks";
import { CalibrationPanel } from "../views/Calibration";

const STATUS_PILL: Record<string, string> = { live: "live", stalled: "warn", done: "good", killed: "bad" };

function StatusPill({ r }: { r: RunSummary }) {
  const label = r.status === "done" ? (r.counts.dead ? "done · degraded" : "done") : r.status;
  return (
    <span className={`pill ${STATUS_PILL[r.status]}`}>
      <span className="dot" />
      {label}
    </span>
  );
}

type SortKey = "when" | "tasks" | "events" | "tokens";

export function History({ source }: { source: Source }) {
  const { data, error } = usePoll(() => source.runs(), source.kind === "api" ? 5000 : 0, [source]);
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<SortKey>("when");
  const runs = useMemo(() => {
    const xs = (data?.runs ?? []).filter((r) => !q || `${r.run_id} ${r.db} ${r.models.join(" ")}`.toLowerCase().includes(q.toLowerCase()));
    const key: Record<SortKey, (r: RunSummary) => number> = {
      when: (r) => r.last_ts ?? r.created,
      tasks: (r) => r.tasks,
      events: (r) => r.events,
      tokens: (r) => r.tokens_used,
    };
    return [...xs].sort((a, b) => key[sort](b) - key[sort](a));
  }, [data, q, sort]);

  return (
    <div className="history">
      <section aria-labelledby="h-runs">
        <div className="section-head">
          <div>
            <div className="kicker">History</div>
            <h2 id="h-runs">Runs</h2>
            <p className="muted small">
              Every swarm database under <span className="mono">{data?.root ?? "…"}</span>. Open one to replay it through the same views as Live.
            </p>
          </div>
          <div className="row">
            <input className="search" type="search" placeholder="Filter by run, path or model" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Filter runs" />
            <select className="select" value={sort} onChange={(e) => setSort(e.target.value as SortKey)} aria-label="Sort runs">
              <option value="when">Newest first</option>
              <option value="tasks">Most tasks</option>
              <option value="events">Most events</option>
              <option value="tokens">Most tokens</option>
            </select>
          </div>
        </div>
        {error && <p className="error">{error}</p>}
        <div className="table-wrap card">
          <table className="runs">
            <thead>
              <tr>
                <th scope="col">Run</th>
                <th scope="col">Status</th>
                <th scope="col">Started</th>
                <th scope="col" className="r">Duration</th>
                <th scope="col" className="r">Symbols</th>
                <th scope="col">Model</th>
                <th scope="col" className="r">Tasks</th>
                <th scope="col" className="r">Events</th>
                <th scope="col" className="r">Tokens</th>
                <th scope="col">Ledger</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((r) => (
                <tr key={`${r.db}|${r.run_id}`}>
                  <td>
                    <a className="mono strong" href={r.status === "live" ? href.live(r.db, r.run_id) : href.run(r.db, r.run_id)}>
                      {r.run_id}
                    </a>
                    <div className="muted small mono">{r.db}</div>
                  </td>
                  <td>
                    <StatusPill r={r} />
                  </td>
                  <td className="small" title={fmtDate(r.created)}>
                    {fmtAgo(r.created)}
                  </td>
                  <td className="r num">{r.first_ts && r.last_ts ? fmtDuration(r.last_ts - r.first_ts) : "–"}</td>
                  <td className="r num">{r.symbols.length}</td>
                  <td className="small mono">{r.models.length ? r.models.join(", ") : "–"}</td>
                  <td className="r num">
                    {fmtNum(r.counts.done ?? 0)}/{fmtNum(r.tasks)}
                  </td>
                  <td className="r num">{fmtNum(r.events)}</td>
                  <td className="r num">{fmtNum(r.tokens_used)}</td>
                  <td className="small">
                    {r.anchors ? (
                      <span className="mono">
                        {r.anchors}× {r.topic_id}
                      </span>
                    ) : (
                      <span className="muted">none</span>
                    )}
                  </td>
                </tr>
              ))}
              {!runs.length && (
                <tr>
                  <td colSpan={10} className="muted center">
                    {data ? "No runs found." : "Loading…"}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
      <CalibrationPanel source={source} scoreboards={data?.scoreboards ?? []} defaultScores={data?.default_scores ?? null} />
    </div>
  );
}
