import { useEffect } from "react";
import { go, href } from "../App";
import { fmtAgo, fmtNum } from "../engine/format";
import type { Source } from "../engine/source";
import type { RunSummary } from "../engine/types";
import { usePoll } from "../hooks";
import { RunPage } from "./RunPage";

function LiveCard({ r }: { r: RunSummary }) {
  const done = r.counts.done ?? 0;
  return (
    <a className="run-card card" href={href.live(r.db, r.run_id)}>
      <div className="row">
        <span className={`pill ${r.status === "live" ? "live" : "warn"}`}>
          <span className="dot" />
          {r.status === "live" ? "LIVE" : "stalled"}
        </span>
        <span className="mono">{r.run_id}</span>
      </div>
      <div className="muted small mono">{r.db}</div>
      <div className="meter" aria-label={`${done} of ${r.tasks} tasks done`}>
        <span style={{ width: `${r.tasks ? (100 * done) / r.tasks : 0}%` }} />
      </div>
      <div className="row small dim">
        <span className="num">
          {fmtNum(done)}/{fmtNum(r.tasks)} tasks
        </span>
        <span className="num">{fmtNum(r.events)} events</span>
        <span>last event {fmtAgo(r.last_ts)}</span>
      </div>
    </a>
  );
}

export function Live({ source, db, run }: { source: Source; db?: string; run?: string }) {
  const { data, error } = usePoll(() => source.runs(), db ? 0 : 3000, [source, db]);
  const live = (data?.runs ?? []).filter((r) => r.status === "live" || r.status === "stalled");
  const active = live.filter((r) => r.status === "live");

  useEffect(() => {
    if (!db && active.length === 1) go(href.live(active[0].db, active[0].run_id));
  }, [db, active.length, active[0]?.db, active[0]?.run_id]); // eslint-disable-line react-hooks/exhaustive-deps

  if (db && run) return <RunPage key={`${db}|${run}`} source={source} db={db} run={run} live />;

  if (source.kind === "static")
    return (
      <div className="empty">
        <div className="box">
          <div className="kicker">Live</div>
          <h2>Live mode needs the local server</h2>
          <p>This is a static export, so it can only replay finished runs. To watch a run as it happens, start the read-only server next to your runs:</p>
          <code className="code">python ui/serve.py --root runs/</code>
          <p style={{ marginTop: 16 }}>
            <a className="btn" href={href.history()}>
              Open History
            </a>
          </p>
        </div>
      </div>
    );

  if (live.length)
    return (
      <div className="live-picker">
        <div className="kicker">Live</div>
        <h2>{active.length ? `${active.length} swarm${active.length > 1 ? "s" : ""} running` : "No swarm is running"}</h2>
        <div className="run-cards">
          {live.map((r) => (
            <LiveCard key={`${r.db}|${r.run_id}`} r={r} />
          ))}
        </div>
        {live.some((r) => r.status === "stalled") && (
          <p className="muted small">
            Stalled: not finished and no new events for two minutes. The supervisor probably stopped; the run can still be opened.
          </p>
        )}
      </div>
    );

  return (
    <div className="empty">
      <div className="box">
        <div className="radar" aria-hidden="true">
          <span />
        </div>
        <div className="kicker">Live</div>
        <h2>Waiting for a swarm</h2>
        <p>
          Nothing is running under <span className="mono">{data?.root ?? "the runs root"}</span>. Start a run from the CLI and it appears here within a few
          seconds. The UI only reads the run's database, so watching it changes nothing.
        </p>
        <code className="code">
          {`python -m cipher_swarm run --db runs/live/swarm.db --snapshot runs/live/snap.db \\
  --workers 4 --out runs/live/brief.json`}
        </code>
        <p className="muted small" style={{ marginTop: 12 }}>
          No keys? <span className="mono">python ui/setup.py --demo-live</span> starts a slowed mock run to watch.
        </p>
        {error && <p className="error small">{error}</p>}
        <p>
          <a className="btn" href={href.history()}>
            Replay a past run
          </a>
        </p>
      </div>
    </div>
  );
}
