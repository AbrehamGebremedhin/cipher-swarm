import { motion } from "framer-motion";
import { useEffect, useMemo, useState } from "react";
import type { ViewProps } from "../components/RunView";
import { Sheet } from "../components/Sheet";
import { Key, Legend, ViewToolbar } from "../components/ViewToolbar";
import { reducedMotion } from "../engine/colors";
import { aggregate, logit, seqColor } from "../engine/forecast";
import { fmtDate, fmtP } from "../engine/format";
import type { Calibration, Forecast, Forecasts } from "../engine/types";
import { useMobile } from "../hooks";

const QLABEL: Record<string, string> = {
  fund_hi: "Funding above break-even (72h)",
  up_7d: "Price up over 7 days",
  vol_up_24h: "Volatility up next 24h",
  liq_touch_7d: "Touches liquidation band (7d)",
};
const QSHORT: Record<string, string> = { fund_hi: "funding hi", up_7d: "up 7d", vol_up_24h: "vol up 24h", liq_touch_7d: "liq touch 7d" };

function useForecasts(props: ViewProps): { data: Forecasts | null; error: string | null } {
  const { session } = props;
  const m = session.model;
  const [state, setState] = useState<{ data: Forecasts | null; error: string | null }>({ data: null, error: null });
  // refetch as forecasts complete on a live run (throttled by the count of finished forecast tasks)
  const doneAtHead = useMemo(() => {
    let n = 0;
    m.tasks.forEach((t, ti) => {
      if (t.role === "forecast" && m.viewAt(ti, m.length - 1)?.view === "done") n++;
    });
    return n;
  }, [m, session.version]); // eslint-disable-line react-hooks/exhaustive-deps
  const bucket = session.live ? Math.floor(doneAtHead / 8) : 0;
  useEffect(() => {
    let alive = true;
    session.source.forecasts(session.db, m.runId).then(
      (d) => alive && setState({ data: d, error: null }),
      (e) => alive && setState((s) => ({ ...s, error: String((e as Error).message ?? e) })),
    );
    return () => {
      alive = false;
    };
  }, [session, m.runId, bucket, session.stream === "ended"]); // eslint-disable-line react-hooks/exhaustive-deps
  return state;
}

