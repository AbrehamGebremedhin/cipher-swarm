// RunModel: one run's events, tasks and anchors, indexed for "what did the swarm look like at event i?".
// Events arrive in seq order (snapshot, then live deltas), so every index here only ever appends.
// Status at any point is a binary search, which is what makes scrubbing back through a live run cheap.

import type { Anchor, Delta, Digest, EventCols, RunState, Snapshot, Task } from "./types";

/** Display state of a task: the store's status plus the transient ones the event log reveals. */
export type View = "hidden" | "pending" | "claimed" | "retry" | "done" | "dead" | "skipped";

const STATUS_OF: Record<string, View> = {
  task_submitted: "pending",
  claimed: "claimed",
  completed: "done",
  failed_retry: "retry",
  lease_expired: "retry",
  dead: "dead",
  skipped: "skipped",
};

export const MARKER_KINDS = ["failed_retry", "lease_expired", "dead", "skipped", "stale_rejected", "killed", "budget_kill"];

export interface Transition {
  i: number; // event index
  view: View;
  worker: number;
}

export type Outcome = "open" | "done" | "retry" | "expired" | "dead" | "stale";

export interface Segment {
  task: number; // task index
  worker: number;
  start: number; // event index of the claim
  end: number; // event index that closed it, -1 while open
  outcome: Outcome;
  attempt: number;
  fence: number;
  llm: number;
  tools: number;
}

export interface Tick {
  i: number;
  kind: "llm" | "tool" | "stale";
}

