import { useEffect, useRef, useState } from "react";
import { SPEEDS, type Speed } from "../engine/clock";
import { token, withAlpha } from "../engine/colors";
import { fmtClock } from "../engine/format";
import type { RunSession } from "../engine/session";
import { prepCanvas, useSize } from "../hooks";

const MARK: Record<string, string> = {
  failed_retry: "--warning",
  lease_expired: "--serious",
  stale_rejected: "--serious",
  dead: "--critical",
  skipped: "--faint",
  killed: "--critical",
  budget_kill: "--critical",
};

const MARK_LABEL: Record<string, string> = {
  failed_retry: "retry",
  lease_expired: "lease lost",
  stale_rejected: "stale write refused",
  dead: "task died",
  skipped: "task skipped",
  killed: "run killed",
  budget_kill: "budget kill",
};

function Scrubber({ session }: { session: RunSession }) {
  const m = session.model;
  const c = session.clock;
  const tb = session.timebase;
  const [box, size] = useSize<HTMLDivElement>();
  const canvas = useRef<HTMLCanvasElement>(null);
  const drag = useRef(false);
  const [tip, setTip] = useState<{ x: number; text: string } | null>(null);
  const dur = Math.max(tb.duration, 1e-6);

  // activity histogram + markers, redrawn when the run grows or the playhead moves
  useEffect(() => {
    const ctx = prepCanvas(canvas.current, size.w, size.h);
    if (!ctx) return;
    const W = size.w;
    const H = size.h;
    const bins = Math.max(1, Math.floor(W / 3));
    const counts = new Array(bins).fill(0);
    for (let i = 0; i < m.length; i++) counts[Math.min(bins - 1, Math.floor((tb.timeOf(i) / dur) * bins))]++;
    // scale to the 95th percentile (sqrt): one transaction can submit a thousand tasks, which would flatten the rest
    const nz = counts.filter((x) => x > 0).sort((a, b) => a - b);
    const max = Math.sqrt(Math.max(1, nz[Math.floor(nz.length * 0.95)] ?? 1));
    const px = (c.t / dur) * W;
    const top = 8;
    const base = H - 10;
    const hh = base - top;
    ctx.fillStyle = token("--surface-3");
    ctx.fillRect(0, base, W, 1);
    for (let b = 0; b < bins; b++) {
      if (!counts[b]) continue;
      const h = Math.max(1.5, Math.min(1, Math.sqrt(counts[b]) / max) * hh);
      const x = (b / bins) * W;
      ctx.fillStyle = x <= px ? withAlpha(token("--accent"), 0.8) : "#3b3b38";
      ctx.fillRect(x, base - h, Math.max(1, W / bins - 1), h);
    }
    // markers below the baseline: retries, lost leases, deaths, skips, kills
    for (const mk of m.markers) {
      const x = (tb.timeOf(mk.i) / dur) * W;
      ctx.fillStyle = token(MARK[mk.kind] ?? "--muted");
      ctx.beginPath();
      ctx.moveTo(x, base + 3);
      ctx.lineTo(x - 2.5, base + 8);
      ctx.lineTo(x + 2.5, base + 8);
      ctx.closePath();
      ctx.fill();
    }
    // anchors: a thin violet rule with a diamond cap
    for (const a of m.anchors) {
      const k = m.anchorVisibleAt(a);
      if (k < 0) continue;
      const x = (tb.timeOf(k) / dur) * W;
      ctx.fillStyle = withAlpha(token("--w7"), 0.55);
      ctx.fillRect(x - 0.5, top, 1, hh);
      ctx.fillStyle = token("--w7");
      ctx.beginPath();
      ctx.moveTo(x, 1);
      ctx.lineTo(x + 3.5, 4.5);
      ctx.lineTo(x, 8);
      ctx.lineTo(x - 3.5, 4.5);
      ctx.closePath();
      ctx.fill();
    }
    // playhead
    ctx.fillStyle = token("--text-1");
    ctx.fillRect(Math.round(px) - 1, 2, 2, H - 4);
  }, [size, m.length, c.t, dur, m, c, tb, session.version]);

  const toT = (clientX: number) => {
    const r = box.current!.getBoundingClientRect();
    const f = (clientX - r.left) / r.width;
    return (f > 0.995 ? 1 : Math.max(0, f)) * dur; // the last few pixels mean "the end"
  };

  /** What sits under the pointer: the nearest marker or anchor within a few pixels, else the event there. */
  const describe = (clientX: number): { x: number; text: string } | null => {
    const r = box.current?.getBoundingClientRect();
    if (!r) return null;
    const x = clientX - r.left;
    const near = (i: number) => Math.abs((tb.timeOf(i) / dur) * r.width - x) <= 5;
    for (const a of m.anchors) {
      const k = m.anchorVisibleAt(a);
      if (k >= 0 && near(k)) return { x, text: `anchor #${a.anchor_no} · events ${a.from_seq + 1}–${a.to_seq}` };
    }
    const mk = m.markers.find((q) => near(q.i));
    if (mk) return { x, text: `${MARK_LABEL[mk.kind] ?? mk.kind} · #${m.seq[mk.i]}${m.workerName(mk.i) ? ` · ${m.workerName(mk.i)}` : ""}` };
    const i = tb.indexAtTime(toT(clientX));
    return { x, text: `${fmtClock(toT(clientX))}${i >= 0 ? ` · event #${m.seq[i]}` : ""}` };
  };

  const step = Math.max(dur / 200, 0.01);
  return (
    <div
      ref={box}
      className="scrubber"
      role="slider"
      tabIndex={0}
      aria-label="Playhead"
      aria-valuemin={0}
      aria-valuemax={Math.round(dur * 10) / 10}
      aria-valuenow={Math.round(c.t * 10) / 10}
      aria-valuetext={`${fmtClock(c.t)} of ${fmtClock(dur)}, event ${c.index >= 0 ? m.seq[c.index] : 0}`}
      onPointerDown={(e) => {
        drag.current = true;
        (e.target as HTMLElement).setPointerCapture(e.pointerId);
        c.scrub(toT(e.clientX));
      }}
      onPointerMove={(e) => {
        if (drag.current) c.scrub(toT(e.clientX));
        setTip(describe(e.clientX));
      }}
      onPointerUp={() => (drag.current = false)}
      onPointerLeave={() => setTip(null)}
      onKeyDown={(e) => {
        const big = e.shiftKey ? 10 : 1;
        if (e.key === "ArrowRight") c.scrub(c.t + step * big);
        else if (e.key === "ArrowLeft") c.scrub(c.t - step * big);
        else if (e.key === "Home") c.scrub(0);
        else if (e.key === "End") (session.live ? c.goLive() : c.scrub(dur));
        else return;
        e.preventDefault();
      }}
    >
      <canvas ref={canvas} style={{ width: size.w, height: size.h }} />
      {tip && (
        <span className="scrub-tip" style={{ left: Math.max(60, Math.min(size.w - 60, tip.x)) }} aria-hidden="true">
          {tip.text}
        </span>
      )}
    </div>
  );
}

export function Transport({ session }: { session: RunSession }) {
  const c = session.clock;
  const playing = c.playing || c.following;
  const behind = session.live && c.following && c.chase ? c.backlog() : 0;
  return (
    <div className="transport">
      <div className="tp-left">
        <button className="btn icon play" onClick={() => c.toggle()} aria-label={playing ? "Pause (space)" : "Play (space)"} title={playing ? "Pause (space)" : "Play (space)"}>
          {playing ? (
            <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
              <rect x="2.5" y="2" width="3" height="10" rx="1" fill="currentColor" />
              <rect x="8.5" y="2" width="3" height="10" rx="1" fill="currentColor" />
            </svg>
          ) : (
            <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
              <path d="M4 2.2v9.6a.6.6 0 0 0 .9.5l7.6-4.8a.6.6 0 0 0 0-1L4.9 1.7a.6.6 0 0 0-.9.5z" fill="currentColor" />
            </svg>
          )}
        </button>
        {session.live && (
          <button className={`btn small ghost live-btn ${c.following ? "live-on" : ""}`} onClick={() => c.goLive()} aria-pressed={c.following} title="Follow the newest event (L)">
            <span className="live-dot" aria-hidden="true" />
            Live
          </button>
        )}
        <span className="clock num" aria-live="off">
          {fmtClock(c.t)}
          <span className="muted"> / {fmtClock(session.timebase.duration)}</span>
        </span>
      </div>
      <Scrubber session={session} />
      <div className="tp-right">
        {behind > 5 && (
          <span className="behind" role="status" title="Live story mode animates every step, so it runs a little behind and speeds up to catch up">
            {behind} behind
            <button className="link-btn" onClick={() => c.goLive(true)}>
              skip
            </button>
          </span>
        )}
        <div className="seg" role="group" aria-label="Time base">
          <button aria-pressed={session.timebaseMode === "story"} onClick={() => session.setTimebase("story")} title="Every step gets a readable slot; time is compressed">
            Story
          </button>
          <button aria-pressed={session.timebaseMode === "real"} onClick={() => session.setTimebase("real")} title="True timing; bursts are bundled">
            Real time
          </button>
        </div>
        <label className="speed">
          <span className="sr-only">Playback speed</span>
          <select className="select" value={String(c.speed)} onChange={(e) => c.setSpeed((e.target.value === "fit" ? "fit" : Number(e.target.value)) as Speed)}>
            {SPEEDS.map((s) => (
              <option key={s} value={String(s)}>
                {s === "fit" ? `fit ${Math.round(c.rate() * 10) / 10}×` : `${s}×`}
              </option>
            ))}
          </select>
        </label>
      </div>
    </div>
  );
}
