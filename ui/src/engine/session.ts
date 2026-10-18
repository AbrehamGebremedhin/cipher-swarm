// RunSession ties one run's model, clock, live stream and live chain verifier together, and batches every
// change into one notification per animation frame, so React re-renders at most once a frame.

import { Clock } from "./clock";
import { RunModel } from "./indexes";
import type { Source, StreamHandle } from "./source";
import { LiveVerifier } from "./verify";

export type StreamStatus = "replay" | "connecting" | "open" | "reconnecting" | "ended";

export class RunSession {
  readonly model: RunModel;
  readonly clock: Clock;
  readonly verifier: LiveVerifier;
  readonly live: boolean;
  stream: StreamStatus;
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
    this.clock = new Clock(model, live ? "live" : "replay");
    this.verifier = new LiveVerifier(() => this.touch());
    this.offClock = this.clock.subscribe(() => this.touch());
  }

  static async open(source: Source, db: string, run: string, live: boolean): Promise<RunSession> {
    const snap = await source.run(db, run);
    return new RunSession(source, db, new RunModel(snap), live && !snap.state.terminal);
  }

  start() {
    if (this.live) {
      const m = this.model;
      this.handle = this.source.stream(this.db, m.runId, { cursor: m.cursor, kinds: m.kinds, workers: m.workers }, {
        onDelta: (d) => {
          m.apply(d);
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
