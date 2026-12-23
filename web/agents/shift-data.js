// The recorded shift, read from the replay bundle the hosted replay plays.
//
// The page, its actions, and the action bridge all read the shift through this
// module, so an answer in the chat, a number on the page, and a reply to another
// site come from one set of rules. Nothing here touches the page.
//
// The bundle is the one `twinflow.replay.publish` writes: `manifest.json` names
// gzipped chunks of newline-delimited CloudEvents envelopes and the findings and
// transcript documents, each with its SHA-256. A file whose bytes do not match
// its recorded hash is refused, as the replay page refuses it.

/** Event types the reads use, as the twin and the device agent publish them. */
const CREATED = "twinflow.twin.pallet_created";
const COMPLETED = "twinflow.twin.activity_completed";
const READING = "twinflow.telemetry.sensor_reading";

/** Severity words, most severe first, as finding/v1 names them in lower case. */
export const SEVERITIES = ["critical", "high", "medium", "low", "info"];

/** The most rows any read returns, so a reply stays small enough for a model. */
export const MAX_ROWS = 25;

/**
 * Hex digits of a digest.
 *
 * :param buffer: The digest bytes.
 * :return: Lower-case hex.
 */
function hex(buffer) {
    return Array.from(new Uint8Array(buffer), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/**
 * Fetch one bundle file and check it against the manifest's hash.
 *
 * :param base: The folder that holds manifest.json, ending in a slash.
 * :param entry: The manifest's entry for the file, with path and sha256.
 * :param fetchImpl: The fetch to use.
 * :return: A promise of the file's text, decompressed when its path ends in .gz.
 * :raises Error: When the file cannot be read or its bytes do not match.
 */
async function verified(base, entry, fetchImpl) {
    const response = await fetchImpl(new URL(entry.path, base).href);
    if (!response.ok) {
        throw new Error(`${entry.path} answered ${response.status}`);
    }
    const bytes = await response.arrayBuffer();
    const digest = await crypto.subtle.digest("SHA-256", bytes);
    if (hex(digest) !== entry.sha256) {
        throw new Error(`${entry.path} does not match its recorded hash`);
    }
    if (!/\.gz$/.test(entry.path)) {
        return new TextDecoder().decode(bytes);
    }
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
    return new Response(stream).text();
}

/**
 * One envelope in the shape the reads use.
 *
 * :param envelope: A CloudEvents envelope from a chunk.
 * :return: The type, subject, sim time in ticks, and data.
 */
export function normalize(envelope) {
    return {
        type: envelope.type,
        subject: envelope.subject,
        simTicks: Number(envelope.twinflowsimts),
        data: envelope.data || {},
    };
}

/**
 * Load the recorded shift from its bundle.
 *
 * :param manifestUrl: The address of the bundle's manifest.json.
 * :param fetchImpl: The fetch to use. Tests pass their own.
 * :return: A promise of the shift: run, events in log order, findings, and turns.
 */
export async function loadShift(manifestUrl, fetchImpl = fetch) {
    const response = await fetchImpl(manifestUrl);
    if (!response.ok) {
        throw new Error(`the bundle manifest answered ${response.status}`);
    }
    const manifest = await response.json();
    const base = new URL("./", manifestUrl).href;
    const chunks = await Promise.all(
        manifest.chunks.map((entry) => verified(base, entry, fetchImpl)),
    );
    const events = [];
    for (const text of chunks) {
        for (const line of text.split("\n")) {
            if (line) {
                events.push(normalize(JSON.parse(line)));
            }
        }
    }
    const report = manifest.findings ? JSON.parse(await verified(base, manifest.findings, fetchImpl)) : null;
    const transcript = manifest.transcript
        ? JSON.parse(await verified(base, manifest.transcript, fetchImpl))
        : null;
    return {
        run: manifest.run,
        horizonSeconds: manifest.sim_time_range ? manifest.sim_time_range[1] : null,
        events,
        findings: (report && report.findings) || [],
        turns: (transcript && transcript.turns) || [],
    };
}

/**
 * A sim time as hours, minutes, and seconds from the start of the shift.
 *
 * :param seconds: Sim seconds.
 * :return: The clock text, such as 03:12:40.
 */
export function clock(seconds) {
    const whole = Math.max(0, Math.floor(seconds));
    return [Math.floor(whole / 3600), Math.floor(whole / 60) % 60, whole % 60]
        .map((part) => String(part).padStart(2, "0"))
        .join(":");
}

/**
 * Round a number for a reply, keeping integers as they are.
 *
 * :param value: The number.
 * :param places: Decimal places.
 * :return: The rounded number.
 */
function round(value, places = 2) {
    if (!Number.isFinite(value)) {
        return value;
    }
    const scale = 10 ** places;
    return Math.round(value * scale) / scale;
}

/**
 * The value at a quantile of sorted numbers, by linear interpolation.
 *
 * :param sorted: Numbers in ascending order, at least one.
 * :param q: The quantile, from 0 to 1.
 * :return: The interpolated value.
 */
function quantile(sorted, q) {
    const position = (sorted.length - 1) * q;
    const low = Math.floor(position);
    const high = Math.ceil(position);
    return sorted[low] + (sorted[high] - sorted[low]) * (position - low);
}

/**
 * The tick rate of the run, which every sim time is counted in.
 *
 * :param shift: The loaded shift.
 * :return: Ticks per sim second.
 */
function tickHz(shift) {
    return Number(shift.run.tick_hz) || 1;
}

/**
 * One finding as a reply row.
 *
 * :param record: A finding/v1 record.
 * :return: The fields a visitor or a model reads.
 */
export function findingRow(record) {
    const evidence = record.evidence || {};
    const window = record.evidence_window || {};
    const pallets = evidence.case_ids || [];
    let direction = null;
    if (evidence.direction === "above") {
        direction = "slower than the station's declared cycle time";
    } else if (evidence.direction === "below") {
        direction = "faster than the station's declared cycle time";
    }
    return {
        finding_id: record.finding_id,
        kind: record.kind,
        severity: String((record.severity && record.severity.level) || "").toLowerCase(),
        subject: record.subject ? record.subject.value : null,
        detected_at: record.detected_sim_time == null ? null : clock(record.detected_sim_time),
        rule: evidence.rule_statement || evidence.rule_id || null,
        direction,
        points_in_evidence: window.n_points ?? null,
        pallets: pallets.slice(0, MAX_ROWS),
        pallets_total: pallets.length,
        suggested_next: (record.suggested_next_tool || []).map((step) => `${step.tool}: ${step.reason}`),
    };
}

/**
 * The run's identity and its totals.
 *
 * :param shift: The loaded shift.
 * :return: The summary a visitor sees at the top of the page.
 */
export function summary(shift) {
    const hz = tickHz(shift);
    const stations = new Set();
    const devices = new Set();
    let pallets = 0;
    let units = 0;
    let completed = 0;
    let last = 0;
    for (const event of shift.events) {
        last = Math.max(last, event.simTicks);
        if (event.type === CREATED) {
            pallets += 1;
            units += Number(event.data.qty_units) || 0;
        } else if (event.type === COMPLETED) {
            completed += 1;
            stations.add(event.data.station_id);
        } else if (event.type === READING) {
            devices.add(event.subject);
        }
    }
    const bySeverity = {};
    for (const record of shift.findings) {
        const row = findingRow(record);
        bySeverity[row.severity] = (bySeverity[row.severity] || 0) + 1;
    }
    return {
        run_id: shift.run.run_id,
        seed: shift.run.seed,
        profile: shift.run.profile,
        log_hash: shift.run.log_hash,
        shift_length: clock(shift.horizonSeconds ?? last / hz),
        events: shift.events.length,
        pallets_arrived: pallets,
        units_arrived: units,
        activities_completed: completed,
        stations: [...stations].sort(),
        devices: [...devices].sort(),
        findings_total: shift.findings.length,
        findings_by_severity: bySeverity,
        recorded_answers: shift.turns.length,
    };
}

/**
 * The run's findings, most severe first, optionally for one station or severity.
 *
 * :param shift: The loaded shift.
 * :param filter: Optional station and severity.
 * :return: The rows and how many matched.
 */
export function findings(shift, filter = {}) {
    let rows = shift.findings.map(findingRow);
    if (filter.station) {
        rows = rows.filter((row) => row.subject === filter.station);
    }
    if (filter.severity) {
        rows = rows.filter((row) => row.severity === filter.severity);
    }
    rows.sort((a, b) => {
        const rank = SEVERITIES.indexOf(a.severity) - SEVERITIES.indexOf(b.severity);
        return rank || String(a.detected_at).localeCompare(String(b.detected_at));
    });
    return { matched: rows.length, findings: rows.slice(0, MAX_ROWS) };
}

/**
 * Cycle-time statistics for each station and activity, with the slowest pallets.
 *
 * :param shift: The loaded shift.
 * :param filter: Optional station.
 * :return: One row per station and activity.
 */
export function cycleTimes(shift, filter = {}) {
    const groups = new Map();
    for (const event of shift.events) {
        if (event.type !== COMPLETED) {
            continue;
        }
        const station = event.data.station_id;
        if (filter.station && station !== filter.station) {
            continue;
        }
        const key = `${station}\u0000${event.data.activity}`;
        if (!groups.has(key)) {
            groups.set(key, { station, activity: event.data.activity, samples: [] });
        }
        groups.get(key).samples.push({ pallet: event.data.case_id, seconds: Number(event.data.duration_s) });
    }
    const rows = [];
    for (const group of groups.values()) {
        const values = group.samples.map((sample) => sample.seconds).sort((a, b) => a - b);
        const mean = values.reduce((total, value) => total + value, 0) / values.length;
        const slowest = group.samples
            .slice()
            .sort((a, b) => b.seconds - a.seconds)
            .slice(0, 5)
            .map((sample) => ({ pallet: sample.pallet, seconds: round(sample.seconds, 1) }));
        rows.push({
            station: group.station,
            activity: group.activity,
            pallets: values.length,
            mean_s: round(mean, 1),
            median_s: round(quantile(values, 0.5), 1),
            p90_s: round(quantile(values, 0.9), 1),
            min_s: round(values[0], 1),
            max_s: round(values[values.length - 1], 1),
            slowest,
        });
    }
    rows.sort((a, b) => a.station.localeCompare(b.station) || a.activity.localeCompare(b.activity));
    return { stations: rows };
}

/**
 * One pallet's path through the shift.
 *
 * :param shift: The loaded shift.
 * :param palletId: The pallet id, as findings and cycle times name it.
 * :return: The pallet, or ok false with a reason when the run has no such pallet.
 */
export function pallet(shift, palletId) {
    const hz = tickHz(shift);
    let arrival = null;
    const steps = [];
    for (const event of shift.events) {
        if (event.type === CREATED && event.data.pallet_id === palletId) {
            arrival = {
                at: clock(event.simTicks / hz),
                sku: event.data.sku_id,
                units: event.data.qty_units,
            };
        } else if (event.type === COMPLETED && event.data.case_id === palletId) {
            steps.push({
                activity: event.data.activity,
                station: event.data.station_id,
                finished_at: clock(event.simTicks / hz),
                seconds: round(Number(event.data.duration_s), 1),
            });
        }
    }
    if (!arrival && steps.length === 0) {
        return { ok: false, reason: `This run has no pallet ${palletId}.` };
    }
    const flagged = shift.findings
        .filter((record) => ((record.evidence || {}).case_ids || []).includes(palletId))
        .map((record) => record.finding_id);
    return { pallet: palletId, arrival, steps, in_findings: flagged };
}

/**
 * Each device's readings over the shift: how many, the last, and the range.
 *
 * :param shift: The loaded shift.
 * :return: One row per device topic.
 */
export function devices(shift) {
    const hz = tickHz(shift);
    const rows = new Map();
    for (const event of shift.events) {
        if (event.type !== READING) {
            continue;
        }
        if (!rows.has(event.subject)) {
            rows.set(event.subject, {
                topic: event.subject,
                parameter: event.data.parameter ?? null,
                readings: 0,
                numeric: 0,
                min: null,
                max: null,
                last: null,
                last_at: null,
            });
        }
        const row = rows.get(event.subject);
        const value = event.data.value;
        row.readings += 1;
        row.last = typeof value === "number" ? round(value, 3) : value;
        row.last_at = clock(event.simTicks / hz);
        if (typeof value === "number" && Number.isFinite(value)) {
            row.numeric += 1;
            row.min = row.min === null ? value : Math.min(row.min, value);
            row.max = row.max === null ? value : Math.max(row.max, value);
        }
    }
    return {
        devices: [...rows.values()]
            .map((row) => ({ ...row, min: round(row.min, 3), max: round(row.max, 3) }))
            .sort((a, b) => a.topic.localeCompare(b.topic)),
    };
}

/**
 * The questions a small model answered about this run when it was recorded.
 *
 * :param shift: The loaded shift.
 * :return: Each recorded turn: question, status, answer or abstention, and the tools it ran.
 */
export function recordedAnswers(shift) {
    return {
        model: shift.turns.length ? shift.turns[0].model : null,
        turns: shift.turns.map((turn) => ({
            question: turn.question,
            asked_at: turn.sim_time == null ? null : clock(turn.sim_time),
            status: turn.status,
            answer: turn.text || null,
            abstained_because: turn.abstain_detail || turn.abstain_reason || null,
            tools_run: (turn.tool_calls || []).map((call) => call.tool),
        })),
    };
}
