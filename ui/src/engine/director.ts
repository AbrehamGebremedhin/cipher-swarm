// The director turns the event log into beats: what to animate, for which worker and task, and for how long.
// Every animation is a pure function of the playhead: a beat with start s and duration d is drawn at progress
// (T - s) / d. Scrubbing, seeking and live catch-up therefore need no tween state, and any frame is reproducible.
//
// Two time bases:
//   story - each meaningful event gets a readable slot: start_i = max(start_{i-1} + gap, busyUntil[worker_i]).
//           Events on different workers start a short gap apart (agents work in parallel); on the same worker
//           they wait for the previous beat to finish. Bursts of submissions collapse into one beat.
//   real  - true timing (seconds since the first event); beats last a fixed wall-clock time, and when many land
//           at once the scene bundles them per worker ("+38 claimed").

import type { RunModel } from "./indexes";

export type BeatKind =
  | "run"
  | "submit"
  | "claim"
  | "think"
  | "tool"
  | "compute"
  | "verify"
  | "refute"
  | "done"
  | "noop"
  | "retry"
  | "expired"
  | "dead"
  | "skip"
  | "stale"
  | "anchor"
  | "challenge"
  | "defend"
  | "judge"
  | "pool"
  | "report"
  | "kill"
  | "member" // part of a collapsed burst: no beat of its own
  | "other";

/** Story-mode slot per beat, in story seconds (at 1x, a story second is a wall second). */
export const STORY_DUR: Record<BeatKind, number> = {
  run: 1.2, submit: 1.4, claim: 0.7, think: 0.9, tool: 0.9, compute: 1.2, verify: 1.4, refute: 1.8, done: 0.6,
  noop: 0.25, retry: 1.0, expired: 1.2, dead: 1.2, skip: 0.2, stale: 1.0, anchor: 5.0, challenge: 1.2, defend: 1.2,
  judge: 1.4, pool: 1.6, report: 1.6, kill: 1.6, member: 0, other: 0.2,
};

/** Real-time mode: how long each beat stays on screen, in wall seconds. */
export const REAL_DUR: Record<BeatKind, number> = {
  run: 1.2, submit: 1.0, claim: 0.6, think: 0.7, tool: 0.7, compute: 0.9, verify: 1.0, refute: 1.4, done: 0.5,
  noop: 0.2, retry: 0.9, expired: 1.0, dead: 1.0, skip: 0.2, stale: 0.8, anchor: 3.5, challenge: 1.0, defend: 1.0,
  judge: 1.2, pool: 1.2, report: 1.2, kill: 1.4, member: 0, other: 0.2,
};

export const GAP_OTHER_WORKER = 0.18; // story seconds between events on different workers
export const GAP_NO_WORKER = 0.04;
export const STORY_FIT_S = 180; // "fit" plays a whole story in about three minutes

const MAX_STORY = Math.max(...Object.values(STORY_DUR));
const MAX_REAL = Math.max(...Object.values(REAL_DUR));

export interface Active {
  i: number; // event index the beat starts at
  kind: BeatKind;
  p: number; // progress 0..1
  worker: number;
  task: number;
  bundled: number; // real-time: how many same-kind beats this one stands for on its worker
}

function completedKind(m: RunModel, ti: number): BeatKind {
  const t = m.tasks[ti];
  const d = m.digestOf(ti);
  if (d?.noop) return "noop";
  switch (t.role) {
    case "research":
    case "riskres":
    case "allocate":
      return "compute";
    case "verify":
    case "riskver":
      return d && d.ok === false ? "refute" : "verify";
    case "forecast":
      return "pool";
    case "challenge":
      return "challenge";
    case "defend":
      return "defend";
    case "judge":
      return "judge";
    case "anchor":
      return "anchor";
    case "synth":
    case "alloc_report":
    case "forecast_report":
    case "defense_report":
      return "report";
    default:
      return "done";
  }
}

export function classify(m: RunModel, i: number): BeatKind {
  const k = m.kindName(i);
  switch (k) {
    case "task_submitted":
      return "submit";
    case "claimed":
      return "claim";
    case "llm_call":
      return "think";
    case "tool_call":
      return "tool";
    case "completed":
      return m.task[i] >= 0 ? completedKind(m, m.task[i]) : "done";
    case "failed_retry":
      return "retry";
    case "lease_expired":
      return "expired";
    case "dead":
      return "dead";
    case "skipped":
      return "skip";
    case "stale_rejected":
      return "stale";
    case "run_created":
      return "run";
    case "killed":
    case "budget_kill":
      return "kill";
    default:
      return "other";
  }
}

