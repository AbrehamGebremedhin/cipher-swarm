import { useEffect, useRef } from "react";
import { workerVars } from "../engine/colors";
import { fmtClock, fmtDuration, fmtNum, h8, roleLabel, taskLabel } from "../engine/format";
import type { RunModel, View } from "../engine/indexes";
import type { TaskDetail } from "../engine/types";
import { useLoad } from "../hooks";
import type { Select } from "../selection";
import { ResultView } from "./ResultView";
import { Sheet } from "./Sheet";
import type { ViewId, ViewProps } from "./RunView";
import { eventSummary, kindClass } from "./Ticker";

const VIEW_LABEL: Record<View, string> = { hidden: "not yet planned", pending: "pending", claimed: "running", retry: "waiting to retry", done: "done", dead: "dead", skipped: "skipped" };

function StateBadge({ v }: { v: View }) {
  const cls = { hidden: "", pending: "", claimed: "info", retry: "warn", done: "good", dead: "bad", skipped: "" }[v];
  return (
    <span className={`pill ${cls}`}>
      <i className={`g g-${v === "claimed" ? "claimed" : v}`} aria-hidden="true" />
      {VIEW_LABEL[v]}
    </span>
  );
}

function TaskLink({ m, ti, index, select }: { m: RunModel; ti: number; index: number; select: Select }) {
  const t = m.tasks[ti];
  const v = m.viewAt(ti, index)?.view ?? "hidden";
  return (
    <button className="task-link" onClick={() => select({ type: "task", ti })}>
      <i className={`g g-${v}`} aria-hidden="true" />
      <span className="strong">{roleLabel(t.role)}</span> <span className="dim ellipsis">{taskLabel(t)}</span>
    </button>
  );
}

function EventList({ m, idxs, index, select, setView }: { m: RunModel; idxs: number[]; index: number; select: Select; setView?: (v: ViewId) => void }) {
  return (
    <ol className="ev-list">
      {idxs.map((i) => {
        const k = m.kindName(i);
        const future = i > index;
        return (
          <li key={i} className={future ? "future" : ""}>
            <span className="num muted">{fmtClock(m.t[i])}</span>
            <span className={`kind ${kindClass(k)}`}>{k.replace("_", " ")}</span>
            <span className="small dim ellipsis">{eventSummary(m, i)}</span>
            <button
              className="btn small ghost mono"
              onClick={() => {
                select({ type: "event", i });
                setView?.("ledger");
              }}
              title={`Show event ${m.seq[i]} in the ledger`}
            >
              #{m.seq[i]} {h8(m.h[i])}
            </button>
          </li>
        );
      })}
    </ol>
  );
}

function LlmCalls({ m, idxs, index }: { m: RunModel; idxs: number[]; index: number }) {
  const calls = idxs.filter((i) => m.kindName(i) === "llm_call" && i <= index);
  if (!calls.length) return null;
  return (
    <section>
      <h4>
        Model calls <span className="muted">({calls.length})</span>
      </h4>
      <p className="tiny muted">cipher_swarm records each response, its tokens and the tools it asked for; prompts are not stored.</p>
      {calls.map((i) => {
        const d = m.parsed(i) as { agent?: string; idx?: number; attempt?: number; response?: { text?: string | null; tokens?: number; tool_calls?: { name: string; args: unknown }[] } };
        const r = d.response ?? {};
        return (
          <details key={i} className="llm" open={calls.length <= 2}>
            <summary>
              <span className="mono small">{d.agent ?? "model"}</span>
              <span className="muted small">
                call {Number(d.idx ?? 0) + 1} · attempt {d.attempt} · {fmtNum(r.tokens ?? 0)} tokens
              </span>
            </summary>
            {r.text ? <pre className="code llm-text">{r.text}</pre> : <p className="tiny muted">no text: the model answered with tool calls</p>}
            {!!r.tool_calls?.length && (
              <ul className="tool-req small">
                {r.tool_calls.map((t, k) => (
                  <li key={k} className="mono">
                    → {t.name}({JSON.stringify(t.args)})
                  </li>
                ))}
              </ul>
            )}
          </details>
        );
      })}
    </section>
  );
}

