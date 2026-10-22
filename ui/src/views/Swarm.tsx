import { useEffect, useMemo, useRef, useState } from "react";
import type { ViewProps } from "../components/RunView";
import { Sheet } from "../components/Sheet";
import { TaskList } from "../components/TaskList";
import { Key, Legend, ViewToolbar } from "../components/ViewToolbar";
import { eventSummary, kindClass } from "../components/Ticker";
import { reducedMotion, workerVars } from "../engine/colors";
import type { BeatKind } from "../engine/director";
import { fmtNum, h8, roleLabel, taskLabel } from "../engine/format";
import type { RunModel } from "../engine/indexes";
import { useMobile } from "../hooks";
import { recentCaptions } from "./swarm3d/narrate";

type Manager = import("./swarm3d/scene").SceneManager;

const KIND_TO_EVENT: Partial<Record<BeatKind, string>> = {
  claim: "claimed", think: "llm_call", tool: "tool_call", compute: "completed", verify: "completed", refute: "dead",
  retry: "failed_retry", expired: "lease_expired", dead: "dead", stale: "stale_rejected", anchor: "completed",
  report: "completed", pool: "completed", judge: "completed", challenge: "failed_retry", defend: "completed",
  submit: "task_submitted", run: "run_created", kill: "killed",
};

function Narration({ props, inline = false }: { props: ViewProps; inline?: boolean }) {
  const { session, index, select } = props;
  const m = session.model;
  const items = useMemo(() => recentCaptions(m, session.director, index, 5), [m, session.director, index, session.version]); // eslint-disable-line react-hooks/exhaustive-deps
  // screen readers hear the newest step, at most every few seconds, so playback does not flood them
  const [spoken, setSpoken] = useState("");
  const [openState, setOpen] = useState(() => window.innerWidth >= 860); // phones start on the newest line only
  const open = inline || openState; // the 2D summary always lists the recent steps
  const last = useRef(0);
  useEffect(() => {
    const now = Date.now();
    if (items[0] && now - last.current > 2500) {
      last.current = now;
      setSpoken(items[0].text);
    }
  }, [items]);
  return (
    <div className={`narration ${open ? "" : "collapsed"} ${inline ? "inline" : ""}`} aria-label="What the swarm is doing">
      <div className="nar-head">
        <span className="kicker">What's happening</span>
        {!inline && (
          <button className="btn icon ghost nar-toggle" onClick={() => setOpen(!open)} aria-expanded={open} aria-label={open ? "Show only the newest step" : "Show recent steps"} title={open ? "Show only the newest step" : "Show recent steps"}>
            <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
              <path d={open ? "M3.5 8.5 7 5l3.5 3.5" : "M3.5 5.5 7 9l3.5-3.5"} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </button>
        )}
      </div>
      <ol>
        {items.map((x, k) => (
          <li key={x.i} style={{ opacity: 1 - k * 0.14 }}>
            <button className="nar-row" title={x.text} onClick={() => (m.task[x.i] >= 0 ? select({ type: "task", ti: m.task[x.i] }) : select({ type: "event", i: x.i }))}>
              <span className={`kind ${kindClass(KIND_TO_EVENT[x.kind] ?? "other")}`} aria-hidden="true" />
              <span className="nar-text">{x.text}</span>
            </button>
          </li>
        ))}
        {!items.length && <li className="muted small">Press play to watch the swarm.</li>}
      </ol>
      <div className="sr-only" aria-live="polite">
        {spoken}
      </div>
    </div>
  );
}

