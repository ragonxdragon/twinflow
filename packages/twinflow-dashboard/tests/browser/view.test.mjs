/*
  The view logic of the shipped page, run out of the shipped file.

      node --test view.test.mjs

  The script block is extracted and evaluated in node:vm with no document, which
  works because nothing in it touches the DOM at parse time. What is under test
  is therefore the source the server sends.
*/

import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

import { BUNDLE, EVENTS, REPORT, TRANSCRIPT } from "./recorded-run.mjs";

const PAGE = new URL("../../src/twinflow/dashboard/assets/index.html", import.meta.url);
const markup = await readFile(fileURLToPath(PAGE), "utf8");
const [, source] = markup.match(/<script>([\s\S]*?)<\/script>/);

function load() {
  const context = vm.createContext({
    Blob,
    DecompressionStream,
    Response,
    TextDecoder,
    Uint8Array,
    crypto,
  });
  vm.runInContext(source, context);
  return context.TF;
}

/* Values built inside the vm carry that realm's prototypes. */
const plain = (value) => JSON.parse(JSON.stringify(value));
const seconds = (value) => value * 1_000_000;

function host(files) {
  return async (path) =>
    path in files ? new Response(files[path]) : new Response("", { status: 404 });
}

test("the fold reports the line as it stood at the playhead", () => {
  const TF = load();
  const events = EVENTS.map(TF.normalize);

  const during = TF.foldTo(events, seconds(45), null);
  assert.equal(during.stations["inbound-line-01"].state, "IDLE_NO_WORK");
  assert.equal(during.stations["putaway-01"].state, "RUNNING");
  assert.equal(during.units, 20);
  assert.deepEqual(plain(TF.cycleRows(during)), [{ id: "plt-0000", units: 20, unload: 30 }]);

  const after = TF.foldTo(events, seconds(700), null);
  assert.equal(after.stations["putaway-01"].pallets, 2);
  assert.equal(after.stations["putaway-01"].units, 40);
  assert.equal(after.units, 0);
});

test("seeking back equals never having gone forward", () => {
  const TF = load();
  const events = EVENTS.map(TF.normalize);

  const there = TF.foldTo(events, seconds(700), null);
  const back = TF.foldTo(events, seconds(45), there);

  assert.deepEqual(plain(back), plain(TF.foldTo(events, seconds(45), null)));
});

test("an API event and a bundle envelope normalize to one shape", () => {
  const TF = load();
  const { twinflowsimts, ...rest } = EVENTS[0];

  assert.deepEqual(
    plain(TF.normalize({ ...rest, sim_ts: Number(twinflowsimts) })),
    plain(TF.normalize(EVENTS[0])),
  );
});

test("a recorded bundle loads every event its chunks carry", async () => {
  const TF = load();

  const loaded = await TF.loadFromBundle(JSON.parse(BUNDLE["config.json"]), host(BUNDLE));

  assert.equal(loaded.manifest.run_id, "fixture-run");
  assert.deepEqual(plain(loaded.events), plain(EVENTS.map(TF.normalize)));
});

test("a chunk that does not match its recorded hash is refused", async () => {
  const TF = load();
  const edited = { ...BUNDLE, "replay/frames/0000.ndjson.gz": Buffer.from("edited") };

  await assert.rejects(
    TF.loadFromBundle(JSON.parse(BUNDLE["config.json"]), host(edited)),
    /does not match its recorded hash/,
  );
});

test("the API source follows the cursor to the last page", async () => {
  const TF = load();
  const root = "http://api.test/api/v1/runs/r1";
  const [first, second] = EVENTS.map((event) => ({ ...event, sim_ts: Number(event.twinflowsimts) }));
  const files = {
    [root]: JSON.stringify({ run_id: "r1" }),
    [`${root}/events`]: JSON.stringify({ events: [first], next_cursor: "a+b" }),
    [`${root}/events?cursor=a%2Bb`]: JSON.stringify({ events: [second], next_cursor: null }),
  };

  const loaded = await TF.loadFromApi(
    { api_base_url: "http://api.test", run_id: "r1" },
    host(files),
  );

  assert.equal(loaded.events.length, 2);
});

