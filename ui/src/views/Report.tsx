import { useEffect, useRef } from "react";
import type { ViewId } from "../components/RunView";
import { fmtDate, fmtP, h8 } from "../engine/format";
import type { RunSession } from "../engine/session";
import type { Alloc, Brief, Defense, DigestCheck, Report } from "../engine/types";
import { useLoad } from "../hooks";
import type { Select } from "../selection";

type Obj = Record<string, unknown>;
const VERDICT_TONE: Record<string, string> = { upheld: "good", conceded: "warn", fragile: "warn", unproven: "bad" };

function DigestRow({ name, d }: { name: string; d: DigestCheck }) {
  return (
    <tr>
      <th scope="row">{name}</th>
      <td className="mono small">{d.digest ? `${d.digest.slice(0, 24)}…` : "—"}</td>
      <td>{d.self_ok ? <span className="pill good">✓ recomputes</span> : <span className="pill bad">✕ does not recompute</span>}</td>
      <td>
        {d.committed_ok === null ? (
          <span className="muted small">no final anchor</span>
        ) : d.committed_ok ? (
          <span className="pill good">✓ matches the anchored digest</span>
        ) : d.committed ? (
          <span className="pill bad">✕ anchored {h8(d.committed)}</span>
        ) : (
          <span className="muted small">not committed</span>
        )}
      </td>
    </tr>
  );
}

