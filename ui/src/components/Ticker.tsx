import { memo } from "react";
import { workerVars } from "../engine/colors";
import { fmtClock, fmtNum, h8, roleLabel, taskLabel } from "../engine/format";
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

/** A display row: one event, or a burst of consecutive task submissions folded into one line. */
type Item = { i: number; n: number };

/** Walk back from the playhead, folding runs of 3+ consecutive submissions (a planner fans out
 * hundreds of tasks in one transaction, which would otherwise fill the feed). */
function collect(m: RunModel, index: number): Item[] {
  const out: Item[] = [];
  let i = index;
  while (i >= 0 && out.length < ROWS) {
    if (m.kindName(i) === "task_submitted") {
      let j = i;
      while (j > 0 && m.kindName(j - 1) === "task_submitted") j--;
      if (i - j + 1 >= 3) {
        out.push({ i: j, n: i - j + 1 });
        i = j - 1;
        continue;
      }
    }
    out.push({ i, n: 1 });
    i--;
  }
  return out;
}

function Worker({ m, w, vars }: { m: RunModel; w: number; vars: string[] }) {
  return w >= 0 ? (
    <span className="wchip" style={{ ["--c" as string]: `var(${vars[w]})` }}>
      {m.workers[w]}
    </span>
  ) : null;
}

const Row = memo(function Row({ m, i, vars, onClick }: { m: RunModel; i: number; vars: string[]; onClick: (i: number) => void }) {
  const k = m.kindName(i);
  const ti = m.task[i];
  const t = ti >= 0 ? m.tasks[ti] : null;
  const label = KIND_LABEL[k] ?? k;
  const detail = eventSummary(m, i);
  const what = t ? `${roleLabel(t.role)} ${taskLabel(t)}` : k === "run_created" ? "swarm" : "run";
  return (
    <li>
      <button
        className="tick-row"
        onClick={() => onClick(i)}
        title={`#${m.seq[i]} · ${label} · ${what}${detail ? ` · ${detail}` : ""}\nhash ${h8(m.h[i])}`}
        aria-label={`Event ${m.seq[i]}: ${label}${t ? ` ${t.idem_key}` : ""}`}
      >
        <span className={`kind ${kindClass(k)}`}>{label}</span>
        <span className="tr-meta">
          <Worker m={m} w={m.worker[i]} vars={vars} />
          <span className="num muted">{fmtClock(m.t[i])}</span>
        </span>
        <span className="what">
          <span className="strong">{what}</span>
          {detail && <span className="muted"> {detail}</span>}
        </span>
      </button>
    </li>
  );
});

const Burst = memo(function Burst({ m, i, n, vars, onClick }: { m: RunModel; i: number; n: number; vars: string[]; onClick: (i: number) => void }) {
  const roles = new Map<string, number>();
  for (let j = i; j < i + n; j++) {
    const ti = m.task[j];
    if (ti >= 0) {
      const r = roleLabel(m.tasks[ti].role);
      roles.set(r, (roles.get(r) ?? 0) + 1);
    }
  }
  const mix = [...roles].map(([r, c]) => `${fmtNum(c)} ${r}`).join(" · ");
  return (
    <li>
      <button
        className="tick-row burst"
        onClick={() => onClick(i)}
        title={`#${m.seq[i]}–${m.seq[i + n - 1]} · ${fmtNum(n)} tasks submitted${mix ? `\n${mix}` : ""}`}
        aria-label={`Events ${m.seq[i]} to ${m.seq[i + n - 1]}: ${n} tasks submitted`}
      >
        <span className="kind k-other">submitted</span>
        <span className="tr-meta">
          <Worker m={m} w={m.worker[i]} vars={vars} />
          <span className="num muted">{fmtClock(m.t[i + n - 1])}</span>
        </span>
        <span className="what">
          <span className="strong">+{fmtNum(n)} tasks planned</span>
          {mix && <span className="muted"> {mix}</span>}
        </span>
      </button>
    </li>
  );
});

export function Ticker({ session, index, select }: ViewProps) {
  const m = session.model;
  const vars = workerVars(m.workers);
  const items = collect(m, index);
  const onClick = (i: number) => select(m.task[i] >= 0 ? { type: "task", ti: m.task[i] } : { type: "event", i });
  return (
    <aside className="ticker" aria-label="Event feed">
      <div className="ticker-head">
        <span className="kicker">Event feed</span>
        <span className="muted small num">
          seq {index >= 0 ? m.seq[index] : 0} / {m.length ? m.seq[m.length - 1] : 0}
        </span>
      </div>
      <ol className="ticker-list">
        {items.map((x) =>
          x.n > 1 ? <Burst key={`b${x.i}`} m={m} i={x.i} n={x.n} vars={vars} onClick={onClick} /> : <Row key={x.i} m={m} i={x.i} vars={vars} onClick={onClick} />,
        )}
        {!items.length && <li className="muted small pad">No events yet.</li>}
      </ol>
    </aside>
  );
}
