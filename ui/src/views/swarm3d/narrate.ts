// Plain-language captions for beats: the narration track shown beside the 3D scene and read by screen readers.
// Pure functions of the model and an event index, so the narration is the same however the playhead got there.

import type { BeatKind, Director } from "../../engine/director";
import { fmtP, h8, roleLabel, taskLabel } from "../../engine/format";
import type { RunModel } from "../../engine/indexes";

const sym = (s?: string) => (s ?? "").replace(/USDT$/, "");
const num = (v: unknown) => (typeof v === "number" ? (Math.abs(v) >= 100 ? v.toFixed(1) : +v.toFixed(4)).toString() : String(v));

function cellOf(m: RunModel, ti: number): string {
  const t = m.tasks[ti];
  if (!t) return "";
  if (t.cell) return `${sym(t.cell.split(":")[0])} ${t.cell.split(":")[1] ?? ""}`.trim();
  return [sym(t.symbol), t.topic ?? t.qtype ?? t.method ?? ""].filter(Boolean).join(" ") || t.idem_key;
}

/** The stage-1/2 research task a verifier checked. */
export function researchFor(m: RunModel, ti: number): number {
  const t = m.tasks[ti];
  return m.keyIndex.get(t.idem_key.replace(/^verify:/, "research:").replace(/^riskver:/, "riskres:")) ?? -1;
}

export function stage2For(m: RunModel, ti: number): number {
  const t = m.tasks[ti];
  if (t.role !== "verify" || t.stage === 2) return -1;
  return m.keyIndex.get(t.idem_key.replace(/^verify:/, "research:").replace(/:a1$/, ":a2")) ?? -1;
}

export function caption(m: RunModel, d: Director, i: number): string | null {
  const k: BeatKind = d.kind[i];
  const w = m.workerName(i) ?? "";
  const ti = m.task[i];
  const t = ti >= 0 ? m.tasks[ti] : null;
  const dg = ti >= 0 ? m.digestOf(ti) : undefined;
  const data = () => m.parsed(i);
  const what = t ? `${roleLabel(t.role)} · ${taskLabel(t)}` : "";
  switch (k) {
    case "run":
      return `Run ${m.runId} created`;
    case "submit": {
      let n = 1;
      while (i + n < d.length && d.kind[i + n] === "member" && d.head[i + n] === i) n++;
      return `${n} task${n > 1 ? "s" : ""} planned`;
    }
    case "claim":
      return `${w} picks up ${what} (attempt ${String(data().attempt ?? 1)})`;
    case "think": {
      const r = data().response as { tokens?: number; tool_calls?: { name: string }[] } | undefined;
      const tools = r?.tool_calls?.map((x) => x.name) ?? [];
      return tools.length ? `${w}'s model asks for ${tools.join(", ")}` : `${w}'s model answers (${r?.tokens ?? 0} tokens)`;
    }
    case "tool": {
      const x = data() as { name?: string; args?: Record<string, unknown>; source_id?: string | null };
      return `${w} runs ${x.name}(${Object.values(x.args ?? {}).join(", ")})${x.source_id ? "" : " and it fails"}`;
    }
    case "compute": {
      if (t?.role === "allocate") return `${w} proposes the ${dg?.method ?? t.method} allocation: ${fmtP(dg?.deployed ?? 0, 0)} deployed`;
      const f = dg?.f?.[0];
      return f ? `${w} finds ${cellOf(m, ti)}: ${f[0]} = ${num(f[1])} → ${f[2]}` : `${w} finishes ${what}`;
    }
    case "verify": {
      // name the metric the researcher reported first, as the stage does
      const rt = researchFor(m, ti);
      const first = rt >= 0 ? m.digestOf(rt)?.f?.[0]?.[0] : undefined;
      const key = first && dg?.metrics && first in dg.metrics ? first : Object.keys(dg?.metrics ?? {})[0];
      return key ? `${w} recomputes ${cellOf(m, ti)}: ${key} ${num(dg?.metrics?.[key])} matches ✓` : `${w} verifies ${cellOf(m, ti)} ✓`;
    }
    case "refute": {
      const r = dg?.refuted?.[0];
      const why = r ? `${r[1].join(", ").replace(/_/g, " ")}${r[0] ? ` on ${r[0]}` : ""}` : `missing ${dg?.missing?.join(", ")}`;
      return `${w} refutes ${cellOf(m, ti)}: ${why}${t?.stage !== 2 && t?.role === "verify" ? " → a second researcher takes it" : ""} ✗`;
    }
    case "noop":
      return null;
    case "done":
      return t ? `${w} completes ${what}` : null;
    case "retry":
      return `${w} fails ${cellOf(m, ti)} and will retry: ${String(data().error ?? "").split("\n")[0].slice(0, 70)}`;
    case "expired":
      return `${w} lost its lease on ${cellOf(m, ti)}; the task goes back to the pool`;
    case "dead":
      return `${cellOf(m, ti)} dies: ${String(data().error ?? dg?.error ?? "").split("\n")[0].slice(0, 70)}`;
    case "skip":
      return `${cellOf(m, ti)} is skipped (a dependency died)`;
    case "stale":
      return `${w}'s late write to ${cellOf(m, ti)} is refused (stale fence)`;
    case "anchor": {
      const a = m.anchors.find((x) => x.kind === t?.kind);
      return a
        ? `${w} anchors events ${a.from_seq + 1}–${a.to_seq}: Merkle root ${h8(a.root)} → ${a.topic_id} #${a.hcs_seq}`
        : `${w} anchors the ledger`;
    }
    case "challenge":
      return `${w} challenges ${cellOf(m, ti)}: ${dg?.param} = ${num(dg?.value)}`;
    case "defend":
      return `${w} ${dg?.position === "concede" ? "concedes" : "defends"} ${cellOf(m, ti)} with ${dg?.citations ?? 0} ledger citation${dg?.citations === 1 ? "" : "s"}`;
    case "judge":
      return `${w} judges ${cellOf(m, ti)}: ${dg?.verdict} (${dg?.from} → ${dg?.to})`;
    case "pool": {
      const ms = (dg?.m ?? []).map(([a, p]) => `${a} ${fmtP(p, 0)}`).join(", ");
      return `${w} pools ${cellOf(m, ti)}: ${ms} → ${fmtP(dg?.p ?? 0)}`;
    }
    case "report":
      if (t?.role === "synth") return `${w} writes the brief: ${dg?.verified}/${dg?.expected} cells verified`;
      return `${w} writes the ${roleLabel(t?.role ?? "").toLowerCase()}`;
    case "kill":
      return `The run is stopped: ${String(data().reason ?? "budget")}`;
    default:
      return null;
  }
}

/** The latest `n` captions at or before event i, newest first. */
export function recentCaptions(m: RunModel, d: Director, i: number, n = 6): { i: number; text: string; kind: BeatKind }[] {
  const out: { i: number; text: string; kind: BeatKind }[] = [];
  for (let k = i; k >= 0 && out.length < n; k--) {
    const kind = d.kind[k];
    if (kind === "member" || kind === "other" || kind === "noop" || kind === "skip") continue;
    const text = caption(m, d, k);
    if (text) out.push({ i: k, text, kind });
  }
  return out;
}
