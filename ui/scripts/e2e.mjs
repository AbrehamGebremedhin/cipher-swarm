// End-to-end check of the built UI against a running ui/serve.py, with screenshots.
//   python ui/serve.py --root runs/ &   then   node ui/scripts/e2e.mjs [--live] [--base URL] [--out DIR] [--run RUN_ID]
// --live also starts a fast mock swarm (python ui/setup.py --demo-live) and watches it from start to finish.
// Exits non-zero on any failed check or console error.
import { spawnSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { launchOptions, loadPlaywright } from "./pw.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const args = process.argv.slice(2);
const opt = (k, d) => (args.includes(k) ? args[args.indexOf(k) + 1] : d);
const BASE = opt("--base", "http://127.0.0.1:8765");
const OUT = resolve(opt("--out", join(here, "..", "test-results")));
const LIVE = args.includes("--live");
mkdirSync(OUT, { recursive: true });

const { chromium } = loadPlaywright();
const browser = await chromium.launch(launchOptions());
const results = [];
const errors = [];
const check = (name, ok, detail = "") => {
  results.push({ name, ok, detail });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? `  (${detail})` : ""}`);
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function newPage(width = 1440, height = 900) {
  const page = await browser.newPage({ viewport: { width, height } });
  page.on("console", (m) => m.type() === "error" && errors.push(`${page.url()}: ${m.text()}`));
  page.on("pageerror", (e) => errors.push(`${page.url()}: ${e}`));
  return page;
}
const shot = (page, name) => page.screenshot({ path: join(OUT, `${name}.png`) });
async function scrub(page, frac) {
  const box = await page.locator(".scrubber").boundingBox();
  await page.mouse.click(box.x + Math.max(1, Math.min(box.width - 1, box.width * frac)), box.y + box.height / 2);
  await sleep(350);
}

const runs = await (await fetch(`${BASE}/api/runs`)).json();
const done = runs.runs.find((r) => r.status === "done" && (!opt("--run") || r.run_id === opt("--run")));
check("server lists runs", runs.runs.length > 0, `${runs.runs.length} runs`);
if (!done) {
  console.error("no finished run to replay");
  process.exit(1);
}
const runUrl = `${BASE}/#/run/${encodeURIComponent(done.db)}/${encodeURIComponent(done.run_id)}`;

// ---------------------------------------------------------------- History
{
  const page = await newPage(1440, 1600);
  await page.goto(`${BASE}/#/history`);
  await page.waitForSelector("table.runs tbody tr a");
  check("history shows the run table", (await page.locator("table.runs tbody tr").count()) === runs.runs.length);
  if (runs.scoreboards.length) {
    await page.waitForSelector(".verdict", { timeout: 15000 });
    check("calibration verdicts render from the scoreboard", (await page.locator(".verdict").count()) > 0);
  }
  await shot(page, "01-history");
  await page.close();
}

// ---------------------------------------------------------------- Swarm stage (3D)
{
  const p = await newPage();
  await p.goto(runUrl);
  await p.waitForSelector(".runbar");
  check("Swarm is the default view", (await p.locator("#tab-swarm").getAttribute("aria-selected")) === "true");
  await p.waitForFunction(() => window.__swarm && window.__swarmScene, null, { timeout: 30000 });
  check("3D stage starts (WebGL)", (await p.locator(".swarm-gl").count()) === 1);
  check("story mode by default", await p.evaluate(() => window.__swarm.timebaseMode === "story"));
  const at = (kind, nth, frac) =>
    p.evaluate(([kind, nth, frac]) => {
      const s = window.__swarm;
      const d = s.director;
      const idx = d.kind.map((k, i) => (k === kind ? i : -1)).filter((i) => i >= 0);
      const i = idx[Math.min(nth, idx.length - 1)];
      if (i === undefined) return false;
      s.clock.pause();
      s.clock.scrub(d.start[i] + d.dur[i] * frac);
      return true;
    }, [kind, nth, frac]);
  const labelText = (sel) => p.evaluate((sel) => [...document.querySelectorAll(sel)].filter((e) => e.closest("[style*='display: none']") === null && e.offsetParent !== null).map((e) => e.textContent).join(" | "), sel);
  if (await at("verify", 30, 0.3)) {
    await sleep(700);
    const t = await labelText(".l3d.chip");
    check("verify beat sets the researcher's value against the recompute", t.includes("researcher") && t.includes("recomputed"), t.slice(0, 90));
    await shot(p, "80-swarm-verify");
  }
  if (await at("refute", 3, 0.65)) {
    await sleep(700);
    const t = await labelText(".l3d.bad");
    const nar = await p.locator(".narration li").first().innerText();
    check("refute beat shows the reason and the narration says so", t.includes("✗") && nar.includes("refutes"), `${t.slice(0, 50)} / ${nar.slice(0, 60)}`);
    await shot(p, "81-swarm-refute");
  }
  if (await at("anchor", 0, 0.45)) {
    await sleep(700);
    await shot(p, "82-swarm-anchor-fold");
    await at("anchor", 0, 0.92);
    await sleep(700);
    const t = await labelText(".l3d.value");
    check("anchor beat posts the root to the ledger (topic and message #)", /message #\d+/.test(t), t.slice(0, 90));
    await shot(p, "83-swarm-anchor-posted");
  }
  // real time keeps the playhead on the same event
  const before = await p.evaluate(() => window.__swarm.clock.index);
  await p.click(".transport button:has-text('Real time')");
  const after = await p.evaluate(() => ({ i: window.__swarm.clock.index, mode: window.__swarm.timebaseMode }));
  check("switching to real time keeps the event", after.mode === "real" && after.i === before, `${before} -> ${after.i}`);
  await p.click(".transport button:has-text('Story')");
  // clicking a station opens that worker's drawer (real mouse, through the 3D picking)
  const pos = await p.evaluate(() => window.__swarmScene.screenOf({ worker: 0 }));
  if (pos) {
    await p.mouse.click(pos.x, pos.y);
    await sleep(500);
    check("clicking a station in 3D opens the worker drawer", (await p.locator(".drawer .tiles").count()) === 1);
    await p.click(".dr-close");
  }
  // let adaptive resolution settle, then measure the scene's own frames and its JavaScript cost
  const perf = await p.evaluate(async () => {
    const s = window.__swarm;
    const m = window.__swarmScene;
    s.clock.scrub(s.timebase.duration * 0.3);
    s.clock.play();
    await new Promise((r) => setTimeout(r, 6000));
    const f0 = m.stats.frames;
    const t0 = performance.now();
    await new Promise((r) => setTimeout(r, 3000));
    s.clock.pause();
    return { fps: ((m.stats.frames - f0) * 1000) / (performance.now() - t0), js: m.stats.jsMs, ratio: m.stats.pixelRatio };
  });
  check("3D scene JavaScript stays cheap per frame", perf.js < 8, `${perf.js.toFixed(1)} ms/frame`);
  check("3D stage frame rate after adaptive resolution (software WebGL here; a GPU is faster)", perf.fps >= 10, `${perf.fps.toFixed(0)} fps at pixel ratio ${perf.ratio.toFixed(2)}`);
  await shot(p, "84-swarm-playing");
  await p.close();
}

// ---------------------------------------------------------------- Everything clickable opens its details
// At 1440px with a mouse and at 390px with taps: a task cube, a chain block and a station in 3D (at 30% and at the
// end of the run), a Task DAG node and a Workers lane bar. The details must open and still be open half a second
// later (on a phone a tap's trailing click used to land on the new sheet's scrim and close it at once). The 3D
// stage is mounted at event 0, as a replay opens: before the fix the cached bounding spheres of the pool and the
// chain froze there and no cube or block (but the first) could ever be hit.
{
  const SHOTS = join(here, "..", "screenshots");
  mkdirSync(SHOTS, { recursive: true });
  for (const [w, h, touch] of [[1440, 900, false], [390, 844, true]]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: h }, hasTouch: touch, isMobile: touch, deviceScaleFactor: touch ? 2 : 1 });
    const p = await ctx.newPage();
    p.on("console", (m) => m.type() === "error" && errors.push(`${p.url()}: ${m.text()}`));
    p.on("pageerror", (e) => errors.push(`${p.url()}: ${e}`));
    const tag = `${w}px`;
    const press = (x, y) => (touch ? p.touchscreen.tap(x, y) : p.mouse.click(x, y));
    // the kicker of the open details ("Ledger event", "Worker", a task's role), once it has stayed open 500ms
    const details = async () => {
      const sel = touch ? ".sheet .dr-head .kicker" : ".drawer .dr-head .kicker";
      try {
        await p.waitForSelector(sel, { timeout: 2000 });
      } catch {
        return "";
      }
      await sleep(500);
      return (await p.locator(sel).count()) ? ((await p.locator(sel).first().textContent()) ?? "").trim() : ""; // not innerText: .kicker is upper-cased by CSS
    };
    const closeDetails = async () => {
      await p.keyboard.press("Escape");
      await sleep(300);
    };
    const seekFrac = (f) => p.evaluate((f) => { const s = window.__swarm; s.clock.pause(); s.clock.scrub(s.timebase.duration * f); }, f);
    // a point where the canvas itself is on top (not the narration, the hint or a label)
    const onCanvas = (target) =>
      p.evaluate((target) => {
        const m = window.__swarmScene;
        const s = window.__swarm;
        const free = (q) => q && document.elementFromPoint(q.x, q.y)?.classList.contains("swarm-gl");
        if (target === "task") {
          for (let ti = 0; ti < s.model.tasks.length; ti += 7) {
            const q = m.screenOf({ task: ti });
            if (free(q)) return q;
          }
        } else if (target === "event") {
          for (let k = 0; k < 120; k += 3) {
            const q = m.screenOf({ event: s.clock.index - k });
            if (free(q)) return q;
          }
        } else {
          for (let wk = 0; wk < s.model.workers.length; wk++) {
            const q = m.screenOf({ worker: wk });
            if (free(q)) return q;
          }
        }
        return null;
      }, target);

    await p.goto(runUrl);
    await p.waitForSelector(".runbar");
    if (touch) await p.click(".tabrow button:has-text('Open 3D')");
    await p.waitForFunction(() => window.__swarm && window.__swarmScene, null, { timeout: 30000 });
    await sleep(800); // the first frames are drawn at event 0, as a replay opens
    const fails = [];
    for (const f of [0.3, 1]) {
      await seekFrac(f);
      await sleep(700);
      for (const [target, want] of [["task", (k) => k && !/worker|ledger event/i.test(k)], ["event", (k) => k === "Ledger event"], ["worker", (k) => /worker/i.test(k)]]) {
        const q = await onCanvas(target);
        if (!q) {
          fails.push(`${target} at ${f * 100}%: none on screen`);
          continue;
        }
        await press(q.x, q.y);
        const k = await details();
        if (!want(k)) fails.push(`${target} at ${f * 100}%: ${k ? `opened "${k}"` : "nothing opened"}`);
        if (f === 1 && target === "task") await (touch ? p.screenshot({ path: join(SHOTS, "390-swarm-3d-task-sheet.png") }) : shot(p, "85-swarm-task-drawer"));
        await closeDetails();
      }
    }
    check(`${tag}: a task cube, a chain block and a station in 3D open their details (at 30% and at the end)`, !fails.length, fails.join(" | "));

    // the end of a finished run: a hint, and the task list it points to
    const hint = await p.locator(".sw-hint").count();
    if (hint) await (touch ? p.screenshot({ path: join(SHOTS, "390-swarm-3d-end-hint.png") }) : p.screenshot({ path: join(SHOTS, "1440-swarm-end-hint.png") }));
    await p.click(".sw-hint .link-btn").catch(() => {});
    await sleep(400);
    const listed = await p.locator(touch ? ".sheet .tl-row" : ".tasks-panel .tl-row").count();
    if (listed) await (touch ? p.screenshot({ path: join(SHOTS, "390-tasks-sheet.png") }) : p.screenshot({ path: join(SHOTS, "1440-tasks-panel.png") }));
    await p.locator(touch ? ".sheet .tl-row" : ".tasks-panel .tl-row").first().click().catch(() => {});
    const fromList = await details();
    check(`${tag}: at the end of the run a hint opens the task list, and a row opens the task`, hint === 1 && listed > 0 && !!fromList && !/worker|ledger event/i.test(fromList), `hint ${hint}, rows ${listed}, opened "${fromList}"`);
    await closeDetails();
    if (!touch) await p.click(".tasks-panel .tp-head button");
    // search by symbol or topic
    await p.click(".tabrow button:has-text('Tasks')");
    await p.fill(".tl-search", "BTC");
    await sleep(300);
    const found = await p.locator(".tl-row").allInnerTexts();
    check(`${tag}: task search by symbol lists only that symbol's tasks`, found.length > 0 && found.every((t) => t.includes("BTC")), `${found.length} rows`);
    if (touch) await p.click(".sheet-close");
    else await p.click(".tasks-panel .tp-head button");

    // Task DAG and Workers: find a node or a bar by hover (the cursor turns to a pointer), then click or tap it
    const findHot = async (sel) => {
      const box = await p.locator(sel).boundingBox();
      for (let gy = 0.15; gy < 0.9; gy += 0.07)
        for (let gx = 0.05; gx < 0.95; gx += 0.03) {
          const x = box.x + box.width * gx;
          const y = box.y + box.height * gy;
          await p.mouse.move(x, y);
          if ((await p.locator(sel).evaluate((c) => c.style.cursor)) === "pointer") return { x, y };
        }
      return null;
    };
    for (const [tab, sel, what] of [["dag", "canvas.dag-canvas", "a Task DAG node"], ["lanes", ".view-canvas canvas", "a Workers lane bar"]]) {
      await p.click(`#tab-${tab}`);
      // phones open the DAG as its Stages table: switch to the node graph to tap a node
      if (tab === "dag" && (await p.locator(".seg[aria-label='DAG mode'] button[aria-pressed=false]:has-text('Tasks')").count()))
        await p.click(".seg[aria-label='DAG mode'] button:has-text('Tasks')");
      await seekFrac(0.6);
      await sleep(600);
      const q = await findHot(sel);
      let k = "";
      if (q) {
        await press(q.x, q.y);
        k = await details();
        await closeDetails();
      }
      check(`${tag}: ${what} opens the task's details`, !!k && !/worker|ledger event/i.test(k), q ? `opened "${k}"` : "no node found");
    }

    if (touch) {
      // the 2D summary: every row opens the same sheet (workers, recent steps, tasks at the playhead, latest blocks)
      await p.click("#tab-swarm");
      await p.click(".tabrow button:has-text('2D summary')");
      await seekFrac(0.3);
      await sleep(500);
      const bad = [];
      for (const [sel, name] of [[".sw-worker", "worker"], [".narration.inline .nar-row", "recent step"], [".sw-tasks .tl-row", "task"], [".sw-block", "block"]]) {
        const row = p.locator(sel).first();
        if (!(await row.count())) {
          bad.push(`${name}: no row`);
          continue;
        }
        await row.scrollIntoViewIfNeeded();
        await row.tap();
        if (!(await details())) bad.push(`${name}: nothing opened`);
        await closeDetails();
      }
      await p.locator(".sw-blocks").scrollIntoViewIfNeeded();
      await p.screenshot({ path: join(SHOTS, "390-swarm-2d-rows.png") });
      check("390px: every 2D summary row (worker, recent step, task, block) opens its details", !bad.length, bad.join(" | "));

      // the 2D/3D choice is remembered per browser
      await p.click(".tabrow button:has-text('Open 3D')");
      await p.waitForFunction(() => window.__swarmScene, null, { timeout: 30000 });
      await p.reload();
      await p.waitForSelector(".runbar");
      const reopened3d = await p.waitForFunction(() => document.querySelector(".swarm-gl"), null, { timeout: 30000 }).then(() => true, () => false);
      await p.click(".tabrow button:has-text('2D summary')");
      await p.reload();
      await p.waitForSelector(".runbar");
      await sleep(800);
      const back2d = (await p.locator(".swarm-2d").count()) === 1 && (await p.locator(".swarm-gl").count()) === 0;
      check("390px: the 2D/3D choice is remembered across a reload", reopened3d && back2d, `3D after reload ${reopened3d}, 2D after reload ${back2d}`);
    }
    await ctx.close();
  }

  // storage that throws (private mode, blocked site data): the Swarm view still renders and switches
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    await ctx.addInitScript(() => Object.defineProperty(window, "localStorage", { get() { throw new Error("storage denied"); } }));
    const p = await ctx.newPage();
    const own = [];
    p.on("pageerror", (e) => own.push(String(e)));
    await p.goto(runUrl);
    await p.waitForSelector(".swarm-2d .sw-worker", { timeout: 20000 }).catch(() => {});
    const summary = await p.locator(".swarm-2d .sw-worker").count();
    await p.click(".tabrow button:has-text('Open 3D')").catch(() => {});
    const gl = await p.waitForFunction(() => document.querySelector(".swarm-gl"), null, { timeout: 30000 }).then(() => true, () => false);
    check("390px: with storage that throws, the 2D summary renders and 3D still opens", summary > 0 && gl && !own.length, `rows ${summary}, 3D ${gl}, errors ${own.join(" | ")}`);
    await ctx.close();
  }

  // a tab opened before ui/dist was rebuilt asks for a scene chunk that is gone: say so and offer a reload
  {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await ctx.route("**/assets/scene-*.js", (r) => r.fulfill({ status: 404, contentType: "text/plain", body: "not found" }));
    const p = await ctx.newPage(); // its expected 404 is not collected as a console error
    await p.goto(runUrl);
    const reload = await p.waitForSelector(".swarm-stage .empty button:has-text('Reload')", { timeout: 20000 }).then(() => true, () => false);
    check("a missing 3D chunk (stale tab after a rebuild) shows a Reload button", reload);
    await ctx.close();
  }
}

