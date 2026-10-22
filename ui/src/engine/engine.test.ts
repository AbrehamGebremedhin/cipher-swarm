import { existsSync, readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Clock } from "./clock";
import { RunModel } from "./indexes";
import type { Delta, EventCols, Snapshot } from "./types";
import { checkChain, hashEngine, LiveVerifier, merkleLevels, merkleProof, merkleRoot, pyStr, rootFromProof, sha256Hex, sha256Js } from "./verify";

const here = dirname(fileURLToPath(import.meta.url));
const fixture: Snapshot = JSON.parse(readFileSync(join(here, "__fixtures__", "run.json"), "utf8"));
const fresh = () => JSON.parse(JSON.stringify(fixture)) as Snapshot;

function sliceCols(e: EventCols, a: number, b: number): EventCols {
  const out = {} as EventCols;
  for (const k of Object.keys(e) as (keyof EventCols)[]) (out as unknown as Record<string, unknown[]>)[k] = (e[k] as unknown[]).slice(a, b);
  return out;
}

/** Split a snapshot into a head snapshot plus live deltas, the way a stream would deliver it. */
function asStream(s: Snapshot, cuts: number[]): { head: Snapshot; deltas: Delta[] } {
  const bounds = [0, ...cuts, s.events.seq.length];
  const taskAt = (seqHi: number) => {
    // tasks visible once their task_submitted event is in
    const ids = new Set<number>();
    for (let i = 0; i < s.events.seq.length && s.events.seq[i] <= seqHi; i++)
      if (s.kinds[s.events.kind[i]] === "task_submitted") ids.add(s.events.task[i]!);
    return s.tasks.filter((t) => ids.has(t.id));
  };
  const kindsUsed = (b: number) => new Set(s.events.kind.slice(0, b));
  const head: Snapshot = { ...s, events: sliceCols(s.events, 0, bounds[1]), tasks: taskAt(s.events.seq[bounds[1] - 1]) };
  const k0 = Math.max(...kindsUsed(bounds[1])) + 1;
  head.kinds = s.kinds.slice(0, k0);
  const w0 = Math.max(-1, ...s.events.worker.slice(0, bounds[1])) + 1;
  head.workers = s.workers.slice(0, w0);
  head.anchors = [];
  const deltas: Delta[] = [];
  let kCount = k0;
  let wCount = w0;
  let seen = new Set(head.tasks.map((t) => t.id));
  for (let c = 1; c < bounds.length - 1; c++) {
    const [a, b] = [bounds[c], bounds[c + 1]];
    const kMax = Math.max(kCount - 1, ...s.events.kind.slice(a, b)) + 1;
    const wMax = Math.max(wCount - 1, ...s.events.worker.slice(a, b)) + 1;
    const tasks = taskAt(s.events.seq[b - 1]).filter((t) => !seen.has(t.id));
    seen = new Set([...seen, ...tasks.map((t) => t.id)]);
    deltas.push({
      events: sliceCols(s.events, a, b), tasks, state: s.state, new_kinds: s.kinds.slice(kCount, kMax),
      new_workers: s.workers.slice(wCount, wMax), cursor: { seq: s.events.seq[b - 1], task: 0, anchor: 0 }, more: false,
      anchors: c === bounds.length - 2 ? s.anchors : [],
    });
    kCount = kMax;
    wCount = wMax;
  }
  return { head, deltas };
}

describe("pyStr matches Python json.dumps (ensure_ascii)", () => {
  it("escapes like CPython", () => {
    // expected values produced by: python3 -c 'import json; print(json.dumps(s))'
    expect(pyStr('a"b\\c')).toBe('"a\\"b\\\\c"');
    expect(pyStr("\n\r\t\b\f")).toBe('"\\n\\r\\t\\b\\f"');
    expect(pyStr("\x00\x1f\x7f")).toBe('"\\u0000\\u001f\\u007f"');
    expect(pyStr("café ↑")).toBe('"caf\\u00e9 \\u2191"');
    expect(pyStr("\u{1F680}")).toBe('"\\ud83d\\ude80"');
  });
});

