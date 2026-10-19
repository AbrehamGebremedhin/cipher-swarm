import { useEffect, useRef } from "react";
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

function Scrubber({ session }: { session: RunSession }) {
  const m = session.model;
  const c = session.clock;
  const tb = session.timebase;
  const [box, size] = useSize<HTMLDivElement>();
  const canvas = useRef<HTMLCanvasElement>(null);
  const drag = useRef(false);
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
    const max = Math.sqrt(Math.max(1, ...counts)); // sqrt: one transaction can submit a thousand tasks at once
    const px = (c.t / dur) * W;
    const top = 6;
    const hh = H - 16;
    for (let b = 0; b < bins; b++) {
      if (!counts[b]) continue;
      const h = Math.max(1, (Math.sqrt(counts[b]) / max) * hh);
      const x = (b / bins) * W;
      ctx.fillStyle = x <= px ? withAlpha(token("--accent"), 0.55) : token("--surface-4");
      ctx.fillRect(x, top + hh - h, Math.max(1, W / bins - 1), h);
    }
    // markers: retries, expiries, deaths, skips, kills (shape + color)
    for (const mk of m.markers) {
      const x = (tb.timeOf(mk.i) / dur) * W;
      ctx.fillStyle = token(MARK[mk.kind] ?? "--muted");
      ctx.beginPath();
      ctx.moveTo(x, H - 2);
      ctx.lineTo(x - 3, H - 8);
      ctx.lineTo(x + 3, H - 8);
      ctx.closePath();
      ctx.fill();
    }
    // anchors: violet diamonds on the top edge
    for (const a of m.anchors) {
      const k = m.anchorVisibleAt(a);
      if (k < 0) continue;
      const x = (tb.timeOf(k) / dur) * W;
      ctx.fillStyle = token("--w7");
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x + 4, 4);
      ctx.lineTo(x, 8);
      ctx.lineTo(x - 4, 4);
      ctx.closePath();
      ctx.fill();
      ctx.fillRect(x - 0.5, 8, 1, hh);
    }
    ctx.fillStyle = token("--text-1");
    ctx.fillRect(Math.round(px) - 1, 0, 2, H);
  }, [size, m.length, c.t, dur, m, c, tb, session.version]);

  const toT = (clientX: number) => {
    const r = box.current!.getBoundingClientRect();
    const f = (clientX - r.left) / r.width;
    return (f > 0.995 ? 1 : Math.max(0, f)) * dur; // the last few pixels mean "the end"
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
      onPointerMove={(e) => drag.current && c.scrub(toT(e.clientX))}
      onPointerUp={() => (drag.current = false)}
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
    </div>
  );
}

export function Transport({ session }: { session: RunSession }) {
  const c = session.clock;
  const playing = c.playing || c.following;
  const behind = session.live && c.following && c.chase ? c.backlog() : 0;
  return (
    <div className="transport">
      <button className="btn icon" onClick={() => c.toggle()} aria-label={playing ? "Pause (space)" : "Play (space)"} title={playing ? "Pause (space)" : "Play (space)"}>
        {playing ? (
          <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
            <rect x="2" y="1.5" width="3.5" height="11" rx="1" fill="currentColor" />
            <rect x="8.5" y="1.5" width="3.5" height="11" rx="1" fill="currentColor" />
          </svg>
        ) : (
          <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
            <path d="M3 1.8v10.4a.6.6 0 0 0 .9.5l8.4-5.2a.6.6 0 0 0 0-1L3.9 1.3a.6.6 0 0 0-.9.5z" fill="currentColor" />
          </svg>
        )}
      </button>
      {session.live && (
        <button className={`btn small ${c.following ? "live-on" : ""}`} onClick={() => c.goLive()} aria-pressed={c.following} title="Follow the newest event (L)">
          <span className="live-dot" aria-hidden="true" />
          LIVE
        </button>
      )}
      <div className="seg" role="group" aria-label="Time base">
        <button aria-pressed={session.timebaseMode === "story"} onClick={() => session.setTimebase("story")} title="Every step gets a readable slot; time is compressed">
          Story
        </button>
        <button aria-pressed={session.timebaseMode === "real"} onClick={() => session.setTimebase("real")} title="True timing; bursts are bundled">
          Real time
        </button>
      </div>
      {behind > 5 && (
        <span className="pill warn behind" role="status" title="Live story mode animates every step, so it runs a little behind and speeds up to catch up">
          behind by {behind} events
          <button className="btn small ghost" onClick={() => c.goLive(true)}>
            skip
          </button>
        </span>
      )}
      <label className="speed">
        <span className="sr-only">Playback speed</span>
        <select className="select" value={String(c.speed)} onChange={(e) => c.setSpeed((e.target.value === "fit" ? "fit" : Number(e.target.value)) as Speed)}>
          {SPEEDS.map((s) => (
            <option key={s} value={String(s)}>
              {s === "fit" ? `fit (${Math.round(c.rate() * 10) / 10}×)` : `${s}×`}
            </option>
          ))}
        </select>
      </label>
      <span className="clock num" aria-live="off">
        {fmtClock(c.t)} <span className="muted">/ {fmtClock(session.timebase.duration)}</span>
      </span>
      <Scrubber session={session} />
      <span className="legend-mini small muted" aria-hidden="true">
        <i className="tri warn" /> retry <i className="tri bad" /> dead <i className="dia" /> anchor
      </span>
    </div>
  );
}
