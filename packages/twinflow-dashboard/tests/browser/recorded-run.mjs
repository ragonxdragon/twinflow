/*
  A two-pallet recording in the bundle shape the page reads from a static host,
  shared by the view tests and the axe gate. The envelopes carry the type names
  and payload fields `twinflow.twin` and `twinflow.sensors` publish.
*/

import { createHash } from "node:crypto";
import { gzipSync } from "node:zlib";

const TICK_HZ = 1_000_000;
const RECEIVING = "inbound-line-01";
const PUTAWAY = "putaway-01";

function envelope(seconds, type, subject, data) {
  return { type: `twinflow.${type}`, subject, twinflowsimts: String(seconds * TICK_HZ), data };
}

function pallet(index, start, unload, putaway) {
  const id = `plt-000${index}`;
  const unloaded = start + unload;
  const work = (activity, station) => ({
    case_id: id,
    activity,
    station_id: station,
    attrs: { qty_units: 20 },
  });
  return [
    envelope(start, "twin.pallet_created", id, { pallet_id: id, sku_id: "sku-a", qty_units: 20 }),
    envelope(start, "twin.wip_sampled", PUTAWAY, { station_id: PUTAWAY, units: 20 }),
    envelope(start, "twin.resource_state", RECEIVING, { resource_id: RECEIVING, state: "RUNNING" }),
    envelope(start, "twin.activity_started", id, work("unload", RECEIVING)),
    envelope(unloaded, "twin.activity_completed", id, {
      ...work("unload", RECEIVING),
      duration_s: unload,
    }),
    envelope(unloaded, "twin.resource_state", RECEIVING, {
      resource_id: RECEIVING,
      state: "IDLE_NO_WORK",
    }),
    envelope(unloaded, "twin.resource_state", PUTAWAY, { resource_id: PUTAWAY, state: "RUNNING" }),
    envelope(unloaded, "twin.activity_started", id, work("putaway", PUTAWAY)),
    envelope(unloaded + putaway, "twin.activity_completed", id, {
      ...work("putaway", PUTAWAY),
      duration_s: putaway,
    }),
    envelope(unloaded + putaway, "twin.wip_sampled", PUTAWAY, { station_id: PUTAWAY, units: 0 }),
  ];
}

const READING = "twinflow/dc-01/receiving/inbound-line-01/portal-03/read_rate";

export const EVENTS = [
  ...pallet(0, 0, 30, 70),
  envelope(300, "telemetry.sensor_reading", READING, { parameter: "read_rate", value: 0.9875 }),
  ...pallet(1, 600, 25, 65),
];

const chunk = gzipSync(EVENTS.map((event) => JSON.stringify(event)).join("\n"));

function finding(id, level, at, station, cases) {
  return {
    finding_id: id,
    kind: "SPC_RULE_VIOLATION",
    subject: { type: "station_id", value: station },
    detected_sim_time: at,
    severity: { level },
    evidence: { rule_statement: "one point beyond 3 sigma", direction: "above", case_ids: cases },
  };
}

export const REPORT = {
  context: "How to read these.",
  findings: [
    finding("aa01", "LOW", 100, PUTAWAY, ["plt-0000"]),
    finding("aa02", "HIGH", 625, RECEIVING, ["plt-0000", "plt-0001"]),
  ],
};

export const TRANSCRIPT = {
  context: "These are recorded answers. No model runs here.",
  turns: [
    {
      id: "count",
      question: "How many findings are there?",
      status: "answered",
      text: "There are 2 findings.",
      abstain_detail: null,
      data_needed: [],
      numbers: [{ text: "2" }],
      tool_calls: [{ tool: "get_findings" }, { tool: "get_findings" }],
    },
    {
      id: "bottleneck",
      question: "What is the bottleneck?",
      status: "abstained",
      text: null,
      abstain_detail: "the question needs get_bottleneck",
      data_needed: ["get_bottleneck: the bottleneck analysis producer"],
      numbers: [],
      tool_calls: [],
    },
  ],
};

const findings = Buffer.from(JSON.stringify(REPORT));
const transcript = Buffer.from(JSON.stringify(TRANSCRIPT));

export const BUNDLE = {
  "config.json": JSON.stringify({
    bundle: "replay/manifest.json",
    tick_hz: TICK_HZ,
    theme_mode: "light",
    contrast: "normal",
    motion: "system",
    provenance_badge: "SYNTHETIC",
    speed_presets: [0, 1, 60],
    default_speed: 60,
  }),
  "replay/manifest.json": JSON.stringify({
    schema: "replay.manifest.v1",
    run: { run_id: "fixture-run", seed: 7, profile: "fixture", log_hash: "00ff" },
    chunks: [
      {
        path: "frames/0000.ndjson.gz",
        sha256: createHash("sha256").update(chunk).digest("hex"),
      },
    ],
    findings: {
      path: "findings.json",
      sha256: createHash("sha256").update(findings).digest("hex"),
    },
    transcript: {
      path: "transcript.json",
      sha256: createHash("sha256").update(transcript).digest("hex"),
    },
  }),
  "replay/findings.json": findings,
  "replay/transcript.json": transcript,
  "replay/frames/0000.ndjson.gz": chunk,
};
