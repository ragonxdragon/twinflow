// Registers the shift desk's reads with the agent runtime.
//
// agent-manifest.json loads this module through "actions.module". Only the names in
// "actions.agentTools" become model tools, called website_<name>. Every action here
// reads the recorded run and changes nothing, so none needs a confirmation dialog.
import { ShiftPage } from "./shift.js";
import { SEVERITIES } from "./shift-data.js";

/** Links the assistant gives a visitor, the same ones the page shows. */
export const LINKS = {
    replay: new URL("../replay/", import.meta.url).href,
    source: "https://github.com/ragonxdragon/twinflow",
    docs: new URL("../", import.meta.url).href,
};

/** A station or pallet id as the run writes it: letters, digits, dot, dash, underscore. */
const ID_PATTERN = "^[A-Za-z0-9._-]{1,64}$";

/**
 * The shift desk's actions, each a read of the recorded run.
 */
export class SiteActions {
    /**
     * Register every action with the runtime.
     *
     * :param actions: The runtime registry facade with a register(definition) method.
     */
    static registerActions(actions) {
        for (const definition of SiteActions.definitions(ShiftPage.page)) {
            actions.register(definition);
        }
    }

    /**
     * The action definitions, over one page object.
     *
     * :param page: The ShiftPage whose methods the actions call.
     * :return: The definitions, in the order the manifest lists them.
     */
    static definitions(page) {
        return [
            {
                name: "get_shift_summary",
                description:
                    "Read the recorded shift's identity and totals: run id, seed, log hash, shift length, pallets and units that arrived, the stations and devices, the number of findings at each severity, and the links to the replay and the source. Call it first in a conversation, and before naming a station or device.",
                effect: "read",
                inputSchema: { type: "object", properties: {}, additionalProperties: false },
                execute: async () => ({ ...(await page.getSummary()), links: LINKS }),
            },
            {
                name: "get_findings",
                description:
                    "Read the findings the Lean Six Sigma engine raised on the recorded shift, most severe first: kind, severity, station, when it was detected, the control-chart rule, the direction, and the pallets in its evidence. Optionally for one station or one severity. Station ids come from website_get_shift_summary.",
                effect: "read",
                inputSchema: {
                    type: "object",
                    additionalProperties: false,
                    properties: {
                        station: {
                            type: "string",
                            pattern: ID_PATTERN,
                            description: "A station id from website_get_shift_summary. Leave it out for every station.",
                        },
                        severity: {
                            type: "string",
                            enum: SEVERITIES,
                            description: "One severity. Leave it out for every severity.",
                        },
                    },
                },
                execute: (args) => page.getFindings(args || {}),
            },
            {
                name: "get_cycle_times",
                description:
                    "Read cycle-time statistics measured on the recorded shift for each station and activity: pallets, mean, median, 90th percentile, minimum and maximum in seconds, and the five slowest pallets. Optionally for one station from website_get_shift_summary.",
                effect: "read",
                inputSchema: {
                    type: "object",
                    additionalProperties: false,
                    properties: {
                        station: {
                            type: "string",
                            pattern: ID_PATTERN,
                            description: "A station id from website_get_shift_summary. Leave it out for every station.",
                        },
                    },
                },
                execute: (args) => page.getCycleTimes(args || {}),
            },
            {
                name: "get_pallet",
                description:
                    "Read one pallet's path through the recorded shift: when it arrived, its SKU and units, each activity with its station, finish time and seconds, and the findings whose evidence names it. Use a pallet id from website_get_findings or website_get_cycle_times. Returns ok false with a reason when the run has no such pallet.",
                effect: "read",
                inputSchema: {
                    type: "object",
                    additionalProperties: false,
                    required: ["pallet_id"],
                    properties: {
                        pallet_id: {
                            type: "string",
                            pattern: ID_PATTERN,
                            description: "The pallet id exactly as a finding or a cycle-time row names it.",
                        },
                    },
                },
                execute: (args) => page.getPallet(args.pallet_id),
            },
            {
                name: "get_device_readings",
                description:
                    "Read each simulated device's telemetry over the recorded shift: its unified namespace topic, parameter, number of readings, last value and time, and the minimum and maximum of its numeric readings.",
                effect: "read",
                inputSchema: { type: "object", properties: {}, additionalProperties: false },
                execute: () => page.getDevices(),
            },
            {
                name: "get_recorded_answers",
                description:
                    "Read the questions a small local model answered about this run when it was recorded, with each answer or the reason it abstained and the tools it ran. These are recorded, not live: say so when you quote one.",
                effect: "read",
                inputSchema: { type: "object", properties: {}, additionalProperties: false },
                execute: () => page.getRecordedAnswers(),
            },
        ];
    }
}

// The runtime calls the module's registerActions export.
export const registerActions = SiteActions.registerActions;
