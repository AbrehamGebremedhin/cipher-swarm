// Tap versus drag, and the touch hit area, for the 3D stage. Pure, so the rules are unit-tested without WebGL.

/** A press that moves less than this (CSS px) between down and up is a tap, not an orbit drag. */
export const TAP_SLOP_PX = 8;

/** Extra reach of a touch or pen tap (CSS px): a fingertip covers more than one pixel of a small cube. */
export const TOUCH_REACH_PX = 22;

export const isTap = (down: { x: number; y: number }, up: { x: number; y: number }, slop = TAP_SLOP_PX): boolean =>
  Math.hypot(up.x - down.x, up.y - down.y) <= slop;

/** Offsets to try, nearest first: the point itself, then rings out to `reach`. A mouse gets only the point. */
export function hitOffsets(coarse: boolean, reach = TOUCH_REACH_PX): [number, number][] {
  const out: [number, number][] = [[0, 0]];
  if (!coarse) return out;
  for (const r of [reach / 3, (2 * reach) / 3, reach]) {
    const n = r < reach / 2 ? 8 : 12;
    for (let k = 0; k < n; k++) {
      const a = (k / n) * Math.PI * 2;
      out.push([r * Math.cos(a), r * Math.sin(a)]);
    }
  }
  return out;
}

/** Tracks the pointers on the stage so one finger's tap selects, while a drag or a pinch (two fingers) never does. */
export class TapTracker {
  private downs = new Map<number, { x: number; y: number }>();
  private multi = false;

  down(id: number, x: number, y: number) {
    this.downs.set(id, { x, y });
    if (this.downs.size > 1) this.multi = true;
  }

  /** The pointer lifted: true when it was a tap. */
  up(id: number, x: number, y: number): boolean {
    const d = this.downs.get(id);
    this.downs.delete(id);
    const multi = this.multi;
    if (!this.downs.size) this.multi = false;
    return !!d && !multi && isTap(d, { x, y });
  }

  cancel(id: number) {
    this.downs.delete(id);
    if (!this.downs.size) this.multi = false;
  }

  get pressed(): boolean {
    return this.downs.size > 0;
  }
}
