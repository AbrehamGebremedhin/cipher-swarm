import { motion } from "framer-motion";
import { useEffect, useMemo, useRef, useState } from "react";
import type { ViewProps } from "../components/RunView";
import { kindClass } from "../components/Ticker";
import { reducedMotion, workerVars } from "../engine/colors";
import { fmtNum, h8, roleLabel } from "../engine/format";
import type { RunModel } from "../engine/indexes";
import type { Anchor } from "../engine/types";
import { checkChain, eventHashOf, merkleLevels, merkleProof, proofIndexes, rootFromProof, type ChainSource, type Problem } from "../engine/verify";
import { useSize } from "../hooks";
import { Key, Legend, ViewToolbar } from "../components/ViewToolbar";

const BW = 150; // block width
const GAP = 26; // link width
const STEP = BW + GAP;

type TamperMode = "off" | "edit" | "rehash";

interface VerifyState {
  running: boolean;
  progress: number; // events checked
  problems: Problem[] | null;
  roots: Record<number, { computed: string; ok: boolean }>;
  tamper: TamperMode;
  target: number;
  source: ChainSource | null;
}

/** A copy of the chain with one event's data changed (and, for "rehash", its stored hash recomputed to match). */
async function tamperedSource(m: RunModel, i: number, mode: TamperMode): Promise<{ src: ChainSource; before: string; after: string }> {
  const before = m.data[i];
  // a minimal edit to the stored JSON text: one added field, everything else byte-for-byte
  const after = before === "{}" ? '{"tampered": true}' : before.replace(/^\{/, '{"tampered": true, ');
  const data = m.data.slice();
  data[i] = after;
  const h = m.h.slice();
  const src: ChainSource = { ...m, runId: m.runId, seq: m.seq, ts: m.ts, taskId: m.taskId, worker: m.worker, workers: m.workers, kind: m.kind, kinds: m.kinds, data, prev: m.prev, h };
  if (mode === "rehash") h[i] = await eventHashOf(src, i);
  return { src, before, after };
}

function AnchorStrip({ m, index, focusI, selectedAnchor, onAnchor }: { m: RunModel; index: number; focusI: number; selectedAnchor: number; onAnchor: (no: number) => void }) {
  const n = Math.max(1, m.length);
  const visible = m.anchorsAt(index);
  const lastTo = visible.length ? m.indexOfSeq(visible[visible.length - 1].to_seq) + 1 : 0;
  const [box, size] = useSize<HTMLDivElement>();
  // a segment carries its label only when the label fits inside it (about 6.6 px per character at 11.5 px)
  const fits = (count: number, text: string) => (count / n) * size.w >= text.length * 6.6 + 14;
  return (
    <div className="anchor-strip" aria-label="Anchored ranges" ref={box}>
      {m.anchors.map((a) => {
        const from = m.indexOfSeq(a.from_seq) + 1;
        const to = m.indexOfSeq(a.to_seq) + 1;
        const on = visible.includes(a);
        return (
          <button
            key={a.anchor_no}
            className={`as-seg ${on ? "on" : "future"} ${selectedAnchor === a.anchor_no ? "sel" : ""}`}
            style={{ left: `${(from / n) * 100}%`, width: `${((to - from) / n) * 100}%` }}
            onClick={() => onAnchor(a.anchor_no)}
            disabled={!on}
            title={on ? `Anchor #${a.anchor_no} (${a.kind}): events ${a.from_seq + 1}–${a.to_seq}` : "not anchored yet at the playhead"}
          >
            {on && fits(to - from, `#${a.anchor_no} ${a.kind} · ${fmtNum(a.n)}`) && (
              <span>
                #{a.anchor_no} {a.kind} · {fmtNum(a.n)}
              </span>
            )}
          </button>
        );
      })}
      {index + 1 > lastTo && (
        <div className="as-tail" style={{ left: `${(lastTo / n) * 100}%`, width: `${((index + 1 - lastTo) / n) * 100}%` }} title="Recorded but not anchored yet">
          {fits(index + 1 - lastTo, `unanchored ${fmtNum(index + 1 - lastTo)}`) && <span>unanchored {fmtNum(index + 1 - lastTo)}</span>}
        </div>
      )}
      <div className="as-future" style={{ left: `${((index + 1) / n) * 100}%`, right: 0 }} />
      {focusI >= 0 && <div className="as-cursor" style={{ left: `${((focusI + 0.5) / n) * 100}%` }} />}
    </div>
  );
}

function Blocks({ m, index, focusI, follow, onPick, problems, progress, tamper }: { m: RunModel; index: number; focusI: number; follow: boolean; onPick: (i: number) => void; problems: Problem[] | null; progress: number; tamper: { i: number; mode: TamperMode } | null }) {
  const [box, size] = useSize<HTMLDivElement>();
  const scroller = useRef<HTMLDivElement>(null);
  const [scroll, setScroll] = useState(0);
  const count = index + 1;
  const vars = workerVars(m.workers);
  const bad = useMemo(() => {
    const out = new Map<number, Problem[]>();
    for (const p of problems ?? []) out.set(p.i, [...(out.get(p.i) ?? []), p]);
    return out;
  }, [problems]);

  useEffect(() => {
    const el = scroller.current;
    if (!el || !follow || focusI < 0) return;
    const target = focusI * STEP - size.w / 2 + BW / 2;
    el.scrollTo({ left: Math.max(0, target), behavior: reducedMotion() || Math.abs(el.scrollLeft - target) > size.w * 3 ? "auto" : "smooth" });
  }, [focusI, follow, size.w]);

  const first = Math.max(0, Math.floor(scroll / STEP) - 2);
  const last = Math.min(count - 1, Math.ceil((scroll + size.w) / STEP) + 2);
  const items: number[] = [];
  for (let i = first; i <= last; i++) items.push(i);

  return (
    <div className="blocks" ref={box}>
      <div className="blocks-scroll" ref={scroller} onScroll={(e) => setScroll((e.target as HTMLDivElement).scrollLeft)} tabIndex={0} aria-label="Hash chain blocks">
        <div style={{ width: count * STEP, height: 1 }} />
        {items.map((i) => {
          const k = m.kindName(i);
          const t = m.task[i] >= 0 ? m.tasks[m.task[i]] : null;
          const w = m.worker[i];
          const probs = bad.get(i);
          const verified = problems !== null || progress > i;
          const status = probs ? "broken" : verified ? "ok" : "";
          const linkBroken = probs?.some((p) => p.kind === "link");
          const isT = tamper?.i === i;
          return (
            <div key={i} className="block-slot" style={{ left: i ? i * STEP - GAP : 0 }}>
              {i > 0 && (
                <span className={`link ${linkBroken ? "broken" : verified ? "ok" : ""}`} aria-hidden="true">
                  <svg width={GAP} height="14" viewBox={`0 0 ${GAP} 14`}>
                    <path d={`M0 7H${GAP}`} stroke="currentColor" strokeWidth="2" strokeDasharray={linkBroken ? "3 3" : undefined} />
                  </svg>
                </span>
              )}
              <button className={`block ${status} ${i === focusI ? "focus" : ""} ${isT ? "tampered" : ""}`} onClick={() => onPick(i)} aria-label={`Event ${m.seq[i]} ${k}, hash ${h8(m.h[i])}${probs ? ", fails verification" : ""}`}>
                <div className="b-top">
                  <span className="num strong">#{m.seq[i]}</span>
                  <span className={`kind ${kindClass(k)}`}>{k.replace("_", " ")}</span>
                </div>
                <div className="b-who small ellipsis">
                  {w >= 0 && (
                    <span className="wchip" style={{ ["--c" as string]: `var(${vars[w]})` }}>
                      {m.workers[w]}
                    </span>
                  )}{" "}
                  <span className="dim">{t ? roleLabel(t.role) : "run"}</span>
                </div>
                <div className="b-hash mono">
                  <span className="muted">h</span> {h8(m.h[i])}
                </div>
                <div className="b-hash mono">
                  <span className="muted">prev</span> {h8(m.prev[i])}
                </div>
                <span className="b-mark" aria-hidden="true">
                  {status === "ok" ? "✓" : status === "broken" ? "✕" : ""}
                </span>
              </button>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function MerkleTree({ m, anchor, focusI, levels, proofOk }: { m: RunModel; anchor: Anchor; focusI: number; levels: string[][] | null; proofOk: boolean | null }) {
  const from = m.indexOfSeq(anchor.from_seq) + 1;
  const leafIndex = focusI >= from && m.seq[focusI] <= anchor.to_seq ? focusI - from : -1;
  const depth = levels ? levels.length : 0;
  const SHOW = Math.min(5, depth); // root and the 4 levels below it
  const W = 520;
  const rowH = 46;
  const path = levels && leafIndex >= 0 ? proofIndexes(levels, leafIndex) : null;
  const still = reducedMotion();
  if (!levels) return <div className="muted small pad">Building the tree in your browser…</div>;
  const rows: { level: number; nodes: { idx: number; hash: string }[] }[] = [];
  for (let r = 0; r < SHOW; r++) {
    const level = depth - 1 - r; // r=0 is the root
    const lv = levels[level];
    const onPath = path ? path[level] : -1;
    // the top levels in full; deeper ones as a window around the path
    const cap = 8;
    let idxs = lv.map((_, k) => k);
    if (idxs.length > cap) {
      const c = onPath >= 0 ? onPath : 0;
      const a = Math.max(0, Math.min(lv.length - cap, c - cap / 2));
      idxs = idxs.slice(a, a + cap);
    }
    rows.push({ level, nodes: idxs.map((k) => ({ idx: k, hash: lv[k] })) });
  }
  return (
    <svg className="merkle" viewBox={`0 0 ${W} ${SHOW * rowH + 10}`} role="img" aria-label={`Merkle tree of anchor ${anchor.anchor_no}, ${anchor.n} leaves, ${depth} levels; top ${SHOW} levels shown`}>
      {rows.map((row, r) => {
        const n = row.nodes.length;
        const y = 8 + r * rowH;
        return row.nodes.map((nd, k) => {
          const x = ((k + 0.5) / n) * W;
          const onPath = path ? path[row.level] === nd.idx : false;
          const isRoot = r === 0;
          const parentRow = r > 0 ? rows[r - 1] : null;
          const pk = parentRow ? parentRow.nodes.findIndex((p) => p.idx === nd.idx >> 1) : -1;
          const px = pk >= 0 && parentRow ? ((pk + 0.5) / parentRow.nodes.length) * W : null;
          return (
            <g key={`${row.level}-${nd.idx}`}>
              {px !== null && (
                <line x1={x} y1={y} x2={px} y2={y - rowH + 22} stroke={onPath ? "var(--w7)" : "var(--baseline)"} strokeWidth={onPath ? 2 : 1} />
              )}
              <motion.g
                initial={still ? false : { opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ delay: still ? 0 : (SHOW - r) * 0.12, duration: 0.25 }}
              >
                <rect x={x - 30} y={y} width={60} height={22} rx={4} fill={onPath ? "rgba(144,133,233,.22)" : "var(--surface-3)"} stroke={isRoot ? (proofOk === false ? "var(--critical)" : "var(--w7)") : onPath ? "var(--w7)" : "var(--border)"} />
                <text x={x} y={y + 15} textAnchor="middle" className="mono" fontSize="10" fill={onPath || isRoot ? "var(--text-1)" : "var(--muted)"}>
                  {nd.hash.slice(0, 6)}
                </text>
              </motion.g>
            </g>
          );
        });
      })}
    </svg>
  );
}

function AnchorPanel({ m, anchor, focusI, computedRoot }: { m: RunModel; anchor: Anchor; focusI: number; computedRoot: { computed: string; ok: boolean } | undefined }) {
  const [levels, setLevels] = useState<string[][] | null>(null);
  const [proof, setProof] = useState<{ path: [("L" | "R"), string][]; root: string } | null>(null);
  const from = m.indexOfSeq(anchor.from_seq) + 1;
  const to = m.indexOfSeq(anchor.to_seq);
  const inRange = focusI >= from && focusI <= to;

  useEffect(() => {
    let alive = true;
    setLevels(null);
    void merkleLevels(m.h.slice(from, to + 1)).then((lv) => alive && setLevels(lv));
    return () => {
      alive = false;
    };
  }, [m, anchor.anchor_no, from, to]);

  useEffect(() => {
    let alive = true;
    setProof(null);
    if (!levels || !inRange) return;
    const path = merkleProof(levels, focusI - from);
    void rootFromProof(m.h[focusI], path).then((root) => alive && setProof({ path, root }));
    return () => {
      alive = false;
    };
  }, [levels, focusI, inRange, from, m]);

  const treeRoot = levels ? levels[levels.length - 1][0] : null;
  const msg = anchor.message as Record<string, unknown>;
  const digests = Object.entries(msg).filter(([k]) => k.endsWith("_digest"));
  return (
    <div className="anchor-panel">
      <div className="ap-facts">
        <div className="kicker">Anchor #{anchor.anchor_no} · {anchor.kind}</div>
        <dl className="facts">
          <dt>Covers</dt>
          <dd className="num">
            events {anchor.from_seq + 1}–{anchor.to_seq} ({fmtNum(anchor.n)})
          </dd>
          <dt>Merkle root</dt>
          <dd className="mono small wrap">{anchor.root}</dd>
          <dt>Recomputed here</dt>
          <dd>
            {treeRoot ? (
              treeRoot === anchor.root ? (
                <span className="pill good">✓ matches · {h8(treeRoot)}</span>
              ) : (
                <span className="pill bad">✕ differs · {h8(treeRoot)}</span>
              )
            ) : (
              <span className="muted small">computing…</span>
            )}
            {computedRoot && !computedRoot.ok && <span className="pill bad" style={{ marginLeft: 6 }}>tampered copy: {h8(computedRoot.computed)}</span>}
          </dd>
          <dt>Chain head</dt>
          <dd className="mono small">{h8(anchor.head)}…</dd>
          <dt>Topic · sequence</dt>
          <dd className="mono small">
            {anchor.topic_id} · #{anchor.hcs_seq}
          </dd>
          <dt>Consensus time</dt>
          <dd className="mono small">{anchor.consensus_ts}</dd>
          {digests.map(([k, v]) => (
            <div key={k} className="contents">
              <dt>{k.replace("_digest", "")} digest</dt>
              <dd className="mono small">{v ? `${String(v).slice(0, 16)}…` : "—"}</dd>
            </div>
          ))}
        </dl>
        {anchor.mirror_url ? (
          <a className="btn small" href={anchor.mirror_url} target="_blank" rel="noreferrer">
            View on the Hedera mirror node ↗
          </a>
        ) : (
          <p className="muted small">Local ledger (an HCS look-alike for tests): no public mirror node to link to.</p>
        )}
      </div>
      <div className="ap-tree">
        <div className="kicker">
          Merkle tree · {fmtNum(anchor.n)} leaves · {levels ? levels.length : "…"} levels
        </div>
        <MerkleTree m={m} anchor={anchor} focusI={focusI} levels={levels} proofOk={proof ? proof.root === anchor.root : null} />
        {inRange ? (
          proof ? (
            <div className="proof">
              <div className="small">
                Proof for event <span className="num strong">#{m.seq[focusI]}</span>: {proof.path.length} sibling hashes from leaf to root
              </div>
              <ol className="proof-steps mono small">
                {proof.path.map(([side, sib], k) => (
                  <li key={k}>
                    <span className="muted">L{k}</span> sibling on the {side === "L" ? "left " : "right"} {sib.slice(0, 12)}
                  </li>
                ))}
              </ol>
              <div className={`pill ${proof.root === anchor.root ? "good" : "bad"}`}>
                {proof.root === anchor.root ? "✓" : "✕"} root from proof {h8(proof.root)} {proof.root === anchor.root ? "= anchored root" : "≠ anchored root"}
              </div>
            </div>
          ) : (
            <div className="muted small">Computing proof…</div>
          )
        ) : (
          <p className="muted small">Pick a block inside this anchor's range to see its proof path.</p>
        )}
      </div>
    </div>
  );
}

export function Ledger({ session, index, selected, select }: ViewProps) {
  const m = session.model;
  // a picked block stays the focus (also after its drawer closes) until the user follows the playhead again
  const [pick, setPick] = useState<number | null>(null);
  useEffect(() => {
    if (selected?.type === "event") setPick(selected.i);
  }, [selected]);
  const focusI = pick !== null && pick <= index ? pick : index;
  const follow = pick === null;
  const visible = m.anchorsAt(index);
  const [anchorNo, setAnchorNo] = useState<number | null>(null);
  const anchor =
    (selected?.type === "anchor" ? visible.find((a) => a.anchor_no === selected.no) : null) ??
    visible.find((a) => a.anchor_no === anchorNo) ??
    (focusI >= 0 ? visible.find((a) => a.from_seq < m.seq[focusI] && m.seq[focusI] <= a.to_seq) : null) ??
    visible[visible.length - 1] ??
    null;
  const [v, setV] = useState<VerifyState>({ running: false, progress: 0, problems: null, roots: {}, tamper: "off", target: -1, source: null });
  const [diff, setDiff] = useState<{ before: string; after: string } | null>(null);

  const runVerify = async (mode: TamperMode) => {
    const target = mode === "off" ? -1 : focusI;
    let src: ChainSource = m;
    if (mode !== "off" && target >= 0) {
      const t = await tamperedSource(m, target, mode);
      src = t.src;
      setDiff({ before: t.before, after: t.after });
    } else setDiff(null);
    const upto = index + 1;
    setV({ running: true, progress: 0, problems: null, roots: {}, tamper: mode, target, source: src });
    const r = await checkChain(src, 0, upto, { chunk: 128, onProgress: (n) => setV((s) => ({ ...s, progress: n })) });
    const roots: VerifyState["roots"] = {};
    for (const a of m.anchorsAt(index)) {
      const from = m.indexOfSeq(a.from_seq) + 1;
      const to = m.indexOfSeq(a.to_seq);
      const lv = await merkleLevels(src.h.slice(from, to + 1));
      const root = lv[lv.length - 1][0];
      roots[a.anchor_no] = { computed: root, ok: root === a.root };
    }
    setV((s) => ({ ...s, running: false, progress: upto, problems: r.problems, roots }));
  };

  const anchorsOk = Object.values(v.roots).every((x) => x.ok);
  const nRoots = Object.keys(v.roots).length;

  return (
    <div className="ledger">
      <ViewToolbar>
        <button className="btn primary small" onClick={() => void runVerify("off")} disabled={v.running || index < 0}>
          {v.running && v.tamper === "off" ? `Verifying ${fmtNum(v.progress)}/${fmtNum(index + 1)}…` : "Verify chain"}
        </button>
        <div className="seg" role="group" aria-label="Tamper demo">
          <button onClick={() => void runVerify("edit")} disabled={v.running || focusI < 0} title="Change the focused event's data in memory, keep its stored hash">
            Tamper: edit
          </button>
          <button onClick={() => void runVerify("rehash")} disabled={v.running || focusI < 0} title="Change the focused event and recompute its hash to cover the edit">
            Edit + re-hash
          </button>
        </div>
        {pick !== null && (
          <button className="btn small ghost" onClick={() => setPick(null)} title="Focus the newest event at the playhead again">
            Follow playhead
          </button>
        )}
        <Legend label="Ledger legend">
          <div className="kicker">Blocks</div>
          <p className="small dim">Each block is one event. Its hash covers its content and the previous block's hash (prev), so editing any block breaks the chain from there on.</p>
          <Key glyph={<span className="ok-mark">✓</span>}>recomputed in this browser and intact</Key>
          <Key glyph={<span className="bad-mark">✕</span>}>does not match its hash or link</Key>
          <div className="kicker">Anchors</div>
          <p className="small dim">An anchor commits a range of blocks to the ledger as one Merkle root. Pick a block inside a range to see its proof path to that root.</p>
        </Legend>
      </ViewToolbar>
      <div className="ledger-body">
        <div className="verify-line">
          <span role="status" className="verify-status small">
          {v.problems === null ? (
            v.running ? (
              <span className="muted">recomputing SHA-256 in this browser…</span>
            ) : (
              <span className="muted">Verify recomputes every hash, link and anchored root in this browser.</span>
            )
          ) : v.problems.length === 0 && anchorsOk ? (
            <span className="pill good">
              ✓ {fmtNum(v.progress)} hashes and links intact{nRoots ? ` · ${nRoots} anchored root${nRoots > 1 ? "s" : ""} match` : ""}
            </span>
          ) : (
            <span className="pill bad">
              ✕ {v.problems[0]?.message ?? "an anchored root no longer matches"}
              {!anchorsOk && v.problems.length ? " · anchored root no longer matches" : ""}
            </span>
          )}
          {v.tamper !== "off" && !v.running && (
            <button className="btn small ghost" onClick={() => void runVerify("off")}>
              Undo tamper
            </button>
          )}
        </span>
        </div>
        <AnchorStrip m={m} index={index} focusI={focusI} selectedAnchor={anchor?.anchor_no ?? -1} onAnchor={(no) => setAnchorNo(no)} />
        <Blocks
          m={m}
          index={index}
          focusI={focusI}
          follow={follow || v.tamper !== "off"}
          onPick={(i) => {
            setPick(i);
            select({ type: "event", i });
          }}
          problems={v.problems}
          progress={v.running ? v.progress : v.problems ? index + 1 : 0}
          tamper={v.tamper !== "off" ? { i: v.target, mode: v.tamper } : null}
        />
        {diff && v.target >= 0 && !v.running && v.problems && (
          <div className="tamper-note small">
            <span className="strong">Tampered event #{m.seq[v.target]}</span> (in memory only):{" "}
            {v.problems.length || !anchorsOk ? (
              v.tamper === "edit" ? (
                "its data changed but its stored hash did not, so recomputing that hash exposes it."
              ) : (
                <>
                  its hash was recomputed to hide the edit, so{" "}
                  {[v.problems.some((p) => p.kind === "link") && "the next event's prev link", !anchorsOk && "the anchored Merkle root"].filter(Boolean).join(" and ")} no longer
                  match.
                </>
              )
            ) : (
              <>
                <span className="strong">not detected.</span> It is the newest event and no anchor covers it yet, so an edit with a recomputed hash leaves no
                trace. That is what anchoring is for: once an anchor commits this range to the ledger, the same edit breaks the anchored root.
              </>
            )}
            <div className="mono diff">
              <span className="del">{diff.before.slice(0, 140)}</span>
              <span className="add">{diff.after.slice(0, 160)}</span>
            </div>
          </div>
        )}
        {anchor ? (
          <AnchorPanel m={m} anchor={anchor} focusI={focusI} computedRoot={v.roots[anchor.anchor_no]} />
        ) : (
          <div className="note-card centered">
            <div className="kicker">{m.anchors.length ? "No anchor yet" : "No ledger anchors"}</div>
            <p className="small dim">
              {m.anchors.length
                ? "Events so far are hash-chained but not yet committed to the ledger. The first anchor appears in the strip above when the playhead reaches it."
                : "This run ran with --no-ledger, so nothing was anchored. The hash chain is still verifiable."}
            </p>
          </div>
        )}
      </div>
    </div>
  );
}
