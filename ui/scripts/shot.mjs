// Quick screenshot: node scripts/shot.mjs URL OUT.png [width] [height] [waitMs] [js-to-run-first]
import { launchOptions, loadPlaywright } from "./pw.mjs";

const [url, out, w = "1440", h = "900", wait = "1500", js] = process.argv.slice(2);
const { chromium } = loadPlaywright();
const browser = await chromium.launch(launchOptions());
const page = await browser.newPage({ viewport: { width: +w, height: +h } });
const errors = [];
page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
page.on("pageerror", (e) => errors.push(String(e)));
await page.goto(url);
await page.waitForTimeout(+wait);
if (js) {
  await page.evaluate(js);
  await page.waitForTimeout(800);
}
await page.screenshot({ path: out });
console.log(errors.length ? `console errors:\n${errors.join("\n")}` : "no console errors");
await browser.close();
