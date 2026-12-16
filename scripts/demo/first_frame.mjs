/*
  BG-LOAD-1: seconds from navigation start to the replay's first drawn frame.

      node scripts/demo/first_frame.mjs --url https://ragonxdragon.github.io/twinflow/replay/ \
          --out first-frame.json

  Each load opens a fresh browser context, so nothing is cached between loads,
  and slows the page's CPU fourfold through the DevTools protocol, which is the
  throttling the gate names. The page sets the User Timing mark
  `tf-first-frame` when it has drawn the first frame of the loaded run, and a
  mark's startTime is milliseconds after the navigation started. Ten loads by
  default, every one reported, with the median beside them.

  The output is the raw observation. `tools/measure_replay.py first-frame`
  turns it into the committed record, and only an output taken against the
  deployed Pages build may be committed: a local server is a development aid,
  not the measurement the gate defines.
*/

import { createRequire } from "node:module";
import { writeFile } from "node:fs/promises";
import process from "node:process";
import { parseArgs } from "node:util";

const ROOT = new URL("../../", import.meta.url);
const require = createRequire(
  new URL("packages/twinflow-dashboard/tests/browser/package.json", ROOT),
);
const { chromium } = require("playwright");

const MARK = "tf-first-frame";

const { values } = parseArgs({
  options: {
    url: { type: "string" },
    out: { type: "string" },
    runs: { type: "string", default: "10" },
    throttle: { type: "string", default: "4" },
    timeout: { type: "string", default: "60000" },
  },
});

if (!values.url || !values.out) {
  console.error("usage: first_frame.mjs --url URL --out FILE [--runs 10] [--throttle 4]");
  process.exit(2);
}

const runs = Number(values.runs);
const rate = Number(values.throttle);
const timeout = Number(values.timeout);

function median(sorted) {
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

const browser = await chromium.launch();
const engine = `chromium ${browser.version()}`;
const samples = [];
let manifest = null;
try {
  for (let index = 0; index < runs; index += 1) {
    const context = await browser.newContext();
    const page = await context.newPage();
    const session = await context.newCDPSession(page);
    await session.send("Emulation.setCPUThrottlingRate", { rate });
    const failures = [];
    page.on("pageerror", (error) => failures.push(String(error)));
    await page.goto(values.url, { waitUntil: "commit", timeout });
    await page.waitForFunction(
      (name) => performance.getEntriesByName(name).length > 0,
      MARK,
      { timeout },
    );
    const milliseconds = await page.evaluate(
      (name) => performance.getEntriesByName(name)[0].startTime,
      MARK,
    );
    if (failures.length) throw new Error(`the page raised: ${failures.join("; ")}`);
    if (manifest === null) {
      manifest = await page.evaluate(async () => {
        const config = await (await fetch("config.json")).json();
        const loaded = await (await fetch(config.bundle)).json();
        return { run: loaded.run, budget: loaded.budget };
      });
    }
    samples.push(milliseconds / 1000);
    console.log(`load ${index + 1}: ${(milliseconds / 1000).toFixed(3)} s`);
    await context.close();
  }
} finally {
  await browser.close();
}

const sorted = [...samples].sort((a, b) => a - b);
const record = {
  url: values.url,
  mark: MARK,
  cpu_throttling_rate: rate,
  loads: samples.length,
  samples_seconds: samples,
  median_seconds: median(sorted),
  spread_seconds: sorted[sorted.length - 1] - sorted[0],
  browser: engine,
  run_id: manifest.run.run_id,
  seed: manifest.run.seed,
  log_hash: manifest.run.log_hash,
  commit: process.env.GITHUB_SHA ?? null,
  ci_run_url: process.env.GITHUB_RUN_ID
    ? `${process.env.GITHUB_SERVER_URL}/${process.env.GITHUB_REPOSITORY}/actions/runs/${process.env.GITHUB_RUN_ID}`
    : null,
  measured_at: new Date().toISOString(),
};
await writeFile(values.out, `${JSON.stringify(record, null, 2)}\n`);
console.log(`median ${record.median_seconds.toFixed(3)} s over ${record.loads} loads`);
