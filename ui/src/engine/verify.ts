// In-browser re-verification of the run's hash chain and Merkle anchors, bit-for-bit with cipher_swarm:
//   event_hash = sha256(json.dumps([prev, repr(float(ts)), run_id, task_id, worker, kind, data_json],
//                                  separators=(",", ":")))          (store.py)
//   leaf = sha256(0x00 || h), node = sha256(0x01 || a || b), odd node promoted   (ledger.py)
// The server sends ts as the exact repr string and data as the stored JSON text, so nothing is re-serialized
// here except the outer list, which needs Python's ensure_ascii string escaping.

export interface ChainSource {
  runId: string;
  seq: number[];
  ts: string[];
  taskId: (number | null)[];
  worker: number[];
  workers: string[];
  kind: number[];
  kinds: string[];
  data: string[];
  prev: string[];
  h: string[];
}

export const GENESIS = "0".repeat(64);

const SHORT: Record<string, string> = { '"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f" };

/** Python json.dumps(s) with the default ensure_ascii=True. */
export function pyStr(s: string): string {
  let out = '"';
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    const c = s.charCodeAt(i);
    if (SHORT[ch]) out += SHORT[ch];
    else if (c < 0x20 || c > 0x7e) out += "\\u" + c.toString(16).padStart(4, "0");
    else out += ch;
  }
  return out + '"';
}

export function eventBody(prev: string, ts: string, runId: string, taskId: number | null, worker: string | null,
                          kind: string, data: string): string {
  const parts = [pyStr(prev), pyStr(ts), pyStr(runId), taskId === null ? "null" : String(taskId),
                 worker === null ? "null" : pyStr(worker), pyStr(kind), pyStr(data)];
  return "[" + parts.join(",") + "]";
}

const enc = new TextEncoder();

function hex(buf: ArrayBuffer): string {
  const b = new Uint8Array(buf);
  let s = "";
  for (let i = 0; i < b.length; i++) s += b[i].toString(16).padStart(2, "0");
  return s;
}

