// RunSession ties one run's model, director, clock, live stream and live chain verifier together, and batches
// every change into one notification per animation frame, so React re-renders at most once a frame.

import { Clock } from "./clock";
import { Director, RealTimebase, STORY_FIT_S, StoryTimebase, type Timebase } from "./director";
import { FIT_S } from "./clock";
import { RunModel } from "./indexes";
import type { Source, StreamHandle } from "./source";
import { LiveVerifier } from "./verify";

export type StreamStatus = "replay" | "connecting" | "open" | "reconnecting" | "ended";
export type TimebaseMode = "story" | "real";
/** Story mode starts at 4x: slow enough to read each value, about ten minutes for a full 24-coin run. */
export const STORY_SPEED = 4 as const;

function savedTimebase(): TimebaseMode {
  try {
    const v = localStorage.getItem("swarm-ui:timebase");
    if (v === "story" || v === "real") return v;
  } catch {
    /* storage unavailable */
  }
  return "story";
}

export class RunSession {
  readonly model: RunModel;
  readonly director: Director;
  readonly clock: Clock;
  readonly verifier: LiveVerifier;
  readonly live: boolean;
  stream: StreamStatus;
  timebaseMode: TimebaseMode;
  timebase: Timebase;
  version = 0;
  private handle: StreamHandle | null = null;
  private raf = 0;
  private last = 0;
  private dirty = true;
  private listeners = new Set<() => void>();
  private offClock: () => void;

  constructor(readonly source: Source, readonly db: string, model: RunModel, live: boolean) {
    this.model = model;
    this.live = live;
    this.stream = live ? "connecting" : "replay";
    this.director = new Director(model);
    this.timebaseMode = savedTimebase();
    this.timebase = this.timebaseMode === "story" ? new StoryTimebase(this.director) : new RealTimebase(model);
    this.clock = new Clock(this.timebase, live ? "live" : "replay");
    this.clock.chase = live && this.timebaseMode === "story";
    this.clock.fitSeconds = this.timebaseMode === "story" ? STORY_FIT_S : FIT_S;
    if (this.timebaseMode === "story") this.clock.speed = STORY_SPEED;
    this.verifier = new LiveVerifier(() => this.touch());
    this.offClock = this.clock.subscribe(() => this.touch());
  }

  static async open(source: Source, db: string, run: string, live: boolean): Promise<RunSession> {
    const snap = await source.run(db, run);
    return new RunSession(source, db, new RunModel(snap), live && !snap.state.terminal);
  }

  /** Story (every step gets a readable slot) or real time (true timing, bursts bundled). */
  setTimebase(mode: TimebaseMode) {
    if (mode === this.timebaseMode) return;
    const i = this.clock.index;
    this.timebaseMode = mode;
    this.timebase = mode === "story" ? new StoryTimebase(this.director) : new RealTimebase(this.model);
    this.clock.rebase(this.timebase, this.timebase.timeOf(i), {
      chase: this.live && mode === "story",
      fitSeconds: mode === "story" ? STORY_FIT_S : FIT_S,
    });
    this.clock.setSpeed(mode === "story" ? STORY_SPEED : "fit");
    try {
      localStorage.setItem("swarm-ui:timebase", mode);
    } catch {
      /* storage unavailable */
    }
    this.touch();
  }

  start() {
    if (this.live) {
      const m = this.model;
      this.handle = this.source.stream(this.db, m.runId, { cursor: m.cursor, kinds: m.kinds, workers: m.workers }, {
        onDelta: (d) => {
          m.apply(d);
          this.director.update();
          void this.verifier.catchUp(m);
          this.touch();
        },
        onEnd: () => {
          this.stream = "ended";
          this.touch();
        },
        onStatus: (s) => {
          if (this.stream !== "ended") this.stream = s;
          this.touch();
        },
      });
    }
    void this.verifier.catchUp(this.model);
    const loop = (now: number) => {
      const dt = this.last ? Math.min(0.25, (now - this.last) / 1000) : 0;
      this.last = now;
      this.clock.tick(dt);
      if (this.dirty) {
        this.dirty = false;
        this.version++;
        for (const fn of this.listeners) fn();
      }
      this.raf = requestAnimationFrame(loop);
    };
    this.raf = requestAnimationFrame(loop);
  }

  stop() {
    cancelAnimationFrame(this.raf);
    this.handle?.close();
    this.offClock();
    this.listeners.clear();
  }

  touch() {
    this.dirty = true;
  }

  subscribe = (fn: () => void) => {
    this.listeners.add(fn);
    return () => {
      this.listeners.delete(fn);
    };
  };

  getVersion = () => this.version;
}
