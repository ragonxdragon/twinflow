// Node tests for the shift desk: the reads, the page's actions, the bridge's shared
// reads, and the mount. Run with the published runtime next to the page:
//   just agents-site
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { MANIFEST, bundleFiles, fakeFetch } from "./fixture.mjs";
import * as ShiftData from "../shift-data.js";
import { ShiftPage } from "../shift.js";
import { SiteActions } from "../site-actions.js";

const manifest = JSON.parse(await readFile(new URL("../agent-manifest.json", import.meta.url), "utf8"));
const agentTools = manifest.actions.agentTools;

/**
 * Load the fixture shift.
 *
 * :return: A promise of the loaded shift.
 */
function loadFixture() {
    return ShiftData.loadShift(MANIFEST, fakeFetch(bundleFiles()).impl);
}

test("the bundle loads every chunk in log order with its findings and turns", async () => {
    const shift = await loadFixture();
    assert.equal(shift.events.length, 8);
    assert.deepEqual(
        shift.events.map((event) => event.simTicks),
        [0, 10000, 60000, 90000, 100000, 200000, 3700000, 3800000],
    );
    assert.equal(shift.findings.length, 2);
    assert.equal(shift.turns.length, 1);
});

test("a chunk whose bytes do not match the manifest is refused", async () => {
    await assert.rejects(
        ShiftData.loadShift(MANIFEST, fakeFetch(bundleFiles({ tamper: true })).impl),
        /does not match its recorded hash/,
    );
});

test("a manifest that cannot be read is reported, not answered", async () => {
    await assert.rejects(ShiftData.loadShift("https://example.test/none.json", fakeFetch(new Map()).impl), /answered 404/);
});

test("the summary counts what the run recorded", async () => {
    const summary = ShiftData.summary(await loadFixture());
    assert.equal(summary.run_id, "run-1");
    assert.equal(summary.seed, 7);
    assert.equal(summary.log_hash, "abc123");
    assert.equal(summary.shift_length, "08:00:00");
    assert.equal(summary.pallets_arrived, 2);
    assert.equal(summary.units_arrived, 60);
    assert.equal(summary.activities_completed, 4);
    assert.deepEqual(summary.stations, ["PUT-1", "RECV-1"]);
    assert.deepEqual(summary.devices, ["site/area/line/motor-1/temperature"]);
    assert.deepEqual(summary.findings_by_severity, { low: 1, high: 1 });
});

test("findings come most severe first and filter by station and severity", async () => {
    const shift = await loadFixture();
    const all = ShiftData.findings(shift);
    assert.equal(all.matched, 2);
    assert.deepEqual(all.findings.map((row) => row.finding_id), ["f-high", "f-low"]);
    const high = all.findings[0];
    assert.equal(high.subject, "PUT-1");
    assert.equal(high.detected_at, "01:03:20");
    assert.equal(high.direction, "slower than the station's declared cycle time");
    assert.deepEqual(high.pallets, ["P-0002"]);
    assert.deepEqual(ShiftData.findings(shift, { station: "RECV-1" }).findings.map((row) => row.finding_id), ["f-low"]);
    assert.equal(ShiftData.findings(shift, { severity: "critical" }).matched, 0);
});

test("cycle times give each station's statistics and slowest pallets", async () => {
    const { stations } = ShiftData.cycleTimes(await loadFixture());
    assert.deepEqual(
        stations.map((row) => [row.station, row.activity, row.pallets, row.median_s, row.max_s]),
        [
            ["PUT-1", "putaway", 2, 270, 400],
            ["RECV-1", "unload", 2, 75, 90],
        ],
    );
    assert.equal(stations[0].p90_s, 374);
    assert.deepEqual(stations[0].slowest[0], { pallet: "P-0002", seconds: 400 });
});

test("a pallet's path names its steps and the findings that cite it", async () => {
    const shift = await loadFixture();
    const path = ShiftData.pallet(shift, "P-0002");
    assert.deepEqual(path.arrival, { at: "00:00:10", sku: "SKU-B", units: 20 });
    assert.deepEqual(path.steps.map((step) => step.activity), ["unload", "putaway"]);
    assert.deepEqual(path.in_findings, ["f-low", "f-high"]);
    const missing = ShiftData.pallet(shift, "P-9999");
    assert.equal(missing.ok, false);
    assert.match(missing.reason, /no pallet P-9999/);
});

