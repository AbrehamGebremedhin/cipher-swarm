import { scaleLinear } from "d3-scale";
import { useEffect, useMemo, useRef, useState } from "react";
import type { ViewProps } from "../components/RunView";
import { reducedMotion, token, withAlpha, workerColors, workerVars } from "../engine/colors";
import { fmtClock, fmtDuration, roleLabel, taskLabel } from "../engine/format";
import type { Outcome, Segment } from "../engine/indexes";
import { prepCanvas, useSize } from "../hooks";
import { Key, Legend, ViewToolbar } from "../components/ViewToolbar";

const WIDE_GUTTER = 168;
const NARROW_GUTTER = 112;
const AXIS = 26;
const OUTCOME_LABEL: Record<Outcome, string> = {
  open: "running",
  done: "completed",
  retry: "failed, will retry",
  expired: "lease expired (worker lost)",
  dead: "failed for good",
  stale: "stale",
};

type Domain = "all" | "recent";

export function Lanes({ session, index, selected, select }: ViewProps) {
  const m = session.model;
  const [box, size] = useSize<HTMLDivElement>();
  const canvas = useRef<HTMLCanvasElement>(null);
  const [domain, setDomain] = useState<Domain>(session.live ? "recent" : "all");
  const [hover, setHover] = useState<{ seg: number; x: number; y: number } | null>(null);
  const nW = m.workers.length;
  const tNow = index >= 0 ? m.t[index] : 0;

  // lanes: work workers by number, anchor worker(s) last
  const order = useMemo(() => {
    const ids = m.workers.map((_, w) => w);
    const num = (w: number) => parseInt(/(\d+)$/.exec(m.workers[w])?.[1] ?? "0", 10);
    return ids.sort((a, b) => Number(m.workers[a].startsWith("anchor")) - Number(m.workers[b].startsWith("anchor")) || num(a) - num(b));
  }, [m, nW]);

  // phones: a narrower label column leaves the bars room; desktop keeps the full one
  const GUTTER = size.w > 0 && size.w < 520 ? NARROW_GUTTER : WIDE_GUTTER;
  const plotW = Math.max(10, size.w - GUTTER - 36);
  const laneH = Math.max(30, Math.min(76, (size.h - AXIS - 12) / Math.max(1, order.length)));
  const recentSpan = Math.max(1, Math.min(90, m.duration * 0.12));
  const [d0, d1] = domain === "all" ? [0, Math.max(m.duration, 1e-3)] : [Math.max(0, tNow - recentSpan * 0.85), Math.max(tNow + recentSpan * 0.15, recentSpan)];
  const x = scaleLinear().domain([d0, d1]).range([GUTTER, GUTTER + plotW]);

  const selTi = selected?.type === "task" ? selected.ti : -1;
  const selW = selected?.type === "worker" ? selected.w : -1;

  useEffect(() => {
    const ctx = prepCanvas(canvas.current, size.w, size.h);
    if (!ctx) return;
    const colors = workerColors(m.workers);
    const still = reducedMotion();
    const top = 6;
    // axis + gridlines
    const ticks = x.ticks(Math.max(2, Math.floor(plotW / 110)));
    ctx.font = `400 11px ${token("--font-mono")}`;
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (const tk of ticks) {
      const px = Math.round(x(tk)) + 0.5;
      ctx.fillStyle = "rgba(255,255,255,0.045)";
      ctx.fillRect(px, top, 1, order.length * laneH);
      ctx.fillStyle = token("--muted");
      ctx.fillText(fmtClock(tk), px, top + order.length * laneH + 8);
    }
    ctx.fillStyle = token("--baseline");
    ctx.fillRect(GUTTER, top + order.length * laneH, plotW, 1);

    ctx.save();
    ctx.beginPath();
    ctx.rect(GUTTER, 0, plotW + 1, size.h);
    ctx.clip();
    order.forEach((w, li) => {
      const y0 = top + li * laneH;
      const barH = Math.max(10, laneH * 0.48);
      const by = y0 + (laneH - barH) / 2;
      if (li % 2 === 0) {
        ctx.fillStyle = "rgba(255,255,255,0.02)";
        ctx.fillRect(GUTTER, y0, plotW, laneH);
      }
      const c = colors[w];
      for (const si of m.workerSegments[w]) {
        const sg = m.segments[si];
        if (sg.start > index) break;
        const t0 = m.t[sg.start];
        const closed = sg.end >= 0 && sg.end <= index;
        const t1 = closed ? m.t[sg.end] : tNow;
        if (t1 < d0 || t0 > d1) continue;
        const xa = x(t0);
        const xb = Math.max(xa + 1.5, x(t1));
        const wpx = xb - xa;
        const outcome: Outcome = closed ? sg.outcome : "open";
        const hl = sg.task === selTi;
        ctx.fillStyle = outcome === "done" || outcome === "open" ? withAlpha(c, hl ? 1 : 0.82) : withAlpha(c, 0.35);
        ctx.fillRect(xa, by, wpx > 3 ? wpx - 1 : wpx, barH); // 1px surface gap between touching bars
        if (outcome === "open") {
          const p = still ? 1 : 0.55 + 0.45 * Math.sin(performance.now() / 200);
          ctx.fillStyle = withAlpha("#ffffff", 0.5 * p);
          ctx.fillRect(xb - 2, by, 2, barH);
        } else if (outcome !== "done") {
          const col = outcome === "retry" ? token("--warning") : outcome === "expired" ? token("--serious") : token("--critical");
          ctx.fillStyle = col;
          const ex = xb - 1;
          if (outcome === "dead") {
            ctx.strokeStyle = col;
            ctx.lineWidth = 2;
            ctx.beginPath();
            ctx.moveTo(ex - 4, by - 4);
            ctx.lineTo(ex + 4, by + 4);
            ctx.moveTo(ex + 4, by - 4);
            ctx.lineTo(ex - 4, by + 4);
            ctx.stroke();
          } else {
            ctx.beginPath();
            ctx.moveTo(ex, by - 1);
            ctx.lineTo(ex + 5, by - 8);
            ctx.lineTo(ex - 5, by - 8);
            ctx.closePath();
            ctx.fill();
          }
        }
        if (hl) {
          ctx.strokeStyle = token("--text-1");
          ctx.lineWidth = 1.5;
          ctx.strokeRect(xa - 1.5, by - 1.5, wpx + 2, barH + 3);
        }
      }
      // ticks: model calls above the bars, tool calls below
      for (const tk of m.workerTicks[w]) {
        if (tk.i > index) break;
        const tt = m.t[tk.i];
        if (tt < d0 || tt > d1) continue;
        const px = Math.round(x(tt)) + 0.5;
        if (tk.kind === "llm") {
          ctx.fillStyle = withAlpha(token("--text-2"), 0.7);
          ctx.fillRect(px - 0.5, by - 5, 1, 4);
        } else if (tk.kind === "tool") {
          ctx.fillStyle = withAlpha(token("--text-2"), 0.7);
          ctx.fillRect(px - 1, by + barH + 2, 2, 2);
        } else {
          ctx.fillStyle = token("--serious");
          ctx.fillRect(px - 1, by - 7, 2, barH + 14);
        }
      }
    });
    ctx.restore();

    // now cursor
    if (tNow >= d0 && tNow <= d1) {
      const px = Math.round(x(tNow));
      ctx.fillStyle = token("--text-1");
      ctx.fillRect(px - 0.5, 0, 1.5, top + order.length * laneH + 4);
      ctx.beginPath();
      ctx.moveTo(px - 5, 0);
      ctx.lineTo(px + 5.5, 0);
      ctx.lineTo(px + 0.25, 6);
      ctx.closePath();
      ctx.fill();
    }
  }, [size, index, d0, d1, order, laneH, selTi, session.version, m, plotW, tNow, x]);

  // keep the "running" edge breathing while something is in flight
  useEffect(() => {
    if (reducedMotion()) return;
    let raf = 0;
    let last = 0;
    const tick = (now: number) => {
      raf = requestAnimationFrame(tick);
      if (now - last > 80) {
        last = now;
        session.touch();
      }
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [session]);

  const hit = (cx: number, cy: number): number => {
    const r = canvas.current!.getBoundingClientRect();
    const px = cx - r.left;
    const py = cy - r.top - 6;
    const li = Math.floor(py / laneH);
    if (li < 0 || li >= order.length || px < GUTTER) return -1;
    const w = order[li];
    const tt = x.invert(px);
    const tol = (d1 - d0) / plotW * 3;
    let best = -1;
    for (const si of m.workerSegments[w]) {
      const sg = m.segments[si];
      if (sg.start > index) break;
      const t0 = m.t[sg.start];
      const t1 = sg.end >= 0 && sg.end <= index ? m.t[sg.end] : tNow;
      if (tt >= t0 - tol && tt <= t1 + tol) best = si;
    }
    return best;
  };

  const vars = workerVars(m.workers);
  const hs: Segment | null = hover ? m.segments[hover.seg] : null;
  const ht = hs ? m.tasks[hs.task] : null;

  return (
    <div className="lanes">
      <ViewToolbar>
        <div className="seg" role="group" aria-label="Time range">
          <button aria-pressed={domain === "all"} onClick={() => setDomain("all")}>
            Whole run
          </button>
          <button aria-pressed={domain === "recent"} onClick={() => setDomain("recent")}>
            Last {fmtDuration(recentSpan)}
          </button>
        </div>
        <Legend label="Workers legend">
          <div className="kicker">Each lane is one worker</div>
          <Key glyph={<i className="g" style={{ background: "var(--w1)", width: 18, height: 8 }} />}>one attempt at a task, in the worker's color</Key>
          <Key glyph={<i className="g g-retry" />}>attempt failed, task will be retried</Key>
          <Key glyph={<i className="g g-expired" />}>lease expired: the worker was lost mid-task</Key>
          <Key glyph={<i className="g g-dead" />}>attempt failed for good</Key>
          <Key glyph={<i className="g" style={{ width: 1, height: 9, background: "var(--text-2)" }} />}>model call (above the bar)</Key>
          <Key glyph={<i className="g" style={{ width: 3, height: 3, background: "var(--text-2)" }} />}>tool call (below the bar)</Key>
        </Legend>
      </ViewToolbar>
      <div className="view-canvas" ref={box}>
        <canvas
          ref={canvas}
          style={{ width: size.w, height: size.h, cursor: hover ? "pointer" : "default", display: "block" }}
          role="img"
          aria-label={`Worker timelines for ${order.length} workers; open a worker's details for its task list.`}
          onPointerMove={(e) => {
            const si = hit(e.clientX, e.clientY);
            const r = box.current!.getBoundingClientRect();
            setHover(si >= 0 ? { seg: si, x: e.clientX - r.left, y: e.clientY - r.top } : null);
          }}
          onPointerLeave={() => setHover(null)}
          onClick={(e) => {
            const si = hit(e.clientX, e.clientY);
            if (si >= 0) select({ type: "task", ti: m.segments[si].task });
          }}
        />
        <div className="lane-labels" style={{ width: GUTTER - 12 }}>
          {order.map((w, li) => {
            let done = 0;
            let current = -1;
            for (const si of m.workerSegments[w]) {
              const sg = m.segments[si];
              if (sg.start > index) break;
              if (sg.end >= 0 && sg.end <= index) {
                if (sg.outcome === "done") done++;
              } else current = sg.task;
            }
            const t = current >= 0 ? m.tasks[current] : null;
            return (
              <button
                key={w}
                className={`lane-label ${selW === w ? "on" : ""}`}
                style={{ top: 6 + li * laneH, height: laneH }}
                onClick={() => select({ type: "worker", w })}
                aria-label={`Worker ${m.workers[w]}: ${done} tasks done${t ? `, running ${t.idem_key}` : ", idle"}`}
              >
                <span className="ll-head">
                  <span className="wchip strong" style={{ ["--c" as string]: `var(${vars[w]})`, color: "var(--text-1)" }}>
                    {m.workers[w]}
                  </span>
                  <span className="small muted num">{done} done</span>
                </span>
                {laneH > 34 && t && <span className="small muted ellipsis">{`${roleLabel(t.role)} · ${taskLabel(t)}`}</span>}
              </button>
            );
          })}
        </div>
        {hs && ht && hover && (
          <div className="tooltip" style={{ left: Math.min(hover.x + 14, size.w - 270), top: Math.min(hover.y + 14, size.h - 130) }} role="tooltip">
            <div className="tt-value">
              {fmtDuration((hs.end >= 0 && hs.end <= index ? m.t[hs.end] : tNow) - m.t[hs.start])}
              <span className="muted small"> · {OUTCOME_LABEL[hs.end >= 0 && hs.end <= index ? hs.outcome : "open"]}</span>
            </div>
            <div className="strong">{roleLabel(ht.role)}</div>
            <div className="dim small">{taskLabel(ht)}</div>
            <div className="small muted">
              attempt {hs.attempt} · fence {hs.fence} · {hs.llm} model call{hs.llm === 1 ? "" : "s"} · {hs.tools} tool call{hs.tools === 1 ? "" : "s"}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
