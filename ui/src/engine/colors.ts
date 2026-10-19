// Color by identity, never by rank: a worker's slot comes from its name (w1 -> slot 1, a respawned w6 -> the
// next free slot), so a worker that appears mid-run never repaints the others. The anchor worker is pinned.

const WORK_SLOTS = ["--w1", "--w2", "--w3", "--w4", "--w5", "--w6", "--w8"];

let cache: Record<string, string> | null = null;

export function token(name: string): string {
  if (typeof document === "undefined") return "#888";
  cache ??= {};
  if (!(name in cache)) cache[name] = getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888";
  return cache[name];
}

function num(w: string): number {
  const m = /(\d+)$/.exec(w);
  return m ? parseInt(m[1], 10) : Number.MAX_SAFE_INTEGER;
}

/** CSS variable for each worker, by name. */
export function workerVars(workers: string[]): string[] {
  const work = workers.filter((w) => !w.startsWith("anchor")).sort((a, b) => num(a) - num(b) || a.localeCompare(b));
  return workers.map((w) => {
    if (w.startsWith("anchor")) return "--w7";
    const k = work.indexOf(w);
    return k < WORK_SLOTS.length ? WORK_SLOTS[k] : "--w-other";
  });
}

export function workerColors(workers: string[]): string[] {
  return workerVars(workers).map(token);
}

export function withAlpha(hex: string, a: number): string {
  const h = hex.replace("#", "");
  if (h.length !== 6) return hex;
  const n = parseInt(h, 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
}

export const reducedMotion = (): boolean =>
  typeof window !== "undefined" && !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
