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

export const CHASE_K = 40; // live catch-up: one extra x of speed per CHASE_K events of backlog
export const CHASE_MAX = 200;

type Listener = () => void;

export class Clock {
  mode: "live" | "replay";
  t = 0;
  playing = false;
  speed: Speed = "fit";
  following: boolean;
  /** Live story mode: while following, play forward toward the head (faster the further behind) instead of
   * jumping to it, so every beat is still animated. */
  chase = false;
  /** Seconds "fit" aims to play the whole timeline in. */
  fitSeconds = FIT_S;
  private listeners = new Set<Listener>();

  constructor(private model: ClockModel, mode: "live" | "replay") {
    this.mode = mode;
    this.following = mode === "live";
    this.t = mode === "live" ? model.duration : 0;
  }

  setModel(model: ClockModel) {
    this.model = model;
    if (this.following && !this.chase) this.t = model.duration;
    this.emit();
  }

  /** Switch time base (story <-> real) keeping the playhead on the same event. */
  rebase(model: ClockModel, t: number, opts: { chase?: boolean; fitSeconds?: number } = {}) {
    this.model = model;
    this.chase = opts.chase ?? this.chase;
    this.fitSeconds = opts.fitSeconds ?? this.fitSeconds;
    this.t = this.following && !this.chase ? model.duration : Math.max(0, Math.min(model.duration, t));
    this.emit();
  }

  /** Events between the playhead and the newest event. */
  backlog(): number {
    return Math.max(0, this.model.indexAtTime(this.model.duration) - this.index);
  }

  chaseRate(): number {
    const base = this.speed === "fit" ? 1 : this.speed;
    return Math.min(CHASE_MAX, base * (1 + this.backlog() / CHASE_K));
  }

  get index(): number {
    return this.model.indexAtTime(this.t);
  }

  get atEnd(): boolean {
    return this.t >= this.model.duration;
  }

  /** Effective multiplier of real time. */
  rate(): number {
    if (this.speed === "fit") return Math.max(1, this.model.duration / this.fitSeconds);
    return this.speed;
  }

  tick(dt: number) {
    if (this.following && this.chase) {
      const end = this.model.duration;
      if (this.t < end) {
        this.t = Math.min(end, this.t + dt * this.chaseRate());
        this.emit();
      }
      return;
    }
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

  /** Follow the head again. In chase mode this resumes catching up; `jump` skips the backlog. */
  goLive(jump = false) {
    if (this.mode !== "live") return;
    const wasFollowing = this.following;
    this.following = true;
    this.playing = false;
    if (!this.chase || jump || wasFollowing) this.t = this.model.duration;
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
