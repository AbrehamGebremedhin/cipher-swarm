import { useMemo, useState } from "react";
import { workerVars } from "../engine/colors";
import { fmtNum, roleLabel, taskLabel } from "../engine/format";
import { tasksAtPlayhead, type TaskRow } from "../engine/taskList";
import type { ViewProps } from "./RunView";

/** Tasks at the playhead (running, waiting to retry, just finished) and a search by symbol or topic. Every row
 * opens the same task details as a cube, a DAG node or a lane bar. */
export function TaskList({ session, index, select, onPicked, label = "Tasks" }: ViewProps & { onPicked?: () => void; label?: string }) {
  const m = session.model;
  const [query, setQuery] = useState("");
  const g = useMemo(() => tasksAtPlayhead(m, index, { query }), [m, index, query, session.version]); // eslint-disable-line react-hooks/exhaustive-deps
  const vars = workerVars(m.workers);

  const row = (r: TaskRow) => {
    const t = m.tasks[r.ti];
    return (
      <li key={r.ti}>
        <button
          className="tl-row"
          onClick={() => {
            onPicked?.();
            select({ type: "task", ti: r.ti });
          }}
          title={t.idem_key}
        >
          <i className={`g g-${r.view}`} aria-hidden="true" />
          <span className="tl-text">
            <span className="strong">{roleLabel(t.role)}</span> <span className="dim">{taskLabel(t)}</span>
          </span>
          {r.worker >= 0 && (
            <span className="wchip" style={{ "--c": `var(${vars[r.worker]})` } as React.CSSProperties}>
              {m.workers[r.worker]}
            </span>
          )}
        </button>
      </li>
    );
  };
  const group = (title: string, rows: TaskRow[]) =>
    rows.length > 0 && (
      <section className="tl-group" aria-label={title}>
        <h4 className="kicker">
          {title} <span className="num">{fmtNum(rows.length)}</span>
        </h4>
        <ul>{rows.map(row)}</ul>
      </section>
    );

  return (
    <div className="task-list" aria-label={label}>
      <input
        className="search tl-search"
        type="search"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder="Search by symbol or topic"
        aria-label="Search tasks by symbol or topic"
        enterKeyHint="search"
      />
      {g.matches ? (
        <>
          {group("Matches", g.matches)}
          {!g.matches.length && <p className="small muted tl-note">No planned task matches “{query.trim()}”.</p>}
          {g.more > 0 && <p className="small muted tl-note">{fmtNum(g.more)} more: narrow the search.</p>}
        </>
      ) : (
        <>
          {group("Running", g.running)}
          {group("Retrying", g.retrying)}
          {group("Recently finished", g.recent)}
          <p className="small muted tl-note">
            {g.planned === 0
              ? "No task planned yet: press play."
              : `${fmtNum(g.waiting)} waiting in the pool · ${fmtNum(g.planned)} planned. Search to find any of them.`}
          </p>
        </>
      )}
    </div>
  );
}
