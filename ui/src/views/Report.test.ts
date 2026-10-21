import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { RunSession } from "../engine/session";
import type { Brief } from "../engine/types";
import { BriefSection } from "./Report";

const brief: Brief = {
  as_of: 1, authority: "research_only", coverage: { expected_cells: 1, verified_cells: 1, missing: [] },
  degraded: false, digest: "digest", snapshot_id: "snap", symbols: { BTCUSDT: { funding: { label: "candidate", metrics: {} } } },
};
const render = (value: Brief, topics = ["funding"]) => renderToStaticMarkup(
  createElement(BriefSection, { brief: value, refuted: {}, session: { model: { meta: { topics }, tasks: [] } } as unknown as RunSession, select: () => {}, onClose: () => {} }),
);

describe("brief venue and available coverage", () => {
  it("preserves legacy Binance markup exactly without metadata extensions", () => {
    expect(render(brief)).toBe('<section class="rp-section" aria-labelledby="rp-brief"><div class="rp-head"><h3 id="rp-brief">Research brief</h3><div class="row small"><span class="pill">research_only</span><span class="pill good">1/1 cells verified</span><span class="muted">snapshot snap · as of 1970-01-01 00:00 UTC</span></div></div><p class="small muted">Each cell is a verified label for one symbol and topic; hover for its metrics, click for the verifier task that checked it. Blank cells were not verified (their research was lost or refuted).</p><div class="table-wrap"><table class="brief-grid"><thead><tr><th scope="col"></th><th scope="col">funding</th></tr></thead><tbody><tr><th scope="row" class="mono small">BTC</th><td><button class="bcell" title="">candidate</button></td></tr></tbody></table></div></section>');
  });

  it("labels Hyperliquid and shows unavailable topics and reasons without failures", () => {
    const html = render({
      ...brief, venue: "Hyperliquid",
      no_data: {
        "BTCUSDT:oi_check": { status: "no data", reason: "no OI history on this venue" },
        "BTCUSDT:flow": { status: "no data", reason: "no taker flow on this venue" },
      },
    }, ["funding", "oi_check", "flow"]);
    expect(html).toContain('<span class="pill">Hyperliquid</span>');
    expect(html).toContain("1/1 available cells (2 not available: no OI history on this venue; no taker flow on this venue)");
    expect(html).toContain('<span class="bcell none" title="no OI history on this venue">no data</span>');
    expect(html).toContain('<span class="bcell none" title="no taker flow on this venue">no data</span>');
    expect(html).not.toContain('class="bcell none missing"');
    expect(html).not.toContain("degraded");
  });

  it("keeps real missing cells distinct and deduplicates unavailable reasons", () => {
    const html = render({
      ...brief, venue: "Binance", degraded: true, coverage: { expected_cells: 2, verified_cells: 1, missing: ["BTCUSDT:trend"] },
      no_data: {
        "BTCUSDT:oi_check": { status: "no data", reason: "no OI/flow history on this venue" },
        "BTCUSDT:flow": { status: "no data", reason: "no OI/flow history on this venue" },
      },
    }, ["funding", "trend", "oi_check", "flow"]);
    expect(html).toContain('<span class="pill">Binance</span>');
    expect(html).toContain("1/2 available cells (2 not available: no OI/flow history on this venue) · degraded");
    expect(html.match(/class="bcell none missing"/g)).toHaveLength(1);
    expect(html.match(/>no data<\/span>/g)).toHaveLength(2);
  });
});
