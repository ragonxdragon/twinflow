// A small recorded shift in the replay bundle's shape, served by a fake fetch.
//
// The real bundle is the one `just demo-site` writes. This one carries the event
// types and fields the reads use, at sizes small enough to check by hand.
import { createHash } from "node:crypto";
import { gzipSync } from "node:zlib";

export const BASE = "https://example.test/twinflow/replay/bundle/";
export const MANIFEST = `${BASE}manifest.json`;
const HZ = 1000;

/**
 * One envelope.
 *
 * :param seq: Its sequence number.
 * :param seconds: Its sim time in seconds.
 * :param type: Its event type.
 * :param subject: Its subject.
 * :param data: Its data.
 * :return: The envelope.
 */
function envelope(seq, seconds, type, subject, data) {
    return {
        specversion: "1.0",
        id: `run-1-${seq}`,
        type,
        subject,
        twinflowsimts: String(seconds * HZ),
        twinflowseq: String(seq),
        twinflowproducerid: "twin",
        data,
    };
}

/** The shift's envelopes, in log order. */
export const EVENTS = [
    envelope(1, 0, "twinflow.twin.pallet_created", "P-0001", { pallet_id: "P-0001", qty_units: 40, sku_id: "SKU-A" }),
    envelope(2, 10, "twinflow.twin.pallet_created", "P-0002", { pallet_id: "P-0002", qty_units: 20, sku_id: "SKU-B" }),
    envelope(3, 60, "twinflow.twin.activity_completed", "P-0001", { case_id: "P-0001", station_id: "RECV-1", activity: "unload", duration_s: 60, attrs: { qty_units: 40 } }),
    envelope(4, 90, "twinflow.telemetry.sensor_reading", "site/area/line/motor-1/temperature", { parameter: "temperature", value: 41.5 }),
    envelope(5, 100, "twinflow.twin.activity_completed", "P-0002", { case_id: "P-0002", station_id: "RECV-1", activity: "unload", duration_s: 90, attrs: { qty_units: 20 } }),
    envelope(6, 200, "twinflow.twin.activity_completed", "P-0001", { case_id: "P-0001", station_id: "PUT-1", activity: "putaway", duration_s: 140, attrs: { qty_units: 40 } }),
    envelope(7, 3700, "twinflow.telemetry.sensor_reading", "site/area/line/motor-1/temperature", { parameter: "temperature", value: 44.25 }),
    envelope(8, 3800, "twinflow.twin.activity_completed", "P-0002", { case_id: "P-0002", station_id: "PUT-1", activity: "putaway", duration_s: 400, attrs: { qty_units: 20 } }),
];

/** The run's findings, as `judge` writes them. */
export const FINDINGS = {
    findings: [
        {
            finding_id: "f-low",
            kind: "SPC_RULE_VIOLATION",
            subject: { type: "station_id", value: "RECV-1" },
            detected_sim_time: 100,
            evidence_window: { n_points: 2 },
            severity: { level: "LOW" },
            evidence: { rule_statement: "two of three points beyond two sigma", direction: "below", case_ids: ["P-0002"] },
            suggested_next_tool: [],
        },
        {
            finding_id: "f-high",
            kind: "SPC_RULE_VIOLATION",
            subject: { type: "station_id", value: "PUT-1" },
            detected_sim_time: 3800,
            evidence_window: { n_points: 2 },
            severity: { level: "HIGH" },
            evidence: { rule_statement: "one point beyond three sigma", direction: "above", case_ids: ["P-0002"] },
            suggested_next_tool: [{ tool: "get_variants", reason: "see which paths the cases took" }],
        },
    ],
};

/** The recorded answers, as `transcript` writes them. */
export const TRANSCRIPT = {
    turns: [
        {
            id: "q1",
            question: "Why was the putaway station flagged?",
            sim_time: 28800,
            status: "answered",
            text: "One putaway ran past three sigma.",
            abstain_reason: null,
            abstain_detail: null,
            tool_calls: [{ tool: "get_findings" }],
            model: "local:test-model",
        },
    ],
};

/**
 * The bundle's files by URL, with a manifest that hashes them.
 *
 * :param tamper: When true, the chunk's bytes no longer match the manifest.
 * :return: A map of URL to bytes.
 */
export function bundleFiles({ tamper = false } = {}) {
    const files = new Map();
    const sha = (bytes) => createHash("sha256").update(bytes).digest("hex");
    const add = (path, bytes) => {
        files.set(`${BASE}${path}`, bytes);
        return { path, bytes: bytes.length, sha256: sha(bytes) };
    };
    const first = EVENTS.filter((event) => Number(event.twinflowsimts) < 3600 * HZ);
    const second = EVENTS.filter((event) => Number(event.twinflowsimts) >= 3600 * HZ);
    const lines = (events) => Buffer.from(events.map((event) => JSON.stringify(event)).join("\n") + "\n");
    const chunks = [add("chunks/0000.ndjson.gz", gzipSync(lines(first))), add("chunks/0001.ndjson.gz", gzipSync(lines(second)))];
    if (tamper) {
        files.set(`${BASE}chunks/0000.ndjson.gz`, gzipSync(lines(first.slice(1))));
    }
    const manifest = {
        run: { run_id: "run-1", seed: 7, profile: "profiles/demo.yaml", log_hash: "abc123", tick_hz: HZ },
        sim_time_range: [0, 28800],
        chunks,
        findings: add("findings.json", Buffer.from(JSON.stringify(FINDINGS))),
        transcript: add("transcript.json", Buffer.from(JSON.stringify(TRANSCRIPT))),
    };
    files.set(MANIFEST, Buffer.from(JSON.stringify(manifest)));
    return files;
}

/**
 * A fetch over the bundle's files, which answers 404 for anything else.
 *
 * :param files: The map from bundleFiles.
 * :return: The fetch, and the list of URLs it was asked for.
 */
export function fakeFetch(files) {
    const asked = [];
    const impl = async (url) => {
        asked.push(String(url));
        const bytes = files.get(String(url));
        return bytes ? new Response(bytes, { status: 200 }) : new Response("missing", { status: 404 });
    };
    return { impl, asked };
}
