import { fmtP } from "../engine/format";
import type { TaskDetail } from "../engine/types";
import type { ViewProps } from "./RunView";

type Obj = Record<string, unknown>;
const isObj = (x: unknown): x is Obj => !!x && typeof x === "object" && !Array.isArray(x);

function Metrics({ metrics }: { metrics: unknown }) {
  if (!isObj(metrics)) return null;
  return (
    <table className="data small">
      <tbody>
        {Object.entries(metrics).map(([k, v]) => (
          <tr key={k}>
            <td className="mono dim">{k}</td>
            <td className="r num">{typeof v === "number" ? +v.toFixed(6) : String(v)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Label({ text, tone }: { text: unknown; tone?: string }) {
  return <span className={`pill ${tone ?? ""}`}>{String(text)}</span>;
}

function Raw({ value }: { value: unknown }) {
  return (
    <details className="small">
      <summary className="muted">Raw result</summary>
      <pre className="code">{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}

/** A task's result, rendered for its role; anything unrecognised falls back to JSON. */
export function ResultView({ detail, props }: { detail: TaskDetail; props: ViewProps }) {
  const r = detail.result;
  if (!isObj(r)) return <Raw value={r} />;
  const role = detail.role;

  if (r.noop) return <p className="small muted">No work needed: stage 1 was verified, so this second opinion stood down.</p>;

  if (role === "research" || role === "riskres") {
    const findings = (r.findings as Obj[] | undefined) ?? [];
    return (
      <div className="result">
        <p className="small muted">
          {findings.length} finding{findings.length === 1 ? "" : "s"} from {String(r.calls ?? "?")} model call{r.calls === 1 ? "" : "s"}. Every claim cites the tool output it came from.
        </p>
        {findings.map((f, k) => (
          <div key={k} className="finding">
            <div className="row">
              <Label text={f.label} />
              <span className="mono small">
                {String(f.metric)} = {typeof f.value === "number" ? +f.value.toFixed(6) : String(f.value)}
              </span>
            </div>
            <div className="small dim">{String(f.claim)}</div>
            <div className="tiny muted mono">evidence: {((f.evidence as string[]) ?? []).join(", ") || "none"}</div>
          </div>
        ))}
        <Raw value={r} />
      </div>
    );
  }

  if (role === "verify" || role === "riskver") {
    const ok = r.ok === true;
    return (
      <div className="result">
        <div className="row">
          <span className={`pill ${ok ? "good" : "bad"}`}>{ok ? "✓ verified" : "✕ refuted"}</span>
          <span className="mono small">{String(r.cell)}</span>
          {r.label != null && <Label text={r.label} />}
        </div>
        <p className="small muted">The verifier recomputes each metric from the snapshot itself and checks the researcher's numbers and label against it.</p>
        <Metrics metrics={r.metrics} />
        {!!(r.refuted as unknown[] | undefined)?.length && (
          <>
            <h5>Refuted</h5>
            <pre className="code">{JSON.stringify(r.refuted, null, 2)}</pre>
          </>
        )}
        {!!(r.missing as unknown[] | undefined)?.length && <p className="small">missing: {(r.missing as string[]).join(", ")}</p>}
      </div>
    );
  }

  if (role === "forecast") {
    const members = (r.members as { agent: string; p: number }[]) ?? [];
    return (
      <div className="result">
        <p className="small dim">{String(r.text)}</p>
        <div className="row">
          <span className="pill info">p final {fmtP(r.p_final as number)}</span>
          {members.map((mm) => (
            <span key={mm.agent} className="pill">
              {mm.agent} {fmtP(mm.p)}
            </span>
          ))}
        </div>
        <button
          className="btn small"
          onClick={() => {
            props.setView?.("forecast");
            props.select({ type: "forecast", qid: String(r.qid) });
          }}
        >
          Open in Forecasts
        </button>
      </div>
    );
  }

  if (role === "challenge") {
    return (
      <div className="result">
        <p className="small">
          Challenges <span className="mono">{String(r.cell)}</span>: {String(r.reason)}
        </p>
        <p className="small mono dim">
          {String(r.param)} = {String(r.value)}
        </p>
      </div>
    );
  }

  if (role === "defend") {
    return (
      <div className="result">
        <div className="row">
          <Label text={r.position} tone={r.position === "defend" ? "info" : "warn"} />
          <span className="mono small">{String(r.cell)}</span>
        </div>
        <p className="small">{String(r.argument)}</p>
        <h5>Citations into the anchored ledger</h5>
        <ul className="small mono">
          {((r.citations as Obj[]) ?? []).map((c, k) => (
            <li key={k}>
              event #{String(c.event_seq)} · HCS {String(c.topic_id)} #{String(c.hcs_sequence)}
            </li>
          ))}
        </ul>
        <Raw value={r} />
      </div>
    );
  }

  if (role === "judge") {
    const tone = { upheld: "good", conceded: "warn", fragile: "warn", unproven: "bad" }[String(r.verdict)] ?? "";
    return (
      <div className="result">
        <div className="row">
          <Label text={r.verdict} tone={tone} />
          <span className="mono small">{String(r.cell)}</span>
        </div>
        <dl className="facts small">
          <dt>Label</dt>
          <dd>
            {String(r.original_label)} → under the challenge: {String(r.perturbed_label)}
          </dd>
          <dt>Robust</dt>
          <dd>{r.robust ? "yes" : "no"}</dd>
          <dt>Overclaim</dt>
          <dd>{r.overclaim ? "yes" : "no"}</dd>
          <dt>Valid citations</dt>
          <dd>{String(r.citations_valid)}</dd>
        </dl>
        {!!(r.problems as unknown[])?.length && <pre className="code">{JSON.stringify(r.problems, null, 2)}</pre>}
      </div>
    );
  }

  if (role === "synth" && isObj(r.brief)) {
    const b = r.brief as Obj;
    const cov = b.coverage as Obj;
    return (
      <div className="result">
        <p className="small">
          Brief with <span className="num strong">{String(cov?.verified_cells)}</span> of {String(cov?.expected_cells)} cells verified{b.degraded ? " (degraded)" : ""}.
        </p>
        <button className="btn small primary" onClick={() => props.select({ type: "report" })}>
          Open the final report
        </button>
      </div>
    );
  }

  if (role === "allocate" && isObj(r.proposal)) {
    const p = r.proposal as Obj;
    const weights = Object.entries((p.weights as Record<string, Obj>) ?? {}).sort((a, b) => Number(b[1].weight) - Number(a[1].weight));
    return (
      <div className="result">
        <p className="small">
          <span className="mono">{String(p.method)}</span>: deploys {fmtP(p.deployed as number)}, keeps {fmtP(p.cash as number)} cash, {weights.length} positions.
        </p>
        <table className="data small">
          <tbody>
            {weights.slice(0, 12).map(([sym, w]) => (
              <tr key={sym}>
                <td className="mono">{sym}</td>
                <td className="dim">{String(w.direction)}</td>
                <td className="dim">sleeve {String(w.sleeve)}</td>
                <td className="r num">{fmtP(w.weight as number)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }

  if (role === "anchor" && isObj(r.anchor)) {
    const a = r.anchor as Obj;
    return (
      <div className="result">
        <p className="small">
          Posted to <span className="mono">{String(a.topic_id)}</span> as message #{String(a.hcs_sequence)} (consensus {String(a.consensus_timestamp)}).
        </p>
        <button className="btn small" onClick={() => props.setView?.("ledger")}>
          Open the ledger
        </button>
      </div>
    );
  }

  if (isObj(r.report)) {
    return (
      <div className="result">
        <p className="small">This task wrote a report; the final report shows it in full.</p>
        <button className="btn small" onClick={() => props.select({ type: "report" })}>
          Open the final report
        </button>
        <Raw value={r} />
      </div>
    );
  }

  return (
    <div className="result">
      <pre className="code">{JSON.stringify(r, null, 2)}</pre>
    </div>
  );
}
