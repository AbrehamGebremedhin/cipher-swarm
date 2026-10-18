// Fixed, data-independent DAG layout: stage columns left to right in the swarm's own order, one row per symbol,
// and a top band for swarm-wide tasks (plan, synth, reports, anchors) and per-method tasks (allocation, risk).
// No force simulation: a task's position never moves as the run grows, which keeps live updates readable.

import type { Task } from "./types";

export const PITCH = 12; // node pitch along a row, layout units
export const ROW = 18; // row pitch: rows breathe more than slots, so the graph uses the height it has
export const NODE = 9;
const COL_GAP = 26;
const ROW_LABEL_W = 92;
const HEADER_H = 64;
const BAND_GAP = 18;

export interface ColumnDef {
  id: string;
  label: string;
  sub?: string;
  test: (t: Task) => boolean;
  slot: (t: Task, ctx: Ctx) => number;
  slots: (ctx: Ctx) => number;
}

interface Ctx {
  topics: string[];
  qtypes: string[];
  riskTopics: string[];
}

const idx = (xs: string[], v?: string) => Math.max(0, v ? xs.indexOf(v) : 0);

export const COLUMNS: ColumnDef[] = [
  { id: "plan", label: "Plan", test: (t) => t.role === "plan", slot: () => 0, slots: () => 1 },
  { id: "r1", label: "Research", sub: "stage 1", test: (t) => t.role === "research" && t.stage !== 2, slot: (t, c) => idx(c.topics, t.topic), slots: (c) => c.topics.length },
  { id: "v1", label: "Verify", sub: "stage 1", test: (t) => t.role === "verify" && t.stage !== 2, slot: (t, c) => idx(c.topics, t.topic), slots: (c) => c.topics.length },
  { id: "r2", label: "Research", sub: "stage 2", test: (t) => t.role === "research" && t.stage === 2, slot: (t, c) => idx(c.topics, t.topic), slots: (c) => c.topics.length },
  { id: "v2", label: "Verify", sub: "stage 2", test: (t) => t.role === "verify" && t.stage === 2, slot: (t, c) => idx(c.topics, t.topic), slots: (c) => c.topics.length },
  { id: "synth", label: "Synth", test: (t) => ["synth", "stability", "sceptic"].includes(t.role), slot: (t) => ["synth", "stability", "sceptic"].indexOf(t.role), slots: () => 1 },
  { id: "alloc", label: "Allocate", test: (t) => t.role === "allocate", slot: () => 0, slots: () => 1 },
  {
    id: "risk", label: "Risk", sub: "research · verify",
    test: (t) => t.role === "riskres" || t.role === "riskver",
    slot: (t, c) => idx(c.riskTopics, t.topic) * 4 + ((t.stage ?? 1) - 1) * 2 + (t.role === "riskver" ? 1 : 0),
    slots: (c) => c.riskTopics.length * 4,
  },
  { id: "arep", label: "Alloc", sub: "report", test: (t) => t.role === "alloc_report", slot: () => 0, slots: () => 1 },
  { id: "fc", label: "Forecast", test: (t) => t.role === "forecast", slot: (t, c) => idx(c.qtypes, t.qtype), slots: (c) => c.qtypes.length },
  { id: "frep", label: "Fcst", sub: "report", test: (t) => t.role === "forecast_report", slot: () => 0, slots: () => 1 },
  {
    id: "def", label: "Defense", sub: "challenge · defend · judge",
    test: (t) => ["defense_plan", "challenge", "defend", "judge", "defense_report"].includes(t.role),
    slot: (t) => ({ defense_plan: 0, challenge: 0, defend: 1, judge: 2, defense_report: 2 })[t.role] ?? 0,
    slots: () => 3,
  },
  { id: "anchor", label: "Anchor", test: (t) => t.role === "anchor" || t.role === "hcs10", slot: (t) => (t.role === "hcs10" ? 2 : t.kind === "final" ? 1 : 0), slots: () => 2 },
];

const OTHER: ColumnDef = { id: "other", label: "Other", test: () => true, slot: () => 0, slots: () => 1 };

export interface Layout {
  x: Float32Array; // node center, layout units
  y: Float32Array;
  col: Int16Array;
  columns: { id: string; label: string; sub?: string; x0: number; x1: number }[];
  rows: { label: string; y: number; band: "top" | "symbol" }[];
  width: number;
  height: number;
  bandY: number; // where the symbol band starts
}

export function rowSymbol(t: Task): string | undefined {
  return t.symbol ?? (t.cell ? t.cell.split(":")[0] : undefined);
}

// cipher_swarm's own names (rules.ALLOC_METHODS, rules.RISK_TOPICS, forecasting.QTYPES), so a live run's frame
// is laid out before those tasks exist; anything new is appended.
const ALLOC_METHODS = ["equal", "inv_vol", "risk_parity", "kelly_carry"];
const RISK_TOPICS = ["es", "stress", "conc", "mc"];
const QTYPES = ["fund_hi", "up_7d", "vol_up_24h", "liq_touch_7d"];

