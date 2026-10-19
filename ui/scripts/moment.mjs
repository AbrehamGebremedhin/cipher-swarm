// Screenshot the Swarm stage at a chosen beat: node scripts/moment.mjs URL OUT.png KIND [NTH] [PROGRESS] [W] [H]
// e.g. node scripts/moment.mjs "http://127.0.0.1:8765/#/run/ui-demo%2Fswarm.db/demo1" refute.png refute 3 0.6
import { launchOptions, loadPlaywright } from "./pw.mjs";

const [url, out, kind, nth = "0", frac = "0.5", w = "1440", h = "900"] = process.argv.slice(2);
const { chromium } = loadPlaywright();
const browser = await chromium.launch(launchOptions());
const page = await browser.newPage({ viewport: { width: +w, height: +h } });
const errors = [];
page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
page.on("pageerror", (e) => errors.push(String(e)));
await page.goto(url);
await page.waitForFunction(() => window.__swarm && document.querySelector(".swarm-gl"), null, { timeout: 30000 });
const info = await page.evaluate(
  ([kind, nth, frac]) => {
    const s = window.__swarm;
    s.setTimebase("story");
    const d = s.director;
    const idx = d.kind.map((k, i) => (k === kind ? i : -1)).filter((i) => i >= 0);
    const i = idx[Math.min(nth, idx.length - 1)];
    if (i === undefined) return { found: 0 };
    s.clock.pause();
    s.clock.scrub(d.start[i] + d.dur[i] * frac);
    return { found: idx.length, i, seq: s.model.seq[i] };
  },
  [kind, +nth, +frac],
);
await page.waitForTimeout(1200);
await page.screenshot({ path: out });
console.log(JSON.stringify(info), errors.length ? `console errors: ${errors.join(" | ")}` : "no console errors");
await browser.close();
