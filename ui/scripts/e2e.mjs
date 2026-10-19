// End-to-end check of the built UI against a running ui/serve.py, with screenshots.
//   python ui/serve.py --root runs/ &   then   node ui/scripts/e2e.mjs [--live] [--base URL] [--out DIR]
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
const done = runs.runs.find((r) => r.status === "done");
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

// ---------------------------------------------------------------- Replay: every view at 0/25/60/100%
const page = await newPage();
await page.goto(runUrl);
await page.waitForSelector(".runbar");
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
await page.waitForSelector(".pill.good:has-text('chain verified')", { timeout: 20000 });
check("chain pill: every hash recomputed in the browser", true);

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

// ---------------------------------------------------------------- Live
if (LIVE) {
  const r = spawnSync(process.platform === "win32" ? "python" : "python3", [join(here, "..", "setup.py"), "--demo-live", "--demo-latency", "0.12"], { encoding: "utf8" });
  check("demo live run started", r.status === 0, (r.stdout || r.stderr).trim().split("\n").pop());
  const p = await newPage();
  await p.goto(`${BASE}/#/live`);
  await p.waitForSelector(".runbar .pill.live", { timeout: 30000 });
  check("Live auto-attaches to the running swarm", true);
  const seqOf = async () => Number((await p.locator(".ticker-head .num").innerText()).match(/seq (\d+)/)?.[1] ?? 0);
  const a = await seqOf();
  await sleep(3000);
  const b = await seqOf();
  check("live event feed advances", b > a, `${a} -> ${b}`);
  await shot(p, "70-live-dag");
  await p.click("#tab-lanes");
  await sleep(1500);
  await shot(p, "71-live-workers");
  await p.click("#tab-dag");
  await p.waitForSelector(".runbar .pill.good:has-text('finished')", { timeout: 240000 });
  check("live run finishes and the stream ends", true);
  await p.waitForSelector(".pill.good:has-text('chain verified')", { timeout: 30000 });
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