// ---------------------------------------------------------------- Replay: every view at 0/25/60/100%
const page = await newPage();
await page.goto(runUrl);
await page.waitForSelector(".runbar");
await page.click("#tab-dag");
for (const [tab, name] of [["dag", "dag"], ["lanes", "workers"], ["ledger", "ledger"], ["forecast", "forecasts"]]) {
  await page.click(`#tab-${tab}`);
  for (const f of [0, 0.25, 0.6, 1]) {
    await scrub(page, f);
    await shot(page, `10-${name}-${String(Math.round(f * 100)).padStart(3, "0")}`);
  }
}
const evAtEnd = Number((await page.locator(".stat-value").nth(4).innerText()).replace(/[^\d]/g, ""));
check("playhead at 100% shows every event", evAtEnd === done.events, `${evAtEnd} of ${done.events}`);

// chain verified in the browser
await page.waitForSelector(".chain-status.good", { timeout: 20000 });
check("chain status: every hash recomputed in the browser", true);

// task drawer from the event feed
await page.click("#tab-dag");
await page.locator(".tick-row").first().click();
await page.waitForSelector(".drawer .dr-head h3");
check("feed row opens the task drawer", (await page.locator(".drawer .dr-head").innerText()).length > 0);
const researchLink = page.locator(".drawer .task-link", { hasText: "Researcher" }).first();
if (await researchLink.count()) await researchLink.click();
await sleep(600);
await shot(page, "20-drawer-task");
await page.click(".dr-close");

