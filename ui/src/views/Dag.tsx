import { useEffect, useMemo, useRef, useState } from "react";
import type { ViewProps } from "../components/RunView";
import { reducedMotion, token, withAlpha, workerColors } from "../engine/colors";
import { NODE, PITCH, ROW, layoutDag, type Layout } from "../engine/dagLayout";
import { fmtDuration, roleLabel, taskLabel } from "../engine/format";
import type { RunModel, Transition, View } from "../engine/indexes";
import { prepCanvas, useSize } from "../hooks";
import { Key, Legend, ViewToolbar } from "../components/ViewToolbar";

interface Xform {
  s: number;
  tx: number;
  ty: number;
}

const STATE_ORDER: View[] = ["done", "claimed", "retry", "pending", "dead", "skipped"];
const STATE_LABEL: Record<View, string> = { hidden: "not yet planned", pending: "pending", claimed: "running", retry: "retry pending", done: "done", dead: "dead", skipped: "skipped" };

function fit(l: Layout, w: number, h: number): Xform {
  const s = Math.max(0.3, Math.min(3, (w - 24) / l.width, (h - 20) / l.height));
  return { s, tx: Math.max(8, (w - l.width * s) / 2), ty: 8 };
}

/** Draws one task glyph centered at (x, y): shape carries state, so color is never the only cue. */
function glyph(ctx: CanvasRenderingContext2D, v: View, x: number, y: number, r: number, color: string, lw: number) {
  const h = r / 2;
  ctx.lineWidth = lw;
  switch (v) {
    case "pending":
      ctx.strokeStyle = token("--faint");
      ctx.strokeRect(x - h + lw / 2, y - h + lw / 2, r - lw, r - lw);
      break;
    case "claimed":
      ctx.fillStyle = color;
      ctx.fillRect(x - h, y - h, r, r);
      break;
    case "done":
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.arc(x, y, h * 0.92, 0, Math.PI * 2);
      ctx.fill();
      break;
    case "retry":
      ctx.fillStyle = token("--warning");
      ctx.beginPath();
      ctx.moveTo(x, y - h);
      ctx.lineTo(x + h, y + h);
      ctx.lineTo(x - h, y + h);
      ctx.closePath();
      ctx.fill();
      break;
    case "dead":
      ctx.strokeStyle = token("--critical");
      ctx.lineWidth = lw * 2;
      ctx.beginPath();
      ctx.moveTo(x - h, y - h);
      ctx.lineTo(x + h, y + h);
      ctx.moveTo(x + h, y - h);
      ctx.lineTo(x - h, y + h);
      ctx.stroke();
      break;
    case "skipped":
      ctx.fillStyle = token("--faint");
      ctx.fillRect(x - h, y - lw, r, lw * 2);
      break;
  }
}

function DagLegend() {
  const items: [View, string][] = [
    ["pending", "waiting for its dependencies"],
    ["claimed", "running (in its worker's color, pulsing)"],
    ["done", "done"],
    ["retry", "failed, will retry"],
    ["dead", "failed for good"],
    ["skipped", "skipped: a dependency died"],
  ];
  return (
    <Legend label="Task graph legend">
      <div className="kicker">Task state</div>
      {items.map(([v, label]) => (
        <Key key={v} glyph={<i className={`g g-${v}`} />}>
          {label}
        </Key>
      ))}
      <div className="kicker">Reading it</div>
      <p className="small dim">Columns are the swarm's stages left to right, rows are symbols. Lines are dependencies: hover a task to trace what it needs and what it feeds. Scroll to zoom, drag to pan.</p>
    </Legend>
  );
}

