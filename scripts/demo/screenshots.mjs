/*
  The README's two dashboard images, taken from the running page.

      just screenshots

  Starts `serve_dashboard.py` on its own ports, seeks to one instant of the
  recorded shift, and captures the light and dark palettes. The run is seeded
  and the playhead is fixed, so the same commit shows the same numbers.
*/

import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import process from "node:process";
import { fileURLToPath } from "node:url";

const ROOT = new URL("../../", import.meta.url);
const require = createRequire(
  new URL("packages/twinflow-dashboard/tests/browser/package.json", ROOT),
);
const { chromium } = require("playwright");

const PORT = 8395;
const ADDRESS = `http://127.0.0.1:${PORT}/`;
/* 05:50:30, while a pallet is being put away and the slow pallets are in view. */
const PLAYHEAD_S = 21_030;

/* The interpreter itself, because killing `uv run` leaves its child serving. */
const PYTHON = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";

const server = spawn(
  fileURLToPath(new URL(PYTHON, ROOT)),
  ["scripts/demo/serve_dashboard.py", "--port", `${PORT}`, "--api-port", "8394"],
  { cwd: fileURLToPath(ROOT), stdio: ["ignore", "pipe", "inherit"] },
);

async function listening() {
  for await (const line of server.stdout) {
    if (String(line).includes("dashboard:")) break;
  }
  for (let attempt = 0; attempt < 50; attempt += 1) {
    if (await fetch(ADDRESS).then((r) => r.ok, () => false)) return;
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`nothing answered at ${ADDRESS}`);
}

try {
  await listening();
  const browser = await chromium.launch();
  const page = await browser.newPage({
    viewport: { width: 1280, height: 780 },
    deviceScaleFactor: 1.5,
    /* Stops the conveyor dashes, the one thing that differs between two captures. */
    reducedMotion: "reduce",
  });
  await page.goto(ADDRESS);
  await page.waitForFunction(() => window.TF.run, null, { timeout: 15_000 });
  await page.evaluate((at) => window.TF.seek(document, at * window.TF.run.tickHz), PLAYHEAD_S);
  for (const theme of ["light", "dark"]) {
    await page.click("#tf-settings");
    await page.click(`input[name="tf-theme"][value="${theme}"]`);
    await page.click("#tf-settings-close");
    await page.evaluate(() => {
      document.activeElement.blur();
      scrollTo(0, 0);
    });
    await page.screenshot({
      path: fileURLToPath(new URL(`docs/assets/dashboard-${theme}.png`, ROOT)),
    });
  }
  await browser.close();
} finally {
  server.kill();
}