/** The task a worker holds at event i (its open attempt), or -1. */
function heldBy(m: RunModel, w: number, i: number): number {
  const segs = m.workerSegments[w] ?? [];
  let lo = 0;
  let hi = segs.length - 1;
  let k = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (m.segments[segs[mid]].start <= i) {
      k = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  if (k < 0) return -1;
  const sg = m.segments[segs[k]];
  return sg.end < 0 || sg.end > i ? sg.task : -1;
}

/** Phones: what each worker is doing at the playhead, as a list instead of stations in a scene. */
function WorkerList({ session, index, select }: ViewProps) {
  const m = session.model;
  const vars = workerVars(m.workers);
  const num = (w: number) => parseInt(/(\d+)$/.exec(m.workers[w])?.[1] ?? "0", 10);
  const order = m.workers.map((_, w) => w).sort((a, b) => Number(m.workers[a].startsWith("anchor")) - Number(m.workers[b].startsWith("anchor")) || num(a) - num(b));
  return (
    <section className="sw-workers" aria-label="Workers at the playhead">
      <div className="kicker">Workers</div>
      <ul>
        {order.map((w) => {
          const ti = heldBy(m, w, index);
          const t = ti >= 0 ? m.tasks[ti] : null;
          let done = 0;
          for (const g of m.workerSegments[w] ?? []) {
            const sg = m.segments[g];
            if (sg.outcome === "done" && sg.end >= 0 && sg.end <= index) done++;
          }
          return (
            <li key={w}>
              <button className="sw-worker" onClick={() => select({ type: "worker", w })} style={{ "--c": `var(${vars[w]})` } as React.CSSProperties}>
                <span className="wchip sw-name">{m.workers[w]}</span>
                <span className={`sw-doing ${t ? "" : "muted"}`}>{t ? `${roleLabel(t.role)} · ${taskLabel(t)}` : "idle"}</span>
                <span className="num muted sw-done">{fmtNum(done)} done</span>
              </button>
            </li>
          );
        })}
        {!order.length && <li className="muted">No worker has joined yet.</li>}
      </ul>
    </section>
  );
}

/** Phones: the newest blocks on the chain at the playhead, each opening its event. */
function LatestBlocks({ session, index, select }: ViewProps) {
  const m = session.model;
  const rows: number[] = [];
  for (let i = index; i >= 0 && rows.length < 6; i--) rows.push(i);
  return (
    <section className="sw-blocks" aria-label="Latest ledger blocks at the playhead">
      <div className="kicker">Latest blocks</div>
      <ul>
        {rows.map((i) => (
          <li key={i}>
            <button className="sw-block" onClick={() => select({ type: "event", i })}>
              <span className="mono sw-seq">#{m.seq[i]}</span>
              <span className={`kind ${kindClass(m.kindName(i))}`}>{m.kindName(i).replace("_", " ")}</span>
              <span className="sw-sum muted">{eventSummary(m, i) || h8(m.h[i])}</span>
            </button>
          </li>
        ))}
        {!rows.length && <li className="muted">No block yet: press play.</li>}
      </ul>
    </section>
  );
}

// phones remember 2D summary or 3D stage per browser; storage can be missing or throw (private mode, blocked)
const MODE_KEY = "swarm-ui:swarm-3d";
function load3d(): boolean {
  try {
    return localStorage.getItem(MODE_KEY) === "1";
  } catch {
    return false;
  }
}
function save3d(on: boolean) {
  try {
    localStorage.setItem(MODE_KEY, on ? "1" : "0");
  } catch {
    /* storage unavailable: the choice lasts until the page closes */
  }
}

export function SwarmView(props: ViewProps) {
  const mobile = useMobile();
  const [want3d, setWant3dState] = useState(load3d);
  const setWant3d = (on: boolean) => {
    setWant3dState(on);
    save3d(on);
  };
  // phones get the 2D summary; three.js loads only when someone asks for the 3D stage
  if (mobile && !want3d)
    return (
      <div className="swarm swarm-2d">
        <ViewToolbar>
          <button className="btn small" onClick={() => setWant3d(true)}>
            Open 3D
          </button>
        </ViewToolbar>
        <div className="sw-summary">
          <Narration props={props} inline />
          <WorkerList {...props} />
          <section className="sw-tasks" aria-label="Tasks at the playhead">
            <div className="kicker">Tasks</div>
            <TaskList {...props} label="Tasks at the playhead" />
          </section>
          <LatestBlocks {...props} />
          <p className="small dim sw-note">
            The 3D stage shows the same run as a scene: tasks fly from the pool to workers, and blocks drop onto the hash chain.{" "}
            <button className="link-btn" onClick={() => setWant3d(true)}>
              Open 3D
            </button>
          </p>
        </div>
      </div>
    );
  return <SwarmStage {...props} compact={mobile} onClose2d={mobile ? () => setWant3d(false) : undefined} />;
}

function SwarmStage(props: ViewProps & { compact: boolean; onClose2d?: () => void }) {
  const { session, index, selected, select, setView, compact, onClose2d } = props;
  const stage = useRef<HTMLDivElement>(null);
  const mgr = useRef<Manager | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "nogl" | "error" | "stale">("loading");
  const [tasksOpen, setTasksOpen] = useState(false);
  const [err, setErr] = useState("");
  const [hover, setHover] = useState<string | null>(null);
  const [orbit, setOrbit] = useState(!reducedMotion());
  const selectRef = useRef(select);
  selectRef.current = select;

  useEffect(() => {
    let alive = true;
    import("./swarm3d/scene").then(
      ({ SceneManager, webglAvailable }) => {
        if (!alive || !stage.current) return;
        if (!webglAvailable()) {
          setState("nogl");
          return;
        }
        try {
          mgr.current = new SceneManager(stage.current, { session, select: (s) => selectRef.current(s), onHover: setHover, compact });
          (window as unknown as { __swarmScene?: Manager }).__swarmScene = mgr.current;
          setState("ready");
        } catch (e) {
          setErr(String((e as Error).message ?? e));
          setState("error");
        }
      },
      (e) => {
        // the scene's chunk did not load: almost always a tab opened before ui/dist was rebuilt in place
        if (!alive) return;
        setErr(String((e as Error).message ?? e));
        setState("stale");
      },
    );
    return () => {
      alive = false;
      mgr.current?.dispose();
      mgr.current = null;
    };
  }, [session, compact]);

  useEffect(() => {
    if (!tasksOpen) return;
    const on = (e: KeyboardEvent) => e.key === "Escape" && !selected && setTasksOpen(false);
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [tasksOpen, selected]);

  // at the end of a finished run nothing moves and nothing waits: say where the details are
  const m = session.model;
  const finished = (!session.live || session.stream === "ended") && m.state.terminal && session.clock.atEnd;
  const allDone = finished && index >= 0 && tasksInFlight(m, index) === 0;

  return (
    <div className="swarm">
      <ViewToolbar>
        <button className={`btn small ${compact ? "" : "ghost"} toggle ${tasksOpen ? "on" : ""}`} aria-pressed={tasksOpen} onClick={() => setTasksOpen(!tasksOpen)} title="Running, retrying and finished tasks at the playhead, with search">
          Tasks
        </button>
        {onClose2d && (
          <button className="btn small" onClick={onClose2d} title="Back to the summary">
            2D summary
          </button>
        )}
        <button className="btn small ghost" onClick={() => mgr.current?.resetView()} disabled={state !== "ready"} title="Back to the starting camera">
          {compact ? "Reset" : "Reset view"}
        </button>
        {!compact && (
          <button
            className={`btn small ghost toggle ${orbit ? "on" : ""}`}
            aria-pressed={orbit}
            onClick={() => {
              mgr.current?.setAutoRotate(!orbit);
              setOrbit(!orbit);
            }}
            disabled={state !== "ready" || reducedMotion()}
          >
            Auto-orbit
          </button>
        )}
        <Legend label="Swarm legend">
          <div className="kicker">The stage</div>
          <Key glyph={<i className="g g-pending" />}>task waiting in the pool</Key>
          <Key glyph={<i className="g g-claimed" />}>task at a worker (worker's color)</Key>
          <Key glyph={<i className="g g-done" />}>done</Key>
          <Key glyph={<i className="g g-dead" />}>refuted or failed</Key>
          <Key glyph={<i className="g" style={{ background: "var(--w7)" }} />}>block on the chain, violet once anchored</Key>
          <div className="kicker">Controls</div>
          <p className="small dim">Drag to orbit, scroll to zoom, right-drag to pan. Click a cube, station or block for its details, or pick a task from Tasks.</p>
        </Legend>
      </ViewToolbar>
      <div className={`swarm-stage ${compact ? "compact" : ""}`} ref={stage}>
        {state === "loading" && <div className="empty"><p className="muted">Loading the 3D stage…</p></div>}
        {(state === "nogl" || state === "error" || state === "stale") && (
          <div className="empty">
            <div className="box">
              <h2>{state === "nogl" ? "This browser can't draw 3D (WebGL is off)" : state === "stale" ? "The 3D stage could not load" : "The 3D stage could not start"}</h2>
              <p>
                {state === "nogl"
                  ? "The narration below still follows the swarm, and the other views show the same run in 2D."
                  : state === "stale"
                    ? "The UI on the server was probably updated after this page opened. Reload to get the new version."
                    : err}
              </p>
              {state === "stale" && <p className="tiny muted">{err}</p>}
              <div className="row" style={{ justifyContent: "center" }}>
                {state === "stale" && (
                  <button className="btn primary" onClick={() => window.location.reload()}>
                    Reload
                  </button>
                )}
                <button className="btn" onClick={() => setView?.("dag")}>
                  Task DAG
                </button>
                <button className="btn" onClick={() => setView?.("ledger")}>
                  Ledger
                </button>
              </div>
            </div>
          </div>
        )}
        <Narration props={props} />
        {hover && <div className="hover-tag" aria-hidden="true">{hover}</div>}
        {allDone && !tasksOpen && state === "ready" && (
          <div className="sw-hint" role="status">
            All tasks done: scrub back, or{" "}
            <button className="link-btn" onClick={() => setTasksOpen(true)}>
              pick a task from the list
            </button>
          </div>
        )}
        {tasksOpen && !compact && (
          <aside className="tasks-panel" aria-label="Tasks">
            <div className="tp-head">
              <span className="kicker">Tasks at the playhead</span>
              <button className="btn icon ghost" onClick={() => setTasksOpen(false)} aria-label="Close tasks">
                ✕
              </button>
            </div>
            <TaskList {...props} />
          </aside>
        )}
      </div>
      {tasksOpen && compact && (
        <Sheet label="Tasks" onClose={() => setTasksOpen(false)} className="tasks-sheet">
          <TaskList {...props} onPicked={() => setTasksOpen(false)} />
        </Sheet>
      )}
    </div>
  );
}

/** Tasks waiting, running or waiting to retry at event i. */
function tasksInFlight(m: RunModel, i: number): number {
  const c = m.counts(i);
  return c.pending + c.claimed + c.retry;
}
