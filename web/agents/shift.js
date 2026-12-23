// The page's own script: loads the recorded shift and shows it without the assistant.
//
// The assistant's actions (site-actions.js) call the same methods the page uses, so the
// chat and the page read one copy of the shift.
import * as ShiftData from "./shift-data.js";

/**
 * The shift desk page: the recorded run, its findings, and its cycle times.
 */
export class ShiftPage {
    /** The page object that site-actions.js and site.js use. */
    static page = null;

    /** Where the hosted replay publishes its bundle, next to this page. */
    static BUNDLE = new URL("../replay/bundle/manifest.json", import.meta.url).href;

    /**
     * :param doc: The document to draw into, or null in a test with no page.
     * :param manifestUrl: The bundle manifest to read.
     * :param fetchImpl: The fetch to use.
     */
    constructor(doc, manifestUrl = ShiftPage.BUNDLE, fetchImpl = (...args) => fetch(...args)) {
        this.doc = doc;
        this.manifestUrl = manifestUrl;
        this.fetchImpl = fetchImpl;
        this.shift = null;
        this.loading = null;
    }

    /**
     * Load the shift once. Later calls share the same load.
     *
     * :return: A promise of the loaded shift.
     */
    load() {
        if (!this.loading) {
            this.loading = ShiftData.loadShift(this.manifestUrl, this.fetchImpl).then((shift) => {
                this.shift = shift;
                return shift;
            });
        }
        return this.loading;
    }

    /** :return: A promise of the run's identity and totals. */
    async getSummary() {
        return ShiftData.summary(await this.load());
    }

    /**
     * :param filter: Optional station and severity.
     * :return: A promise of the findings, most severe first.
     */
    async getFindings(filter = {}) {
        return ShiftData.findings(await this.load(), filter);
    }

    /**
     * :param filter: Optional station.
     * :return: A promise of the cycle-time rows.
     */
    async getCycleTimes(filter = {}) {
        return ShiftData.cycleTimes(await this.load(), filter);
    }

    /**
     * :param palletId: The pallet id.
     * :return: A promise of the pallet's path, or ok false with a reason.
     */
    async getPallet(palletId) {
        return ShiftData.pallet(await this.load(), palletId);
    }

    /** :return: A promise of each device's readings. */
    async getDevices() {
        return ShiftData.devices(await this.load());
    }

    /** :return: A promise of the recorded model answers. */
    async getRecordedAnswers() {
        return ShiftData.recordedAnswers(await this.load());
    }

    /**
     * Fill one element's text, when the page has it.
     *
     * :param id: The element id.
     * :param text: The text.
     */
    setText(id, text) {
        const element = this.doc && this.doc.getElementById(id);
        if (element) {
            element.textContent = String(text);
        }
    }

    /**
     * Replace a table body's rows.
     *
     * :param id: The tbody id.
     * :param rows: Lists of cell text.
     */
    setRows(id, rows) {
        const body = this.doc && this.doc.getElementById(id);
        if (!body) {
            return;
        }
        body.replaceChildren(
            ...rows.map((cells) => {
                const row = this.doc.createElement("tr");
                for (const cell of cells) {
                    const td = this.doc.createElement("td");
                    td.textContent = cell == null ? "" : String(cell);
                    row.append(td);
                }
                return row;
            }),
        );
    }

    /**
     * Draw the shift on the page. A failure leaves a message and the rest of the page.
     *
     * :return: A promise that settles once the page shows the shift or the failure.
     */
    async render() {
        try {
            const summary = await this.getSummary();
            this.setText("run-id", summary.run_id);
            this.setText("run-seed", summary.seed);
            this.setText("run-hash", summary.log_hash || "not recorded");
            this.setText("run-length", summary.shift_length);
            this.setText("run-pallets", summary.pallets_arrived);
            this.setText("run-units", summary.units_arrived);
            this.setText("run-findings", summary.findings_total);
            const found = await this.getFindings();
            this.setRows(
                "findings-rows",
                found.findings.map((row) => [
                    row.severity,
                    row.subject,
                    row.detected_at,
                    [row.rule, row.direction].filter(Boolean).join(", "),
                    row.pallets_total,
                ]),
            );
            const times = await this.getCycleTimes();
            this.setRows(
                "cycle-rows",
                times.stations.map((row) => [
                    row.station,
                    row.activity,
                    row.pallets,
                    row.median_s,
                    row.p90_s,
                    row.max_s,
                ]),
            );
            this.setText("shift-status", "Loaded from the recorded run the replay plays.");
        } catch (error) {
            this.setText("shift-status", `The recorded run could not be read: ${error.message}`);
        }
    }
}

ShiftPage.page = new ShiftPage(typeof document === "undefined" ? null : document);
if (typeof document !== "undefined") {
    ShiftPage.page.render();
}
