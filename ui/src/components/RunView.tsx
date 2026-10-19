import { useCallback, useEffect, useState } from "react";
import { href } from "../App";
import { fmtNum } from "../engine/format";
import type { RunSession } from "../engine/session";
import { useSession } from "../hooks";
import type { Selection } from "../selection";
import { Dag } from "../views/Dag";
import { ForecastView } from "../views/Forecast";
import { Lanes } from "../views/Lanes";
import { Ledger } from "../views/Ledger";
import { ReportOverlay } from "../views/Report";
import { SwarmView } from "../views/Swarm";
import { Drawer } from "./Drawer";
import { Ticker } from "./Ticker";
import { Transport } from "./Transport";

export type ViewId = "swarm" | "dag" | "lanes" | "ledger" | "forecast";
const VIEWS: { id: ViewId; label: string; key: string }[] = [
  { id: "swarm", label: "Swarm", key: "1" },
  { id: "dag", label: "Task DAG", key: "2" },
  { id: "lanes", label: "Workers", key: "3" },
  { id: "ledger", label: "Ledger", key: "4" },
  { id: "forecast", label: "Forecasts", key: "5" },
];

function loadView(): ViewId {
  try {
    const v = localStorage.getItem("swarm-ui:view");
    if (v && VIEWS.some((x) => x.id === v)) return v as ViewId;
  } catch {
    /* storage unavailable */
  }
  return "swarm";
}

export interface ViewProps {
  session: RunSession;
  index: number;
  selected: Selection | null;
  select: (s: Selection | null) => void;
  setView?: (v: ViewId) => void;
}

function ChainPill({ session }: { session: RunSession }) {
  const m = session.model;
  const v = session.verifier;
  const bad = v.problems.length > 0;
  const done = v.verified >= m.length;
  const cls = bad ? "bad" : done ? "good" : "info";
  const label = bad ? `chain broken at seq ${v.problems[0].seq}` : done ? `chain verified · ${fmtNum(v.verified)}` : `verifying ${fmtNum(v.verified)}/${fmtNum(m.length)}`;
  return (
    <span className={`pill ${cls}`} role="status" title="Every event hash recomputed in this browser (SHA-256, same encoding as cipher_swarm)">
      <svg width="12" height="12" viewBox="0 0 16 16" aria-hidden="true">
        {bad ? (
          <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        ) : (
          <path d="M3 8.5l3.2 3L13 5" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round" />
        )}
      </svg>
      {label}
    </span>
  );
}

function Stat({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: string }) {
  return (
    <div className={`stat ${tone ?? ""}`}>
      <div className="stat-label">{label}</div>
      <div className="stat-value num">
        {value}
        {sub && <span className="stat-sub">{sub}</span>}
      </div>
    </div>
  );
}

function RunBar({ session, index, onReport }: { session: RunSession; index: number; onReport: () => void }) {
  const m = session.model;
  const counts = m.counts(index);
  const visible = m.tasks.length - counts.hidden;
  const tokens = m.tokensAt(index);
  const stream = session.stream;
  const modeBadge = session.live ? (
    stream === "ended" ? (
      <span className="pill good">
        <span className="dot" />
        finished
      </span>
    ) : stream === "reconnecting" ? (
      <span className="pill warn">
        <span className="dot" />
        reconnecting
      </span>
    ) : (
      <span className="pill live">
        <span className="dot" />
        LIVE
      </span>
    )
  ) : (
    <span className="pill">
      <span className="dot" />
      REPLAY
    </span>
  );
  const hasReport = m.tasks.some((t) => t.role === "synth" && m.viewAt(m.taskIndex.get(t.id)!, m.length - 1)?.view === "done");
  return (
    <div className="runbar">
      <div className="run-id">
        {modeBadge}
        <div>
          <div className="mono strong">{m.runId}</div>
          <div className="muted small mono ellipsis" title={m.db}>
            {session.db}
          </div>
        </div>
      </div>
      <div className="stats" aria-label="Run state at the playhead">
        <Stat label="Tasks done" value={fmtNum(counts.done)} sub={`/${fmtNum(visible)}`} />
        <Stat label="In flight" value={fmtNum(counts.claimed)} tone={counts.claimed ? "accent" : ""} />
        <Stat label="Retrying" value={fmtNum(counts.retry)} tone={counts.retry ? "warn" : ""} />
        <Stat label="Dead · skipped" value={`${counts.dead} · ${counts.skipped}`} tone={counts.dead ? "bad" : ""} />
        <Stat label="Events" value={fmtNum(index + 1)} />
        <Stat label="Tokens" value={fmtNum(tokens)} sub={m.state.token_cap ? `/${fmtNum(m.state.token_cap)}` : undefined} />
      </div>
      <div className="run-actions">
        <ChainPill session={session} />
        {session.live && session.stream === "ended" && (
          <a className="btn small" href={href.run(session.db, m.runId)}>
            Open in History
          </a>
        )}
        <button className="btn primary" onClick={onReport} disabled={!hasReport} title={hasReport ? "Brief, allocation, defense and anchored digests" : "Appears when the synthesizer finishes"}>
          Final report
        </button>
      </div>
    </div>
  );
}

