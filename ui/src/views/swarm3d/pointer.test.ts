import { describe, expect, it } from "vitest";
import { TAP_SLOP_PX, TOUCH_REACH_PX, TapTracker, hitOffsets, isTap } from "./pointer";

describe("tap versus drag", () => {
  it("a press that moves up to 8px is a tap, more is a drag", () => {
    expect(TAP_SLOP_PX).toBe(8);
    expect(isTap({ x: 10, y: 10 }, { x: 10, y: 10 })).toBe(true);
    expect(isTap({ x: 10, y: 10 }, { x: 15.6, y: 15.6 })).toBe(true); // 7.9px diagonally
    expect(isTap({ x: 10, y: 10 }, { x: 16, y: 16 })).toBe(false); // 8.5px diagonally
    expect(isTap({ x: 0, y: 0 }, { x: 0, y: 9 })).toBe(false);
  });

  it("one finger taps; a drag, a pinch or a cancelled press never selects", () => {
    const t = new TapTracker();
    t.down(1, 100, 100);
    expect(t.pressed).toBe(true);
    expect(t.up(1, 103, 104)).toBe(true);
    expect(t.pressed).toBe(false);

    t.down(1, 100, 100);
    expect(t.up(1, 140, 100)).toBe(false); // orbit drag

    t.down(1, 100, 100);
    t.down(2, 200, 200); // second finger: pinch
    expect(t.up(2, 200, 200)).toBe(false);
    expect(t.up(1, 100, 100)).toBe(false);
    t.down(1, 50, 50); // the next single tap works again
    expect(t.up(1, 50, 50)).toBe(true);

    t.down(3, 10, 10);
    t.cancel(3);
    expect(t.up(3, 10, 10)).toBe(false);
    expect(t.up(9, 0, 0)).toBe(false); // an up without a down
  });
});

describe("touch hit area", () => {
  it("a mouse tests only the pointer itself", () => {
    expect(hitOffsets(false)).toEqual([[0, 0]]);
  });

  it("a finger tests the point first, then rings out to the reach, nearest first", () => {
    const o = hitOffsets(true);
    expect(o[0]).toEqual([0, 0]);
    const d = o.map(([x, y]) => Math.hypot(x, y));
    for (let k = 1; k < d.length; k++) expect(d[k]).toBeGreaterThanOrEqual(d[k - 1] - 1e-9);
    expect(Math.max(...d)).toBeCloseTo(TOUCH_REACH_PX);
    // every direction is covered at the outer ring
    const outer = o.filter(([x, y]) => Math.abs(Math.hypot(x, y) - TOUCH_REACH_PX) < 1e-6);
    expect(outer.length).toBeGreaterThanOrEqual(12);
  });
});
