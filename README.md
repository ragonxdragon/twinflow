# twinflow

A digital twin of a warehouse operation. A discrete-event model of receiving and putaway runs coupled to a simulated IoT device fleet over MQTT, a Lean Six Sigma engine judges both the live telemetry and the model's own predictions, and an AI agent answers what-if questions with a statistical verdict instead of a paragraph.

[![CI](https://img.shields.io/github/actions/workflow/status/ragonxdragon/twinflow/ci.yml?branch=main&label=CI)](https://github.com/ragonxdragon/twinflow/actions)
[![License](https://img.shields.io/badge/license-Apache--2.0%20or%20commercial-blue)](LICENSING.md)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue)](https://github.com/ragonxdragon/twinflow)
[![Docs](https://img.shields.io/badge/docs-live-blue)](https://ragonxdragon.github.io/twinflow/)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/ragonxdragon/twinflow/badge)](https://scorecard.dev/viewer/?uri=github.com/ragonxdragon/twinflow)

## For the Drawerrr data leakage jury

The entry is one package, [`packages/twinflow-privacy`](packages/twinflow-privacy/README.md). It needs Python 3.12 and nothing else, so you can skip the rest of this repository.

- **Run your benchmark on it:** [the two adapters and the commands](packages/twinflow-privacy/README.md#run-the-drawerrr-benchmark). On the public cases it scores <!--METRIC:drawerrr_public_text_score@v0.4.0-->1.0<!--/METRIC--> out of 1 for text and <!--METRIC:drawerrr_public_action_score@v0.4.0-->1.0<!--/METRIC--> for actions.
- **What it covers and what it does not:** [the list of data types](packages/twinflow-privacy/README.md#what-it-detects) and [the known gaps](packages/twinflow-privacy/README.md#what-it-does-not-cover).
- **How it works inside a real agent:** [the design, the threat model, and a second bench](docs/design/data-boundary.md) that counts leaks with the boundary on and off.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dashboard-dark.png">
  <img src="docs/assets/dashboard-light.png" alt="The twinflow dashboard part way through a recorded shift: receiving idle, putaway running, a run chart of cycle time per pallet with three slow putaways, the latest device readings, and the log hash of the run.">
</picture>

One simulated eight-hour shift, played back from its event log. [Play it in your browser](https://ragonxdragon.github.io/twinflow/replay/) with nothing to install, or run `just dashboard` from a clone. Press Play, and compare the log hash in the corner with the one `just demo` prints: the same seed and the same configuration always produce the same log. The hosted page also plays back four recorded answers from a small language model, labeled as recorded. Every other value on the page comes from the recorded run. The [shift desk](web/agents/README.md) answers questions about the same shift through an agent network that runs in your browser, and other agentic websites can call it.

## What runs today

| Works now                                                                                                                                                                                                                                                                                                                                       | Not built yet                                                                                                  |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| One receiving and putaway line on SimPy, byte-identical across runs at one seed                                                                                                                                                                                                                                                                 | Findings on anything but cycle time, or on a run where something goes wrong (P2)                               |
| An RFID portal and a motor temperature sensor, a Sparkplug B session, and an ISA-95 unified namespace                                                                                                                                                                                                                                           | A release with the fleet health tool, the bottleneck tool, and the alarm manager. All three are on `main` (P3) |
| An append-only event log, a REST API over it, and the dashboard above, which lists the control-chart findings on the run's cycle times                                                                                                                                                                                                          | Metric queries in the hosted replay (E1, at v0.4.0)                                                            |
| Control charts, capability, Gage R and R, and hypothesis tests, checked against NIST values or, for gage studies, a simulation with known answers                                                                                                                                                                                               | Checks of the gage study, the Pareto chart, and one hypothesis test against their published examples (P2)      |
| An agent that takes a question, runs typed tools, a what-if run among them, and answers or says why it cannot, with a checker that rejects a number with no logged result. Its tests use a scripted model, [Agent accuracy](#agent-accuracy) gives a local model's score on the eval suite, and the hosted replay carries four recorded answers | Process mining (P3c) and planning (P3d)                                                                        |
| A Docker Compose file that splits OT from IT, with mutual TLS at the broker. CI starts the stack and reads back the frames the historian recorded                                                                                                                                                                                               | Everything else [ROADMAP.md](ROADMAP.md) places in a later phase                                               |

twinflow is designed in full and built from the bottom up. [ROADMAP.md](ROADMAP.md) places every milestone in a phase and records every change of order, and [ARCHITECTURE.md](ARCHITECTURE.md) holds the decisions and their rationale.

Three places show how the work is done:

- **Determinism as a contract.** [Doctrine D-01](docs/design/DOCTRINE.md) caught a defect that would have broken the determinism claim on the first event of every log. `just determinism` runs the scenario twice and compares the logs byte for byte.
- **Gates that can fail.** [docs/gates.md](docs/gates.md) lists every validation gate, what falsifies it, and whether it is built. A phase does not close while one of its gates is only promised.
- **No unmeasured number.** A result this project has not measured reads `TBD`, and a release that still owes one does not ship.

<!--
METRIC MARKER CONVENTION

Every quantitative result in this file sits inside a pair of HTML comment markers:
an opening marker naming the metric, the value, then a closing marker. TBD means
the number has not been measured.

The four rates of the agent eval suite, the two leak bench counts, the two
Drawerrr scores, and the two load figures are measured. No marker in this file reads TBD.

  1. A marker value is only ever replaced by a number from a recorded run, with
     the seed and the commit that produced it.
  2. No estimate, no round figure, no plausible guess goes in a marker.
  3. scripts/checks/metric-marker-gate.sh reports unfilled markers on every lint
     run and fails on any that is malformed. Its --release mode fails the build
     on any marker still holding TBD, and the release workflow calls it in that
     mode.
  4. A number stated outside a marker is a configuration value, a gate budget, or
     a published reference value, never a result claimed for this system.
-->

## Architecture

```mermaid
flowchart LR
  subgraph OT["OT segment (Purdue L0 to L2)"]
    TWIN["Process twin<br/>discrete-event simulation"]
    FLEET["Simulated device fleet<br/>sensors, RFID portals, camera"]
    GW["Edge gateway<br/>store-and-forward<br/>local inference"]
    BROKER["MQTT broker<br/>Unified Namespace<br/>ISA-95 topics, Sparkplug B"]
  end

  subgraph BRIDGE["Bridge (the only crossing point)"]
    UNSB["UNS broker bridge"]
  end

  subgraph IT["IT segment (Purdue L3 to L4)"]
    HIST["Historian<br/>time-series system of record"]
    LSS["Lean Six Sigma engine<br/>SPC, capability, MSA,<br/>hypothesis tests, process mining"]
    AGENT["AI agent<br/>execution-grounded tools"]
    DASH["Dashboard<br/>line state, fleet, findings, chat"]
  end

  TWIN -->|"physical state"| FLEET
  FLEET -->|"publish"| GW
  GW -->|"publish"| BROKER
  BROKER --> UNSB
  UNSB --> HIST
  HIST --> LSS
  TWIN -->|"predicted flow"| LSS
  LSS -->|"findings stream"| DASH
  LSS -->|"findings and verdicts"| AGENT
  HIST -->|"live state"| DASH
  AGENT -->|"run_whatif"| TWIN
  HIST -->|"recalibration"| TWIN
  AGENT -->|"accepted change, audited, via bridge"| UNSB
  UNSB -->|"config write-back"| TWIN
```

The broker bridge is the only crossing point between the two segments, and section 7 of ARCHITECTURE.md specifies the compose topology that puts the Purdue Model in the deployment rather than only in a diagram. A static gate, `scripts/checks/compose-segmentation-gate.py`, asserts that no device service is attached to the IT network. No test yet checks reachability on a running stack. The full layer map, with an ISA-95 level, a Purdue level, and a real-world counterpart for every component, is section 4 of [ARCHITECTURE.md](ARCHITECTURE.md).

## What it does

Each row is its own installable package, so taking one brick does not drag in the rest. The last column is the phase a part arrives in: P0 and P1 are built, P2 is tagged at v0.3.0 with one work package open, P3 is in progress, and later phases are specified.

| Part                  | What it does                                                                                                                                                                     | Package              | Lands in               |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------- | ---------------------- |
| Process twin          | Discrete-event model of receiving and putaway on SimPy, with takt, cycle time, WIP, utilization, OEE, and the bottleneck, all from `facility.yaml`                               | `twinflow-twin`      | P1, flow metrics at P2 |
| Simulated IoT fleet   | Edge devices publishing Sparkplug B into an ISA-95 unified namespace, from a YAML sensor catalog with declared failure modes                                                     | `twinflow-sensors`   | P1, breadth at P3      |
| Fleet health          | Device registry, severity-occurrence-detection scoring, and trend detection on motor temperature, vibration, and current                                                         | `twinflow-fleet`     | P3                     |
| Lean Six Sigma engine | SPC charts with typed Western Electric and Nelson violations, process capability, Gage R and R, and hypothesis tests with an assumption checker                                  | `twinflow-lss`       | P2                     |
| Process mining        | Discovery, conformance, variant analysis, and rework-loop detection, scored against the twin as the known reference model                                                        | `twinflow-procmine`  | P3c                    |
| AI agent              | Tools for fleet health, findings, what-if runs, and capability reports, on the accuracy stack below                                                                              | `twinflow-agent`     | P1, core at P2         |
| Data boundary         | Private text replaced with placeholders before the model sees it, and every exit checked against a flow policy                                                                   | `twinflow-privacy`   | P2                     |
| Dashboard             | One HTML file, no build step and no package manager. Severity is encoded by shape and text, not by color alone, because color-only alarm severity is a control-room failure mode | `twinflow-dashboard` | P1                     |

`compare_scenarios`, which ranks candidate changes by throughput gained per dollar of assumed cost, lands at P3b.

## Why this is a twin and not a simulation

A simulation runs a model of a process. A twin stays coupled to what it mirrors. The design specifies three couplings:

1. **The twin recalibrates from telemetry.** Service-time distributions, failure rates, and resource capacities are re-estimated from what the historian recorded.
2. **Divergence is itself a finding.** When predicted flow and observed flow separate beyond a control limit, the engine raises a typed finding with its evidence window. A twin that is wrong is required to say so.
3. **Accepted changes flow back as config.** An approved what-if is written back through the bridge with an audit trail of what changed, who or what approved it, and why. Autonomy is tiered: advise, recommend with approval, or auto-apply within guardrails.

Remove any of the three and this is a simulation with a dashboard.

## Statistical validation

No statistic merges without a validation gate that checks it against a published reference value. The registry that holds those gates lands at P0, ahead of the first statistic, and each family goes to the reference that covers it.

| Statistic family                                              | Reference                                                  | Coverage, as the source states it                                                          |
| ------------------------------------------------------------- | ---------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| Univariate statistics, ANOVA, linear and nonlinear regression | NIST Statistical Reference Datasets                        | "univariate statistics, linear regression, nonlinear regression, and analysis of variance" |
| Control charts, process capability, acceptance sampling       | NIST/SEMATECH e-Handbook of Statistical Methods, chapter 6 | Chapter 6 is "Process or Product Monitoring and Control", covering all three               |
| Gage R and R                                                  | The CRAN documentation for the R SixSigma package          | Both published F-test error terms for the operator effect                                  |

StRD is a numerical-accuracy benchmark. Its stated scope names no control chart and no capability index, so those expected values come from the e-Handbook, and each test names the reference its own expected value came from.

The Gage R and R F-test needs a stated convention, because the published ones disagree. The CRAN documentation for the R SixSigma package 0.11.1 puts appendix A of the AIAG MSA manual, Montgomery (2009), and Minitab on the interaction error term, and then records that "in the example provided in page 127 of the AIAG MSA Manual, the F test is performed as `$MS_factor/MS_equipment$`, i.e., repeatability". The AIAG manual is sold rather than published and was not read for this file, so the split is reported here as the SixSigma documentation states it. twinflow builds both error terms and names the convention in every generated report. A test checks the two on a simulated study with known components. The two gates that hold each term to its published example, `VAL-GATE-MSA-001` and `VAL-GATE-MSA-002`, are specified and not built.

Every claim in this README was checked against the primary text of its source. Where a claim rests on a single source that could not be verified directly, the source is named in the sentence that makes it.

## Agent accuracy

The target: the agent never states a number it did not get from an execution. Seven layers enforce it, specified in [docs/design/ai-layer.md](docs/design/ai-layer.md), with the core landing at P2.

1. **Execution-grounded answers.** A quantitative question becomes generated SQL or Python, run against the historian in a sandbox. The reported number is the execution result.
2. **Governed semantic metrics.** Fill rate, OTIF, OEE, and landed cost are defined once in YAML with exact SQL, so the model picks a metric rather than writing its own aggregation.
3. **Execution-based verification.** Every generated query runs before an answer ships, and errors, empty results, and out-of-range magnitudes feed back for bounded retries.
4. **Schema-constrained outputs.** Tool calls are constrained by schema, on the local model path through constrained decoding.
5. **Self-consistency.** Hard questions sample several query programs and execute all of them. The modal result answers, and no majority flags the question.
6. **Grounding checker.** A sentence carrying a number that matches no logged query result ID does not ship.
7. **Calibrated abstention.** Below the calibrated agreement threshold the agent says the twin lacks the data to answer reliably.

Rates on the full eval suite, 720 questions answered by a local `llama3.1` model: eval-suite accuracy <!--METRIC:agent_eval_accuracy@v0.3.0-->0.9903<!--/METRIC-->, grounding pass <!--METRIC:grounding_pass_rate@v0.3.0-->1.0<!--/METRIC-->, retry resolution <!--METRIC:retry_resolution_rate@v0.3.0-->0.668<!--/METRIC-->, abstention under the calibrated policy <!--METRIC:calibrated_abstention_rate@v0.3.0-->0.3407<!--/METRIC-->. The calibrated policy answers at a confidence of 0.7778 or more, the lowest threshold at which the Wilson lower bound of accuracy on the calibration split reaches the 0.98 target. On the test split it answers 238 of 361 questions and all 238 are right, and that accuracy is the figure gate VAL-GATE-AGT-001 bounds at 0.98. It declines the other 123: 61 that the twin cannot answer, 59 answers that were right, one that was wrong, and two the agent had refused. Every what-if answer on the test split is among the 59. Of the 247 answers that needed a retry, 165 passed after it, and 80 of the other 82 are on questions the twin cannot answer, where the right outcome is an abstention. The run's seven misses are three wrong what-if answers, one wrong and one refused answer about open pallets, and two refused questions about mean work in process. [docs/eval/latest.json](docs/eval/latest.json) holds the run, which is of commit `d024737`. Layers 3 to 7 ship as `twinflow-accuracy`, which installs with no LLM SDK, so a team that already has an agent can take the grounding checker alone.

## Private data stays inside the boundary

A pasted note, a retrieved finding, or a tool result can carry a name, an email address, or a card number into places the user never chose: the model provider, the next tool call, the trace, the log, and the next turn. `twinflow-privacy` replaces each private value with a typed placeholder such as `<EMAIL_A>` before the model sees it, so a model cannot leak what it never held. At every exit a flow policy decides what may leave. The user's own words can come back to the user, a flow the user asked for can reach the one tool a rule names, and the trace and the logs hold placeholders only.

`twinflow.agent.PrivateAnswerer` puts that boundary on all four seams of the answer pipeline: the question, every model call, every tool call and result, and every report file. The bench `just leakbench` runs eleven fake-data cases twice against one adversarial model that obeys whatever its prompt asks. Without the boundary it counts <!--METRIC:leakbench_baseline_leaks@v0.4.0-->101<!--/METRIC--> leaks across the model, tool, reply, record, and log sinks. With it the count is <!--METRIC:leakbench_guarded_leaks@v0.4.0-->0<!--/METRIC-->, and every benign question is still answered. [docs/design/data-boundary.md](docs/design/data-boundary.md) records the threat model, the cases, the ablation of each seam, and what the boundary does not cover.

## Determinism, and what it does not mean

One run seed governs every stochastic stream through per-subsystem child seeds, so the same seed and the same config produce a byte-identical event log. That is what makes counterfactual replay and reproducible chaos testing possible at all. The repeated-run hash check that asserts it runs `SCN-F1` twice in CI and compares the two logs byte for byte.

Determinism of the run is not predictability of the operation. No distribution is truncated at any sigma anywhere in the codebase, because telling a rare common-cause tail from a genuine special cause is the judgment the engine exists to make. Reproducing a run byte for byte and forecasting the next hour are different properties, and only the first is claimed here.

## Load

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/scaling-dark.svg">
  <img src="docs/assets/scaling-light.svg" alt="Two panels over device count on an AMD EPYC 7763 runner. The rate stored follows the rate offered up to 8,000 devices and falls short at 10,000. The p99 latency rises from a few milliseconds at 2,000 devices to over two seconds at 10,000.">
</picture>

On a hosted runner with an AMD EPYC 7763 and four threads, the path from device to historian breaks at <!--METRIC:loadtest_knee_devices@v0.4.0-->10000<!--/METRIC--> devices sending once a second, where it stores <!--METRIC:loadtest_knee_rate@v0.4.0-->8888<!--/METRIC--> messages a second. Those are means of 20 curves, and all 20 broke at the same device count. Every message passes through Mosquitto with mutual TLS, and its latency runs from the moment it was due, so a slow system cannot hide a delay by slowing the sender. [docs/performance.md](docs/performance.md) says what the curve does not show and how to record one.

## Quickstart

Both paths run locally with no cloud account and no API key.

```bash
git clone https://github.com/ragonxdragon/twinflow && cd twinflow
uv sync --frozen --all-packages
uv run python scripts/demo/ten_minute_demo.py   # or: just demo
```

The demo runs the station model at the profile's seed, publishes Sparkplug B births onto the unified namespace, records the append-only log, serves it through the REST API, renders the dashboard over it, and writes one audited command back. Each of its eleven beats asserts on something it observed, never on a sleep. Gate `VAL-GATE-QS-001` times those three commands from a clean export of the commit and holds them to under 300 seconds; `just quickstart` runs it.

The full stack splits the OT and IT segments across two Docker networks, with the broker as the one crossing point:

```bash
sh deploy/garage/make-certs.sh
export TWINFLOW_RUN_ID=garage-001 TWINFLOW_EPOCH=2026-01-01T00:00:00Z
docker compose -f deploy/garage/docker-compose.yaml up
```

The device services open a Sparkplug session over mTLS and hold it, the historian records every frame and writes the run when it stops, and `python -m twinflow.agent tools` lists the agent's tools from any checkout.

## Limitations

- **All data is synthetic.** Every reading, event, image, order, and lot is generated by this repository. Nothing here is evidence about any real facility.
- **The computer vision runs on rendered synthetic frames.** Detection on clean synthetic imagery is easy, and no claim is made otherwise. The audit logic is the part worth reading: what counts as a standard-work violation, and how a vision count that disagrees with the RFID count is adjudicated.
- **Laptop scale, not plant scale.** The [load curve](#load) is of synthetic devices, the broker, and the historian on one host.
- **No real PLC or OPC UA hardware in the default path.** The OT layer is simulated. An OPC UA bridge and a hardware-in-the-loop mode are roadmap milestones, not current capability.
- **The statistical engine is validated, not certified.** Checking outputs against published reference values is reproducible evidence of correctness on the covered cases. It is not an independent certification, and it does not make this software fit for regulated measurement or release decisions.

## Why I built this

I deploy IoT tracking fleets in industrial settings and apply Lean Six Sigma to the processes those fleets measure. The gap I keep meeting is that the telemetry, the statistical judgment, and the decision live in three different places, so improvements get argued rather than tested. This is that loop built as one system: fully synthetic, fully public, and honest about what has been measured.

## Product and design docs

The plan, the decisions behind it, and the requirements for the next feature are public. [ROADMAP.md](ROADMAP.md) lists every milestone with its phase and gates, [ARCHITECTURE.md](ARCHITECTURE.md) records the decisions and their rationale, and the [E1 product requirements](docs/prd/e1-hosted-replay-demo.md) describe the hosted replay demo, which shipped at v0.3.0. Its in-browser metric queries are due at v0.4.0.

## Documentation

Start with [docs/reading-guide.md](docs/reading-guide.md). It gives three routes through this repository, sized to fifteen minutes, one hour, and a full contributor onboarding, and each step names what it is evidence of.

| Document                                                   | Contents                                                                                        |
| ---------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| [docs/reading-guide.md](docs/reading-guide.md)             | Where to start, what is built today, and the commands that check each claim on this page        |
| [docs/CONFIGURING.md](docs/CONFIGURING.md)                 | How to start a facility file from the template, measure your building, and run the twin on it   |
| [docs/glossary.md](docs/glossary.md)                       | Every domain term, marked as defined here or owned by a named external standard                 |
| [ARCHITECTURE.md](ARCHITECTURE.md)                         | Layer map, ISA-95 and Purdue assignments, real-world counterparts, and decisions with rationale |
| [ENGINEERING.md](ENGINEERING.md)                           | The rules the work is done under, what each costs, and where the build enforces it              |
| [ROADMAP.md](ROADMAP.md)                                   | Living backlog: every milestone with its phase, dependencies, and validation gates              |
| [docs/design/](docs/design/)                               | The section specifications the roadmap is built from, plus the doctrine rulings                 |
| [docs/adr/](docs/adr/)                                     | Numbered decision records, and the cross-index to the technology and doctrine registers         |
| [CONTRIBUTING.md](CONTRIBUTING.md)                         | Development setup, test tiers, and commit and review conventions                                |
| [docs/code-review.md](docs/code-review.md)                 | What a reviewer checks, what blocks a merge, and which external criteria this repository misses |
| [docs/testing-strategy.md](docs/testing-strategy.md)       | The six kinds of test, how to pick one, and what is not measured yet                            |
| [docs/performance.md](docs/performance.md)                 | What a speed claim owes, the fix ladder, and which optimizations determinism forbids            |
| [docs/testing-policy.md](docs/testing-policy.md)           | The rule that a fix ships with the test that catches it, and the gate behind it                 |
| [LICENSING.md](LICENSING.md)                               | The Apache-2.0 obligations, the commercial option, and the dependency license policy            |
| [SECURITY.md](SECURITY.md)                                 | Private disclosure channel, supported versions, and the MCP and REST threat model               |
| [docs/design/threat-model.md](docs/design/threat-model.md) | STRIDE per trust boundary: each control, the test behind it, and the gaps still open            |
| [CHANGELOG.md](CHANGELOG.md)                               | Release notes for each tag                                                                      |
| [docs/compatibility.md](docs/compatibility.md)             | What a release promises below 1.0.0, what it does not, and the check behind each promise        |
| [docs/migration.md](docs/migration.md)                     | How a recorded run, a facility config, and an event schema move to a newer release              |

ADOPTION.md lands with milestone A5.

## Provenance and license

Built on the author's own time and own equipment, from public knowledge. It contains no client artifacts, no employer code, no internal documents, and no proprietary data. No real company, facility, product, customer, or person is depicted, and no client or employer is named anywhere in this repository. Clean ownership is what makes the dual license possible.

Apache-2.0, see [LICENSE](LICENSE), with a commercial license available for anyone the attribution obligations do not suit. [LICENSING.md](LICENSING.md) covers both options, and [CLA.md](CLA.md) is why an outside contribution needs an agreement. The process mining engine is written here under Apache-2.0 rather than taken from PM4Py, which is AGPL-3.0 and whose section 13 would place this whole work under AGPL; see ruling D-14 in [docs/design/DOCTRINE.md](docs/design/DOCTRINE.md).

Citation metadata is in [CITATION.cff](CITATION.cff).
