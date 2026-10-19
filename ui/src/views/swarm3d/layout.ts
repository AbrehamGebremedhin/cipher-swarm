// Scene geometry as plain math (no three.js), so it can be unit-tested and stays stable as a live run grows.
// World units: y is up; the task pool sits at the origin, worker stations on a ring around it, and the hash
// chain rises as a helix behind them with the Hedera beacon above it.

import type { Task } from "../../engine/types";
import { COLUMNS, rowSymbol } from "../../engine/dagLayout";

export const POOL_SPACING = 0.46; // phyllotaxis scale: r = c * sqrt(k)
export const STATION_RADIUS = 25;
export const CRADLE_Y = 3.6;
export const CHAIN_CENTER = { x: 0, z: -34 };
export const CHAIN_RADIUS = 8;
export const CHAIN_VISIBLE = 140; // newest blocks drawn in the helix
export const CHAIN_TURN = 0.33; // radians per block
export const CHAIN_RISE = 0.13; // world units per block
export const BEACON = { x: 0, y: 25, z: -34 };
/** Where the anchor worker stands, and the Merkle tree rises above it before its root flies to the beacon. */
export const ANCHOR_SITE = { x: 20, y: 0, z: -24 };
export const MERKLE_BASE = { x: 20, y: 5.5, z: -24 };
const GOLDEN = Math.PI * (3 - Math.sqrt(5));

export interface Vec3 {
  x: number;
  y: number;
  z: number;
}

/** Order tasks by stage (the DAG's columns), then symbol, then key, so stages form bands in the pool. */
export function poolOrder(tasks: Task[]): number[] {
  const col = (t: Task) => {
    const k = COLUMNS.findIndex((c) => c.test(t));
    return k < 0 ? COLUMNS.length : k;
  };
  return tasks
    .map((t, i) => ({ i, c: col(t), s: rowSymbol(t) ?? "", k: t.idem_key }))
    .sort((a, b) => a.c - b.c || a.s.localeCompare(b.s) || a.k.localeCompare(b.k))
    .map((x) => x.i);
}

/** Slot of the k-th task in pool order: a sunflower (phyllotaxis) disc, densest bands in the middle. */
export function poolSlot(k: number): Vec3 {
  const r = POOL_SPACING * Math.sqrt(k + 0.5);
  const a = k * GOLDEN;
  return { x: r * Math.cos(a), y: 0.25, z: r * Math.sin(a) };
}

/** Pool slots for every task, by task index. Slots depend only on the task set, so they never move mid-run
 * except when new tasks are planned (which only happens in bursts). */
export function poolSlots(tasks: Task[]): Vec3[] {
  const order = poolOrder(tasks);
  const out: Vec3[] = new Array(tasks.length);
  order.forEach((ti, k) => (out[ti] = poolSlot(k)));
  return out;
}

/** Stations: work workers spread over the front 240 degrees of the ring, anchor workers at the back by the chain. */
export function stationPositions(workers: string[]): Vec3[] {
  const work = workers.map((w, i) => ({ w, i })).filter((x) => !x.w.startsWith("anchor"));
  const anchors = workers.map((w, i) => ({ w, i })).filter((x) => x.w.startsWith("anchor"));
  const num = (w: string) => parseInt(/(\d+)$/.exec(w)?.[1] ?? "0", 10);
  work.sort((a, b) => num(a.w) - num(b.w));
  const out: Vec3[] = new Array(workers.length);
  const span = (Math.PI * 4) / 3;
  work.forEach((x, k) => {
    const a = Math.PI / 2 - span / 2 + (work.length === 1 ? span / 2 : (span * k) / (work.length - 1)); // front arc, +z toward the camera
    out[x.i] = { x: STATION_RADIUS * Math.cos(a), y: 0, z: STATION_RADIUS * Math.sin(a) };
  });
  anchors.forEach((x, k) => {
    out[x.i] = { x: ANCHOR_SITE.x + k * 6, y: 0, z: ANCHOR_SITE.z };
  });
  return out;
}

/** Position of the j-th newest block (j = 0 is the head) on the chain helix. */
export function chainPos(j: number): Vec3 {
  const a = -j * CHAIN_TURN + Math.PI / 2;
  return { x: CHAIN_CENTER.x + CHAIN_RADIUS * Math.cos(a), y: 1 + j * CHAIN_RISE, z: CHAIN_CENTER.z + CHAIN_RADIUS * Math.sin(a) };
}

export function lerp3(a: Vec3, b: Vec3, t: number): Vec3 {
  return { x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t, z: a.z + (b.z - a.z) * t };
}

/** Point on a raised arc from a to b (quadratic Bezier through a lifted midpoint). */
export function arc(a: Vec3, b: Vec3, t: number, lift = 6): Vec3 {
  const mid = { x: (a.x + b.x) / 2, y: Math.max(a.y, b.y) + lift, z: (a.z + b.z) / 2 };
  const u = 1 - t;
  return {
    x: u * u * a.x + 2 * u * t * mid.x + t * t * b.x,
    y: u * u * a.y + 2 * u * t * mid.y + t * t * b.y,
    z: u * u * a.z + 2 * u * t * mid.z + t * t * b.z,
  };
}

export const ease = (t: number) => (t < 0.5 ? 4 * t * t * t : 1 - (-2 * t + 2) ** 3 / 2);
export const clamp01 = (t: number) => Math.max(0, Math.min(1, t));
/** Progress of a sub-phase [a, b] within a beat. */
export const phase = (p: number, a: number, b: number) => clamp01((p - a) / (b - a));
