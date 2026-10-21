// Wire types: exactly what ui/serve.py sends (and what `serve.py export` writes for static mode).

export type TaskStatus = "pending" | "leased" | "done" | "dead" | "skipped";

export interface Task {
  id: number;
  idem_key: string;
  role: string;
  status: TaskStatus;
  attempts: number;
  max_attempts: number;
  dep_policy: string;
  priority: number;
  error: string | null;
  symbol?: string;
  topic?: string;
  stage?: number;
  qtype?: string;
  method?: string;
  cell?: string;
  kind?: string;
  deps: number[];
}

/** Columnar events. `ts` is Python's repr(float(ts)) and `data` the stored JSON text: both hash inputs, verbatim. */
export interface EventCols {
  seq: number[];
  ts: string[];
  task: (number | null)[];
  worker: number[]; // index into workers, -1 = none
  kind: number[]; // index into kinds
  data: string[];
  prev: string[];
  h: string[];
}

export interface Anchor {
  anchor_no: number;
  kind: string;
  from_seq: number;
  to_seq: number;
  n: number;
  root: string;
  head: string;
  topic_id: string;
  hcs_seq: number;
  consensus_ts: string;
  message: Record<string, unknown>;
  root_ok?: boolean;
  mirror_url: string | null;
}

export interface RunState {
  killed: boolean;
  kill_reason: string | null;
  tokens_used: number;
  token_cap: number;
  calls_used: number;
  call_cap: number;
  counts: Record<string, number>;
  terminal: boolean;
}

export interface Cursor {
  seq: number;
  task: number;
  anchor: number;
}

/** Compact per-task result summary from serve.py's digest(), keyed by task id. Shape depends on the role. */
export interface Digest {
  error?: string;
  noop?: boolean;
  calls?: number;
  f?: [string, number | string | null, string][]; // research: metric, value, label
  ok?: boolean;
  cell?: string;
  metrics?: Record<string, number | string | null>;
  label?: string;
  refuted?: [string | null, string[]][];
  missing?: string[];
  p?: number; // forecast
  m?: [string, number][];
  w?: number[];
  q?: string;
  ai?: boolean;
  param?: string;
  value?: unknown;
  position?: string;
  citations?: number;
  verdict?: string;
  from?: string;
  to?: string;
  method?: string;
  deployed?: number;
  n?: number;
  verified?: number;
  expected?: number;
  escalated?: number;
  topic?: string;
  hcs_seq?: number;
  consensus_ts?: string;
  report?: boolean;
  digest?: string;
}

export interface Snapshot {
  run_id: string;
  db: string;
  created: number;
  meta: Record<string, unknown> & { symbols?: string[]; topics?: string[] };
  state: RunState;
  tasks: Task[];
  events: EventCols;
  kinds: string[];
  workers: string[];
  anchors: Anchor[];
  digests?: Record<string, Digest>;
  chain: { ok: boolean; problems: string[]; checked: number; unanchored_tail: number };
  cursor: Cursor;
}

export interface Delta {
  events: EventCols;
  tasks: Task[];
  state: RunState;
  anchors: Anchor[];
  digests?: Record<string, Digest>;
  new_kinds: string[];
  new_workers: string[];
  cursor: Cursor;
  more: boolean;
}

export type RunStatus = "live" | "stalled" | "done" | "killed";

export interface RunSummary {
  db: string;
  run_id: string;
  status: RunStatus;
  created: number;
  killed: boolean;
  kill_reason: string | null;
  tokens_used: number;
  token_cap: number;
  calls_used: number;
  call_cap: number;
  symbols: string[];
  topics: string[];
  ledger: boolean;
  forecast: boolean;
  counts: Record<string, number>;
  tasks: number;
  terminal: boolean;
  events: number;
  last_seq: number;
  first_ts: number | null;
  last_ts: number | null;
  anchors: number;
  topic_id: string | null;
  models: string[];
  static?: string;
}

