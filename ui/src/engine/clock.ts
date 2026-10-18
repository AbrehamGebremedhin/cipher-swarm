// One playback clock drives every view. Position is a time t (seconds since the run's first event);
// the cursor is the last event at or before t. Two modes:
//   live   - `following` pins t to the newest event; scrubbing back unfollows, LIVE re-follows.
//   replay - play/pause at a speed: "fit" plays the whole run in FIT_S seconds, or 1x..64x real time.
// The clock has no timer of its own: the UI calls tick(dt) from requestAnimationFrame, and tests call it directly.

export type Speed = "fit" | 1 | 2 | 4 | 8 | 16 | 32 | 64;
export const SPEEDS: Speed[] = ["fit", 1, 2, 4, 8, 16, 32, 64];
export const FIT_S = 60;

export interface ClockModel {
  readonly duration: number;
  indexAtTime(t: number): number;
}

type Listener = () => void;

export class Clock {
  mode: "live" | "replay";
  t = 0;
  playing = false;
  speed: Speed = "fit";
  following: boolean;
  private listeners = new Set<Listener>();

  constructor(private model: ClockModel, mode: "live" | "replay") {
    this.mode = mode;
    this.following = mode === "live";
    this.t = mode === "live" ? model.duration : 0;
  }

  setModel(model: ClockModel) {
    this.model = model;
    if (this.following) this.t = model.duration;
    this.emit();
  }

  get index(): number {
    return this.model.indexAtTime(this.t);
  }

  get atEnd(): boolean {
    return this.t >= this.model.duration;
  }

  /** Effective multiplier of real time. */
  rate(): number {
    if (this.speed === "fit") return Math.max(1, this.model.duration / FIT_S);
    return this.speed;
  }

  tick(dt: number) {
    if (this.following) {
      if (this.t !== this.model.duration) {
        this.t = this.model.duration;
        this.emit();
      }
      return;
    }
    if (!this.playing) return;
    const end = this.model.duration;
    this.t = Math.min(end, this.t + dt * this.rate());
    if (this.t >= end) {
      if (this.mode === "live") this.following = true; // caught up with the head
      this.playing = false;
    }
    this.emit();
  }

  play() {
    if (this.following) return;
    if (this.atEnd && this.mode === "replay") this.t = 0;
    this.playing = true;
    this.emit();
  }

  pause() {
    if (this.mode === "live" && this.following) this.following = false;
    this.playing = false;
    this.emit();
  }

  toggle() {
    if (this.playing || this.following) this.pause();
    else this.play();
  }

  seek(t: number) {
    this.t = Math.max(0, Math.min(this.model.duration, t));
    if (this.mode === "live") this.following = this.t >= this.model.duration && this.following;
    this.emit();
  }

  /** Scrub by user: always leaves live-follow. */
  scrub(t: number) {
    this.following = false;
    this.seek(t);
  }

  goLive() {
    if (this.mode !== "live") return;
    this.following = true;
    this.playing = false;
    this.t = this.model.duration;
    this.emit();
  }

  setSpeed(s: Speed) {
    this.speed = s;
    this.emit();
  }

  subscribe(fn: Listener): () => void {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  emit() {
    for (const fn of this.listeners) fn();
  }
}
