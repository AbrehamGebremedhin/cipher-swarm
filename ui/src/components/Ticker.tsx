import { memo } from "react";
import { workerVars } from "../engine/colors";
import { fmtClock, h8, roleLabel, taskLabel } from "../engine/format";
import type { RunModel } from "../engine/indexes";
import type { ViewProps } from "./RunView";

const ROWS = 80;

const KIND_LABEL: Record<string, string> = {
  run_created: "run created",
  task_submitted: "submitted",
  claimed: "claimed",
  completed: "completed",
  failed_retry: "retry",
  lease_expired: "lease expired",
  dead: "dead",
  skipped: "skipped",
  stale_rejected: "stale write",
  llm_call: "llm call",
  tool_call: "tool call",
  killed: "killed",
  budget_kill: "budget kill",
};

export const kindClass = (k: string) =>
  ({
    completed: "k-done",
    claimed: "k-claim",
    failed_retry: "k-warn",
    lease_expired: "k-serious",
    stale_rejected: "k-serious",
    dead: "k-bad",
    skipped: "k-muted",
    killed: "k-bad",
    budget_kill: "k-bad",
    llm_call: "k-llm",
    tool_call: "k-tool",
  })[k] ?? "k-other";

export function eventSummary(m: RunModel, i: number): string {
  const k = m.kindName(i);
  const d = m.parsed(i);
  if (k === "llm_call") {
    const r = d.response as { tokens?: number; tool_calls?: { name: string }[] } | undefined;
    const tools = r?.tool_calls?.map((t) => t.name).join(", ");
    return `${String(d.agent ?? "model")} · ${r?.tokens ?? 0} tok${tools ? ` → ${tools}` : ""}`;
  }
  if (k === "tool_call") return `${String(d.name)}(${Object.values((d.args as Record<string, unknown>) ?? {}).join(", ")})`;
  if (k === "claimed") return `attempt ${d.attempt} · fence ${d.fence}`;
  if (k === "completed") return d.children ? `+${d.children} child tasks` : `result ${String(d.result_h ?? "").slice(0, 8)}`;
  if (k === "failed_retry" || k === "dead") return String(d.error ?? "").split("\n")[0].slice(0, 80);
  if (k === "run_created") return `token cap ${d.token_cap}`;
  return "";
}

const Row = memo(function Row({ m, i, vars, onClick }: { m: RunModel; i: number; vars: string[]; onClick: (i: number) => void }) {
  const k = m.kindName(i);
  const ti = m.task[i];
  const t = ti >= 0 ? m.tasks[ti] : null;
  const w = m.worker[i];
  return (
    <li>
      <button className="tick-row" onClick={() => onClick(i)} aria-label={`Event ${m.seq[i]}: ${KIND_LABEL[k] ?? k}${t ? ` ${t.idem_key}` : ""}`}>
        <span className="num muted seq">{m.seq[i]}</span>
        <span className="num muted">{fmtClock(m.t[i])}</span>
        <span className={`kind ${kindClass(k)}`}>{KIND_LABEL[k] ?? k}</span>
        {w >= 0 ? (
          <span className="wchip" style={{ ["--c" as string]: `var(${vars[w]})` }}>
            {m.workers[w]}
          </span>
        ) : (
          <span className="wchip none">—</span>
        )}
        <span className="what">
          {t ? (
            <>
              <span className="strong">{roleLabel(t.role)}</span> <span className="dim">{taskLabel(t)}</span>
            </>
          ) : (
            <span className="dim">{k === "run_created" ? "swarm" : "run"}</span>
          )}
          <span className="detail muted">{eventSummary(m, i)}</span>
        </span>
        <span className="mono faint hash">{h8(m.h[i])}</span>
      </button>
    </li>
  );
});

export function Ticker({ session, index, select }: ViewProps) {
  const m = session.model;
  const vars = workerVars(m.workers);
  const from = Math.max(0, index - ROWS + 1);
  const rows: number[] = [];
  for (let i = index; i >= from; i--) rows.push(i);
  const onClick = (i: number) => select(m.task[i] >= 0 ? { type: "task", ti: m.task[i] } : { type: "event", i });
  return (
    <aside className="ticker" aria-label="Event feed">
      <div className="ticker-head">
        <span className="kicker">Event feed</span>
        <span className="muted small num">
          seq {index >= 0 ? m.seq[index] : 0} / {m.length ? m.seq[m.length - 1] : 0}
        </span>
      </div>
      <ol className="ticker-list" reversed>
        {rows.map((i) => (
          <Row key={i} m={m} i={i} vars={vars} onClick={onClick} />
        ))}
        {!rows.length && <li className="muted small pad">No events yet.</li>}
      </ol>
    </aside>
  );
}