test("device readings give the count, last value and range", async () => {
    const { devices } = ShiftData.devices(await loadFixture());
    assert.equal(devices.length, 1);
    assert.equal(devices[0].readings, 2);
    assert.equal(devices[0].last, 44.25);
    assert.equal(devices[0].min, 41.5);
    assert.equal(devices[0].max, 44.25);
});

test("recorded answers are returned as recorded, with the tools they ran", async () => {
    const answers = ShiftData.recordedAnswers(await loadFixture());
    assert.equal(answers.model, "local:test-model");
    assert.equal(answers.turns[0].asked_at, "08:00:00");
    assert.deepEqual(answers.turns[0].tools_run, ["get_findings"]);
});

test("the page's actions are the manifest's agentTools, all reads with closed schemas", () => {
    const definitions = SiteActions.definitions(new ShiftPage(null, MANIFEST, fakeFetch(bundleFiles()).impl));
    assert.deepEqual(definitions.map((entry) => entry.name), agentTools);
    for (const entry of definitions) {
        assert.equal(entry.effect, "read", `${entry.name} changes nothing, so it is a read`);
        assert.equal(entry.inputSchema.additionalProperties, false, `${entry.name} refuses unknown arguments`);
        assert.ok(!/TODO/.test(JSON.stringify(entry.inputSchema) + entry.description), `${entry.name} has a TODO`);
    }
});

test("the page's actions answer from the same reads the page shows", async () => {
    const page = new ShiftPage(null, MANIFEST, fakeFetch(bundleFiles()).impl);
    const byName = Object.fromEntries(SiteActions.definitions(page).map((entry) => [entry.name, entry]));
    const summary = await byName.get_shift_summary.execute({});
    assert.equal(summary.findings_total, 2);
    assert.ok(summary.links.replay.endsWith("/replay/"));
    const found = await byName.get_findings.execute({ station: "PUT-1" });
    assert.equal(found.matched, 1);
    const path = await byName.get_pallet.execute({ pallet_id: "P-9999" });
    assert.equal(path.ok, false);
});

test("the page loads the bundle once for every read", async () => {
    const fetcher = fakeFetch(bundleFiles());
    const page = new ShiftPage(null, MANIFEST, fetcher.impl);
    await Promise.all([page.getSummary(), page.getFindings(), page.getCycleTimes(), page.getDevices()]);
    assert.equal(fetcher.asked.filter((url) => url === MANIFEST).length, 1);
});

test("the bridge shares the same reads with every site, and nothing else", async () => {
    const registered = [];
    const bridge = await import("../bridge/bridge-actions.js");
    bridge.registerActions({ register: (definition) => registered.push(definition) });
    assert.deepEqual(registered.map((entry) => entry.name), agentTools);
    for (const entry of registered) {
        assert.equal(entry.effect, "read");
        assert.equal(entry.availability, "bridge");
        assert.deepEqual(entry.callerOrigins, ["*"]);
        assert.equal(entry.inputSchema.additionalProperties, false);
    }
});

test("the network's front agent lists exactly the website tools the manifest names", async () => {
    const network = JSON.parse(await readFile(new URL("../twinflow_shift_desk.network.json", import.meta.url), "utf8"));
    const front = network.tools.find((tool) => tool.name === manifest.networks[0].front_man);
    const listed = front.tools.filter((name) => name.startsWith("website_")).sort();
    assert.deepEqual(listed, agentTools.map((name) => `website_${name}`).sort());
});

test("the mount has a greeting and no dialog, since no action changes anything", async () => {
    const { AssistantMount } = await import("../site.js");
    assert.ok(AssistantMount.GREETING.length > 0 && !AssistantMount.GREETING.includes("TODO"));
    assert.deepEqual(AssistantMount.DIALOGS, {});
});

test("the page keeps the assistant mount and works without it", async () => {
    const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
    for (const id of ["agent-app", "assistant-status", "findings-rows", "cycle-rows", "shift-status"]) {
        assert.ok(html.includes(`id="${id}"`), `index.html has #${id}`);
    }
    assert.ok(!html.includes("TODO"));
});
