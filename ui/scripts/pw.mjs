// Locate Playwright: the project's own install if present, else a global one (the cloud image ships one),
// and the preinstalled Chromium when PLAYWRIGHT_BROWSERS_PATH points at it.
import { existsSync } from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const candidates = ["playwright", "/opt/node-tools/node_modules/playwright", "/usr/local/lib/node_modules/playwright", "/usr/lib/node_modules/playwright"];

export function loadPlaywright() {
  for (const c of candidates) {
    try {
      return require(c);
    } catch {
      /* next */
    }
  }
  throw new Error("Playwright not found: npm i -D playwright (then npx playwright install chromium)");
}

export function launchOptions() {
  const exe = "/opt/pw-browsers/chromium";
  return existsSync(exe) && !process.env.PLAYWRIGHT_BROWSERS_PATH ? { executablePath: exe } : {};
}
