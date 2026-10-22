// Tasks at the playhead, for the Swarm view's task list: what is running, what waits to retry, what just finished,
// and a search by symbol or topic. Pure, over the RunModel's per-task transitions.

import type { RunModel, View } from "./indexes";
import type { Task } from "./types";

export interface TaskRow {
  ti: number;
  view: View;
  worker: number; // -1 when no worker holds it
  at: number; // event index of the task's latest transition at the playhead
}

export interface TaskGroups {
  running: TaskRow[];
  retrying: TaskRow[];
  recent: TaskRow[]; // finished (done or failed), newest first
  waiting: number; // pending, not yet claimed
  inFlight: number; // pending + running + retrying
  planned: number; // every task submitted by the playhead
  /** Search results when a query is given (any planned task), else null. */
  matches: TaskRow[] | null;
  more: number; // matches left out by the limit
}

type Model = Pick<RunModel, "tasks" | "viewAt">;

/** Words a task can be found by: its symbol with and without the quote currency, topic, question, method, role. */
export function searchText(t: Task): string {
  const sym = t.symbol ?? t.cell?.split(":")[0] ?? "";
  return [sym, sym.replace(/USDT$/, ""), t.topic, t.qtype, t.method, t.cell, t.role, t.kind].filter(Boolean).join(" ").toLowerCase();
}

/** Every word of the query must appear in the task's search text ("btc carry", "eth", "funding"). */
export function matchesQuery(t: Task, query: string): boolean {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const text = searchText(t);
  return words.every((w) => text.includes(w));
}

const ORDER: Record<View, number> = { claimed: 0, retry: 1, pending: 2, done: 3, dead: 3, skipped: 4, hidden: 5 };

export function tasksAtPlayhead(m: Model, index: number, opts: { query?: string; recent?: number; limit?: number } = {}): TaskGroups {
  const recentN = opts.recent ?? 8;
  const limit = opts.limit ?? 60;
  const query = (opts.query ?? "").trim();
  const g: TaskGroups = { running: [], retrying: [], recent: [], waiting: 0, inFlight: 0, planned: 0, matches: query ? [] : null, more: 0 };
  const finished: TaskRow[] = [];
  for (let ti = 0; ti < m.tasks.length; ti++) {
    const tr = index >= 0 ? m.viewAt(ti, index) : null;
    if (!tr || tr.view === "hidden") continue;
    const row: TaskRow = { ti, view: tr.view, worker: tr.view === "claimed" ? tr.worker : -1, at: tr.i };
    g.planned++;
    if (tr.view === "claimed") g.running.push(row);
    else if (tr.view === "retry") g.retrying.push(row);
    else if (tr.view === "pending") g.waiting++;
    else if (tr.view === "done" || tr.view === "dead") finished.push(row);
    if (g.matches && matchesQuery(m.tasks[ti], query)) g.matches.push(row);
  }
  const newest = (a: TaskRow, b: TaskRow) => b.at - a.at || a.ti - b.ti;
  g.running.sort(newest);
  g.retrying.sort(newest);
  g.recent = finished.sort(newest).slice(0, recentN);
  g.inFlight = g.waiting + g.running.length + g.retrying.length;
  if (g.matches) {
    g.matches.sort((a, b) => ORDER[a.view] - ORDER[b.view] || newest(a, b));
    g.more = Math.max(0, g.matches.length - limit);
    g.matches = g.matches.slice(0, limit);
  }
  return g;
}