function unhex(h: string): Uint8Array {
  const out = new Uint8Array(h.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(h.substr(i * 2, 2), 16);
  return out;
}

function subtle(): SubtleCrypto {
  const c = globalThis.crypto?.subtle;
  if (!c) throw new Error("WebCrypto is unavailable (the page must be served from localhost or https)");
  return c;
}

export async function sha256Hex(data: string | Uint8Array): Promise<string> {
  const bytes = typeof data === "string" ? enc.encode(data) : data;
  return hex(await subtle().digest("SHA-256", bytes as BufferSource));
}

export function eventHashOf(src: ChainSource, i: number, dataOverride?: string): Promise<string> {
  const w = src.worker[i];
  return sha256Hex(eventBody(src.prev[i], src.ts[i], src.runId, src.taskId[i], w < 0 ? null : src.workers[w],
                             src.kinds[src.kind[i]], dataOverride ?? src.data[i]));
}

export interface Problem {
  i: number;
  seq: number;
  kind: "link" | "altered";
  message: string;
}

export interface ChainResult {
  checked: number;
  problems: Problem[];
  computed: string[]; // recomputed hashes for [from, to)
}

/** ledger.check_chain, in the browser: recompute each hash and check each link to the previous stored hash. */
export async function checkChain(src: ChainSource, from = 0, to = src.seq.length,
                                 opts: { override?: Map<number, string>; onProgress?: (done: number) => void; chunk?: number } = {}):
  Promise<ChainResult> {
  const chunk = opts.chunk ?? 256;
  const problems: Problem[] = [];
  const computed: string[] = [];
  let prev = from === 0 ? GENESIS : src.h[from - 1];
  for (let a = from; a < to; a += chunk) {
    const b = Math.min(to, a + chunk);
    const hs = await Promise.all(Array.from({ length: b - a }, (_, k) => eventHashOf(src, a + k, opts.override?.get(a + k))));
    for (let k = 0; k < hs.length; k++) {
      const i = a + k;
      if (src.prev[i] !== prev)
        problems.push({ i, seq: src.seq[i], kind: "link", message: `event ${src.seq[i]}: broken link (prev does not match the previous event)` });
      if (hs[k] !== src.h[i])
        problems.push({ i, seq: src.seq[i], kind: "altered", message: `event ${src.seq[i]}: content does not match its hash (altered)` });
      computed.push(hs[k]);
      prev = src.h[i];
    }
    opts.onProgress?.(b - from);
  }
  return { checked: to - from, problems, computed };
}

async function leaf(h: string): Promise<Uint8Array> {
  const b = unhex(h);
  const buf = new Uint8Array(b.length + 1);
  buf[0] = 0;
  buf.set(b, 1);
  return new Uint8Array(await subtle().digest("SHA-256", buf));
}

async function node(a: Uint8Array, b: Uint8Array): Promise<Uint8Array> {
  const buf = new Uint8Array(1 + a.length + b.length);
  buf[0] = 1;
  buf.set(a, 1);
  buf.set(b, 1 + a.length);
  return new Uint8Array(await subtle().digest("SHA-256", buf));
}

function toHex(b: Uint8Array): string {
  let s = "";
  for (let i = 0; i < b.length; i++) s += b[i].toString(16).padStart(2, "0");
  return s;
}

/** Every level of the Merkle tree, leaves first, root last (as hex). */
export async function merkleLevels(leaves: string[]): Promise<string[][]> {
  if (!leaves.length) throw new Error("no leaves");
  let level = await Promise.all(leaves.map(leaf));
  const levels: Uint8Array[][] = [level];
  while (level.length > 1) {
    const pairs: Promise<Uint8Array>[] = [];
    for (let i = 0; i + 1 < level.length; i += 2) pairs.push(node(level[i], level[i + 1]));
    const nxt = await Promise.all(pairs);
    if (level.length % 2) nxt.push(level[level.length - 1]);
    level = nxt;
    levels.push(level);
  }
  return levels.map((l) => l.map(toHex));
}

export async function merkleRoot(leaves: string[]): Promise<string> {
  const lv = await merkleLevels(leaves);
  return lv[lv.length - 1][0];
}

/** ledger.merkle_proof over precomputed levels: [side, sibling]; side "L" means the sibling is on the left. */
export function merkleProof(levels: string[][], index: number): [("L" | "R"), string][] {
  const path: [("L" | "R"), string][] = [];
  let i = index;
  for (let d = 0; d < levels.length - 1; d++) {
    const lv = levels[d];
    if (i % 2 === 1) path.push(["L", lv[i - 1]]);
    else if (i + 1 < lv.length) path.push(["R", lv[i + 1]]);
    i = i >> 1;
  }
  return path;
}

/** Index of each proof step's node per level, for drawing the path (leaf index -> parent indexes). */
export function proofIndexes(levels: string[][], index: number): number[] {
  const out = [index];
  let i = index;
  for (let d = 0; d < levels.length - 1; d++) {
    i = i >> 1;
    out.push(i);
  }
  return out;
}

export async function rootFromProof(leafHex: string, path: [("L" | "R"), string][]): Promise<string> {
  let h = await leaf(leafHex);
  for (const [side, sib] of path) h = side === "L" ? await node(unhex(sib), h) : await node(h, unhex(sib));
  return toHex(h);
}

/** Verifies a live run as it grows: each call checks only the events that arrived since the last one. */
export class LiveVerifier {
  verified = 0;
  problems: Problem[] = [];
  private busy: Promise<void> | null = null;

  constructor(private onChange: () => void) {}

  catchUp(src: ChainSource): Promise<void> {
    if (this.busy) return this.busy;
    const run = async () => {
      while (this.verified < src.seq.length) {
        const to = Math.min(src.seq.length, this.verified + 1024);
        const r = await checkChain(src, this.verified, to);
        this.problems.push(...r.problems);
        this.verified = to;
        this.onChange();
      }
    };
    this.busy = run().finally(() => {
      this.busy = null;
    });
    return this.busy;
  }
}