export function BriefSection({ brief, refuted, session, select, onClose }: { brief: Brief; refuted: Obj; session: RunSession; select: Select; onClose: () => void }) {
  const m = session.model;
  const symbols = Object.keys(brief.symbols);
  const topics = (m.meta.topics as string[] | undefined) ?? [...new Set(symbols.flatMap((s) => Object.keys(brief.symbols[s])))];
  const missing = new Set(brief.coverage.missing);
  const unavailable = Object.values(brief.no_data ?? {});
  const open = (sym: string, topic: string) => {
    const k2 = m.tasks.findIndex((t) => t.role === "verify" && t.symbol === sym && t.topic === topic && t.stage === 2);
    const k1 = m.tasks.findIndex((t) => t.role === "verify" && t.symbol === sym && t.topic === topic && t.stage !== 2);
    const ti = k2 >= 0 && m.viewAt(k2, m.length - 1)?.view === "done" && Object.keys(refuted).includes(`${sym}:${topic}`) ? k2 : k1;
    if (ti >= 0) {
      onClose();
      select({ type: "task", ti });
    }
  };
  return (
    <section className="rp-section" aria-labelledby="rp-brief">
      <div className="rp-head">
        <h3 id="rp-brief">Research brief</h3>
        <div className="row small">
          <span className="pill">{brief.authority}</span>
          {brief.venue && <span className="pill">{brief.venue}</span>}
          <span className={`pill ${brief.degraded ? "warn" : "good"}`}>
            {brief.coverage.verified_cells}/{brief.coverage.expected_cells}{unavailable.length
              ? ` available cells (${unavailable.length} not available: ${[...new Set(unavailable.map((c) => c.reason))].join("; ")})`
              : " cells verified"}{brief.degraded ? " · degraded" : ""}
          </span>
          <span className="muted">
            snapshot {brief.snapshot_id} · as of {fmtDate(brief.as_of)}
          </span>
        </div>
      </div>
      <p className="small muted">Each cell is a verified label for one symbol and topic; hover for its metrics, click for the verifier task that checked it. Blank cells were not verified (their research was lost or refuted).</p>
      <div className="table-wrap">
        <table className="brief-grid">
          <thead>
            <tr>
              <th scope="col" />
              {topics.map((t) => (
                <th key={t} scope="col">
                  {t}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {symbols.map((s) => (
              <tr key={s}>
                <th scope="row" className="mono small">
                  {s.replace(/USDT$/, "")}
                </th>
                {topics.map((t) => {
                  const c = brief.symbols[s]?.[t];
                  const miss = missing.has(`${s}:${t}`);
                  const noData = brief.no_data?.[`${s}:${t}`];
                  return (
                    <td key={t}>
                      {c ? (
                        <button
                          className="bcell"
                          title={Object.entries(c.metrics ?? {})
                            .map(([k, v]) => `${k}: ${typeof v === "number" ? +v.toFixed(4) : v}`)
                            .join("\n")}
                          onClick={() => open(s, t)}
                        >
                          {c.label}
                        </button>
                      ) : noData ? (
                        <span className="bcell none" title={noData.reason}>{noData.status}</span>
                      ) : (
                        <span className={`bcell none ${miss ? "missing" : ""}`}>{miss ? "missing" : ""}</span>
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {Object.keys(refuted).length > 0 && (
        <details className="small">
          <summary className="muted">{Object.keys(refuted).length} cells refuted or lost</summary>
          <ul className="mono tiny">
            {Object.entries(refuted).map(([cell, v]) => (
              <li key={cell}>
                {cell}: {JSON.stringify(v)}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

function AllocSection({ alloc }: { alloc: Alloc }) {
  return (
    <section className="rp-section" aria-labelledby="rp-alloc">
      <div className="rp-head">
        <h3 id="rp-alloc">Allocation proposals</h3>
        <span className="pill">research only: the risk kernel rejects this file by design</span>
      </div>
      <p className="small">
        Ranking:{" "}
        {alloc.ranking.map((r, k) => (
          <span key={r} className="mono">
            {k ? " › " : ""}
            {r}
          </span>
        ))}
      </p>
      <div className="alloc-cards">
        {alloc.ranking.map((meth, k) => {
          const p = alloc.proposals[meth] as Obj;
          if (!p) return null;
          const risk = (p.risk as Record<string, { label: string; metrics: Obj }>) ?? {};
          const weights = Object.entries((p.weights as Record<string, Obj>) ?? {}).sort((a, b) => Number(b[1].weight) - Number(a[1].weight));
          const maxW = Math.max(0.0001, ...weights.map(([, w]) => Number(w.weight)));
          return (
            <div key={meth} className="card alloc-card">
              <div className="row" style={{ justifyContent: "space-between" }}>
                <span className="strong mono">
                  #{k + 1} {meth}
                </span>
                <span className={`pill ${p.passes_limits ? "good" : "warn"}`}>{p.passes_limits ? "within limits" : "breaks a limit"}</span>
              </div>
              <div className="small dim">
                deploys {fmtP(p.deployed as number)} · cash {fmtP(p.cash as number)} · {weights.length} positions
              </div>
              <div className="row small">
                {Object.entries(risk).map(([t, v]) => (
                  <span key={t} className={`pill ${v.label === "breach" ? "bad" : ""}`} title={JSON.stringify(v.metrics)}>
                    {t}: {v.label}
                  </span>
                ))}
              </div>
              <div className="wbars">
                {weights.slice(0, 8).map(([sym, w]) => (
                  <div key={sym} className="wbar">
                    <span className="mono small">{sym.replace(/USDT$/, "")}</span>
                    <span className="wtrack">
                      <span style={{ width: `${(Number(w.weight) / maxW) * 100}%` }} />
                    </span>
                    <span className="num small">{fmtP(Number(w.weight))}</span>
                    <span className="tiny muted">{String(w.direction)}</span>
                  </div>
                ))}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}

function DefenseSection({ defense }: { defense: Defense }) {
  const cells = Object.values(defense.cells);
  return (
    <section className="rp-section" aria-labelledby="rp-def">
      <div className="rp-head">
        <h3 id="rp-def">Challenge and defense</h3>
      </div>
      <p className="small muted">The most fragile findings were challenged with a changed parameter, defended with citations into the anchored ledger, and judged.</p>
      <div className="tiles">
        {["upheld", "conceded", "fragile", "unproven"].map((v) => (
          <div key={v} className={`tile ${VERDICT_TONE[v]}`}>
            <span className="num">{defense.summary[v] ?? 0}</span>
            <span className="small muted">{v}</span>
          </div>
        ))}
      </div>
      <div className="table-wrap">
        <table className="data small">
          <thead>
            <tr>
              <th scope="col">Cell</th>
              <th scope="col">Verdict</th>
              <th scope="col">Challenge</th>
              <th scope="col">Label → under challenge</th>
              <th scope="col">Defender</th>
              <th scope="col" className="r">
                Valid citations
              </th>
            </tr>
          </thead>
          <tbody>
            {cells.map((c) => (
              <tr key={c.cell}>
                <td className="mono">{c.cell}</td>
                <td>
                  <span className={`pill ${VERDICT_TONE[c.verdict] ?? ""}`}>{c.verdict}</span>
                </td>
                <td className="mono dim">{c.challenge ? `${String(c.challenge.param)}=${String(c.challenge.value)}` : "—"}</td>
                <td>
                  {String(c.original_label)} → {String(c.perturbed_label)}
                </td>
                <td>{c.position}</td>
                <td className="r num">{c.citations_valid ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function ReportOverlay({ session, onClose, select, setView }: { session: RunSession; onClose: () => void; select: Select; setView: (v: ViewId) => void }) {
  const m = session.model;
  const { data, error, loading } = useLoad<Report>(() => session.source.report(session.db, m.runId), [session, m.runId, session.stream === "ended"]);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => ref.current?.focus(), []);
  const fa = data?.final_anchor;
  return (
    <div className="overlay" role="dialog" aria-modal="true" aria-labelledby="rp-title">
      <div className="report" ref={ref} tabIndex={-1}>
        <header className="rp-top">
          <div>
            <div className="kicker">Final report</div>
            <h2 id="rp-title" className="mono">
              {m.runId}
            </h2>
          </div>
          {fa && (
            <button
              className="pill info anchor-link"
              onClick={() => {
                onClose();
                setView("ledger");
                select({ type: "anchor", no: fa.anchor_no });
              }}
              title="Open this anchor in the ledger"
            >
              ◆ anchored in #{fa.anchor_no} · {fa.topic_id} #{fa.hcs_seq}
            </button>
          )}
          <button className="btn icon ghost" onClick={onClose} aria-label="Close report (Esc)">
            ✕
          </button>
        </header>
        <div className="rp-body">
          {loading && <p className="muted">Loading…</p>}
          {error && <p className="error">{error}</p>}
          {data && (
            <>
              <section className="rp-section" aria-labelledby="rp-dig">
                <div className="rp-head">
                  <h3 id="rp-dig">Anchored digests</h3>
                </div>
                <p className="small muted">
                  Each report's digest is recomputed from its content, then compared with the digest the final anchor committed to the ledger. A match means the report you
                  are reading is the one that was anchored.
                </p>
                <div className="table-wrap">
                  <table className="data">
                    <tbody>
                      {Object.entries(data.digests).map(([k, d]) => (
                        <DigestRow key={k} name={k} d={d} />
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
              {data.brief && <BriefSection brief={data.brief} refuted={data.refuted as Obj} session={session} select={select} onClose={onClose} />}
              {data.alloc && <AllocSection alloc={data.alloc} />}
              {data.defense && <DefenseSection defense={data.defense} />}
              {!data.brief && <p className="muted">No brief yet: the synthesizer has not finished.</p>}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
