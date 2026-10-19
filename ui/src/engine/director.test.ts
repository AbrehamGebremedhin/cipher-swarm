import { existsSync, readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { Clock, CHASE_K } from "./clock";
import { Director, STORY_DUR, StoryTimebase } from "./director";
import { RunModel } from "./indexes";
import type { EventCols, Snapshot } from "./types";

const here = dirname(fileURLToPath(import.meta.url));
const fixture: Snapshot = JSON.parse(readFileSync(join(here, "__fixtures__", "run.json"), "utf8"));
const dataDir = join(here, "..", "..", "public", "data", "runs");
const exported: Snapshot[] = existsSync(dataDir) ? readdirSync(dataDir).map((d) => JSON.parse(readFileSync(join(dataDir, d, "run.json"), "utf8"))) : [];
const runs: [string, Snapshot][] = [["fixture", fixture], ...exported.map((s) => [s.run_id, s] as [string, Snapshot])];

function slice(e: EventCols, a: number, b: number): EventCols {
  const out = {} as EventCols;
  for (const k of Object.keys(e) as (keyof EventCols)[]) (out as unknown as Record<string, unknown[]>)[k] = (e[k] as unknown[]).slice(a, b);
  return out;
}

describe.each(runs)("director on %s", (_name, snap) => {
  const m = new RunModel(JSON.parse(JSON.stringify(snap)));
  const d = new Director(m);

  it("classifies every event and keeps story time monotonic", () => {
    expect(d.length).toBe(m.length);
    for (let i = 1; i < d.length; i++) expect(d.start[i]).toBeGreaterThanOrEqual(d.start[i - 1]);
  });

  it("never overlaps two beats on the same worker", () => {
    const last = new Map<number, number>();
    for (let i = 0; i < d.length; i++) {
      const w = m.worker[i];
      if (w < 0 || d.dur[i] === 0) continue;
      if (last.has(w)) expect(d.start[i]).toBeGreaterThanOrEqual(last.get(w)! - 1e-9);
      last.set(w, d.start[i] + d.dur[i]);
    }
  });

  it("collapses submission bursts into one beat", () => {
    for (let i = 1; i < d.length; i++) {
      if (m.kindName(i) === "task_submitted" && m.kindName(i - 1) === "task_submitted") {
        expect(d.kind[i]).toBe("member");
        expect(d.start[i]).toBe(d.start[i - 1]);
        expect(d.dur[i]).toBe(0);
      }
    }
  });

  it("maps story time back to the event (indexAtTime is the inverse of timeOf)", () => {
    const tb = new StoryTimebase(d);
    for (let i = 0; i < d.length; i += Math.max(1, Math.floor(d.length / 400))) {
      const k = tb.indexAtTime(tb.timeOf(i));
      expect(k).toBeGreaterThanOrEqual(i); // events sharing a slot (a burst) resolve to its last member
      expect(d.start[k]).toBe(d.start[i]);
    }
    expect(tb.indexAtTime(tb.duration)).toBe(d.length - 1);
  });

  it("knows a verifier that refuted from one that verified, from the digests", () => {
    const refutes = d.kind.filter((k) => k === "refute").length;
    const wrong = Object.values(m.digests).filter((x) => x.ok === false).length;
    expect(refutes).toBe(wrong);
  });

  it("shows active beats at story time T with progress in [0, 1)", () => {
    for (const T of [0, d.storyDuration * 0.3, d.storyDuration * 0.7]) {
      for (const a of d.activeStory(T)) {
        expect(a.p).toBeGreaterThanOrEqual(0);
        expect(a.p).toBeLessThan(1);
        expect(d.start[a.i]).toBeLessThanOrEqual(T);
      }
    }
  });

  it("bundles real-time beats per worker and kind", () => {
    let maxPer = 0;
    for (const T of [m.duration * 0.25, m.duration * 0.5]) {
      const act = d.activeReal(T, 64, 3);
      const per = new Map<string, number>();
      for (const a of act) per.set(`${a.worker}|${a.kind}`, (per.get(`${a.worker}|${a.kind}`) ?? 0) + 1);
      maxPer = Math.max(maxPer, ...per.values(), 0);
    }
    expect(maxPer).toBeLessThanOrEqual(3);
  });

  it("growing the run event by event gives the same plan as a bulk load", () => {
    const s = JSON.parse(JSON.stringify(snap)) as Snapshot;
    const n = s.events.seq.length;
    const head: Snapshot = { ...s, events: slice(s.events, 0, Math.min(5, n)) };
    const live = new RunModel(head);
    const ld = new Director(live);
    for (let a = 5; a < n; a += 97) {
      live.apply({ events: slice(s.events, a, Math.min(n, a + 97)), tasks: [], state: s.state, anchors: [], new_kinds: [], new_workers: [], cursor: s.cursor, more: false, digests: {} });
      ld.update();
    }
    expect(ld.kind).toEqual(d.kind);
    expect(ld.start).toEqual(d.start);
  });
});

describe("live catch-up", () => {
  it("runs faster the further behind, and settles to 1x when caught up", () => {
    const md = { duration: 100, indexAtTime: (t: number) => Math.floor(t) }; // one event per story second
    const c = new Clock(md, "live");
    c.chase = true;
    c.t = 20; // 80 events behind
    expect(c.backlog()).toBe(80);
    expect(c.chaseRate()).toBeCloseTo(1 + 80 / CHASE_K);
    let steps = 0;
    while (c.t < md.duration && steps++ < 10000) c.tick(0.05);
    expect(c.t).toBe(100);
    expect(c.chaseRate()).toBe(1);
    md.duration = 110; // new events arrive: it animates them rather than jumping
    c.tick(0.5);
    expect(c.t).toBeGreaterThan(100);
    expect(c.t).toBeLessThan(110);
    c.goLive(true);
    expect(c.t).toBe(110);
  });

  it("story slots are long enough to read", () => {
    expect(STORY_DUR.claim).toBeGreaterThanOrEqual(0.5);
    expect(STORY_DUR.anchor).toBeGreaterThan(STORY_DUR.verify);
  });
});
