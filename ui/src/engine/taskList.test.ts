import { describe, expect, it } from "vitest";
import type { Transition, View } from "./indexes";
import { matchesQuery, tasksAtPlayhead } from "./taskList";
import type { Task } from "./types";

const task = (id: number, extra: Partial<Task>): Task => ({
  id, idem_key: `k${id}`, role: "research", status: "done", attempts: 1, max_attempts: 3, dep_policy: "all", priority: 0, error: null, deps: [], ...extra,
});

/** A model from per-task timelines: [event index, view, worker]. */
function model(tasks: Task[], timelines: [number, View, number][][]) {
  const tr: Transition[][] = timelines.map((tl) => tl.map(([i, view, worker]) => ({ i, view, worker })));
  return {
    tasks,
    viewAt(ti: number, i: number): Transition | null {
      let out: Transition | null = null;
      for (const t of tr[ti]) if (t.i <= i) out = t;
      return out;
    },
  };
}

const tasks = [
  task(1, { symbol: "BTCUSDT", topic: "carry" }),
  task(2, { symbol: "ETHUSDT", topic: "funding" }),
  task(3, { symbol: "BTCUSDT", topic: "trend" }),
  task(4, { role: "verify", cell: "SOLUSDT:carry" }),
  task(5, { role: "forecast", symbol: "BTCUSDT", qtype: "up_7d" }),
  task(6, { role: "synth" }),
];
const m = model(tasks, [
  [[0, "pending", -1], [3, "claimed", 0], [6, "done", 0]],
  [[0, "pending", -1], [4, "claimed", 1], [7, "retry", -1], [9, "claimed", 2]],
  [[0, "pending", -1], [5, "claimed", 2], [8, "done", 2]],
  [[2, "pending", -1], [10, "claimed", 0], [11, "dead", 0]],
  [[2, "pending", -1]],
  [[12, "pending", -1]],
]);

describe("tasks at the playhead", () => {
  it("nothing before the first event", () => {
    const g = tasksAtPlayhead(m, -1);
    expect([g.planned, g.running.length, g.recent.length, g.inFlight]).toEqual([0, 0, 0, 0]);
  });

  it("groups running, retrying, waiting and recently finished, newest first", () => {
    const g = tasksAtPlayhead(m, 7);
    expect(g.running.map((r) => [r.ti, r.worker])).toEqual([[2, 2]]); // task 1 finished at event 6
    expect(g.retrying.map((r) => r.ti)).toEqual([1]);
    expect(g.recent.map((r) => r.ti)).toEqual([0]);
    expect(g.waiting).toBe(2); // tasks 4 and 5 (task 6 is not planned yet)
    expect(g.planned).toBe(5);
    expect(g.inFlight).toBe(4);
    expect(g.matches).toBeNull();
  });

  it("at the end of a run nothing is in flight and every finished task is listed, failed ones too", () => {
    const g = tasksAtPlayhead(m, 12);
    expect(g.running.map((r) => r.ti)).toEqual([1]);
    const end = tasksAtPlayhead(model(tasks.slice(0, 4), [
      [[0, "pending", -1], [6, "done", 0]],
      [[0, "pending", -1], [9, "done", 2]],
      [[0, "pending", -1], [8, "done", 2]],
      [[2, "pending", -1], [11, "dead", 0]],
    ]), 12);
    expect(end.inFlight).toBe(0);
    expect(end.recent.map((r) => [r.ti, r.view])).toEqual([[3, "dead"], [1, "done"], [2, "done"], [0, "done"]]);
    expect(tasksAtPlayhead(m, 12, { recent: 1 }).recent).toHaveLength(1);
  });

  it("search by symbol or topic covers every planned task, in-flight first, and reports what the limit left out", () => {
    const g = tasksAtPlayhead(m, 12, { query: "btc" });
    expect(g.matches!.map((r) => r.ti)).toEqual([4, 2, 0]); // pending forecast, then done newest first
    expect(tasksAtPlayhead(m, 12, { query: "BTC carry" }).matches!.map((r) => r.ti)).toEqual([0]);
    expect(tasksAtPlayhead(m, 12, { query: "sol" }).matches!.map((r) => r.ti)).toEqual([3]); // from the cell
    expect(tasksAtPlayhead(m, 12, { query: "funding" }).matches!.map((r) => r.ti)).toEqual([1]);
    expect(tasksAtPlayhead(m, 7, { query: "synth" }).matches).toEqual([]); // not planned yet
    const lim = tasksAtPlayhead(m, 12, { query: "usdt", limit: 2 });
    expect([lim.matches!.length, lim.more]).toEqual([2, 3]);
    expect(tasksAtPlayhead(m, 12, { query: "   " }).matches).toBeNull();
  });

  it("matches every word against symbol (with or without USDT), topic, question, method and role", () => {
    expect(matchesQuery(tasks[0], "btcusdt")).toBe(true);
    expect(matchesQuery(tasks[0], "eth")).toBe(false);
    expect(matchesQuery(tasks[4], "up_7d forecast")).toBe(true);
    expect(matchesQuery(tasks[5], "")).toBe(true);
  });
});