export interface Listing {
  root: string;
  now: number;
  runs: RunSummary[];
  scoreboards: { key: string; resolved: number }[];
  default_scores: string | null;
  static?: boolean;
}

export interface TaskDetail {
  id: number;
  idem_key: string;
  role: string;
  status: TaskStatus;
  attempts: number;
  max_attempts: number;
  fence: number;
  payload: Record<string, unknown>;
  result: unknown;
  error: string | null;
  done_attempt: number | null;
  lease_owner: string | null;
  dep_policy: string;
  priority: number;
}

export interface DigestCheck {
  digest: string | null;
  self_ok: boolean;
  committed: string | null;
  committed_ok: boolean | null;
}

export interface Report {
  run_id: string;
  brief: Brief | null;
  alloc: Alloc | null;
  defense: Defense | null;
  forecasts: Record<string, unknown> | null;
  refuted: Record<string, unknown>;
  digests: Record<string, DigestCheck>;
  final_anchor: Anchor | null;
}

export interface Cell {
  label: string;
  metrics: Record<string, number | string | null>;
  [k: string]: unknown;
}

export interface Brief {
  as_of: number;
  authority: string;
  coverage: { expected_cells: number; verified_cells: number; missing: string[] };
  degraded: boolean;
  digest: string;
  snapshot_id: string;
  venue?: string;
  no_data?: Record<string, { status: "no data"; reason: string }>;
  symbols: Record<string, Record<string, Cell>>;
  [k: string]: unknown;
}

export interface Alloc {
  ranking: string[];
  proposals: Record<string, Record<string, unknown>>;
  digest: string;
  [k: string]: unknown;
}

export interface DefenseCell {
  cell: string;
  verdict: string;
  position?: string;
  original_label?: string;
  perturbed_label?: string;
  challenge?: Record<string, unknown>;
  robust?: boolean;
  overclaim?: boolean;
  citations_valid?: number;
  problems?: string[];
  [k: string]: unknown;
}

export interface Defense {
  summary: Record<string, number>;
  cells: Record<string, DefenseCell>;
  digest: string;
  [k: string]: unknown;
}

export interface Member {
  agent: string;
  p: number;
}

export interface Forecast {
  qid: string;
  qtype: string;
  symbol: string;
  t0: number;
  horizon_h: number;
  text: string;
  members: Member[];
  weights: number[];
  p_final: number;
  p_quant: number;
  routed_to_ai: boolean;
  params: Record<string, unknown>;
  context: Record<string, unknown>;
  score: {
    resolved: number;
    y: number | null;
    brier: number | null;
    outcome: Record<string, unknown> | null;
    resolved_at: number | null;
    scoreboard: string;
  } | null;
}

export interface Forecasts {
  run_id: string;
  extremize: number;
  complete: boolean;
  digest: string | null;
  routing: { asked_ai: number; total: number } | null;
  forecasts: Forecast[];
}

export interface Bucket {
  lo: number;
  hi: number;
  n: number;
  mean_p: number;
  freq: number;
}

export interface QtypeCalibration {
  n: number;
  note?: string;
  cutoffs?: number;
  positives?: number;
  model_brier?: number;
  causal_base_rate_brier?: number;
  diff?: number;
  ci95?: [number, number] | null;
  verdict?: string;
  buckets?: Bucket[];
}

export interface Calibration {
  scoreboard: string;
  calibration: { min_n: number; block: number; boot: number; qtypes: Record<string, QtypeCalibration> };
  board: {
    agents: Record<string, { forecasts: number; brier: number | null; weight: number; verified_rate: number | null; claims: number }>;
    by_qtype: Record<string, { n: number; brier: number | null; base_rate: number | null; climatology_brier: number | null; causal_climatology_brier: number | null }>;
    coverage: Record<string, unknown> | null;
    counts: Record<string, number>;
  };
  stats: { agent: string; metric: string; n: number; mean: number | null }[];
  weights: Record<string, number>;
}