function lastAtOrBefore(xs: number[], v: number): number {
  let lo = 0;
  let hi = xs.length - 1;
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

export function bisectRight(xs: number[], v: number): number {
  return lastAtOrBefore(xs, v) + 1;
}

export class RunModel {
  runId: string;
  db: string;
  created: number;
  meta: Snapshot["meta"];
  state: RunState;
  kinds: string[] = [];
  workers: string[] = [];
  tasks: Task[] = [];
  taskIndex = new Map<number, number>();
  keyIndex = new Map<string, number>(); // idem_key -> task index
  anchors: Anchor[] = [];
  digests: Record<string, Digest> = {};
  initialChain: Snapshot["chain"];

  // events (columnar, appended)
  seq: number[] = [];
  ts: string[] = [];
  t: number[] = []; // seconds since the first event
  task: number[] = []; // task index, -1 = none
  taskId: (number | null)[] = [];
  worker: number[] = [];
  kind: number[] = [];
  data: string[] = [];
  prev: string[] = [];
  h: string[] = [];
  tokensPrefix: number[] = [];
  t0 = 0;

  // derived
  transitions: Transition[][] = []; // per task index
  trIdx: number[][] = []; // per task: transition event indexes (for bisect)
  segments: Segment[] = [];
  workerSegments: number[][] = []; // worker -> segment indexes
  workerTicks: Tick[][] = [];
  openSeg = new Map<number, number>(); // task index -> open segment
  markers: { i: number; kind: string }[] = [];
  kindCounts: number[] = [];
  submittedCount: number[] = []; // prefix: tasks submitted up to and including event i
  doneCount: number[] = [];
  version = 0;

  constructor(s: Snapshot) {
    this.runId = s.run_id;
    this.db = s.db;
    this.created = s.created;
    this.meta = s.meta;
    this.state = s.state;
    this.initialChain = s.chain;
    this.addTables(s.kinds, s.workers);
    this.addTasks(s.tasks);
    this.addEvents(s.events);
    this.anchors = [...s.anchors];
    this.digests = { ...(s.digests ?? {}) };
  }

  get length(): number {
    return this.seq.length;
  }

  get duration(): number {
    return this.t.length ? this.t[this.t.length - 1] : 0;
  }

  get cursor() {
    return {
      seq: this.length ? this.seq[this.length - 1] : 0,
      task: this.tasks.length ? this.tasks[this.tasks.length - 1].id : 0,
      anchor: this.anchors.length ? this.anchors[this.anchors.length - 1].anchor_no : 0,
    };
  }

  apply(d: Delta) {
    this.addTables(d.new_kinds, d.new_workers);
    this.addTasks(d.tasks);
    this.addEvents(d.events);
    for (const a of d.anchors) if (!this.anchors.some((x) => x.anchor_no === a.anchor_no)) this.anchors.push(a);
    Object.assign(this.digests, d.digests ?? {});
    this.state = d.state;
    this.version++;
  }

  private addTables(kinds: string[], workers: string[]) {
    for (const k of kinds) {
      this.kinds.push(k);
      this.kindCounts.push(0);
    }
    for (const _ of workers) {
      this.workerSegments.push([]);
      this.workerTicks.push([]);
    }
    this.workers.push(...workers);
  }

  private addTasks(ts: Task[]) {
    for (const t of ts) {
      if (this.taskIndex.has(t.id)) continue;
      this.taskIndex.set(t.id, this.tasks.length);
      this.keyIndex.set(t.idem_key, this.tasks.length);
      this.tasks.push(t);
      this.transitions.push([]);
      this.trIdx.push([]);
    }
  }

  private addEvents(e: EventCols) {
    for (let j = 0; j < e.seq.length; j++) {
      if (this.length && e.seq[j] <= this.seq[this.length - 1]) continue; // duplicate after a reconnect
      const i = this.length;
      const ts = parseFloat(e.ts[j]);
      if (i === 0) this.t0 = ts;
      const k = this.kinds[e.kind[j]];
      const tid = e.task[j];
      const ti = tid == null ? -1 : this.taskIndex.get(tid) ?? -1;
      const w = e.worker[j];
      this.seq.push(e.seq[j]);
      this.ts.push(e.ts[j]);
      this.t.push(Math.max(0, ts - this.t0));
      this.taskId.push(tid);
      this.task.push(ti);
      this.worker.push(w);
      this.kind.push(e.kind[j]);
      this.data.push(e.data[j]);
      this.prev.push(e.prev[j]);
      this.h.push(e.h[j]);
      this.kindCounts[e.kind[j]]++;
      let tok = 0;
      if (k === "llm_call") {
        try {
          tok = (JSON.parse(e.data[j]).response?.tokens as number) ?? 0;
        } catch {
          tok = 0;
        }
      }
      this.tokensPrefix.push((i ? this.tokensPrefix[i - 1] : 0) + tok);
      this.submittedCount.push((i ? this.submittedCount[i - 1] : 0) + (k === "task_submitted" ? 1 : 0));
      this.doneCount.push((i ? this.doneCount[i - 1] : 0) + (k === "completed" ? 1 : 0));
      if (MARKER_KINDS.includes(k)) this.markers.push({ i, kind: k });
      this.index(i, k, ti, w, e.data[j]);
    }
    this.version++;
  }

  private index(i: number, k: string, ti: number, w: number, data: string) {
    if (ti >= 0) {
      const view = STATUS_OF[k];
      if (view) {
        this.transitions[ti].push({ i, view, worker: w });
        this.trIdx[ti].push(i);
      }
    }
    if (k === "claimed" && ti >= 0 && w >= 0) {
      let attempt = 0;
      let fence = 0;
      try {
        const d = JSON.parse(data);
        attempt = d.attempt ?? 0;
        fence = d.fence ?? 0;
      } catch {
        /* keep zeros */
      }
      const si = this.segments.length;
      this.segments.push({ task: ti, worker: w, start: i, end: -1, outcome: "open", attempt, fence, llm: 0, tools: 0 });
      this.workerSegments[w].push(si);
      this.openSeg.set(ti, si);
      return;
    }
    if ((k === "llm_call" || k === "tool_call") && w >= 0) {
      this.workerTicks[w].push({ i, kind: k === "llm_call" ? "llm" : "tool" });
      const si = ti >= 0 ? this.openSeg.get(ti) : undefined;
      if (si !== undefined && this.segments[si].worker === w) {
        if (k === "llm_call") this.segments[si].llm++;
        else this.segments[si].tools++;
      }
      return;
    }
    if (k === "stale_rejected" && w >= 0) {
      this.workerTicks[w].push({ i, kind: "stale" });
      return;
    }
    const close: Record<string, Outcome> = { completed: "done", failed_retry: "retry", lease_expired: "expired", dead: "dead" };
    if (close[k] && ti >= 0) {
      const si = this.openSeg.get(ti);
      if (si !== undefined) {
        this.segments[si].end = i;
        this.segments[si].outcome = close[k];
        this.openSeg.delete(ti);
      }
    }
  }

  /** Index of the last event at or before time t (seconds since the first event); -1 before the first. */
  indexAtTime(t: number): number {
    return lastAtOrBefore(this.t, t);
  }

  indexOfSeq(seq: number): number {
    return lastAtOrBefore(this.seq, seq);
  }

  /** A task's display state as of event index i. */
  viewAt(ti: number, i: number): Transition | null {
    const k = lastAtOrBefore(this.trIdx[ti], i);
    return k < 0 ? null : this.transitions[ti][k];
  }

  /** Display state of every task as of event i (hidden = not yet submitted). Workers are indexes, -1 for none. */
  viewsAt(i: number): { view: View[]; worker: number[] } {
    const n = this.tasks.length;
    const view: View[] = new Array(n);
    const worker: number[] = new Array(n);
    for (let ti = 0; ti < n; ti++) {
      const tr = this.viewAt(ti, i);
      view[ti] = tr ? tr.view : "hidden";
      worker[ti] = tr ? tr.worker : -1;
    }
    return { view, worker };
  }

  counts(i: number): Record<View, number> {
    const out: Record<View, number> = { hidden: 0, pending: 0, claimed: 0, retry: 0, done: 0, dead: 0, skipped: 0 };
    for (const v of this.viewsAt(i).view) out[v]++;
    return out;
  }

  tokensAt(i: number): number {
    return i < 0 ? 0 : this.tokensPrefix[i];
  }

  digestOf(ti: number): Digest | undefined {
    return ti >= 0 ? this.digests[String(this.tasks[ti].id)] : undefined;
  }

  kindName(i: number): string {
    return this.kinds[this.kind[i]];
  }

  workerName(i: number): string | null {
    const w = this.worker[i];
    return w < 0 ? null : this.workers[w];
  }

  parsed(i: number): Record<string, unknown> {
    try {
      return JSON.parse(this.data[i]);
    } catch {
      return {};
    }
  }

  /** Events that belong to a task, in order. */
  eventsOfTask(ti: number): number[] {
    const out: number[] = [];
    for (let i = 0; i < this.length; i++) if (this.task[i] === ti) out.push(i);
    return out;
  }

  /** The anchor that covers event i, or null for the unanchored tail. */
  anchorOf(i: number): Anchor | null {
    const s = this.seq[i];
    return this.anchors.find((a) => a.from_seq < s && s <= a.to_seq) ?? null;
  }

  /** Index of the event an anchor's range ends at, or -1 if the client does not have it yet. */
  anchorIndex(a: Anchor): number {
    const k = this.indexOfSeq(a.to_seq);
    return k >= 0 && this.seq[k] === a.to_seq ? k : -1;
  }

  /** Event index at which an anchor became visible: its anchor task's completion (the anchor row is written in
   * that task, after the events it covers). Falls back to the last covered event. */
  anchorVisibleAt(a: Anchor): number {
    const ti = this.tasks.findIndex((t) => t.role === "anchor" && t.kind === a.kind);
    if (ti >= 0) {
      const done = this.transitions[ti].find((tr) => tr.view === "done");
      if (done) return done.i;
    }
    return this.anchorIndex(a);
  }

  /** Anchors that existed as of event i. */
  anchorsAt(i: number): Anchor[] {
    return this.anchors.filter((a) => {
      const k = this.anchorVisibleAt(a);
      return k >= 0 && k <= i;
    });
  }

  dependents(): number[][] {
    const out: number[][] = this.tasks.map(() => []);
    this.tasks.forEach((t, ti) => {
      for (const d of t.deps) {
        const di = this.taskIndex.get(d);
        if (di !== undefined) out[di].push(ti);
      }
    });
    return out;
  }
}