function MemberRows({ f, extremize, track }: { f: Forecast; extremize: number; track: Calibration | null }) {
  const agg = aggregate(f.members.map((x) => x.p), f.weights, extremize);
  const still = reducedMotion();
  const maxAbs = Math.max(2, ...agg.contributions.map(Math.abs), Math.abs(agg.extremized));
  const pos = (x: number) => 50 + (x / maxAbs) * 46;
  const statOf = (agent: string) => track?.stats.find((s) => s.agent === agent && s.metric === `brier:${f.qtype}`);
  return (
    <div className="members">
      <div className="kicker">Ensemble members</div>
      <table className="data">
        <thead>
          <tr>
            <th scope="col">Member</th>
            <th scope="col">Probability</th>
            <th scope="col" className="r">
              Weight
            </th>
            <th scope="col" className="r" title="Historical Brier on this question type (lower is better)">
              Brier here
            </th>
          </tr>
        </thead>
        <tbody>
          {f.members.map((mb, k) => {
            const st = statOf(mb.agent);
            return (
              <tr key={mb.agent}>
                <th scope="row" className="mono small">
                  {mb.agent}
                </th>
                <td style={{ width: "50%" }}>
                  <div className="pbar" aria-label={`${fmtP(mb.p)}`}>
                    <motion.span initial={still ? false : { width: 0 }} animate={{ width: `${mb.p * 100}%` }} transition={{ duration: 0.5, delay: k * 0.08 }} />
                    <i style={{ left: "50%" }} aria-hidden="true" />
                    <b className="num">{fmtP(mb.p)}</b>
                  </div>
                </td>
                <td className="r num">{(f.weights?.[k] ?? 1).toFixed(2)}</td>
                <td className="r num">{st?.mean != null ? st.mean.toFixed(3) : <span className="faint">–</span>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <div className="kicker" style={{ marginTop: 14 }}>
        Weighted log-odds pool
      </div>
      <div className="logodds" role="img" aria-label={`Each member pulls the pooled log-odds; the mean is ${agg.meanLogit.toFixed(2)}, which is ${fmtP(agg.p)}`}>
        <div className="lo-axis">
          <span style={{ left: "4%" }}>no</span>
          <span style={{ left: "50%" }}>50%</span>
          <span style={{ left: "96%" }}>yes</span>
        </div>
        {agg.contributions.map((c, k) => (
          <div key={k} className="lo-row">
            <span className="mono small lo-name">{f.members[k].agent}</span>
            <div className="lo-track">
              <motion.span
                className={c >= 0 ? "pos" : "neg"}
                initial={still ? false : { left: "50%", width: 0 }}
                animate={{ left: `${Math.min(50, pos(c))}%`, width: `${Math.abs(pos(c) - 50)}%` }}
                transition={{ duration: 0.5, delay: 0.2 + k * 0.1 }}
              />
            </div>
            <span className="num small">{c >= 0 ? "+" : ""}{c.toFixed(2)}</span>
          </div>
        ))}
        <div className="lo-row total">
          <span className="small strong lo-name">pooled</span>
          <div className="lo-track">
            <motion.i
              initial={still ? false : { left: "50%" }}
              animate={{ left: `${pos(agg.extremized)}%` }}
              transition={{ duration: 0.6, delay: 0.25 + f.members.length * 0.1, type: "spring", bounce: 0.3 }}
            />
          </div>
          <span className="num small strong">{fmtP(agg.p)}</span>
        </div>
      </div>
      <p className="small muted">
        p<sub>final</sub> = expit({extremize !== 1 ? `${extremize} × ` : ""}Σ w·logit(p) / Σ w). Recomputed here: {fmtP(agg.p, 2)}{" "}
        {Math.abs(agg.p - f.p_final) < 5e-7 ? <span className="pill good">✓ equals the recorded {fmtP(f.p_final, 2)}</span> : <span className="pill bad">✕ recorded {fmtP(f.p_final, 2)}</span>}
      </p>
    </div>
  );
}

function Detail({ f, extremize, track, onTask }: { f: Forecast; extremize: number; track: Calibration | null; onTask: () => void }) {
  const resolvesAt = f.t0 + f.horizon_h * 3600;
  const s = f.score;
  return (
    <div className="fc-detail card">
      <div className="row" style={{ justifyContent: "space-between" }}>
        <div>
          <div className="kicker">
            {f.symbol} · {QLABEL[f.qtype] ?? f.qtype}
          </div>
          <h3 className="fc-q">{f.text}</h3>
        </div>
        <div className="fc-final" style={{ background: seqColor(f.p_final).bg, color: seqColor(f.p_final).fg }}>
          <span className="small">p final</span>
          <span className="num">{fmtP(f.p_final)}</span>
        </div>
      </div>
      <div className="row small">
        {f.routed_to_ai ? <span className="pill info">asked AI forecasters (uncertain question)</span> : <span className="pill">quant + base rate only (confident question)</span>}
        {s && s.resolved === 1 ? (
          <span className={`pill ${s.y ? "good" : "warn"}`}>
            resolved {s.y ? "YES" : "NO"} · Brier {s.brier?.toFixed(3)}
          </span>
        ) : s && s.resolved === -1 ? (
          <span className="pill">unresolvable</span>
        ) : (
          <span className="pill">pending until {fmtDate(resolvesAt)}</span>
        )}
        <button className="btn small" onClick={onTask}>
          Open forecaster task
        </button>
      </div>
      <MemberRows f={f} extremize={extremize} track={track} />
      <details className="small">
        <summary className="muted">Inputs</summary>
        <pre className="code">{JSON.stringify({ params: f.params, context: f.context, p_quant: f.p_quant, logit_quant: +logit(f.p_quant).toFixed(4) }, null, 2)}</pre>
      </details>
    </div>
  );
}

export function ForecastView(props: ViewProps) {
  const { session, index, selected, select } = props;
  const m = session.model;
  const mobile = useMobile();
  const { data, error } = useForecasts(props);
  const [track, setTrack] = useState<Calibration | null>(null);
  useEffect(() => {
    session.source.calibration().then(setTrack, () => setTrack(null));
  }, [session]);

  const byQid = useMemo(() => new Map((data?.forecasts ?? []).map((f) => [f.qid, f])), [data]);
  const taskOf = useMemo(() => {
    const out = new Map<string, number>();
    m.tasks.forEach((t, ti) => {
      if (t.role === "forecast" && t.symbol && t.qtype) out.set(`${t.symbol}:${t.qtype}`, ti);
    });
    return out;
  }, [m, m.tasks.length]); // eslint-disable-line react-hooks/exhaustive-deps

  const symbols = (m.meta.symbols as string[] | undefined) ?? [];
  const qtypes = useMemo(() => {
    const qs: string[] = [];
    for (const k of taskOf.keys()) {
      const q = k.split(":")[1];
      if (!qs.includes(q)) qs.push(q);
    }
    return qs.length ? qs : ["fund_hi", "up_7d", "vol_up_24h", "liq_touch_7d"];
  }, [taskOf]);

  if (!m.meta.forecast && !taskOf.size)
    return (
      <div className="empty">
        <p className="muted">This run did not make forecasts (it ran with --no-forecast).</p>
      </div>
    );

  const visibleQ = (qid: string) => {
    const ti = taskOf.get(qid);
    return ti !== undefined && m.viewAt(ti, index)?.view === "done";
  };
  const selQ = selected?.type === "forecast" ? selected.qid : null;
  const firstVisible = data?.forecasts.find((f) => visibleQ(f.qid))?.qid ?? null;
  const current = selQ && visibleQ(selQ) ? byQid.get(selQ) : firstVisible ? byQid.get(firstVisible) : null;
  const shown = [...taskOf.keys()].filter(visibleQ).length;
  // on a phone the detail opens as a bottom sheet only for a cell the user tapped
  const picked = selQ && visibleQ(selQ) ? byQid.get(selQ) : null;
  const detail = (f: Forecast) => (
    <Detail
      key={f.qid}
      f={f}
      extremize={data?.extremize ?? 1}
      track={track}
      onTask={() => {
        const ti = taskOf.get(f.qid);
        if (ti !== undefined) select({ type: "task", ti });
      }}
    />
  );

  return (
    <div className="forecast">
      <ViewToolbar>
        <span className="small dim tb-note">
          <span className="num strong">{shown}</span>/{taskOf.size || "…"} made{data?.routing ? ` · ${data.routing.asked_ai} asked AI` : ""}
        </span>
        <Legend label="Forecasts legend">
          <div className="kicker">Cells</div>
          <Key glyph={<span className="ramp" />}>probability the answer is yes, 0 to 100%</Key>
          <Key glyph={<i className="g dot-ai" />}>an uncertain question, so AI forecasters were asked too</Key>
          <Key glyph={<i className="g y-yes" />}>resolved yes</Key>
          <Key glyph={<i className="g y-no" />}>resolved no</Key>
          <p className="small dim">Pick a cell to see how each member's probability pulls the pooled result.</p>
        </Legend>
      </ViewToolbar>
      <div className="fc-body">
        <div className="fc-grid-wrap">
          <table className="fc-grid" aria-label="Forecast probability by symbol and question">
            <thead>
              <tr>
                <th scope="col" className="fc-corner">
                  <span className="sr-only">Symbol</span>
                </th>
                {qtypes.map((q) => (
                  <th key={q} scope="col" title={QLABEL[q]}>
                    {QSHORT[q] ?? q}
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
                  {qtypes.map((q) => {
                    const qid = `${s}:${q}`;
                    const ti = taskOf.get(qid);
                    const v = ti !== undefined ? m.viewAt(ti, index)?.view : undefined;
                    const f = byQid.get(qid);
                    const on = v === "done" && f;
                    const c = on ? seqColor(f.p_final) : null;
                    const y = f?.score?.resolved === 1 ? f.score.y : null;
                    return (
                      <td key={q}>
                        {on ? (
                          <button
                            className={`fc-cell ${current?.qid === qid ? "sel" : ""} ${y === 1 ? "yes" : y === 0 ? "no" : ""}`}
                            style={{ background: c!.bg, color: c!.fg }}
                            onClick={() => select({ type: "forecast", qid })}
                            aria-label={`${s} ${q}: ${fmtP(f.p_final)}${y !== null ? `, resolved ${y ? "yes" : "no"}` : ""}`}
                          >
                            <span className="num">{Math.round(f.p_final * 100)}</span>
                            {f.routed_to_ai && <i className="ai" aria-hidden="true" />}
                          </button>
                        ) : (
                          <span className={`fc-cell blank ${v === "claimed" ? "running" : ""}`} aria-label={`${s} ${q}: ${v ?? "not planned"}`}>
                            {v === "claimed" ? "…" : ""}
                          </span>
                        )}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {mobile ? (
          <>
            {error && <p className="error small">{error}</p>}
            {!shown && (
              <div className="note-card">
                <div className="kicker">No forecast yet</div>
                <p className="small dim">Forecasts appear here as the forecasters finish. Each is a probability for a yes/no question, scored later against what happened.</p>
              </div>
            )}
            {shown > 0 && !picked && <p className="small dim fc-hint">Tap a cell to see how its number was made.</p>}
          </>
        ) : (
          <div className="fc-side">
            {error && <p className="error small">{error}</p>}
            {current ? (
              detail(current)
            ) : (
              <div className="note-card">
                <div className="kicker">No forecast yet</div>
                <p className="small dim">Forecasts appear here as the forecasters finish. Each is a probability for a yes/no question, scored later against what happened. Pick a filled cell to see how its number was made.</p>
              </div>
            )}
          </div>
        )}
      </div>
      {mobile && picked && (
        <Sheet label="Forecast detail" onClose={() => select(null)} className="fc-sheet">
          {detail(picked)}
        </Sheet>
      )}
    </div>
  );
}