export interface DagMeta {
  symbols?: string[];
  topics?: string[];
  allocate?: boolean;
  forecast?: boolean;
  ledger?: boolean;
}

export function layoutDag(tasks: Task[], meta: DagMeta): Layout {
  const symbols = [...(meta.symbols ?? [])];
  const topics = [...(meta.topics ?? [])];
  const qtypes: string[] = meta.forecast ? [...QTYPES] : [];
  const riskTopics: string[] = meta.allocate ? [...RISK_TOPICS] : [];
  const methods: string[] = meta.allocate ? [...ALLOC_METHODS] : [];
  for (const t of tasks) {
    const s = rowSymbol(t);
    if (s && !symbols.includes(s)) symbols.push(s);
    if ((t.role === "research" || t.role === "verify") && t.topic && !topics.includes(t.topic)) topics.push(t.topic);
    if (t.role === "forecast" && t.qtype && !qtypes.includes(t.qtype)) qtypes.push(t.qtype);
    if ((t.role === "riskres" || t.role === "riskver") && t.topic && !riskTopics.includes(t.topic)) riskTopics.push(t.topic);
    if (t.method && !methods.includes(t.method)) methods.push(t.method);
  }
  if (!topics.length) topics.push("");
  const ctx: Ctx = { topics, qtypes: qtypes.length ? qtypes : [""], riskTopics: riskTopics.length ? riskTopics : [""] };

  // columns that have at least one task (plus all the core stages, so the frame is stable while a run grows)
  const used = new Set<string>();
  const colOf = tasks.map((t) => {
    const c = COLUMNS.find((c) => c.test(t)) ?? OTHER;
    used.add(c.id);
    return c;
  });
  const core = ["plan", "r1", "v1", "r2", "v2", "synth"];
  if (meta.allocate) core.push("alloc", "risk", "arep");
  if (meta.forecast) core.push("fc", "frep");
  if (meta.ledger) core.push("def", "anchor");
  const cols = [...COLUMNS, OTHER].filter((c) => used.has(c.id) || core.includes(c.id));

  // rows: top band = swarm row + one per method; symbol band = one per symbol
  const topRows = ["swarm", ...methods];
  const rows: Layout["rows"] = [];
  let y = HEADER_H;
  const rowY = new Map<string, number>();
  for (const r of topRows) {
    rowY.set(`top:${r}`, y + ROW / 2);
    rows.push({ label: r, y: y + ROW / 2, band: "top" });
    y += ROW;
  }
  const bandY = y + BAND_GAP;
  y = bandY;
  for (const s of symbols) {
    rowY.set(`sym:${s}`, y + ROW / 2);
    rows.push({ label: s.replace(/USDT$/, ""), y: y + ROW / 2, band: "symbol" });
    y += ROW;
  }

  // slot counts: the "other" column grows to fit
  const otherCount = new Map<string, number>();
  const slotOf = tasks.map((t, i) => {
    const c = colOf[i];
    if (c.id !== "other") return c.slot(t, ctx);
    const key = rowKey(t, methods);
    const n = otherCount.get(key) ?? 0;
    otherCount.set(key, n + 1);
    return n;
  });
  const widthOf = (c: ColumnDef) => (c.id === "other" ? Math.max(1, ...otherCount.values()) : c.slots(ctx)) * PITCH;

  const columns: Layout["columns"] = [];
  let x = ROW_LABEL_W;
  for (const c of cols) {
    const w = widthOf(c);
    columns.push({ id: c.id, label: c.label, sub: c.sub, x0: x, x1: x + w });
    x += w + COL_GAP;
  }
  const colIndex = new Map(columns.map((c, i) => [c.id, i]));

  const n = tasks.length;
  const out: Layout = {
    x: new Float32Array(n), y: new Float32Array(n), col: new Int16Array(n),
    columns, rows, width: x - COL_GAP + 16, height: y + 12, bandY,
  };
  const taken = new Set<string>();
  tasks.forEach((t, i) => {
    const ci = colIndex.get(colOf[i].id)!;
    const key = rowKey(t, methods);
    let slot = slotOf[i];
    while (taken.has(`${ci}|${key}|${slot}`)) slot++; // never draw two tasks on one spot
    taken.add(`${ci}|${key}|${slot}`);
    out.col[i] = ci;
    out.x[i] = columns[ci].x0 + slot * PITCH + PITCH / 2;
    out.y[i] = rowY.get(key) ?? rowY.get("top:swarm")!;
  });
  return out;
}

function rowKey(t: Task, methods: string[]): string {
  const s = rowSymbol(t);
  if (s) return `sym:${s}`;
  if (t.method && methods.includes(t.method)) return `top:${t.method}`;
  return "top:swarm";
}