function ToolCalls({ m, idxs, index }: { m: RunModel; idxs: number[]; index: number }) {
  const calls = idxs.filter((i) => m.kindName(i) === "tool_call" && i <= index);
  if (!calls.length) return null;
  return (
    <section>
      <h4>
        Tool calls <span className="muted">({calls.length})</span>
      </h4>
      <table className="data small">
        <tbody>
          {calls.map((i) => {
            const d = m.parsed(i) as { name?: string; args?: unknown; source_id?: string | null };
            return (
              <tr key={i}>
                <td className="mono">{d.name}</td>
                <td className="mono dim">{JSON.stringify(d.args)}</td>
                <td className="mono tiny">{d.source_id ?? <span className="error">error</span>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </section>
  );
}

function TaskPanel({ props, ti }: { props: ViewProps; ti: number }) {
  const { session, index, select, setView } = props;
  const m = session.model;
  const t = m.tasks[ti];
  const tr = m.viewAt(ti, index);
  const v = tr?.view ?? "hidden";
  const idxs = m.eventsOfTask(ti);
  const deps = t.deps.map((d) => m.taskIndex.get(d)).filter((x): x is number => x !== undefined);
  const dependents = m.dependents()[ti];
  const segs = m.segments.filter((s) => s.task === ti && s.start <= index);
  const doneHere = v === "done";
  const { data, error, loading } = useLoad<TaskDetail | null>(
    () => (doneHere || v === "dead" ? session.source.task(session.db, m.runId, t.id) : Promise.resolve(null)),
    [session, t.id, doneHere, v === "dead"],
  );
  const vars = workerVars(m.workers);
  return (
    <>
      <div className="dr-head">
        <div className="kicker">{roleLabel(t.role)}</div>
        <h3>{taskLabel(t)}</h3>
        <div className="row small">
          <StateBadge v={v} />
          <span className="mono muted">{t.idem_key}</span>
        </div>
      </div>
      <div className="dr-body">
        <dl className="facts">
          <dt>Attempts</dt>
          <dd className="num">
            {segs.length} of {t.max_attempts} allowed
          </dd>
          <dt>Dependencies</dt>
          <dd>{t.dep_policy === "all_terminal" ? "runs once every dependency has finished, even if some died" : "runs once every dependency is done; skipped if one dies"}</dd>
          {segs.map((s, k) => (
            <div className="contents" key={k}>
              <dt>Attempt {s.attempt}</dt>
              <dd className="small">
                <span className="wchip" style={{ ["--c" as string]: `var(${vars[s.worker]})` }}>
                  {m.workers[s.worker]}
                </span>{" "}
                · fence {s.fence} · {fmtDuration((s.end >= 0 && s.end <= index ? m.t[s.end] : m.t[Math.max(0, index)]) - m.t[s.start])} ·{" "}
                {s.end >= 0 && s.end <= index ? { done: "completed", retry: "failed, retried", expired: "lease expired", dead: "failed for good", open: "", stale: "stale" }[s.outcome] : "running"}
              </dd>
            </div>
          ))}
        </dl>
        {(v === "dead" || t.error) && data?.error && (
          <section>
            <h4>Error</h4>
            <pre className="code error-text">{data.error}</pre>
          </section>
        )}
        <section>
          <h4>Result</h4>
          {!doneHere ? (
            <p className="small muted">{v === "hidden" ? "Not planned yet at the playhead." : "No result yet at the playhead."}</p>
          ) : loading ? (
            <p className="small muted">Loading…</p>
          ) : error ? (
            <p className="small error">{error}</p>
          ) : data ? (
            <ResultView detail={data} props={props} />
          ) : null}
        </section>
        <LlmCalls m={m} idxs={idxs} index={index} />
        <ToolCalls m={m} idxs={idxs} index={index} />
        {!!deps.length && (
          <section>
            <h4>
              Depends on <span className="muted">({deps.length})</span>
            </h4>
            <div className="task-links">
              {deps.slice(0, 40).map((d) => (
                <TaskLink key={d} m={m} ti={d} index={index} select={select} />
              ))}
              {deps.length > 40 && <span className="small muted">and {deps.length - 40} more</span>}
            </div>
          </section>
        )}
        {!!dependents.length && (
          <section>
            <h4>
              Feeds <span className="muted">({dependents.length})</span>
            </h4>
            <div className="task-links">
              {dependents.slice(0, 40).map((d) => (
                <TaskLink key={d} m={m} ti={d} index={index} select={select} />
              ))}
              {dependents.length > 40 && <span className="small muted">and {dependents.length - 40} more</span>}
            </div>
          </section>
        )}
        <section>
          <h4>Ledger events</h4>
          <EventList m={m} idxs={idxs} index={index} select={select} setView={setView} />
        </section>
      </div>
    </>
  );
}

function WorkerPanel({ props, w }: { props: ViewProps; w: number }) {
  const { session, index, select } = props;
  const m = session.model;
  const segs = m.workerSegments[w].map((si) => m.segments[si]).filter((s) => s.start <= index);
  const closed = segs.filter((s) => s.end >= 0 && s.end <= index);
  const count = (o: string) => closed.filter((s) => s.outcome === o).length;
  let tokens = 0;
  let llm = 0;
  let tools = 0;
  let busy = 0;
  for (const tk of m.workerTicks[w]) {
    if (tk.i > index) break;
    if (tk.kind === "llm") {
      llm++;
      tokens += (m.parsed(tk.i).response as { tokens?: number } | undefined)?.tokens ?? 0;
    } else if (tk.kind === "tool") tools++;
  }
  const tNow = index >= 0 ? m.t[index] : 0;
  for (const s of segs) busy += (s.end >= 0 && s.end <= index ? m.t[s.end] : tNow) - m.t[s.start];
  const first = segs.length ? m.t[segs[0].start] : 0;
  const span = Math.max(1e-6, tNow - first);
  const name = m.workers[w];
  const vars = workerVars(m.workers);
  const anchor = name.startsWith("anchor");
  return (
    <>
      <div className="dr-head">
        <div className="kicker">{anchor ? "Anchor worker" : "Worker"}</div>
        <h3>
          <span className="wchip strong" style={{ ["--c" as string]: `var(${vars[w]})`, color: "var(--text-1)", fontSize: 16 }}>
            {name}
          </span>
        </h3>
        <p className="small muted">
          {anchor
            ? "The only process given ledger write access (and, on Hedera, the operator key). It posts the Merkle anchors; every other worker can only read."
            : "A worker process: claims any ready task, holds a lease with heartbeats, and completes it under a fencing token so a replaced worker can never overwrite a newer result."}
        </p>
      </div>
      <div className="dr-body">
        <div className="tiles">
          <div className="tile">
            <span className="num">{count("done")}</span>
            <span className="small muted">completed</span>
          </div>
          <div className="tile">
            <span className="num">{(count("done") / (span / 60)).toFixed(span < 60 ? 0 : 1)}</span>
            <span className="small muted">per minute</span>
          </div>
          <div className="tile">
            <span className="num">{Math.round((100 * busy) / span)}%</span>
            <span className="small muted">busy</span>
          </div>
          <div className="tile">
            <span className="num">{fmtNum(tokens)}</span>
            <span className="small muted">tokens · {llm} calls</span>
          </div>
        </div>
        <dl className="facts">
          <dt>Retried</dt>
          <dd className="num">{count("retry")}</dd>
          <dt>Leases lost</dt>
          <dd className="num">{count("expired")}</dd>
          <dt>Failed for good</dt>
          <dd className="num">{count("dead")}</dd>
          <dt>Tool calls</dt>
          <dd className="num">{tools}</dd>
          <dt>Stale writes refused</dt>
          <dd className="num">{m.workerTicks[w].filter((t) => t.kind === "stale" && t.i <= index).length}</dd>
        </dl>
        <section>
          <h4>
            Recent tasks <span className="muted">({segs.length} attempts)</span>
          </h4>
          <div className="task-links">
            {segs
              .slice(-40)
              .reverse()
              .map((s, k) => (
                <TaskLink key={k} m={m} ti={s.task} index={index} select={select} />
              ))}
          </div>
        </section>
      </div>
    </>
  );
}

function EventPanel({ props, i }: { props: ViewProps; i: number }) {
  const { session, select, setView } = props;
  const m = session.model;
  const k = m.kindName(i);
  const a = m.anchorOf(i);
  const ti = m.task[i];
  let pretty = m.data[i];
  try {
    pretty = JSON.stringify(JSON.parse(m.data[i]), null, 2);
  } catch {
    /* raw */
  }
  return (
    <>
      <div className="dr-head">
        <div className="kicker">Ledger event</div>
        <h3 className="num">#{m.seq[i]}</h3>
        <div className="row small">
          <span className={`kind ${kindClass(k)}`}>{k.replace("_", " ")}</span>
          <span className="muted">{fmtClock(m.t[i])}</span>
          {m.workerName(i) && <span className="mono">{m.workerName(i)}</span>}
        </div>
      </div>
      <div className="dr-body">
        {ti >= 0 && (
          <section>
            <h4>Task</h4>
            <TaskLink m={m} ti={ti} index={props.index} select={select} />
          </section>
        )}
        <dl className="facts">
          <dt>Hash</dt>
          <dd className="mono small wrap">{m.h[i]}</dd>
          <dt>Prev</dt>
          <dd className="mono small wrap">{m.prev[i]}</dd>
          <dt>ts (as hashed)</dt>
          <dd className="mono small">{m.ts[i]}</dd>
          <dt>Anchored</dt>
          <dd>{a ? `in anchor #${a.anchor_no} (${a.kind}), HCS ${a.topic_id} #${a.hcs_seq}` : <span className="muted">not yet: part of the unanchored tail</span>}</dd>
        </dl>
        <section>
          <h4>Data</h4>
          <pre className="code">{pretty}</pre>
        </section>
        <button className="btn" onClick={() => setView?.("ledger")}>
          Show in ledger
        </button>
      </div>
    </>
  );
}

export function Drawer(props: ViewProps & { onClose: () => void; sheet?: boolean }) {
  const { selected, onClose, sheet } = props;
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.focus();
  }, [selected?.type]);
  if (!selected) return null;
  const body = (
    <>
      {selected.type === "task" && <TaskPanel key={selected.ti} props={props} ti={selected.ti} />}
      {selected.type === "worker" && <WorkerPanel props={props} w={selected.w} />}
      {selected.type === "event" && <EventPanel props={props} i={selected.i} />}
    </>
  );
  // phones: the same panels in a bottom sheet over the view, instead of a column beside it
  if (sheet)
    return (
      <Sheet label="Details" onClose={onClose} className="drawer-sheet">
        {body}
      </Sheet>
    );
  return (
    <aside className="drawer" aria-label="Details" ref={ref} tabIndex={-1}>
      <button className="btn icon ghost dr-close" onClick={onClose} aria-label="Close details (Esc)">
        ✕
      </button>
      <div className="dr-scroll">{body}</div>
    </aside>
  );
}