describe("hash parity with cipher_swarm", () => {
  it("recomputes every fixture event hash and finds the chain intact", async () => {
    const m = new RunModel(fresh());
    const r = await checkChain(m);
    expect(r.problems).toEqual([]);
    expect(r.computed).toEqual(m.h);
    expect(m.kinds).toEqual(expect.arrayContaining(["lease_expired", "stale_rejected", "dead", "skipped", "killed"]));
  });

  it("recomputes every anchor's Merkle root and proves each leaf", async () => {
    const m = new RunModel(fresh());
    expect(m.anchors.length).toBeGreaterThan(0);
    for (const a of m.anchors) {
      const leaves = m.h.filter((_, i) => a.from_seq < m.seq[i] && m.seq[i] <= a.to_seq);
      expect(await merkleRoot(leaves)).toBe(a.root);
      const levels = await merkleLevels(leaves);
      for (let i = 0; i < leaves.length; i++) expect(await rootFromProof(leaves[i], merkleProof(levels, i))).toBe(a.root);
    }
  });

  it("tampering with one event flags exactly that event", async () => {
    const m = new RunModel(fresh());
    const target = m.kinds.indexOf("completed");
    const i = m.kind.indexOf(target);
    const r = await checkChain(m, 0, m.length, { override: new Map([[i, m.data[i].replace("}", ', "x": 1}')]]) });
    expect(r.problems.map((p) => [p.i, p.kind])).toEqual([[i, "altered"]]);
  });

  it("a broken link is reported as a link problem", async () => {
    const s = fresh();
    s.events.prev[5] = "f".repeat(64);
    const r = await checkChain(new RunModel(s));
    expect(r.problems.map((p) => [p.seq, p.kind])).toEqual([[s.events.seq[5], "link"], [s.events.seq[5], "altered"]]);
  });

});

describe("without WebCrypto (plain http from another machine, e.g. a phone on the LAN)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });
  const hexOf = (b: Uint8Array) => [...b].map((x) => x.toString(16).padStart(2, "0")).join("");

  it("the JavaScript SHA-256 matches the standard vectors and WebCrypto, across block boundaries", async () => {
    expect(hexOf(sha256Js(new Uint8Array()))).toBe("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    expect(hexOf(sha256Js(new TextEncoder().encode("abc")))).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    for (const n of [1, 55, 56, 63, 64, 65, 119, 120, 1000, 70_000]) {
      const b = new Uint8Array(n).map((_, k) => (k * 131 + n) & 255);
      expect(hexOf(sha256Js(b))).toBe(await sha256Hex(b));
    }
  });

  it("verifies the fixture chain and every anchor root without crypto.subtle", async () => {
    vi.stubGlobal("crypto", {});
    expect(hashEngine()).toBe("js");
    const m = new RunModel(fresh());
    const r = await checkChain(m);
    expect(r.problems).toEqual([]);
    expect(r.computed).toEqual(m.h);
    for (const a of m.anchors) {
      const leaves = m.h.filter((_, i) => a.from_seq < m.seq[i] && m.seq[i] <= a.to_seq);
      expect(await merkleRoot(leaves)).toBe(a.root);
    }
  });

  it("the header's live verifier reaches the last event instead of stalling at 0", async () => {
    vi.stubGlobal("crypto", {});
    const m = new RunModel(fresh());
    const v = new LiveVerifier(() => {});
    await v.catchUp(m);
    expect([v.verified, v.problems.length, v.error]).toEqual([m.length, 0, null]);
  });

  it("a verifier that cannot run says so instead of showing progress forever", async () => {
    const m = new RunModel(fresh());
    const bad = { ...m, ts: null } as unknown as RunModel; // a malformed snapshot makes hashing throw
    const v = new LiveVerifier(() => {});
    await v.catchUp(bad);
    expect(v.error).not.toBeNull();
    expect(v.verified).toBe(0);
  });
});