export function RunView({ session }: { session: RunSession }) {
  useSession(session);
  const [view, setViewState] = useState<ViewId>(loadView);
  const [selected, setSelected] = useState<Selection | null>(null);
  const [report, setReport] = useState(false);
  const index = session.clock.index;

  const setView = useCallback((v: ViewId) => {
    setViewState(v);
    try {
      localStorage.setItem("swarm-ui:view", v);
    } catch {
      /* storage unavailable */
    }
  }, []);

  const select = useCallback((s: Selection | null) => {
    if (s?.type === "report") {
      setReport(true);
      return;
    }
    setSelected(s);
  }, []);

  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || e.metaKey || e.ctrlKey || e.altKey) return;
      const c = session.clock;
      if (e.key === " " && (e.target as HTMLElement)?.tagName !== "BUTTON") {
        e.preventDefault();
        c.toggle();
      } else if (e.key === "Escape") {
        if (report) setReport(false);
        else setSelected(null);
      } else if (e.key.toLowerCase() === "l" && session.live) c.goLive();
      else {
        const v = VIEWS.find((x) => x.key === e.key);
        if (v) setView(v.id);
      }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [session, report, setView]);

  const props: ViewProps = { session, index, selected, select, setView };
  useEffect(() => {
    // read-only handle for the end-to-end checks (seek to a moment, read the playhead)
    (window as unknown as { __swarm?: RunSession }).__swarm = session;
  }, [session]);
  // forecasts and anchors are shown in their own views; tasks, workers and events open the drawer
  const drawer = selected && (selected.type === "task" || selected.type === "worker" || selected.type === "event");

  return (
    <div className={`run ${drawer ? "with-drawer" : ""}`}>
      <RunBar session={session} index={index} onReport={() => setReport(true)} />
      <div className="run-body">
        <section className="stage" aria-label="Views">
          <div className="view-tabs" role="tablist" aria-label="View">
            {VIEWS.map((v) => (
              <button key={v.id} role="tab" aria-selected={view === v.id} aria-controls={`view-${v.id}`} id={`tab-${v.id}`} onClick={() => setView(v.id)} title={`${v.label} (${v.key})`}>
                {v.label}
              </button>
            ))}
          </div>
          <div className="view" role="tabpanel" id={`view-${view}`} aria-labelledby={`tab-${view}`}>
            {view === "swarm" && <SwarmView {...props} />}
            {view === "dag" && <Dag {...props} />}
            {view === "lanes" && <Lanes {...props} />}
            {view === "ledger" && <Ledger {...props} />}
            {view === "forecast" && <ForecastView {...props} />}
          </div>
        </section>
        {drawer ? <Drawer {...props} onClose={() => setSelected(null)} /> : <Ticker {...props} />}
      </div>
      <Transport session={session} />
      {report && <ReportOverlay session={session} onClose={() => setReport(false)} select={select} setView={setView} />}
    </div>
  );
}