// worker drawer
await page.click("#tab-lanes");
await page.locator(".lane-label").first().click();
await page.waitForSelector(".drawer .tiles");
check("lane label opens the worker drawer", true);
await shot(page, "21-drawer-worker");
await page.click(".dr-close");

// ledger: verify, then tamper inside an anchored range
await page.click("#tab-ledger");
await scrub(page, 1);
await page.click("button:has-text('Verify chain')");
await page.waitForSelector(".verify-status .pill.good", { timeout: 30000 });
check("Verify: hashes, links and anchored roots intact", (await page.locator(".verify-status .pill.good").innerText()).includes("intact"));
await shot(page, "30-ledger-verified");
const blocks = page.locator(".block");
await blocks.nth(Math.max(0, (await blocks.count()) - 5)).click();
await page.click(".dr-close");
await page.click("button:has-text('edit + re-hash')");
await page.waitForSelector(".verify-status .pill.bad", { timeout: 30000 });
const tamperMsg = await page.locator(".verify-status .pill.bad").innerText();
check("Tamper (re-hash) inside an anchor is detected", /broken link|root/.test(tamperMsg), tamperMsg.slice(0, 90));
await shot(page, "31-ledger-tampered");
await page.click("button:has-text('Undo tamper')");
await page.waitForSelector(".verify-status .pill.good", { timeout: 30000 });