function lastAtOrBefore(xs: ArrayLike<number>, v: number, n = xs.length): number {
  let lo = 0;
  let hi = n - 1;
  let ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (xs[mid] <= v) {
      ans = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return ans;
}

export class Director {
  kind: BeatKind[] = [];
  start: number[] = []; // story start per event
  dur: number[] = []; // story duration per event (0 for burst members)
  head: number[] = []; // index of the beat an event belongs to (itself, or the first of its burst)
  private busy = new Map<number, number>();
  private storyEnd = 0;

  constructor(private m: RunModel) {
    this.update();
  }

  /** Classify events appended to the model since the last call (live runs grow). */
  update() {
    const m = this.m;
    // a completion's digest arrives in the same delta as its event (serve.py), so classification is final here
    for (let i = this.kind.length; i < m.length; i++) {
      const k = classify(m, i);
      const prev = i - 1;
      const w = m.worker[i];
      if (k === "submit" && prev >= 0 && (this.kind[prev] === "submit" || this.kind[prev] === "member")) {
        // part of a burst: same slot as its first submission
        this.kind.push("member");
        this.start.push(this.start[prev]);
        this.dur.push(0);
        this.head.push(this.head[prev]);
        continue;
      }
      if (k === "skip" && prev >= 0 && (this.kind[prev] === "skip" || (this.kind[prev] === "member" && this.kind[this.head[prev]] === "skip"))) {
        this.kind.push("member");
        this.start.push(this.start[prev]);
        this.dur.push(0);
        this.head.push(this.head[prev]);
        continue;
      }
      const prevStart = prev >= 0 ? this.start[prev] : 0;
      const gap = prev < 0 ? 0 : w < 0 ? GAP_NO_WORKER : m.worker[prev] === w ? 0 : GAP_OTHER_WORKER;
      const s = Math.max(prevStart + gap, w >= 0 ? this.busy.get(w) ?? 0 : 0);
      const d = STORY_DUR[k];
      if (w >= 0) this.busy.set(w, s + d);
      this.kind.push(k);
      this.start.push(s);
      this.dur.push(d);
      this.head.push(i);
      this.storyEnd = Math.max(this.storyEnd, s + d);
    }
  }

  get length(): number {
    return this.kind.length;
  }

  /** Story duration: when the last beat has finished. */
  get storyDuration(): number {
    return this.storyEnd;
  }

  /** Last event whose story slot has started by time T (-1 before the first). */
  storyIndexAt(T: number): number {
    return lastAtOrBefore(this.start, T);
  }

  storyTimeOf(i: number): number {
    return i < 0 ? 0 : this.start[Math.min(i, this.start.length - 1)];
  }

  /** Beats on screen at story time T. */
  activeStory(T: number): Active[] {
    const out: Active[] = [];
    const hi = lastAtOrBefore(this.start, T);
    const lo = Math.max(0, lastAtOrBefore(this.start, T - MAX_STORY));
    for (let i = lo; i <= hi; i++) {
      const d = this.dur[i];
      if (d <= 0) continue;
      const p = (T - this.start[i]) / d;
      if (p < 0 || p >= 1) continue;
      out.push({ i, kind: this.kind[i], p, worker: this.m.worker[i], task: this.m.task[i], bundled: 1 });
    }
    return out;
  }

  /** Beats on screen at real time T (run seconds), when one wall second covers `rate` run seconds. Bursts of
   * same-kind beats on one worker are bundled into their newest beat, so the scene never draws hundreds at once. */
  activeReal(T: number, rate: number, perWorker = 3): Active[] {
    const m = this.m;
    const span = MAX_REAL * Math.max(rate, 1e-6);
    const hi = lastAtOrBefore(m.t, T, this.length);
    const lo = Math.max(0, lastAtOrBefore(m.t, T - span, this.length));
    const groups = new Map<string, Active[]>();
    for (let i = lo; i <= hi; i++) {
      const k = this.kind[i];
      if (k === "member") continue;
      const d = REAL_DUR[k] * Math.max(rate, 1e-6);
      if (d <= 0) continue;
      const p = (T - m.t[i]) / d;
      if (p < 0 || p >= 1) continue;
      const key = `${m.worker[i]}|${k}`;
      const g = groups.get(key) ?? [];
      g.push({ i, kind: k, p, worker: m.worker[i], task: m.task[i], bundled: 1 });
      groups.set(key, g);
    }
    const out: Active[] = [];
    for (const g of groups.values()) {
      const keep = g.slice(-perWorker);
      keep[keep.length - 1].bundled = g.length - keep.length + 1;
      out.push(...keep);
    }
    return out.sort((a, b) => a.i - b.i);
  }
}

/** ClockModel over story time, so the existing Clock drives story playback unchanged. */
export class StoryTimebase {
  constructor(private d: Director) {}
  get duration(): number {
    return this.d.storyDuration;
  }
  indexAtTime(t: number): number {
    return this.d.storyIndexAt(t);
  }
  timeOf(i: number): number {
    return this.d.storyTimeOf(i);
  }
}

/** ClockModel over real time (the model itself already is one); adds timeOf for symmetry. */
export class RealTimebase {
  constructor(private m: RunModel) {}
  get duration(): number {
    return this.m.duration;
  }
  indexAtTime(t: number): number {
    return this.m.indexAtTime(t);
  }
  timeOf(i: number): number {
    return i < 0 ? 0 : this.m.t[Math.min(i, this.m.length - 1)];
  }
}

export interface Timebase {
  readonly duration: number;
  indexAtTime(t: number): number;
  timeOf(i: number): number;
}
