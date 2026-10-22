import { useCallback, useEffect, useState } from "react";
import { href } from "../App";
import { fmtNum } from "../engine/format";
import type { RunSession } from "../engine/session";
import { useMobile, useSession } from "../hooks";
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

/** Glyphs for the phone tab bar (20px, drawn in currentColor). */
const VIEW_ICON: Record<ViewId, JSX.Element> = {
  swarm: (
    <>
      <circle cx="10" cy="4.5" r="2.3" />
      <circle cx="4.5" cy="14.5" r="2.3" />
      <circle cx="15.5" cy="14.5" r="2.3" />
      <path d="M8.9 6.6 5.6 12.4M11.1 6.6l3.3 5.8M6.8 14.5h6.4" fill="none" />
    </>
  ),
  dag: (
    <>
      <rect x="2" y="3" width="5" height="4" rx="1" />
      <rect x="13" y="3" width="5" height="4" rx="1" />
      <rect x="7.5" y="13" width="5" height="4" rx="1" />
      <path d="M4.5 7v2.5h11V7M10 9.5V13" fill="none" />
    </>
  ),
  lanes: <path d="M3 5h9M3 10h14M3 15h6" fill="none" strokeWidth="2.6" strokeLinecap="round" />,
  ledger: (
    <>
      <rect x="1.8" y="6" width="6.4" height="8" rx="1.4" fill="none" />
      <rect x="11.8" y="6" width="6.4" height="8" rx="1.4" fill="none" />
      <path d="M8.2 10h3.6" fill="none" />
    </>
  ),
  forecast: (
    <>
      <rect x="2.5" y="2.5" width="6.5" height="6.5" rx="1.2" />
      <rect x="11" y="2.5" width="6.5" height="6.5" rx="1.2" opacity=".55" />
      <rect x="2.5" y="11" width="6.5" height="6.5" rx="1.2" opacity=".35" />
      <rect x="11" y="11" width="6.5" height="6.5" rx="1.2" opacity=".8" />
    </>
  ),
};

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

function ChainStatus({ session, compact = false }: { session: RunSession; compact?: boolean }) {
  const m = session.model;
  const v = session.verifier;
  const bad = v.problems.length > 0;
  const failed = !bad && v.error !== null;
  const done = v.verified >= m.length;
  const cls = bad ? "bad" : failed ? "warn" : done ? "good" : "busy";
  const n = `${fmtNum(v.verified)}/${fmtNum(m.length)}`;
  const label = bad
    ? `Chain broken at #${v.problems[0].seq}`
    : failed
      ? "Not verified"
      : done
        ? compact
          ? `Verified ${fmtNum(v.verified)}`
          : `Verified ${n}`
        : `Verifying ${n}`;
  const title = failed
    ? `The browser could not recompute the hashes: ${v.error}`
    : `${fmtNum(v.verified)} of ${fmtNum(m.length)} event hashes recomputed in this browser (SHA-256, the same encoding as cipher_swarm)`;
  return (
    <span className={`chain-status ${cls}`} role="status" title={title}>
      <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true">
        {bad ? (
          <path d="M4.5 4.5l7 7M11.5 4.5l-7 7" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        ) : failed ? (
          <path d="M8 3.5v5.5M8 12v.5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
        ) : done ? (
          <path d="M3.5 8.5l3 3L12.5 5" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round" />
        ) : (
          <path className="spin" d="M8 2.5a5.5 5.5 0 1 1-5.5 5.5" stroke="currentColor" strokeWidth="2" fill="none" strokeLinecap="round" />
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

function RunBar({ session, index, onReport, compact }: { session: RunSession; index: number; onReport: () => void; compact: boolean }) {
  const m = session.model;
  const counts = m.counts(index);
  const visible = m.tasks.length - counts.hidden;
  const tokens = m.tokensAt(index);
  const failed = counts.dead + counts.skipped;
  const hasReport = m.tasks.some((t) => t.role === "synth" && m.viewAt(m.taskIndex.get(t.id)!, m.length - 1)?.view === "done");
  if (compact) {
    // phones: run id and state on one line, progress and the chain check on the next
    const pct = visible ? (100 * counts.done) / visible : 0;
    return (
      <div className="runbar compact">
        <div className="run-id">
          <ModeBadge session={session} />
          <span className="run-name" title={`${session.db} · ${m.runId}`}>
            {m.runId}
          </span>
        </div>
        <div className="run-actions">
          {session.live && session.stream === "ended" && (
            <a className="btn small ghost" href={href.run(session.db, m.runId)}>
              History
            </a>
          )}
          <button className="btn small" onClick={onReport} disabled={!hasReport} title={hasReport ? "Brief, allocation, defense and anchored digests" : "Available once the synthesizer finishes"}>
            Report
          </button>
        </div>
        <div className="rb-progress" title={`${counts.claimed} running, ${counts.retry} retrying, ${failed} failed · ${fmtNum(index + 1)} events · ${fmtNum(tokens)} tokens`}>
          <span className="meter" role="progressbar" aria-label="Tasks done at the playhead" aria-valuemin={0} aria-valuemax={visible} aria-valuenow={counts.done}>
            <span style={{ width: `${pct}%` }} />
          </span>
          <span className="num small">
            {fmtNum(counts.done)}
            <span className="muted">/{fmtNum(visible)} done</span>
          </span>
          {failed > 0 && <span className="num small rb-failed">{fmtNum(failed)} failed</span>}
        </div>
        <ChainStatus session={session} compact />
      </div>
    );
  }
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
  const mobile = useMobile();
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

  // on a phone the drawer is a bottom sheet over the view, so it does not take the side column
  const side = drawer && !mobile ? "drawer" : feed ? "feed" : "none";

  return (
    <div className={`run side-${side}`}>
      <RunBar session={session} index={index} onReport={() => setReport(true)} compact={mobile} />
      <div className="run-body">
        <section className="stage" aria-label="Views">
          <div className="tabrow">
            {!mobile && (
              <div className="view-tabs" role="tablist" aria-label="View">
                {VIEWS.map((v) => (
                  <button key={v.id} role="tab" aria-selected={view === v.id} aria-controls={`view-${v.id}`} id={`tab-${v.id}`} onClick={() => setView(v.id)} title={`${v.label} (${v.key})`}>
                    {v.label}
                  </button>
                ))}
              </div>
            )}
            <div className="tab-tools" ref={setSlot} />
            {(!drawer || mobile) && (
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
        {drawer && !mobile ? <Drawer {...props} onClose={() => setSelected(null)} /> : feed ? <Ticker {...props} /> : null}
      </div>
      <Transport session={session} />
      {mobile && (
        <nav className="tabbar" aria-label="Views">
          <div role="tablist" aria-label="View">
            {VIEWS.map((v) => (
              <button key={v.id} role="tab" aria-selected={view === v.id} aria-controls={`view-${v.id}`} id={`tab-${v.id}`} onClick={() => setView(v.id)}>
                <svg width="20" height="20" viewBox="0 0 20 20" aria-hidden="true" fill="currentColor" stroke="currentColor" strokeWidth="1.6">
                  {VIEW_ICON[v.id]}
                </svg>
                <span>{v.label}</span>
              </button>
            ))}
          </div>
        </nav>
      )}
      {drawer && mobile && <Drawer {...props} sheet onClose={() => setSelected(null)} />}
      {report && <ReportOverlay session={session} onClose={() => setReport(false)} select={select} setView={setView} />}
    </div>
  );
}