function StageTable({ m, layout, index }: { m: RunModel; layout: Layout; index: number }) {
  const rows = layout.columns.map((c, ci) => {
    const counts: Record<View, number> = { hidden: 0, pending: 0, claimed: 0, retry: 0, done: 0, dead: 0, skipped: 0 };
    m.tasks.forEach((_, ti) => {
      if (layout.col[ti] === ci) counts[m.viewAt(ti, index)?.view ?? "hidden"]++;
    });
    return { c, counts, total: Object.values(counts).reduce((a, b) => a + b, 0) };
  });
  return (
    <div className="stage-table">
      <table className="data">
        <caption className="sr-only">Tasks per stage at the playhead</caption>
        <thead>
          <tr>
            <th scope="col">Stage</th>
            <th scope="col">Progress</th>
            {STATE_ORDER.map((s) => (
              <th key={s} scope="col" className="r">
                {STATE_LABEL[s]}
              </th>
            ))}
            <th scope="col" className="r">
              Total
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ c, counts, total }) => (
            <tr key={c.id}>
              <th scope="row" className="strong">
                {c.label} {c.sub && <span className="muted small">{c.sub}</span>}
              </th>
              <td style={{ width: "40%" }}>
                <div className="stackbar" aria-hidden="true">
                  {STATE_ORDER.map((s) =>
                    counts[s] ? <span key={s} className={`sb-${s}`} style={{ flexGrow: counts[s] }} title={`${STATE_LABEL[s]}: ${counts[s]}`} /> : null,
                  )}
                </div>
              </td>
              {STATE_ORDER.map((s) => (
                <td key={s} className="r num">
                  {counts[s] || <span className="faint">0</span>}
                </td>
              ))}
              <td className="r num">{total - counts.hidden}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Dag({ session, index, selected, select }: ViewProps) {
  const m = session.model;
  const nTasks = m.tasks.length;
  const layout = useMemo(() => layoutDag(m.tasks, m.meta as never), [m, nTasks]);
  const edges = useMemo(() => {
    const from: number[] = [];
    const to: number[] = [];
    m.tasks.forEach((t, ti) => {
      for (const d of t.deps) {
        const di = m.taskIndex.get(d);
        if (di !== undefined) {
          from.push(di);
          to.push(ti);
        }
      }
    });
    return { from, to };
  }, [m, nTasks]);
  const grid = useMemo(() => {
    const g = new Map<string, number>();
    for (let i = 0; i < nTasks; i++) g.set(`${Math.round(layout.x[i] / PITCH)}|${Math.round(layout.y[i] / ROW)}`, i);
    return g;
  }, [layout, nTasks]);

  const [box, size] = useSize<HTMLDivElement>();
  const canvas = useRef<HTMLCanvasElement>(null);
  const [xf, setXf] = useState<Xform | null>(null);
  const [hover, setHover] = useState<{ ti: number; x: number; y: number } | null>(null);
  // on a phone the graph is too dense to read: start with the per-stage table
  const [mode, setMode] = useState<"nodes" | "stages">(() => (typeof window !== "undefined" && window.innerWidth < 700 ? "stages" : "nodes"));
  const drag = useRef<{ x: number; y: number; moved: boolean; start: Xform } | null>(null);
  const t = xf ?? fit(layout, size.w, size.h);

  const selTi = selected?.type === "task" ? selected.ti : -1;
  const focusTi = hover?.ti ?? selTi;

  // ancestors + descendants of the focused task
  const focus = useMemo(() => {
    if (focusTi < 0) return null;
    const set = new Set<number>([focusTi]);
    const deps = m.dependents();
    const up = [focusTi];
    while (up.length) {
      const k = up.pop()!;
      for (const d of m.tasks[k].deps) {
        const di = m.taskIndex.get(d);
        if (di !== undefined && !set.has(di)) {
          set.add(di);
          up.push(di);
        }
      }
    }
    const down = [focusTi];
    while (down.length) {
      const k = down.pop()!;
      for (const c of deps[k])
        if (!set.has(c)) {
          set.add(c);
          down.push(c);
        }
    }
    return set;
  }, [focusTi, m, nTasks]);

  const live = useRef({ index, t, focus, selTi, hover: hover?.ti ?? -1, layout, edges, size });
  live.current = { index, t, focus, selTi, hover: hover?.ti ?? -1, layout, edges, size };
  const dirty = useRef(true);
  useEffect(() => {
    dirty.current = true;
  }, [index, t.s, t.tx, t.ty, focus, selTi, layout, size, session.version, mode]);

  useEffect(() => {
    if (mode !== "nodes") return;
    let raf = 0;
    const still = reducedMotion();
    const draw = (now: number) => {
      raf = requestAnimationFrame(draw);
      const L = live.current;
      const animating = !still && m.length > 0;
      if (!dirty.current && !animating) return;
      dirty.current = false;
      const ctx = prepCanvas(canvas.current, L.size.w, L.size.h);
      if (!ctx) return;
      const { s, tx, ty } = L.t;
      const lay = L.layout;
      const i = L.index;
      const tNow = i >= 0 ? m.t[i] : 0;
      // run-seconds that read as "just happened": under a second of wall time, never more than 1/40 of the run
      const flashWin = Math.max(0.02, Math.min(session.clock.rate() * 0.9, m.duration / 40));
      const wc = workerColors(m.workers);
      const done = token("--done");

      const trs: (Transition | null)[] = new Array(nTasks);
      let anyMotion = false;
      for (let ti = 0; ti < nTasks; ti++) trs[ti] = m.viewAt(ti, i);

      ctx.save();
      ctx.translate(tx, ty);
      ctx.scale(s, s);
      // column bands
      lay.columns.forEach((c, ci) => {
        ctx.fillStyle = ci % 2 ? "rgba(255,255,255,0.012)" : "rgba(255,255,255,0.026)";
        ctx.fillRect(c.x0 - 6, 50, c.x1 - c.x0 + 12, lay.height - 50);
      });
      ctx.fillStyle = token("--baseline");
      ctx.fillRect(lay.columns[0].x0 - 6, lay.bandY - 9, lay.width - lay.columns[0].x0, 1 / s);

      // edges
      const { from, to } = L.edges;
      const ew = 1 / s;
      ctx.lineWidth = ew;
      const curve = (a: number, b: number) => {
        const x1 = lay.x[a] + NODE / 2;
        const y1 = lay.y[a];
        const x2 = lay.x[b] - NODE / 2;
        const y2 = lay.y[b];
        const mx = (x1 + x2) / 2;
        ctx.moveTo(x1, y1);
        ctx.bezierCurveTo(mx, y1, mx, y2, x2, y2);
      };
      ctx.strokeStyle = withAlpha(token("--text-2"), L.focus ? 0.025 : 0.05);
      ctx.beginPath();
      for (let k = 0; k < from.length; k++) if (trs[from[k]] && trs[to[k]]) curve(from[k], to[k]);
      ctx.stroke();
      // flow: edges out of tasks that just completed light up
      const accent = token("--accent");
      for (let k = 0; k < from.length; k++) {
        const a = trs[from[k]];
        if (!a || a.view !== "done" || !trs[to[k]]) continue;
        const age = tNow - m.t[a.i];
        if (age < 0 || age > flashWin) continue;
        anyMotion = true;
        ctx.strokeStyle = withAlpha(accent, 0.65 * (1 - age / flashWin));
        ctx.beginPath();
        curve(from[k], to[k]);
        ctx.stroke();
      }
      if (L.focus) {
        ctx.strokeStyle = withAlpha(token("--text-1"), 0.55);
        ctx.lineWidth = 1.3 / s;
        ctx.beginPath();
        for (let k = 0; k < from.length; k++) if (L.focus.has(from[k]) && L.focus.has(to[k]) && trs[from[k]] && trs[to[k]]) curve(from[k], to[k]);
        ctx.stroke();
      }

      // nodes
      const pulse = still ? 0.5 : 0.5 + 0.5 * Math.sin(now / 260);
      const lw = Math.max(0.8 / s, 0.9);
      for (let ti = 0; ti < nTasks; ti++) {
        const tr = trs[ti];
        if (!tr) continue;
        const x = lay.x[ti];
        const y = lay.y[ti];
        const dim = L.focus && !L.focus.has(ti);
        ctx.globalAlpha = dim ? 0.22 : 1;
        const color = tr.view === "claimed" ? wc[tr.worker] ?? token("--accent") : done;
        if (tr.view === "claimed") {
          anyMotion = true;
          ctx.fillStyle = withAlpha(color, 0.18 + 0.22 * pulse);
          ctx.beginPath();
          ctx.arc(x, y, NODE * (0.75 + 0.35 * pulse), 0, Math.PI * 2);
          ctx.fill();
        }
        glyph(ctx, tr.view, x, y, NODE, color, lw);
        const age = tNow - m.t[tr.i];
        if ((tr.view === "done" || tr.view === "retry" || tr.view === "dead") && age >= 0 && age < flashWin) {
          anyMotion = true;
          ctx.strokeStyle = withAlpha(tr.view === "done" ? "#9be3ad" : tr.view === "retry" ? token("--warning") : token("--critical"), 1 - age / flashWin);
          ctx.lineWidth = 1.5 / s;
          ctx.beginPath();
          ctx.arc(x, y, NODE * (0.6 + 0.6 * (age / flashWin)), 0, Math.PI * 2);
          ctx.stroke();
        }
      }
      ctx.globalAlpha = 1;
      for (const ti of [L.selTi, L.hover]) {
        if (ti < 0 || !trs[ti]) continue;
        ctx.strokeStyle = token("--text-1");
        ctx.lineWidth = 1.5 / s;
        ctx.strokeRect(lay.x[ti] - NODE / 2 - 2.5, lay.y[ti] - NODE / 2 - 2.5, NODE + 5, NODE + 5);
      }
      ctx.restore();

      // screen-space text: column headers and row labels
      ctx.textBaseline = "middle";
      ctx.font = `600 11px ${token("--font-ui")}`;
      // narrow columns put their label on one of two staggered lines, left to right, wherever it does not collide
      const lanes: [number, number][][] = [[], []];
      const free = (lane: number, x0: number, x1: number) => lanes[lane].every(([a, b]) => x1 < a - 8 || x0 > b + 8);
      const base = ty + 46 * s;
      for (const c of lay.columns) {
        const cx = tx + ((c.x0 + c.x1) / 2) * s;
        if (cx < -40 || cx > L.size.w + 40) continue;
        const colPx = (c.x1 - c.x0 + 12) * s;
        const w = ctx.measureText(c.label).width;
        ctx.fillStyle = token("--text-2");
        ctx.textAlign = "center";
        if (w + 6 <= colPx) {
          ctx.fillText(c.label, cx, base - (c.sub ? 14 : 4));
          let span = w;
          if (c.sub) {
            ctx.font = `400 10px ${token("--font-ui")}`;
            ctx.fillStyle = token("--muted");
            const sub = ctx.measureText(c.sub).width + 6 <= colPx ? c.sub : c.sub.split(" ")[0];
            span = Math.max(span, ctx.measureText(sub).width);
            ctx.fillText(sub, cx, base - 2);
            ctx.font = `600 11px ${token("--font-ui")}`;
          }
          lanes[0].push([cx - span / 2, cx + span / 2]);
          lanes[1].push([cx - span / 2, cx + span / 2]);
        } else {
          const x0 = cx - w / 2;
          const x1 = cx + w / 2;
          const lane = free(0, x0, x1) ? 0 : free(1, x0, x1) ? 1 : -1;
          if (lane < 0) continue; // the column's tooltip and the Stages table still name it
          ctx.fillText(c.label, cx, lane ? base - 16 : base - 3);
          lanes[lane].push([x0, x1]);
        }
      }
      const rowPx = ROW * s;
      const every = rowPx >= 11 ? 1 : rowPx >= 6 ? 2 : 4;
      ctx.font = `400 ${Math.min(11, Math.max(9, rowPx - 1))}px ${token("--font-mono")}`;
      ctx.textAlign = "right";
      const labelX = Math.max(78, tx + 80 * s);
      if (tx < 0) {
        ctx.fillStyle = withAlpha(token("--bg"), 0.85);
        ctx.fillRect(0, 0, 84, L.size.h);
      }
      lay.rows.forEach((r, k) => {
        if (r.band === "symbol" && k % every) return;
        const y = ty + r.y * s;
        if (y < ty + 50 * s || y > L.size.h) return;
        ctx.fillStyle = r.band === "top" ? token("--muted") : token("--text-2");
        ctx.fillText(r.label, Math.min(labelX, 80), y);
      });
      if (!anyMotion && still) dirty.current = false;
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [m, nTasks, mode, session]);

  // wheel zoom around the pointer (non-passive, so the page does not scroll)
  useEffect(() => {
    const el = canvas.current;
    if (!el) return;
    const on = (e: WheelEvent) => {
      e.preventDefault();
      const r = el.getBoundingClientRect();
      const px = e.clientX - r.left;
      const py = e.clientY - r.top;
      setXf((prev) => {
        const c = prev ?? fit(layout, size.w, size.h);
        const k = Math.exp(-e.deltaY * 0.0015);
        const s = Math.max(0.25, Math.min(8, c.s * k));
        return { s, tx: px - ((px - c.tx) * s) / c.s, ty: py - ((py - c.ty) * s) / c.s };
      });
    };
    el.addEventListener("wheel", on, { passive: false });
    return () => el.removeEventListener("wheel", on);
  }, [layout, size, mode]);

  const hit = (clientX: number, clientY: number): number => {
    const r = canvas.current!.getBoundingClientRect();
    const wx = (clientX - r.left - t.tx) / t.s;
    const wy = (clientY - r.top - t.ty) / t.s;
    const gx = Math.round(wx / PITCH);
    const gy = Math.round(wy / ROW);
    let best = -1;
    let bd = (PITCH * 0.75) ** 2;
    for (let dx = -1; dx <= 1; dx++)
      for (let dy = -1; dy <= 1; dy++) {
        const ti = grid.get(`${gx + dx}|${gy + dy}`);
        if (ti === undefined || !m.viewAt(ti, index)) continue;
        const d = (layout.x[ti] - wx) ** 2 + (layout.y[ti] - wy) ** 2;
        if (d < bd) {
          bd = d;
          best = ti;
        }
      }
    return best;
  };

  const zoom = (k: number) =>
    setXf((prev) => {
      const c = prev ?? fit(layout, size.w, size.h);
      const s = Math.max(0.25, Math.min(8, c.s * k));
      const cx = size.w / 2;
      const cy = size.h / 2;
      return { s, tx: cx - ((cx - c.tx) * s) / c.s, ty: cy - ((cy - c.ty) * s) / c.s };
    });

  const ht = hover ? m.tasks[hover.ti] : null;
  const htr = hover ? m.viewAt(hover.ti, index) : null;
  const counts = m.counts(index);

  return (
    <div className="dag">
      <ViewToolbar>
        <div className="seg" role="group" aria-label="DAG mode">
          <button aria-pressed={mode === "nodes"} onClick={() => setMode("nodes")}>
            Tasks
          </button>
          <button aria-pressed={mode === "stages"} onClick={() => setMode("stages")}>
            Stages
          </button>
        </div>
        {mode === "nodes" && (
          <div className="seg" role="group" aria-label="Zoom">
            <button onClick={() => zoom(1 / 1.4)} aria-label="Zoom out">
              −
            </button>
            <button onClick={() => setXf(null)} aria-label="Fit to view">
              fit
            </button>
            <button onClick={() => zoom(1.4)} aria-label="Zoom in">
              +
            </button>
          </div>
        )}
        <DagLegend />
      </ViewToolbar>
      <div className="view-canvas" ref={box}>
      {mode === "stages" ? (
        <StageTable m={m} layout={layout} index={index} />
      ) : (
        <>
          <canvas
            ref={canvas}
            className="dag-canvas"
            style={{ width: size.w, height: size.h, cursor: hover ? "pointer" : drag.current?.moved ? "grabbing" : "grab" }}
            tabIndex={0}
            role="img"
            aria-label={`Task graph: ${counts.done} done, ${counts.claimed} running, ${counts.pending + counts.retry} waiting, ${counts.dead} dead, ${counts.skipped} skipped. Use the Stages mode for a table.`}
            onPointerDown={(e) => {
              drag.current = { x: e.clientX, y: e.clientY, moved: false, start: t };
              (e.target as HTMLElement).setPointerCapture(e.pointerId);
            }}
            onPointerMove={(e) => {
              const d = drag.current;
              if (d) {
                const dx = e.clientX - d.x;
                const dy = e.clientY - d.y;
                if (d.moved || Math.abs(dx) + Math.abs(dy) > 4) {
                  d.moved = true;
                  setXf({ s: d.start.s, tx: d.start.tx + dx, ty: d.start.ty + dy });
                  setHover(null);
                  return;
                }
              }
              const ti = hit(e.clientX, e.clientY);
              const r = box.current!.getBoundingClientRect();
              setHover(ti >= 0 ? { ti, x: e.clientX - r.left, y: e.clientY - r.top } : null);
            }}
            onPointerUp={(e) => {
              const d = drag.current;
              drag.current = null;
              if (d && !d.moved) {
                const ti = hit(e.clientX, e.clientY);
                select(ti >= 0 ? { type: "task", ti } : null);
              }
            }}
            onPointerLeave={() => setHover(null)}
            onKeyDown={(e) => {
              const step = 60;
              if (e.key === "+" || e.key === "=") zoom(1.25);
              else if (e.key === "-") zoom(0.8);
              else if (e.key === "0") setXf(null);
              else if (e.key.startsWith("Arrow")) {
                const dx = e.key === "ArrowLeft" ? step : e.key === "ArrowRight" ? -step : 0;
                const dy = e.key === "ArrowUp" ? step : e.key === "ArrowDown" ? -step : 0;
                setXf((p) => {
                  const c = p ?? t;
                  return { ...c, tx: c.tx + dx, ty: c.ty + dy };
                });
              } else return;
              e.preventDefault();
            }}
          />
          {ht && hover && (
            <div className="tooltip" style={{ left: Math.min(hover.x + 14, size.w - 260), top: Math.min(hover.y + 14, size.h - 110) }} role="tooltip">
              <div className="tt-value">{STATE_LABEL[htr?.view ?? "hidden"]}</div>
              <div className="strong">{roleLabel(ht.role)}</div>
              <div className="dim small">{taskLabel(ht)}</div>
              <div className="muted small mono">{ht.idem_key}</div>
              {htr && htr.worker >= 0 && <div className="small">worker {m.workers[htr.worker]}</div>}
              {htr && <div className="small muted">since {fmtDuration(Math.max(0, (index >= 0 ? m.t[index] : 0) - m.t[htr.i]))}</div>}
            </div>
          )}
        </>
      )}
      </div>
    </div>
  );
}