// anchor strip: every drawn label sits inside its own segment and none overlap, at a few playhead points
{
  let worst = "";
  for (const f of [0.5, 0.92, 1]) {
    await scrub(page, f);
    await sleep(300);
    const bad = await page.evaluate(() => {
      const spans = [...document.querySelectorAll(".anchor-strip span")].map((s) => ({ r: s.getBoundingClientRect(), p: s.parentElement.getBoundingClientRect(), t: s.textContent }));
      for (const x of spans) if (x.r.left < x.p.left - 1 || x.r.right > x.p.right + 1) return `"${x.t}" spills out of its segment`;
      for (let i = 0; i < spans.length; i++)
        for (let j = i + 1; j < spans.length; j++) if (spans[i].r.right > spans[j].r.left && spans[j].r.right > spans[i].r.left) return `"${spans[i].t}" overlaps "${spans[j].t}"`;
      return "";
    });
    if (bad) worst = `at ${f * 100}%: ${bad}`;
  }
  check("ledger anchor-strip labels never overlap or spill", !worst, worst);
}

// forecast detail
if (done.forecast) {
  await page.click("#tab-forecast");
  await page.locator("button.fc-cell").nth(5).click();
  await page.waitForSelector(".fc-detail");
  await sleep(900);
  check("forecast pool recomputes the recorded p_final", (await page.locator(".fc-detail .pill.good").last().innerText()).includes("equals"));
  await shot(page, "40-forecast");
}

// final report
await page.click("button:has-text('Final report')");
await page.waitForSelector(".report .rp-section");
await sleep(500);
const matched = await page.locator(".report .pill.good:has-text('matches the anchored digest')").count();
check("final report: digests match the final anchor", matched >= 3, `${matched} matched`);
await shot(page, "50-report");
await page.keyboard.press("Escape");

// the feed toggle hides the event feed and the choice survives a reload
{
  await sleep(300);
  const had = (await page.locator(".ticker").count()) === 1;
  await page.click(".feed-toggle");
  const hidden = (await page.locator(".ticker").count()) === 0;
  await page.reload();
  await page.waitForSelector(".tabrow");
  await sleep(800);
  const stillHidden = (await page.locator(".ticker").count()) === 0;
  await page.click(".feed-toggle");
  const back = (await page.locator(".ticker").count()) === 1;
  check("feed toggle hides the feed and is remembered across a reload", had && hidden && stillHidden && back, `${had}/${hidden}/${stillHidden}/${back}`);
}