describe("hash parity with cipher_swarm (exported runs)", () => {
  const dataDir = join(here, "..", "..", "public", "data", "runs");
  it.skipIf(!existsSync(dataDir))("whole exported mock runs verify end to end", async () => {
    for (const d of readdirSync(dataDir)) {
      const snap: Snapshot = JSON.parse(readFileSync(join(dataDir, d, "run.json"), "utf8"));
      const m = new RunModel(snap);
      const r = await checkChain(m);
      expect(r.problems).toEqual([]);
      for (const a of m.anchors) {
        const leaves = m.h.filter((_, i) => a.from_seq < m.seq[i] && m.seq[i] <= a.to_seq);
        expect(await merkleRoot(leaves)).toBe(a.root);
      }
    }
  }, 60_000);
});

describe("RunModel", () => {
  it("derives task states from the event log", () => {
    const m = new RunModel(fresh());
    const end = m.length - 1;
    const byKey = (k: string) => m.tasks.findIndex((t) => t.idem_key === k);
    expect(m.viewAt(byKey("research:BTCUSDT:trend:a1"), end)!.view).toBe("done");
    expect(m.viewAt(byKey("research:ETHUSDT:trend:a1"), end)!.view).toBe("dead");
    expect(m.viewAt(byKey("verify:ETHUSDT:trend:a1"), end)!.view).toBe("skipped");
    expect(m.viewAt(byKey("plan"), 0)).toBeNull(); // run_created comes first
    const retried = byKey("research:BTCUSDT:trend:a1");
    expect(m.transitions[retried].map((t) => t.view)).toEqual(["pending", "claimed", "retry", "claimed", "done"]);
    const counts = m.counts(end);
    expect(counts.done + counts.dead + counts.skipped).toBe(m.tasks.length);
  });

  it("builds attempt segments per worker, including expired leases and stale completions", () => {
    const m = new RunModel(fresh());
    const eth = m.tasks.findIndex((t) => t.idem_key === "research:ETHUSDT:funding:a1");
    const segs = m.segments.filter((s) => s.task === eth);
    expect(segs.map((s) => [m.workers[s.worker], s.outcome])).toEqual([["w3", "expired"], ["w1", "done"]]);
    const w3 = m.workers.indexOf("w3");
    expect(m.workerTicks[w3].map((t) => t.kind)).toContain("stale");
    const btc = m.tasks.findIndex((t) => t.idem_key === "research:BTCUSDT:funding:a1");
    const s = m.segments.find((x) => x.task === btc)!;
    expect([s.llm, s.tools, s.outcome]).toEqual([1, 1, "done"]);
    expect(m.markers.map((x) => x.kind)).toEqual(["failed_retry", "lease_expired", "stale_rejected", "dead", "skipped", "killed"]);
  });

  it("appending live deltas gives the same model as a bulk load", () => {
    const bulk = new RunModel(fresh());
    for (const cuts of [[3], [5, 11, 17], Array.from({ length: 28 }, (_, i) => i + 1)]) {
      const { head, deltas } = asStream(fresh(), cuts);
      const live = new RunModel(head);
      for (const d of deltas) live.apply(d);
      for (const k of ["seq", "h", "task", "worker", "kind", "t", "tokensPrefix", "submittedCount"] as const)
        expect(live[k].map((x) => (k === "worker" || k === "kind" ? (k === "worker" ? live.workers[x as number] : live.kinds[x as number]) : x)))
          .toEqual(bulk[k].map((x) => (k === "worker" ? bulk.workers[x as number] : k === "kind" ? bulk.kinds[x as number] : x)));
      expect(live.segments.map((s) => [s.start, s.end, s.outcome])).toEqual(bulk.segments.map((s) => [s.start, s.end, s.outcome]));
      for (let i = 0; i < bulk.length; i++) expect(live.viewsAt(i).view).toEqual(bulk.viewsAt(i).view);
      expect(live.anchors.length).toBe(bulk.anchors.length);
    }
  });

  it("ignores duplicate events after a reconnect", () => {
    const s = fresh();
    const m = new RunModel({ ...s, events: sliceCols(s.events, 0, 10) });
    const d: Delta = { events: sliceCols(s.events, 5, 15), tasks: s.tasks, state: s.state, anchors: [], new_kinds: [],
                       new_workers: [], cursor: s.cursor, more: false };
    m.apply(d);
    expect(m.seq).toEqual(s.events.seq.slice(0, 15));
  });

  it("scrubbing backward equals replaying forward", () => {
    const m = new RunModel(fresh());
    const forward: string[][] = [];
    for (let i = -1; i < m.length; i++) forward.push(m.viewsAt(i).view);
    for (let i = m.length - 1; i >= -1; i--) expect(m.viewsAt(i).view).toEqual(forward[i + 1]);
  });

  it("anchors become visible when their anchor task completes, or at their last event", () => {
    const m = new RunModel(fresh());
    const a = m.anchors[0];
    const k = m.anchorVisibleAt(a);
    expect(m.seq[k]).toBe(a.to_seq);
    expect(m.anchorsAt(k - 1)).toEqual([]);
    expect(m.anchorsAt(k)).toEqual([a]);
    expect(m.anchorOf(m.length - 1)).toBeNull(); // the tail after the anchor
  });
});

