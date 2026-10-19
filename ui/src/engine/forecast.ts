// cipher_swarm.quant.aggregate_logodds, step by step, so the view can show each member's pull on the result.

export function logit(p: number): number {
  const q = Math.min(1 - 1e-6, Math.max(1e-6, p));
  return Math.log(q / (1 - q));
}

export function expit(x: number): number {
  return x >= 0 ? 1 / (1 + Math.exp(-x)) : Math.exp(x) / (1 + Math.exp(x));
}

export interface Aggregation {
  contributions: number[]; // w_i * logit(p_i) / sum(w)
  meanLogit: number;
  extremized: number;
  p: number;
}

export function aggregate(ps: number[], weights: number[] | undefined, extremize = 1): Aggregation {
  const w = weights && weights.length === ps.length ? weights : ps.map(() => 1);
  const tot = w.reduce((a, b) => a + b, 0) || 1;
  const contributions = ps.map((p, k) => (w[k] * logit(p)) / tot);
  const meanLogit = contributions.reduce((a, b) => a + b, 0);
  const extremized = extremize * meanLogit;
  return { contributions, meanLogit, extremized, p: expit(extremized) };
}

// dataviz reference sequential ramp (blue, 100 -> 700)
export const SEQ = ["#cde2fb", "#b7d3f6", "#9ec5f4", "#86b6ef", "#6da7ec", "#5598e7", "#3987e5", "#2a78d6", "#256abf", "#1c5cab", "#184f95", "#104281", "#0d366b"];

/** Probability -> ramp step; dark steps for high probability. Text color picked by luminance. */
export function seqColor(p: number): { bg: string; fg: string } {
  const k = Math.max(0, Math.min(SEQ.length - 1, Math.round(p * (SEQ.length - 1))));
  return { bg: SEQ[k], fg: k <= 5 ? "#0b0b0b" : "#ffffff" };
}