// frame rate while the DAG plays
await page.click("#tab-dag");
await scrub(page, 0);
const fps = await page.evaluate(async () => {
  document.querySelector(".transport .btn.icon").click();
  let n = 0;
  const t0 = performance.now();
  await new Promise((res) => {
    const f = () => {
      n++;
      if (performance.now() - t0 < 3000) requestAnimationFrame(f);
      else res();
    };
    requestAnimationFrame(f);
  });
  return (n * 1000) / (performance.now() - t0);
});
check("DAG playback frame rate (headless)", fps > 30, `${fps.toFixed(0)} fps`);
await page.close();

// ---------------------------------------------------------------- Worker joins out of order
// In a live run w1 can start after w2; its arrival changes every worker's rank, and stations must follow
// (colors and arc slots are by rank). Simulated here by a delta that adds "w0", which ranks first.
{
  const p = await newPage();
  await p.goto(runUrl);
  await p.waitForFunction(() => window.__swarmScene && document.querySelectorAll(".l3d.station").length > 0, null, { timeout: 30000 });
  const clash = await p.evaluate(async () => {
    const m = window.__swarm.model;
    m.apply({ new_kinds: [], new_workers: ["w0"], tasks: [], events: { seq: [], ts: [], task: [], worker: [], kind: [], data: [], prev: [], h: [] }, anchors: [], digests: {}, state: m.state });
    await new Promise((r) => setTimeout(r, 800));
    const SLOTS = ["--w1", "--w2", "--w3", "--w4", "--w5", "--w6", "--w8"];
    const num = (w) => parseInt(/(\d+)$/.exec(w)?.[1] ?? "0", 10);
    const work = m.workers.filter((w) => !w.startsWith("anchor")).sort((a, b) => num(a) - num(b));
    const tok = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim().toLowerCase();
    const bad = [];
    for (const st of document.querySelectorAll(".l3d.station")) {
      const name = st.querySelector(".st-name").textContent.trim();
      const want = tok(name.startsWith("anchor") ? "--w7" : SLOTS[work.indexOf(name)]);
      const got = st.style.getPropertyValue("--c").trim().toLowerCase();
      if (want !== got) bad.push(`${name} ${got} (want ${want})`);
    }
    return bad.join("; ");
  });
  check("stations recolor when a worker joins out of order (live)", !clash, clash);
  await p.close();
}

// ---------------------------------------------------------------- Tab row at tight widths
// each view's controls share the tab row; none may spill out of it or sit under another control
{
  let worst = "";
  for (const w of [390, 900, 1024]) {
    const p = await newPage(w, 800);
    await p.goto(runUrl);
    await p.waitForSelector(".tabrow");
    for (const tab of ["swarm", "dag", "lanes", "ledger", "forecast"]) {
      await p.click(`#tab-${tab}`);
      await sleep(400);
      const bad = await p.evaluate(() => {
        const row = document.querySelector(".tabrow").getBoundingClientRect();
        const ctl = [...document.querySelectorAll(".tabrow button, .tabrow select")].map((e) => ({ e, r: e.getBoundingClientRect(), t: (e.getAttribute("aria-label") || e.textContent).trim() })).filter((c) => c.r.width > 0);
        for (const c of ctl) if (c.r.left < row.left - 1 || c.r.right > row.right + 1 || c.r.bottom > row.bottom + 1) return `"${c.t}" spills out of the tab row`;
        for (let i = 0; i < ctl.length; i++)
          for (let j = i + 1; j < ctl.length; j++) {
            const a = ctl[i].r, b = ctl[j].r;
            if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1 && !ctl[i].e.contains(ctl[j].e)) return `"${ctl[i].t}" overlaps "${ctl[j].t}"`;
          }
        return "";
      });
      if (bad && !worst) worst = `${w}px ${tab}: ${bad}`;
    }
    await p.close();
  }
  check("view controls fit the tab row at 390, 900 and 1024px", !worst, worst);
}

// ---------------------------------------------------------------- Narrow screens
{
  const p = await newPage(390, 844);
  for (const [url, name] of [[`${BASE}/#/history`, "60-mobile-history"], [runUrl, "61-mobile-run"]]) {
    await p.goto(url);
    await sleep(1500);
    const over = await p.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    check(`no horizontal page scroll at 390px (${name.slice(3)})`, over <= 0, `${over}px`);
    await shot(p, name);
  }
  await p.close();
}