test("a finding joins the stream when the playhead reaches it, most severe first", () => {
  const TF = load();
  const rows = REPORT.findings.map((record) => TF.normalizeFinding(record, 1_000_000));
  const ids = (at) => plain(TF.findingsAt(rows, seconds(at))).map((row) => row.finding_id);

  assert.deepEqual(ids(99), []);
  assert.deepEqual(ids(100), ["aa01"]);
  assert.deepEqual(ids(700), ["aa02", "aa01"]);
  assert.equal(
    rows[1].statement,
    "one point beyond 3 sigma, slower than declared, plt-0000 to plt-0001",
  );
});

test("a bundle's findings load, and edited ones are refused", async () => {
  const TF = load();
  const config = JSON.parse(BUNDLE["config.json"]);

  const loaded = await TF.loadFromBundle(config, host(BUNDLE));
  assert.deepEqual(plain(loaded.report), REPORT);

  const edited = { ...BUNDLE, "replay/findings.json": Buffer.from('{"findings":[]}') };
  await assert.rejects(TF.loadFromBundle(config, host(edited)), /does not match its recorded hash/);
});

test("a bundle's recorded answers load, and edited ones are refused", async () => {
  const TF = load();
  const config = JSON.parse(BUNDLE["config.json"]);

  const loaded = await TF.loadFromBundle(config, host(BUNDLE));
  assert.deepEqual(plain(loaded.transcript), TRANSCRIPT);

  const edited = { ...BUNDLE, "replay/transcript.json": Buffer.from('{"turns":[]}') };
  await assert.rejects(TF.loadFromBundle(config, host(edited)), /does not match its recorded hash/);
});

test("an answer says what it looked up, and a refusal says why", () => {
  const TF = load();
  const [answered, declined] = TRANSCRIPT.turns.map((turn) => plain(TF.answerLines(turn)));

  assert.deepEqual(answered, [
    ["Answered.", "There are 2 findings."],
    ["Looked up with:", "get_findings"],
    ["Numbers checked:", "each one was matched to what the lookup returned."],
  ]);
  assert.deepEqual(declined, [
    ["Declined to answer.", "Why: the question needs get_bottleneck."],
    ["Missing:", "get_bottleneck: the bottleneck analysis producer"],
  ]);

  const worded = plain(TF.answerLines({ ...TRANSCRIPT.turns[0], numbers: [] }));
  assert.equal(worded.length, 2);
});

test("a run nobody checked is told apart from a run with no findings", async () => {
  const TF = load();
  const root = "http://api.test/api/v1";
  const files = {
    [`${root}/runs/r1`]: JSON.stringify({ run_id: "r1" }),
    [`${root}/runs/r1/events`]: JSON.stringify({ events: [], next_cursor: null }),
  };
  const config = { api_base_url: "http://api.test", run_id: "r1" };
  const clean = JSON.stringify({ context: "Read on.", findings: [] });

  const unchecked = await TF.loadFromApi(config, host(files));
  const checked = await TF.loadFromApi(
    config,
    host({ ...files, [`${root}/findings?run=r1`]: clean }),
  );

  assert.match(TF.findingsNote(unchecked.report, 0), /^Nothing checked this run/);
  assert.equal(TF.findingsNote(checked.report, 0), "0 of 0 findings so far. Read on.");
});

test("the axis tops out at or above the slowest pallet in at most five intervals", () => {
  const TF = load();
  for (const slowest of [0, 9, 41, 193.6, 200, 1234]) {
    const axis = TF.axisFor(slowest);
    assert.ok(axis.max >= slowest, `${axis.max} covers ${slowest}`);
    assert.ok(axis.max / axis.step <= 5, `${axis.max} by ${axis.step}`);
  }
});
