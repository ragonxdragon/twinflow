// Read the published replay bundle through the shift desk's own reads, before it ships.
//
//   node scripts/demo/check_agents_site.mjs site
//
// The shift desk's Node tests run on a small fixture. This check runs the same reads on
// the bundle `just demo-site` wrote, from the folder about to be uploaded, so a field the
// recorder renamed fails the build instead of the published chat. It prints the summary
// and exits 1 when a read comes back empty or disagrees with the bundle's manifest.
import { readFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";

const site = path.resolve(process.argv[2] || "site");
const ShiftData = await import(pathToFileURL(path.join(site, "agents", "shift-data.js")).href);
const manifestUrl = pathToFileURL(path.join(site, "replay", "bundle", "manifest.json")).href;

/**
 * A fetch over files on disk, for the file URLs the reads ask for.
 *
 * :param url: A file URL under the site folder.
 * :return: A promise of a Response, 404 when the file is missing.
 */
async function fetchFile(url) {
    try {
        return new Response(await readFile(new URL(url)), { status: 200 });
    } catch {
        return new Response("missing", { status: 404 });
    }
}

const manifest = JSON.parse(await readFile(new URL(manifestUrl), "utf8"));
const shift = await ShiftData.loadShift(manifestUrl, fetchFile);
const summary = ShiftData.summary(shift);
const cycles = ShiftData.cycleTimes(shift);
const sensors = ShiftData.devices(shift);
const flagged = ShiftData.findings(shift);
console.log(JSON.stringify({ summary, cycle_stations: cycles.stations.length, devices: sensors.devices.length }, null, 2));

const problems = [];
const expectedEvents = manifest.chunks.reduce((total, chunk) => total + chunk.envelopes, 0);
if (summary.events !== expectedEvents) {
    problems.push(`read ${summary.events} envelopes, and the manifest counts ${expectedEvents}`);
}
if (summary.pallets_arrived === 0) {
    problems.push("no pallet_created event was read");
}
if (cycles.stations.length === 0) {
    problems.push("no activity_completed event gave a cycle time");
}
if (summary.findings_total === 0 || flagged.findings.some((row) => !row.severity || !row.subject)) {
    problems.push("a finding was missing, or read without a severity or a station");
}
for (const row of flagged.findings) {
    for (const pallet of row.pallets) {
        if (ShiftData.pallet(shift, pallet).ok === false) {
            problems.push(`finding ${row.finding_id} names pallet ${pallet}, which no event mentions`);
        }
    }
}
if (problems.length) {
    console.error(problems.join("\n"));
    process.exit(1);
}
console.log("The shift desk reads the published bundle.");
