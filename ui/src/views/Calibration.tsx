import { useEffect, useState } from "react";
import type { Source } from "../engine/source";
import type { Calibration, QtypeCalibration } from "../engine/types";
import { fmtNum } from "../engine/format";
import { useLoad } from "../hooks";

const QLABEL: Record<string, string> = {
  fund_hi: "Funding above break-even",
  up_7d: "Price up over 7 days",
  vol_up_24h: "Volatility up next 24h",
  liq_touch_7d: "Touches liquidation band",
};

function verdictTone(v?: string): string {
  if (!v) return "";
  if (v.startsWith("better")) return "good";
  if (v.startsWith("worse")) return "bad";
  return "warn";
}

/** One axis, every question type: model Brier minus causal base-rate Brier, with its 95% block-bootstrap interval. */
function DiffPlot({ qs }: { qs: [string, QtypeCalibration][] }) {
  const rows = qs.filter(([, q]) => q.diff != null);
  if (!rows.length) return null;
  const lim = Math.max(0.02, ...rows.flatMap(([, q]) => [Math.abs(q.ci95?.[0] ?? q.diff!), Math.abs(q.ci95?.[1] ?? q.diff!)])) * 1.15;
  const W = 640;
  const L = 190;
  const R = 70;
  const rowH = 34;
  const H = rows.length * rowH + 40;
  const x = (v: number) => L + ((v + lim) / (2 * lim)) * (W - L - R);
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="diffplot" role="img" aria-label="Model minus base-rate Brier per question type with 95% intervals; left of zero means the model beats the base rate">
      <line x1={x(0)} x2={x(0)} y1={8} y2={H - 26} stroke="var(--baseline)" />
      <text x={x(-lim / 2)} y={H - 8} textAnchor="middle" fontSize="11" fill="var(--muted)">
        ← model better than base rate
      </text>
      <text x={x(lim / 2)} y={H - 8} textAnchor="middle" fontSize="11" fill="var(--muted)">
        model worse →
      </text>
      {rows.map(([qt, q], k) => {
        const y = 22 + k * rowH;
        const tone = verdictTone(q.verdict);
        const col = tone === "good" ? "var(--good)" : tone === "bad" ? "var(--critical)" : "var(--warning)";
        return (
          <g key={qt}>
            <title>{`${QLABEL[qt] ?? qt}: diff ${q.diff} (95% CI ${q.ci95?.join(" to ") ?? "n/a"}) - ${q.verdict}`}</title>
            <text x={L - 12} y={y + 4} textAnchor="end" fontSize="12" fill="var(--text-2)">
              {QLABEL[qt] ?? qt}
            </text>
            {q.ci95 && <line x1={x(q.ci95[0])} x2={x(q.ci95[1])} y1={y} y2={y} stroke={col} strokeWidth="2" strokeLinecap="round" />}
            <circle cx={x(q.diff!)} cy={y} r="5" fill={col} stroke="var(--surface-2)" strokeWidth="2" />
            <text x={W - R + 8} y={y + 4} fontSize="11" fill="var(--text-2)" className="mono">
              {q.diff! > 0 ? "+" : ""}
              {q.diff!.toFixed(4)}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

function Reliability({ qt, q }: { qt: string; q: QtypeCalibration }) {
  const S = 168;
  const P = 26;
  const sc = (v: number) => P + v * (S - P - 18);
  const sy = (v: number) => S - P - v * (S - P - 8);
  const maxN = Math.max(1, ...(q.buckets ?? []).map((b) => b.n));
  return (
    <figure className="rel">
      <figcaption className="small strong">{QLABEL[qt] ?? qt}</figcaption>
      <svg viewBox={`0 0 ${S} ${S}`} role="img" aria-label={`Reliability for ${qt}: forecast probability against observed frequency`}>
        <line x1={sc(0)} y1={sy(0)} x2={sc(1)} y2={sy(1)} stroke="var(--baseline)" strokeDasharray="0" />
        <line x1={sc(0)} y1={sy(0)} x2={sc(1)} y2={sy(0)} stroke="var(--baseline)" />
        <line x1={sc(0)} y1={sy(0)} x2={sc(0)} y2={sy(1)} stroke="var(--baseline)" />
        {[0, 0.5, 1].map((v) => (
          <g key={v}>
            <text x={sc(v)} y={S - 10} fontSize="9" textAnchor="middle" fill="var(--muted)">
              {v * 100}%
            </text>
            <text x={P - 4} y={sy(v) + 3} fontSize="9" textAnchor="end" fill="var(--muted)">
              {v * 100}%
            </text>
          </g>
        ))}
        {(q.buckets ?? []).map((b, k) => (
          <circle key={k} cx={sc(b.mean_p)} cy={sy(b.freq)} r={3 + 7 * Math.sqrt(b.n / maxN)} fill="rgba(57,135,229,.55)" stroke="var(--surface-2)" strokeWidth="2">
            <title>{`forecast ${(b.lo * 100).toFixed(0)}–${(b.hi * 100).toFixed(0)}%: mean ${(b.mean_p * 100).toFixed(1)}%, happened ${(b.freq * 100).toFixed(1)}% of ${b.n}`}</title>
          </circle>
        ))}
      </svg>
      <div className="tiny muted">forecast (x) vs how often it happened (y); on the diagonal = calibrated</div>
    </figure>
  );
}

function MemberTable({ cal }: { cal: Calibration }) {
  const qtypes = Object.keys(cal.calibration.qtypes);
  const agents = [...new Set(cal.stats.filter((s) => s.metric.startsWith("brier:")).map((s) => s.agent))].sort((a, b) => (a === "ensemble" ? -1 : b === "ensemble" ? 1 : a.localeCompare(b)));
  const get = (a: string, q: string) => cal.stats.find((s) => s.agent === a && s.metric === `brier:${q}`);
  const best = Object.fromEntries(qtypes.map((q) => [q, Math.min(...agents.map((a) => get(a, q)?.mean ?? Infinity))]));
  return (
    <div className="table-wrap card">
      <table className="data">
        <caption className="sr-only">Brier score by member and question type, lower is better</caption>
        <thead>
          <tr>
            <th scope="col">Member</th>
            {qtypes.map((q) => (
              <th key={q} scope="col" className="r">
                {QLABEL[q] ?? q}
              </th>
            ))}
            <th scope="col" className="r">
              Weight
            </th>
          </tr>
        </thead>
        <tbody>
          {agents.map((a) => (
            <tr key={a}>
              <th scope="row" className={`mono small ${a === "ensemble" ? "strong" : ""}`}>
                {a}
              </th>
              {qtypes.map((q) => {
                const s = get(a, q);
                const isBest = s?.mean != null && s.mean === best[q];
                return (
                  <td key={q} className="r num">
                    {s?.mean != null ? (
                      <span className={isBest ? "best" : ""} title={`${s.n} resolved`}>
                        {isBest && <span className="sr-only">best: </span>}
                        {s.mean.toFixed(4)}
                        {isBest && " ★"}
                      </span>
                    ) : (
                      <span className="faint">–</span>
                    )}
                  </td>
                );
              })}
              <td className="r num">{cal.weights[a] != null ? cal.weights[a].toFixed(2) : <span className="faint">–</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function CalibrationPanel({ source, scoreboards, defaultScores }: { source: Source; scoreboards: { key: string; resolved: number }[]; defaultScores: string | null }) {
  const [key, setKey] = useState<string | null>(defaultScores);
  useEffect(() => setKey((k) => k ?? defaultScores), [defaultScores]);
  const { data, error, loading } = useLoad(() => source.calibration(key), [source, key]);
  const qs = data ? Object.entries(data.calibration.qtypes) : [];
  const counts = data?.board.counts ?? {};
  return (
    <section aria-labelledby="h-cal" className="cal">
      <div className="section-head">
        <div>
          <div className="kicker">Across runs</div>
          <h2 id="h-cal">Forecast calibration</h2>
          <p className="muted small">
            Every resolved forecast in the scoreboard, scored against the causal base rate (the share of outcomes already known when the forecast was made). Paired block
            bootstrap, {data?.calibration.boot ?? "…"} resamples.
          </p>
        </div>
        {scoreboards.length > 1 && source.kind === "api" && (
          <select className="select" value={key ?? ""} onChange={(e) => setKey(e.target.value)} aria-label="Scoreboard">
            {scoreboards.map((s) => (
              <option key={s.key} value={s.key}>
                {s.key} · {fmtNum(s.resolved)} resolved
              </option>
            ))}
          </select>
        )}
      </div>
      {error && <p className="muted">{error === "no scoreboard under the root" ? "No scoreboard found under the runs root yet." : error}</p>}
      {loading && !data && <p className="muted">Loading the scoreboard…</p>}
      {data && (
        <div className="cal-grid">
          <div className="cal-head row">
            <span className="pill">
              <span className="num">{fmtNum(counts.resolved ?? 0)}</span>&nbsp;resolved
            </span>
            <span className="pill">
              <span className="num">{fmtNum(counts.open ?? 0)}</span>&nbsp;open
            </span>
            <span className="muted small mono">{data.scoreboard}</span>
          </div>
          <div className="verdicts">
            {qs.map(([qt, q]) => (
              <div key={qt} className="verdict card">
                <div className="small dim">{QLABEL[qt] ?? qt}</div>
                {q.n ? (
                  <>
                    <div className={`pill ${verdictTone(q.verdict)}`}>{q.verdict}</div>
                    <div className="vd-nums small" title="Brier score, lower is better">
                      <span>
                        <span className="muted">model</span> <span className="num">{q.model_brier?.toFixed(4)}</span>
                      </span>
                      <span>
                        <span className="muted">base rate</span> <span className="num">{q.causal_base_rate_brier?.toFixed(4)}</span>
                      </span>
                    </div>
                    <div className="tiny muted num">
                      n={fmtNum(q.n)} over {q.cutoffs} cut-offs · {q.positives} yes
                    </div>
                  </>
                ) : (
                  <div className="small muted">{q.note}</div>
                )}
              </div>
            ))}
          </div>
          <div className="card pad">
            <div className="kicker">Model minus base rate (Brier), 95% interval</div>
            <DiffPlot qs={qs} />
          </div>
          <div className="rels">
            {qs.filter(([, q]) => q.buckets?.length).map(([qt, q]) => (
              <Reliability key={qt} qt={qt} q={q} />
            ))}
          </div>
          <div>
            <div className="kicker" style={{ marginBottom: 8 }}>
              Brier by member and question type (lower is better, ★ best)
            </div>
            <MemberTable cal={data} />
          </div>
        </div>
      )}
    </section>
  );
}