describe("Clock", () => {
  const model = (duration: number) => ({ duration, indexAtTime: (t: number) => Math.floor(t) });

  it("fit plays any run in about a minute; fixed speeds are real-time multiples", () => {
    const c = new Clock(model(600), "replay");
    expect(c.rate()).toBe(10);
    c.play();
    c.tick(30);
    expect(c.t).toBe(300);
    c.setSpeed(2);
    c.tick(10);
    expect(c.t).toBe(320);
    c.tick(1000);
    expect([c.t, c.playing]).toEqual([600, false]);
    c.play(); // replay restarts from the top
    expect(c.t).toBe(0);
    expect(new Clock(model(5), "replay").rate()).toBe(1); // short runs never play slower than real time
  });

  it("live mode follows the head, scrubbing unfollows, LIVE returns", () => {
    const md = { duration: 10, indexAtTime: (t: number) => Math.floor(t) };
    const c = new Clock(md, "live");
    expect([c.following, c.t]).toEqual([true, 10]);
    md.duration = 20;
    c.tick(0.016);
    expect(c.t).toBe(20);
    c.scrub(5);
    expect([c.following, c.index]).toEqual([false, 5]);
    md.duration = 30;
    c.tick(1);
    expect(c.t).toBe(5); // paused in the past while the run grows
    c.setSpeed(8);
    c.play();
    c.tick(1);
    expect(c.t).toBe(13);
    c.goLive();
    expect([c.following, c.t]).toEqual([true, 30]);
  });

  it("notifies subscribers", () => {
    const c = new Clock(model(10), "replay");
    let n = 0;
    const off = c.subscribe(() => n++);
    c.play();
    c.tick(1);
    off();
    c.tick(1);
    expect(n).toBe(2);
  });
});

describe("forecast aggregation matches cipher_swarm", async () => {
  const { aggregate } = await import("./forecast");
  const dir = join(here, "..", "..", "public", "data", "runs");
  it.skipIf(!existsSync(dir))("recomputes every exported p_final", () => {
    for (const d of readdirSync(dir)) {
      const fc = JSON.parse(readFileSync(join(dir, d, "forecasts.json"), "utf8"));
      expect(fc.forecasts.length).toBeGreaterThan(0);
      for (const f of fc.forecasts) {
        const a = aggregate(f.members.map((m: { p: number }) => m.p), f.weights, fc.extremize);
        expect(Math.abs(a.p - f.p_final)).toBeLessThan(5e-7); // p_final is rounded to 6 places
      }
    }
  });
  it("weights shift the result toward the heavier member", () => {
    expect(aggregate([0.9, 0.5], [1, 1]).p).toBeCloseTo(0.75, 2);
    expect(aggregate([0.9, 0.5], [3, 1]).p).toBeGreaterThan(aggregate([0.9, 0.5], [1, 1]).p);
  });
});