// ---------------------------------------------------------------- Phones: every view at 360, 390 and 430px
// No horizontal page overflow and nothing cut off at the right edge, body text >= 14px, a bottom tab bar with
// 44px targets, nothing drawn over the forecast heatmap, the detail in a bottom sheet, and a 2D Swarm summary
// that loads three.js only on request. Screenshots of every view at 390px go to ui/screenshots/.
{
  const SHOTS = join(here, "..", "screenshots");
  mkdirSync(SHOTS, { recursive: true });
  const phoneShot = (p, name) => p.screenshot({ path: join(SHOTS, `390-${name}.png`) });
  // page-level layout problems: the page itself scrolls sideways, or an element reaches past the right edge
  // without a scrolling box of its own to scroll it back into view
  const layout = (p) =>
    p.evaluate(() => {
      const over = document.documentElement.scrollWidth - window.innerWidth;
      if (over > 0) return `page scrolls sideways by ${over}px`;
      const scrolls = (e) => {
        for (let a = e.parentElement; a; a = a.parentElement) {
          const o = getComputedStyle(a).overflowX;
          if (o === "auto" || o === "scroll") return true;
        }
        return false;
      };
      for (const e of document.querySelectorAll(".app *, .sheet-layer *")) {
        const r = e.getBoundingClientRect();
        if (r.width < 2 || r.height < 2 || !e.checkVisibility?.({ visibilityProperty: true })) continue;
        const name = `<${e.tagName.toLowerCase()} class="${e.className?.baseVal ?? e.className}">`;
        if (r.right > window.innerWidth + 1 && r.left < window.innerWidth && !scrolls(e)) return `${name} is cut off at the right edge (${Math.round(r.right)} > ${window.innerWidth})`;
        if (r.left < -1 && r.right > 0 && !scrolls(e)) return `${name} is cut off at the left edge (${Math.round(r.left)})`;
      }
      return "";
    });
  const smallText = (p) =>
    p.evaluate(() => {
      const skip = ".kicker, th, .pill, .tiny, .code, .tabbar, .transport, .fc-grid, .l3d, .sr-only, .legend-panel, svg";
      for (const e of document.querySelectorAll(".app p, .app li, .app td, .app dd, .sheet-layer p, .sheet-layer li, .sheet-layer td, .sheet-layer dd")) {
        if (e.closest(skip) || !e.checkVisibility?.({ visibilityProperty: true })) continue;
        if (![...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim())) continue;
        const fs = parseFloat(getComputedStyle(e).fontSize);
        if (fs < 14) return `"${e.textContent.trim().slice(0, 40)}" is ${fs}px`;
      }
      return "";
    });
  // every heatmap cell in view answers a tap itself (nothing on top of it), and no text outside the grid
  // overlaps the part of the grid on screen
  const heatmapClear = (p) =>
    p.evaluate(() => {
      const grid = document.querySelector(".fc-grid");
      if (!grid) return "no heatmap";
      // the part of the table on screen: its box, clipped by every ancestor that clips, and the viewport
      const g = grid.getBoundingClientRect();
      const vis = { left: Math.max(0, g.left), right: Math.min(innerWidth, g.right), top: Math.max(0, g.top), bottom: Math.min(innerHeight, g.bottom) };
      for (let a = grid.parentElement; a; a = a.parentElement) {
        const cs = getComputedStyle(a);
        if (cs.overflowX === "visible" && cs.overflowY === "visible") continue;
        const r = a.getBoundingClientRect();
        vis.left = Math.max(vis.left, r.left);
        vis.right = Math.min(vis.right, r.right);
        vis.top = Math.max(vis.top, r.top);
        vis.bottom = Math.min(vis.bottom, r.bottom);
      }
      let n = 0;
      for (const c of document.querySelectorAll(".fc-grid .fc-cell")) {
        const r = c.getBoundingClientRect();
        const x = r.left + r.width / 2;
        const y = r.top + r.height / 2;
        if (x < vis.left || x > vis.right || y < vis.top || y > vis.bottom) continue;
        n++;
        const hit = document.elementFromPoint(x, y);
        if (!hit || !c.contains(hit)) return `${c.getAttribute("aria-label")} is covered by <${hit?.tagName.toLowerCase()} class="${hit?.className}">`;
      }
      if (!n) return "no heatmap cell on screen";
      for (const e of document.querySelectorAll("body *")) {
        if (e.closest(".fc-grid") || e.closest(".sr-only") || !e.checkVisibility?.({ visibilityProperty: true })) continue;
        if (![...e.childNodes].some((t) => t.nodeType === 3 && t.textContent.trim())) continue;
        const r = e.getBoundingClientRect();
        if (r.width && r.left < vis.right && vis.left < r.right && r.top < vis.bottom && vis.top < r.bottom) return `"${e.textContent.trim().slice(0, 40)}" overlaps the heatmap`;
      }
      return "";
    });

  const fails = { overflow: [], text: [], tabs: [], heat: [], sheet: [], swarm: [] };
  for (const [w, h] of [[360, 740], [390, 844], [430, 932]]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: h }, hasTouch: true, isMobile: true, deviceScaleFactor: 2 });
    const p = await ctx.newPage();
    p.on("console", (m) => m.type() === "error" && errors.push(`${p.url()}: ${m.text()}`));
    p.on("pageerror", (e) => errors.push(`${p.url()}: ${e}`));
    const shoot = w === 390;

    await p.goto(`${BASE}/#/history`);
    await p.waitForSelector("table.runs tbody tr a");
    if (runs.scoreboards.length) await p.waitForSelector(".verdict", { timeout: 15000 });
    await sleep(400);
    for (const bad of [await layout(p), await smallText(p)]) if (bad) fails.overflow.push(`${w}px history: ${bad}`);
    if (shoot) await p.screenshot({ path: join(SHOTS, "390-history.png"), fullPage: false });

    await p.goto(runUrl);
    await p.waitForSelector(".tabbar");
    // tab bar: five tabs, each at least 44px both ways, all on screen
    const tabs = await p.evaluate(() => [...document.querySelectorAll(".tabbar [role=tab]")].map((e) => { const r = e.getBoundingClientRect(); return { w: r.width, h: r.height, bottom: r.bottom, id: e.id }; }));
    const small = tabs.filter((t) => t.w < 44 || t.h < 44 || t.bottom > h + 0.5);
    if (tabs.length !== 5 || small.length) fails.tabs.push(`${w}px: ${tabs.length} tabs; ${small.map((t) => `${t.id} ${t.w.toFixed(0)}x${t.h.toFixed(0)}`).join(", ")}`);

    // compact header: run id, state, progress and the chain check, none on top of another
    await p.evaluate(() => { const s = window.__swarm; s.clock.pause(); s.clock.scrub(s.timebase.duration); });
    await p.waitForSelector(".runbar .chain-status.good", { timeout: 20000 });
    const hdr = await p.evaluate(() => {
      const parts = [...document.querySelectorAll(".runbar.compact .run-id > *, .runbar.compact .run-actions > *, .rb-progress > *, .runbar.compact > .chain-status")]
        .filter((e) => e.checkVisibility?.())
        .map((e) => ({ r: e.getBoundingClientRect(), t: e.textContent.trim() }));
      for (let i = 0; i < parts.length; i++)
        for (let j = i + 1; j < parts.length; j++) {
          const a = parts[i].r, b = parts[j].r;
          if (a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5) return `"${parts[i].t}" overlaps "${parts[j].t}"`;
        }
      const cs = document.querySelector(".runbar .chain-status")?.textContent ?? "";
      return /^Verified [\d,]+$/.test(cs) ? "" : `chain status reads "${cs}"`;
    });
    if (hdr) fails.overflow.push(`${w}px header: ${hdr}`);

    for (const tab of ["swarm", "dag", "lanes", "ledger", "forecast"]) {
      await p.click(`#tab-${tab}`);
      await sleep(500);
      if (tab === "swarm") {
        // 2D summary by default; three.js is not loaded until asked for
        const s2d = await p.evaluate(() => ({ summary: !!document.querySelector(".swarm-2d .narration") && document.querySelectorAll(".sw-worker").length > 0, gl: !!document.querySelector(".swarm-gl"), scene: !!window.__swarmScene }));
        if (!s2d.summary || s2d.gl || s2d.scene) fails.swarm.push(`${w}px: summary ${s2d.summary}, canvas ${s2d.gl}, scene loaded ${s2d.scene}`);
      }
      await p.evaluate(() => { const s = window.__swarm; s.clock.pause(); s.clock.scrub(s.timebase.duration); });
      await sleep(500);
      for (const bad of [await layout(p), await smallText(p)]) if (bad) fails.overflow.push(`${w}px ${tab}: ${bad}`);
      // the view's legend fits on screen too
      if (await p.locator(".tabrow .legend-pop > button").count()) {
        await p.click(".tabrow .legend-pop > button");
        await sleep(200);
        const bad = await layout(p);
        if (bad) fails.overflow.push(`${w}px ${tab} legend: ${bad}`);
        await p.click(".tabrow .legend-pop > button");
      }
      if (tab === "forecast" && done.forecast) {
        const bad = await heatmapClear(p);
        if (bad) fails.heat.push(`${w}px top: ${bad}`);
        // the last rows are not hidden under the transport or the tab bar
        await p.evaluate(() => { const b = document.querySelector(".fc-body"); b.scrollTop = b.scrollHeight; });
        await sleep(200);
        const lastRow = await p.evaluate(() => {
          const row = [...document.querySelectorAll(".fc-grid tbody tr")].pop();
          const c = row?.querySelector(".fc-cell");
          if (!c) return "no last row";
          const r = c.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return hit && c.contains(hit) ? "" : `last row's cell is covered by <${hit?.tagName.toLowerCase()} class="${hit?.className}">`;
        });
        if (lastRow) fails.heat.push(`${w}px bottom: ${lastRow}`);
        const bad2 = await heatmapClear(p);
        if (bad2) fails.heat.push(`${w}px scrolled: ${bad2}`);
        await p.evaluate(() => { document.querySelector(".fc-body").scrollTop = 0; });
      }
      if (shoot) await phoneShot(p, { swarm: "swarm-2d", dag: "dag", lanes: "workers", ledger: "ledger", forecast: "forecasts" }[tab]);
    }

    // forecast detail: a bottom sheet with a handle and a close button, the ensemble and pool fit its width
    if (done.forecast) {
      await p.click("#tab-forecast");
      await p.locator("button.fc-cell").nth(5).tap();
      await p.waitForSelector(".sheet .fc-detail");
      await sleep(900);
      const sh = await p.evaluate(() => {
        const sheet = document.querySelector(".sheet");
        const body = sheet.querySelector(".sheet-body");
        const wide = [...sheet.querySelectorAll(".members table, .logodds, .lo-row")].find((e) => e.getBoundingClientRect().right > innerWidth + 0.5 || e.getBoundingClientRect().left < -0.5);
        return {
          dialog: sheet.getAttribute("role") === "dialog",
          handle: !!sheet.querySelector(".sheet-handle"),
          close: !!sheet.querySelector(".sheet-close"),
          inGrid: !!document.querySelector(".fc-body .fc-detail"),
          scrolls: getComputedStyle(body).overflowY === "auto",
          sideways: body.scrollWidth - body.clientWidth,
          wide: wide ? wide.className : "",
          equals: (sheet.querySelector(".pill.good:last-of-type")?.textContent ?? "").includes("equals"),
        };
      });
      const bad = await layout(p);
      if (!sh.dialog || !sh.handle || !sh.close || sh.inGrid || !sh.scrolls || sh.sideways > 0 || sh.wide || !sh.equals || bad)
        fails.sheet.push(`${w}px: ${JSON.stringify(sh)} ${bad}`);
      if (shoot) await phoneShot(p, "forecast-sheet");
      // drag the handle down to dismiss
      const g = await p.locator(".sheet-grip").boundingBox();
      await p.mouse.move(g.x + 40, g.y + g.height / 2);
      await p.mouse.down();
      await p.mouse.move(g.x + 40, g.y + 80, { steps: 4 });
      await p.mouse.move(g.x + 40, g.y + 200, { steps: 4 });
      await p.mouse.up();
      await sleep(300);
      if (await p.locator(".sheet").count()) fails.sheet.push(`${w}px: dragging the handle down did not close the sheet`);
      // the close button closes it too
      await p.locator("button.fc-cell").nth(2).tap();
      await p.waitForSelector(".sheet .fc-detail");
      await p.click(".sheet-close");
      await sleep(300);
      if (await p.locator(".sheet").count()) fails.sheet.push(`${w}px: the close button did not close the sheet`);
    }

    // a worker's details open as a sheet too
    await p.click("#tab-swarm");
    await p.locator(".sw-worker").first().tap();
    await p.waitForSelector(".sheet .tiles");
    await sleep(300);
    for (const bad of [await layout(p), await smallText(p)]) if (bad) fails.overflow.push(`${w}px worker sheet: ${bad}`);
    if (shoot) await phoneShot(p, "worker-sheet");
    await p.click(".sheet-close");

    // final report
    await p.click(".run-actions button.btn");
    await p.waitForSelector(".report .rp-section");
    await sleep(500);
    for (const bad of [await layout(p), await smallText(p)]) if (bad) fails.overflow.push(`${w}px report: ${bad}`);
    if (shoot) await phoneShot(p, "report");
    await p.keyboard.press("Escape");

    // the 3D stage on request, with labels that never overlap
    if (shoot) {
      await p.click("#tab-swarm");
      await p.click(".tabrow button:has-text('Open 3D')");
      await p.waitForFunction(() => window.__swarmScene && document.querySelector(".swarm-gl"), null, { timeout: 30000 });
      let worst = "";
      for (const [kind, nth, frac] of [["verify", 30, 0.3], ["refute", 3, 0.65], ["anchor", 0, 0.92], ["claim", 200, 0.5]]) {
        await p.evaluate(([kind, nth, frac]) => {
          const s = window.__swarm;
          const d = s.director;
          const idx = d.kind.map((k, i) => (k === kind ? i : -1)).filter((i) => i >= 0);
          const i = idx[Math.min(nth, idx.length - 1)];
          if (i === undefined) return;
          s.clock.pause();
          s.clock.scrub(d.start[i] + d.dur[i] * frac);
        }, [kind, nth, frac]);
        await sleep(700);
        const clash = await p.evaluate(() => {
          const ls = [...document.querySelectorAll(".swarm-labels > .l3d")].filter((e) => e.style.display !== "none" && getComputedStyle(e).visibility !== "hidden" && Number(e.style.opacity || 1) >= 0.05).map((e) => ({ r: e.getBoundingClientRect(), t: e.textContent }));
          for (let i = 0; i < ls.length; i++)
            for (let j = i + 1; j < ls.length; j++) {
              const a = ls[i].r, b = ls[j].r;
              if (a.width && b.width && a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom) return `"${ls[i].t}" overlaps "${ls[j].t}"`;
            }
          return ls.length ? "" : "no labels shown";
        });
        if (clash && !worst) worst = `${kind}: ${clash}`;
      }
      if (worst) fails.swarm.push(`390px 3D: ${worst}`);
      await phoneShot(p, "swarm-3d");
    }
    await ctx.close();
  }
  check("phones: no horizontal page overflow, nothing cut off or overlapping in the header, body text >= 14px (360/390/430, every view)", !fails.overflow.length, fails.overflow.slice(0, 3).join(" | "));
  check("phones: bottom tab bar has five tabs with 44px targets, on screen", !fails.tabs.length, fails.tabs.join(" | "));
  check("phones: nothing overlaps the forecast heatmap; the last rows are reachable", !fails.heat.length, fails.heat.slice(0, 3).join(" | "));
  check("phones: forecast detail is a bottom sheet that fits, drags and closes", !fails.sheet.length, fails.sheet.slice(0, 2).join(" | "));
  check("phones: Swarm opens as a 2D summary; 3D loads on request with no overlapping labels", !fails.swarm.length, fails.swarm.join(" | "));
}

