// The reads this site shares with other agent sites, through its action bridge.
//
// The build names this file in bridge/agent-manifest.json. When another site's assistant
// calls this network, the bridge loads it in a hidden frame on this site's origin, which
// has no page. Each read loads the same public recording the hosted replay plays, so a
// partner learns nothing the replay does not already show.
import * as ShiftData from "../shift-data.js";

/**
 * Shares the shift desk's reads with every site that calls its network.
 */
class BridgeActions {
    /**
     * Every site on the web. Each read returns only what the public replay shows: one
     * simulated shift, recorded at a fixed seed, with no visitor's data in it.
     */
    static EVERY_SITE = ["*"];

    /** The bundle the hosted replay plays, next to this site. */
    static BUNDLE = new URL("../../replay/bundle/manifest.json", import.meta.url).href;

    /** The one load every read shares. */
    static loading = null;

    /** The links the page's own summary read returns. */
    static LINKS = {
        replay: new URL("../../replay/", import.meta.url).href,
        source: "https://github.com/ragonxdragon/twinflow",
        docs: new URL("../../", import.meta.url).href,
    };

    /**
     * Load the recorded shift once.
     *
     * :return: A promise of the loaded shift.
     */
    static shift() {
        if (!BridgeActions.loading) {
            BridgeActions.loading = ShiftData.loadShift(BridgeActions.BUNDLE, (...args) => fetch(...args));
        }
        return BridgeActions.loading;
    }

    /**
     * Register the shared reads. Their names and inputs match the page's own actions,
     * so the network's instructions fit both.
     *
     * :param actions: The runtime registry facade with a register(definition) method.
     */
    static registerActions(actions) {
        for (const definition of BridgeActions.definitions()) {
            actions.register(definition);
        }
    }

    /**
     * The shared read definitions.
     *
     * :return: One definition per shared read.
     */
    static definitions() {
        const id = { type: "string", pattern: "^[A-Za-z0-9._-]{1,64}$" };
        const shared = (name, description, inputSchema, run) => ({
            name,
            description,
            effect: "read",
            availability: "bridge",
            callerOrigins: BridgeActions.EVERY_SITE,
            inputSchema,
            execute: async (args) => run(await BridgeActions.shift(), args || {}),
        });
        const none = { type: "object", properties: {}, additionalProperties: false };
        return [
            shared(
                "get_shift_summary",
                "Read the recorded shift's identity and totals: run id, seed, log hash, shift length, pallets and units, stations, devices, findings at each severity, and the links to the replay and the source. Changes nothing. Call it first, and before naming a station or device.",
                none,
                (shift) => ({ ...ShiftData.summary(shift), links: BridgeActions.LINKS }),
            ),
            shared(
                "get_findings",
                "Read the findings the Lean Six Sigma engine raised on the recorded shift, most severe first, optionally for one station or severity. Changes nothing.",
                {
                    type: "object",
                    additionalProperties: false,
                    properties: {
                        station: { ...id, description: "A station id from website_get_shift_summary." },
                        severity: { type: "string", enum: ShiftData.SEVERITIES, description: "One severity." },
                    },
                },
                (shift, args) => ShiftData.findings(shift, args),
            ),
            shared(
                "get_cycle_times",
                "Read cycle-time statistics for each station and activity on the recorded shift, with the five slowest pallets, optionally for one station. Changes nothing.",
                {
                    type: "object",
                    additionalProperties: false,
                    properties: { station: { ...id, description: "A station id from website_get_shift_summary." } },
                },
                (shift, args) => ShiftData.cycleTimes(shift, args),
            ),
            shared(
                "get_pallet",
                "Read one pallet's path through the recorded shift and the findings that name it. Returns ok false with a reason when the run has no such pallet. Changes nothing.",
                {
                    type: "object",
                    additionalProperties: false,
                    required: ["pallet_id"],
                    properties: { pallet_id: { ...id, description: "The pallet id as a finding names it." } },
                },
                (shift, args) => ShiftData.pallet(shift, args.pallet_id),
            ),
            shared(
                "get_device_readings",
                "Read each simulated device's telemetry over the recorded shift: topic, readings, last value, and range. Changes nothing.",
                none,
                (shift) => ShiftData.devices(shift),
            ),
            shared(
                "get_recorded_answers",
                "Read the questions a small local model answered about this run when it was recorded. These are recorded, not live. Changes nothing.",
                none,
                (shift) => ShiftData.recordedAnswers(shift),
            ),
        ];
    }
}

// The bridge calls the module's registerActions export.
export const registerActions = BridgeActions.registerActions;
