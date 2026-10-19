import { useEffect, useMemo, useRef, useState } from "react";
import type { ViewProps } from "../components/RunView";
import { Key, Legend, ViewToolbar } from "../components/ViewToolbar";
import { kindClass } from "../components/Ticker";
import { reducedMotion } from "../engine/colors";
import type { BeatKind } from "../engine/director";
import { recentCaptions } from "./swarm3d/narrate";

type Manager = import("./swarm3d/scene").SceneManager;

const KIND_TO_EVENT: Partial<Record<BeatKind, string>> = {
  claim: "claimed", think: "llm_call", tool: "tool_call", compute: "completed", verify: "completed", refute: "dead",
  retry: "failed_retry", expired: "lease_expired", dead: "dead", stale: "stale_rejected", anchor: "completed",
  report: "completed", pool: "completed", judge: "completed", challenge: "failed_retry", defend: "completed",
  submit: "task_submitted", run: "run_created", kill: "killed",
};

function Narration({ props }: { props: ViewProps }) {
  const { session, index, select } = props;
  const m = session.model;
  const items = useMemo(() => recentCaptions(m, session.director, index, 5), [m, session.director, index, session.version]); // eslint-disable-line react-hooks/exhaustive-deps
  // screen readers hear the newest step, at most every few seconds, so playback does not flood them
  const [spoken, setSpoken] = useState("");
  const [open, setOpen] = useState(() => window.innerWidth >= 860); // phones start on the newest line only
  const last = useRef(0);
  useEffect(() => {
    const now = Date.now();
    if (items[0] && now - last.current > 2500) {
      last.current = now;
      setSpoken(items[0].text);
    }
  }, [items]);
  return (
    <div className={`narration ${open ? "" : "collapsed"}`} aria-label="What the swarm is doing">
      <div className="nar-head">
        <span className="kicker">What's happening</span>
        <button className="btn icon ghost nar-toggle" onClick={() => setOpen(!open)} aria-expanded={open} aria-label={open ? "Show only the newest step" : "Show recent steps"} title={open ? "Show only the newest step" : "Show recent steps"}>
          <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
            <path d={open ? "M3.5 8.5 7 5l3.5 3.5" : "M3.5 5.5 7 9l3.5-3.5"} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
        </button>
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

export function SwarmView(props: ViewProps) {
  const { session, select, setView } = props;
  const stage = useRef<HTMLDivElement>(null);
  const mgr = useRef<Manager | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "nogl" | "error">("loading");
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
          mgr.current = new SceneManager(stage.current, { session, select: (s) => selectRef.current(s), onHover: setHover });
          (window as unknown as { __swarmScene?: Manager }).__swarmScene = mgr.current;
          setState("ready");
        } catch (e) {
          setErr(String((e as Error).message ?? e));
          setState("error");
        }
      },
      (e) => {
        if (!alive) return;
        setErr(String((e as Error).message ?? e));
        setState("error");
      },
    );
    return () => {
      alive = false;
      mgr.current?.dispose();
      mgr.current = null;
    };
  }, [session]);

  return (
    <div className="swarm">
      <ViewToolbar>
        <button className="btn small ghost" onClick={() => mgr.current?.resetView()} disabled={state !== "ready"} title="Back to the starting camera">
          Reset view
        </button>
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
        <Legend label="Swarm legend">
          <div className="kicker">The stage</div>
          <Key glyph={<i className="g g-pending" />}>task waiting in the pool</Key>
          <Key glyph={<i className="g g-claimed" />}>task at a worker (worker's color)</Key>
          <Key glyph={<i className="g g-done" />}>done</Key>
          <Key glyph={<i className="g g-dead" />}>refuted or failed</Key>
          <Key glyph={<i className="g" style={{ background: "var(--w7)" }} />}>block on the chain, violet once anchored</Key>
          <div className="kicker">Controls</div>
          <p className="small dim">Drag to orbit, scroll to zoom, right-drag to pan. Click a cube, station or block for its details.</p>
        </Legend>
      </ViewToolbar>
      <div className="swarm-stage" ref={stage}>
        {state === "loading" && <div className="empty"><p className="muted">Loading the 3D stage…</p></div>}
        {(state === "nogl" || state === "error") && (
          <div className="empty">
            <div className="box">
              <h2>{state === "nogl" ? "This browser can't draw 3D (WebGL is off)" : "The 3D stage could not start"}</h2>
              <p>{state === "nogl" ? "The narration below still follows the swarm, and the other views show the same run in 2D." : err}</p>
              <div className="row" style={{ justifyContent: "center" }}>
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
      </div>
    </div>
  );
}