// ---------------------------------------------------------------- Live
if (LIVE) {
  const r = spawnSync(process.platform === "win32" ? "python" : "python3", [join(here, "..", "setup.py"), "--demo-live", "--demo-latency", "0.12"], { encoding: "utf8" });
  check("demo live run started", r.status === 0, (r.stdout || r.stderr).trim().split("\n").pop());
  const p = await newPage();
  await p.goto(`${BASE}/#/live`);
  await p.waitForSelector(".runbar .mode.live", { timeout: 30000 });
  check("Live auto-attaches to the running swarm", true);
  await p.waitForFunction(() => window.__swarm && window.__swarmScene, null, { timeout: 30000 });
  check("live opens on the 3D stage in story mode, chasing the head", await p.evaluate(() => window.__swarm.timebaseMode === "story" && window.__swarm.clock.chase));
  await sleep(4000);
  const lag = await p.evaluate(() => window.__swarm.clock.backlog());
  check("live story mode reports its lag", lag === 0 || (await p.locator(".behind").count()) === 1 || lag <= 5, `${lag} events behind`);
  await shot(p, "73-live-swarm");
  const seqOf = async () => Number((await p.locator(".ticker-head .num").innerText()).match(/seq (\d+)/)?.[1] ?? 0);
  const a = await seqOf();
  await sleep(3000);
  const b = await seqOf();
  check("live event feed advances", b > a, `${a} -> ${b}`);
  await p.click("#tab-dag");
  await sleep(1500);
  await shot(p, "70-live-dag");
  await p.click("#tab-lanes");
  await sleep(1500);
  await shot(p, "71-live-workers");
  await p.click("#tab-dag");
  await p.waitForSelector(".runbar .mode.good", { timeout: 240000 });
  check("live run finishes and the stream ends", true);
  await p.waitForSelector(".chain-status.good", { timeout: 30000 });
  check("live chain verified to the last event", true);
  await shot(p, "72-live-finished");
  const after = await (await fetch(`${BASE}/api/runs`)).json();
  const liveRun = after.runs.filter((x) => x.db.startsWith("ui-live/")).sort((x, y) => y.created - x.created)[0];
  check("finished live run is listed as done in History", liveRun?.status === "done", liveRun?.status);
  await p.close();
}

await browser.close();
check("no console errors", errors.length === 0, errors.slice(0, 3).join(" | "));
const failed = results.filter((x) => !x.ok);
console.log(`\n${results.length - failed.length}/${results.length} checks passed; screenshots in ${OUT}`);
process.exit(failed.length ? 1 : 0);
