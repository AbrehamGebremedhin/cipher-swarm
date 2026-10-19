export function fmtDuration(s: number): string {
  if (!isFinite(s) || s < 0) return "–";
  if (s < 60) return `${s.toFixed(s < 10 ? 2 : 1)}s`;
  const m = Math.floor(s / 60);
  const r = Math.floor(s % 60);
  if (m < 60) return `${m}m ${String(r).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

export function fmtClock(s: number): string {
  const sign = s < 0 ? "-" : "";
  s = Math.abs(s);
  const m = Math.floor(s / 60);
  const sec = s - m * 60;
  return `${sign}${String(m).padStart(2, "0")}:${sec.toFixed(1).padStart(4, "0")}`;
}

export function fmtNum(n: number | null | undefined): string {
  if (n == null || !isFinite(n)) return "–";
  if (Math.abs(n) >= 1e6) return `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M`;
  if (Math.abs(n) >= 1e4) return `${(n / 1e3).toFixed(n >= 1e5 ? 0 : 1)}K`;
  return n.toLocaleString("en-US");
}

export function fmtDate(epoch: number | null | undefined): string {
  if (!epoch) return "–";
  const d = new Date(epoch * 1000);
  return d.toISOString().replace("T", " ").slice(0, 16) + " UTC";
}

export function fmtAgo(epoch: number | null | undefined, now = Date.now() / 1000): string {
  if (!epoch) return "–";
  const s = Math.max(0, now - epoch);
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}

export function fmtP(p: number | null | undefined, digits = 1): string {
  if (p == null) return "–";
  return `${(p * 100).toFixed(digits)}%`;
}

export const h8 = (h: string) => h.slice(0, 8);

/** "research:BTCUSDT:funding:a1" -> "BTCUSDT · funding · stage 1" */
export function taskLabel(t: { role: string; symbol?: string; topic?: string; stage?: number; qtype?: string; method?: string; cell?: string; kind?: string; idem_key: string }): string {
  const parts: string[] = [];
  if (t.symbol) parts.push(t.symbol);
  if (t.cell) parts.push(t.cell.replace(":", " · "));
  if (t.method) parts.push(t.method);
  if (t.topic) parts.push(t.topic);
  if (t.qtype) parts.push(t.qtype);
  if (t.kind) parts.push(t.kind);
  if (t.stage) parts.push(`stage ${t.stage}`);
  return parts.length ? parts.join(" · ") : t.idem_key;
}

export const ROLE_LABEL: Record<string, string> = {
  plan: "Planner",
  research: "Researcher",
  verify: "Verifier",
  synth: "Synthesizer",
  allocate: "Allocator",
  riskres: "Risk researcher",
  riskver: "Risk verifier",
  alloc_report: "Allocation report",
  forecast: "Forecaster",
  forecast_report: "Forecast report",
  defense_plan: "Defense planner",
  challenge: "Challenger",
  defend: "Defender",
  judge: "Judge",
  defense_report: "Defense report",
  anchor: "Anchor",
  stability: "Stability",
  sceptic: "Sceptic",
  hcs10: "HCS-10 publisher",
};

export const roleLabel = (r: string) => ROLE_LABEL[r] ?? r;
