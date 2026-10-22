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

function unhex(h: string): Uint8Array {
  const out = new Uint8Array(h.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(h.substr(i * 2, 2), 16);
  return out;
}

// SHA-256 (FIPS 180-4) in plain JavaScript. Browsers expose crypto.subtle only in a secure context, so a page
// opened over plain http from another machine (a phone on the LAN: http://192.168.x.x:8765) has no WebCrypto.
// The check must not depend on how the page was reached, so hashing falls back to this.
const K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01,
  0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
  0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147,
  0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08,
  0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
  0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

export function sha256Js(msg: Uint8Array): Uint8Array {
  const len = msg.length;
  const padded = new Uint8Array((((len + 9 + 63) >> 6) << 6));
  padded.set(msg);
  padded[len] = 0x80;
  const dv = new DataView(padded.buffer);
  dv.setUint32(padded.length - 8, Math.floor(len / 0x20000000));
  dv.setUint32(padded.length - 4, (len << 3) >>> 0);
  const H = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  const W = new Uint32Array(64);
  for (let off = 0; off < padded.length; off += 64) {
    for (let t = 0; t < 16; t++) W[t] = dv.getUint32(off + t * 4);
    for (let t = 16; t < 64; t++) {
      const a = W[t - 15];
      const b = W[t - 2];
      const s0 = ((a >>> 7) | (a << 25)) ^ ((a >>> 18) | (a << 14)) ^ (a >>> 3);
      const s1 = ((b >>> 17) | (b << 15)) ^ ((b >>> 19) | (b << 13)) ^ (b >>> 10);
      W[t] = (W[t - 16] + s0 + W[t - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let t = 0; t < 64; t++) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const t1 = (h + S1 + ((e & f) ^ (~e & g)) + K[t] + W[t]) >>> 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const t2 = (S0 + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
      h = g;
      g = f;
      f = e;
      e = (d + t1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (t1 + t2) >>> 0;
    }
    H[0] += a;
    H[1] += b;
    H[2] += c;
    H[3] += d;
    H[4] += e;
    H[5] += f;
    H[6] += g;
    H[7] += h;
  }
  const out = new Uint8Array(32);
  const ov = new DataView(out.buffer);
  for (let k = 0; k < 8; k++) ov.setUint32(k * 4, H[k]);
  return out;
}

/** "webcrypto" in a secure context, else "js" (the same SHA-256, computed by sha256Js). */
export function hashEngine(): "webcrypto" | "js" {
  return globalThis.crypto?.subtle ? "webcrypto" : "js";
}

async function digest(bytes: Uint8Array): Promise<Uint8Array> {
  const c = globalThis.crypto?.subtle;
  return c ? new Uint8Array(await c.digest("SHA-256", bytes as BufferSource)) : sha256Js(bytes);
}

export async function sha256Hex(data: string | Uint8Array): Promise<string> {
  const bytes = typeof data === "string" ? enc.encode(data) : data;
  return toHex(await digest(bytes));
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
  return digest(buf);
}

async function node(a: Uint8Array, b: Uint8Array): Promise<Uint8Array> {
  const buf = new Uint8Array(1 + a.length + b.length);
  buf[0] = 1;
  buf.set(a, 1);
  buf.set(b, 1 + a.length);
  return digest(buf);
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
  /** Set when the check itself could not run (not a broken chain); shown instead of a progress count. */
  error: string | null = null;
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
    this.busy = run()
      .catch((e) => {
        this.error = String((e as Error)?.message ?? e);
        this.onChange();
      })
      .finally(() => {
        this.busy = null;
      });
    return this.busy;
  }
}
