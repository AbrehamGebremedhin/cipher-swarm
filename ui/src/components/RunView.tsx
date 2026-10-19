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
import { ToolbarSlot } from "./ViewToolbar";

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

function ChainStatus({ session }: { session: RunSession }) {
  const m = session.model;
  const v = session.verifier;
  const bad = v.problems.length > 0;
  const done = v.verified >= m.length;
  const cls = bad ? "bad" : done ? "good" : "busy";
  const label = bad ? `Chain broken at #${v.problems[0].seq}` : done ? "Chain verified" : `Verifying ${fmtNum(v.verified)}/${fmtNum(m.length)}`;
  return (
    <span className={`chain-status ${cls}`} role="status" title={`${fmtNum(v.verified)} event hashes recomputed in this browser (SHA-256, the same encoding as cipher_swarm)`}>
      <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true">
        {bad ? (
          <path d="M4.5 4.5l7 7M11.5 4.5l-7 7" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        ) : (
          <path d="M3.5 8.5l3 3L12.5 5" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round" />
        )}
      </svg>
      {label}
    </span>
  );
}

function Stat({ label, value, sub, tone, title }: { label: string; value: string; sub?: string; tone?: string; title?: string }) {
  return (
    <div className={`stat ${tone ?? ""}`} title={title}>
      <span className="stat-value num">
        {value}
        {sub && <span className="stat-sub">{sub}</span>}
      </span>
      <span className="stat-label">{label}</span>
    </div>
  );
}

function ModeBadge({ session }: { session: RunSession }) {
  if (!session.live) return <span className="mode">Replay</span>;
  if (session.stream === "ended") return <span className="mode good">Finished</span>;
  if (session.stream === "reconnecting") return <span className="mode warn">Reconnecting</span>;
  return (
    <span className="mode live">
      <span className="dot" />
      Live
    </span>
  );
}

function RunBar({ session, index, onReport }: { session: RunSession; index: number; onReport: () => void }) {
  const m = session.model;
  const counts = m.counts(index);
  const visible = m.tasks.length - counts.hidden;
  const tokens = m.tokensAt(index);
  const failed = counts.dead + counts.skipped;
  const hasReport = m.tasks.some((t) => t.role === "synth" && m.viewAt(m.taskIndex.get(t.id)!, m.length - 1)?.view === "done");
  return (
    <div className="runbar">
      <div className="run-id">
        <ModeBadge session={session} />
        <span className="run-name" title={`${session.db} · ${m.runId}`}>
          {m.runId}
        </span>
      </div>
      <div className="stats" aria-label="Run state at the playhead">
        <Stat label="done" value={fmtNum(counts.done)} sub={` / ${fmtNum(visible)}`} />
        <Stat label="running" value={fmtNum(counts.claimed)} tone={counts.claimed ? "accent" : ""} />
        <Stat label="retrying" value={fmtNum(counts.retry)} tone={counts.retry ? "warn" : ""} />
        <Stat label="failed" value={fmtNum(failed)} tone={failed ? "bad" : ""} title={`${counts.dead} dead, ${counts.skipped} skipped because a dependency died`} />
        <Stat label="events" value={fmtNum(index + 1)} />
        <Stat label="tokens" value={fmtNum(tokens)} />
      </div>
      <div className="run-actions">
        <ChainStatus session={session} />
        {session.live && session.stream === "ended" && (
          <a className="btn small ghost" href={href.run(session.db, m.runId)}>
            Open in History
          </a>
        )}
        <button className="btn small" onClick={onReport} disabled={!hasReport} title={hasReport ? "Brief, allocation, defense and anchored digests" : "Available once the synthesizer finishes"}>
          Final report
        </button>
      </div>
    </div>
  );
}

function loadFeed(): boolean {
  try {
    const v = localStorage.getItem("swarm-ui:feed");
    if (v === "0" || v === "1") return v === "1";
  } catch {
    /* storage unavailable */
  }
  return typeof window === "undefined" || window.innerWidth >= 860;
}

export function RunView({ session }: { session: RunSession }) {
  useSession(session);
  const [view, setViewState] = useState<ViewId>(loadView);
  const [selected, setSelected] = useState<Selection | null>(null);
  const [report, setReport] = useState(false);
  const [feed, setFeedState] = useState(loadFeed);
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  const index = session.clock.index;
  const setFeed = (on: boolean) => {
    setFeedState(on);
    try {
      localStorage.setItem("swarm-ui:feed", on ? "1" : "0");
    } catch {
      /* storage unavailable */
    }
  };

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

  const side = drawer ? "drawer" : feed ? "feed" : "none";

  return (
    <div className={`run side-${side}`}>
      <RunBar session={session} index={index} onReport={() => setReport(true)} />
      <div className="run-body">
        <section className="stage" aria-label="Views">
          <div className="tabrow">
            <div className="view-tabs" role="tablist" aria-label="View">
              {VIEWS.map((v) => (
                <button key={v.id} role="tab" aria-selected={view === v.id} aria-controls={`view-${v.id}`} id={`tab-${v.id}`} onClick={() => setView(v.id)} title={`${v.label} (${v.key})`}>
                  {v.label}
                </button>
              ))}
            </div>
            <div className="tab-tools" ref={setSlot} />
            {!drawer && (
              <button className={`btn small ghost toggle feed-toggle ${feed ? "on" : ""}`} aria-pressed={feed} onClick={() => setFeed(!feed)} title="Show or hide the event feed">
                <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true">
                  <path d="M3 4h10M3 8h10M3 12h6" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
                </svg>
                Feed
              </button>
            )}
          </div>
          <ToolbarSlot.Provider value={slot}>
            <div className="view" role="tabpanel" id={`view-${view}`} aria-labelledby={`tab-${view}`}>
              {view === "swarm" && <SwarmView {...props} />}
              {view === "dag" && <Dag {...props} />}
              {view === "lanes" && <Lanes {...props} />}
              {view === "ledger" && <Ledger {...props} />}
              {view === "forecast" && <ForecastView {...props} />}
            </div>
          </ToolbarSlot.Provider>
        </section>
        {drawer ? <Drawer {...props} onClose={() => setSelected(null)} /> : feed ? <Ticker {...props} /> : null}
      </div>
      <Transport session={session} />
      {report && <ReportOverlay session={session} onClose={() => setReport(false)} select={select} setView={setView} />}
    </div>
  );
}
