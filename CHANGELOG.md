# Changelog

All notable changes to this project are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The six headings below are the six change types Keep a Changelog names: Added,
Changed, Deprecated, Removed, Fixed, and Security.

Entries under `[Unreleased]` are written by the `post-commit` hook, which maps
`feat` to Added, `fix` to Fixed, and `perf` to Changed, then folds the edit into
the commit that produced it. `docs`, `chore`, `refactor`, and `test` commits
record nothing. The three headings the hook never writes are filled in by hand.
See [CONTRIBUTING.md](CONTRIBUTING.md) for the full rules, and edit the wording
here freely: the hook only ever adds.

## [Unreleased]

### Added

- send mirror records again after a reconnect
- publish the JSON mirror from the site gateway
- write a sealed run to the event table, once
- check where an action sends data and read more written forms
- serve the transcript of a run as an MCP resource
- serve the MCP tools over HTTP on a loopback port
- draw a curve as a light and a dark SVG
- end a curve once both of its knees are passed
- drive load through a broker into the historian
- read a scaling curve and hold its knee to a measured band
- serve the webhook subscriptions and dead letters over REST
- keep the webhook dispatcher's state across a restart
- let a webhook subscription filter on the payload
- publish an event for every webhook try and gate the delivery
- size the listener windows from the messages of a step
- let the clock chart read past a slow uplink
- gate the in-control run length of the individuals chart
- score detections for precision, recall, and false alarms
- score a register that holds its last count
- give scoring a mode compatibility rule for the sensor faults
- give the mean time to detect from the start of the effect
- let the accountant score a second alarm on a found fault as a repeat
- give the latency fault a ramp for its onset
- let the duplicate client rule wait for a bdSeq out of step
- give scoring a mode compatibility rule for the node faults
- let the heap exhaustion rule wait for boots in a row
- give each boot rule a detected fault record and score from payloads
- publish the boot, injected fault, and detected fault payloads
- degrade the read rate of a portal on a step or a ramp
- raise heap exhaustion from the boots of a panic loop
- raise the duplicate client id signal from boots and births
- tell a crash loop from the uptime its boots report
- keep the boot record of a node that reboots and score the crash loop rule
- run the six node monitors in one listener that emits a detection record
- build the fleet of a fault schedule in one call
- give a node fault an answer-key record
- list the faults of an edge node in the fault schedule file
- model an edge node that cannot reach its time server
- stamp a reading with the time its node believes
- tell a clock that is off from the arrivals
- give an edge node a clock that drifts and resyncs
- tell a silent edge node and one born too often from the arrivals
- take the connection of an edge node away for a flapping link and a crash loop
- tell a slow uplink from the arrivals of a listener
- give a path a latency and the fault that inflates it
- ship an incremental rotary encoder entry and the rate of its register
- publish a catalog channel as a whole-number datatype
- add the monitor that detects out-of-order delivery from the arrivals
- add the counter signal model, a register that accumulates a rate and wraps
- add the delivery path that sends the messages of an edge node out of order
- add the edge node that hosts catalog devices and a fleet of fifty
- add the catalog device that runs the sampling chain in order
- split a sample into its reading and its answer key, and check the key never leaks
- add the tier-0 deadband and count the samples it holds back
- let a dropout and a noise rise act in runs or on a share of samples
- hold an edge node's births for its primary host and walk its servers
- add the Sparkplug host application session and rule on its assertions
- give a fault schedule the answer key of each fault it holds
- fix the sensor faults of a run in a schedule read from a file or sampled from a seed
- compute the instant a sensor fault clears the noise of its channel
- apply the faults of one channel to its samples through transforms registered by kind
- carry a per-device unit offset in a bound channel and round to the resolution
- add Wiener drift and AR(1) noise to a bound channel and ship the rtd_pt100 entry
- sample a catalog channel with the model registered for its kind
- load the sensor catalog from YAML and refuse an entry that breaks a rule
- compare several groups on several variables with Wilks' lambda
- chart a group of correlated variables with Hotelling T-squared
- record the red-team corpus run and the gate it leaves open
- run planted-text attacks against the pipeline and name the defense that stops each
- put a tool that sends above L1 with a send side effect
- report fleet health through get_fleet_health
- hold the eval gate with a replay at every tag
- serve the tool registry over MCP on stdio
- chart a master part over time and call it stable or unstable
- study the bias of one reference part and the linearity across five
- correlate two paired series with a Pearson or Spearman test
- count defects into one cell per station and defect kind
- rank what-ifs against the current state with a Pugh matrix and a stoplight
- sort a timestamped series into a day-by-hour or season-by-week grid
- schedule an improvement plan by critical path with PERT estimates
- compute the numbers behind a Pareto, a histogram, a run chart, a box plot, and a pie
- count the transcript sentences that hold a numeral with no logged result
- fit a trend and give the time it reaches a threshold
- draw a webhook retry delay as full jitter
- sign, retry and dead-letter webhook deliveries
- fold, meter, group and shelve alarms in one manager
- queue maintenance work orders and price each day of deferral
- inject an unplanned outage into a run of the station line
- issue the ship notice and classify what arrived against it
- register models with versions and lineage
- predict the crossing of a fault that accelerates with a ramp model
- hold the nonlinear solver to 14 NIST datasets and mark a rank-deficient stop
- publish the sensor reading subject and measure the historian's stored bytes
- fit a nonlinear model by Levenberg-Marquardt from a start value
- add twinflow-fleet with a device registry, health scoring, and predictive maintenance
- play a conveyor motor's vibration with a bearing fault and its answer key
- publish the shift desk, an open agentic website over the recorded shift
- answer questions about the recorded shift by phone through the voice desk
- price a change to an RFID portal through run_rf_whatif
- hold an answer to the threshold an eval run fitted
- vote over several executed plans before answering
- answer the bottleneck question from the twin's detectors
- add get_work_in_process and carry a long list on the answer
- add get_bottleneck over the twin's three detectors

### Changed

- the mirror record an edge node renders gives its times in seconds since the scenario epoch, and a birth with no reading makes none
- hold a plan and its schedule in frozen pydantic models

### Deprecated

### Removed

### Fixed

- retry a commit that meets a storage error
- send no message before it is due
- compare publisher counts on one machine
- test the broker boundary on what Mosquitto enforces
- raise a refused broker connection in the caller
- accept the reason code paho hands over on connect
- let a device reach the historian on the documented compose file
- keep the id of a fit at the default limits
- give two fits with different limits different ids
- have rule 1 read the limits the chart draws
- leave a node with one client out of quarantine by default
- keep the draws of every stream the same under a connection fault
- encode and decode a session's data message with the birth datatypes
- refuse an HTML tag of any name in a draft
- refuse a link in a draft and keep a result's name on one prompt line
- admit a fleet health result as retrieved text at the privacy boundary
- mark a fleet health result as text someone wrote
- return the usage status from the MCP entry point after a refused command line
- refuse an oversized MCP line and survive one nested too deep to decode
- say the recorded questions were picked by hand
- offer the bottleneck route only to a question that says bottleneck or constraint
- describe the work-in-process route by the ids it lists and the question it answers
- keep a count copied from the question out of an answer about an empty result
- admit a figure echoed from the question only beside something a result holds
- never read an answer that states a count above zero as an empty set
- route by what a question picks out, ground ids, and redraft a refused draft
- hold an answer's ids to the ledger and stop at a refusal no retry repairs
- let the question decide whether an answer is a ranking, a set, or a number
- score a ranking of the true members as the set a question asks for
- read what a question asks for before reading the answer's form
- mark the row a later sliced result holds for an earlier leader

### Security

## [0.3.0] - 2026-12-23

The judge: the Lean Six Sigma engine reads both the telemetry and the twin, and
the agent answers a question about a recorded run from tool results alone.
Control charts raise findings on the run. A capability study and a what-if
reach the agent through ports. Each answer is planned, executed, and checked
against the results it cites, and an answer that fails the check is withheld.
The recorded shift is published at `/replay/` with the agent's recorded
answers, and it needs no install.

The agent eval suite ran in full for this tag: 720 questions, answered by a
local `llama3.1` model at commit `1a903b7`.
[docs/eval/latest.json](docs/eval/latest.json) holds the run.

- Eval-suite accuracy is 0.9125, which is 657 of 720.
- Grounding pass is 0.9983, which is 598 of 599.
- Retry resolution is 0.3333, which is 40 of 120.
- Abstention under the calibrated policy is 1.0, which is 361 of 361.

The abstention figure is the policy failing closed. No confidence threshold
reaches the 0.98 accuracy target on the calibration split, so the policy
answers nothing. Gate VAL-GATE-AGT-001 is not met at this tag.

Four statistical validation gates of this phase stay unverified at this tag:
VAL-GATE-MSA-001, VAL-GATE-MSA-002, VAL-GATE-MTB-002, and VAL-GATE-MTB-003.
Each stays at `specified` in `gates.yaml`, as decided on 2026-12-16. The AIAG
manual behind the two gage study gates is sold, and its study data was not
retrieved. The Minitab pages the other two gates cite were not reachable. No
expected value is invented to fill a gap, and `gates.yaml` records the reason
beside each gate.

The tag also carries the first of phase P3: the RF model behind an RFID read,
a privacy boundary around the agent, and the replay of a recorded run through
a changed config.

### Added

- tell a physics problem from a device problem
- keep private text inside the boundary the user drew
- search antenna placement under the regulatory ceiling
- hold an antenna to the regulatory ceiling of its band
- model cross-reads between neighboring portals
- model the Gen2 inventory round and its Q loop
- chart a fleet's read rate against each portal's geometry
- model the RF link budget and the read zone of a portal
- replay a recorded run through a changed config and read it at one event
- check the built documentation site and stop it loading remote fonts
- add the facility doctor and the tutorial it serves
- pick up a record run that stopped partway
- sort a question into a context route before planning it
- rank a sliced metric and report the level a what-if reaches
- play back recorded agent answers in the hosted demo
- ask the agent about a recorded run and score its answers
- read query_metric values through a MetricValueSource
- publish the recorded shift from twinflow-replay at /replay/
- answer a question end to end through the tools
- show what control charts find in a recorded run
- read findings, capability, and what-if results through ports
- add the agent eval harness and calibrated abstention

### Changed

- pass the spelling gate and stop sharing a name with sensors
- give the answer pipeline's protocols docstring bodies
- name the answer pipeline's abstention inputs AnswerSignals
- give the answerer protocols docstring bodies
- give each producer port method a docstring body

### Fixed

- give a what-if level its unit and each ranked row its rank
- keep the schema constraint on a plan that holds a what-if patch
- key the recorded answers by the token limit the model was given
- cap the tokens a local model call may emit
- read the local model timeout from TWINFLOW_OLLAMA_TIMEOUT_S
- return the counts, rule, and cases a findings answer needs
- tell the planner which run a question is about
- expect only the dependencies this platform installs

## [0.2.0] - 2026-12-16

The walking skeleton: one receiving and putaway station end to end. Two
devices open a Sparkplug B session over mTLS onto the unified namespace, the
historian records every frame into the append-only log and writes the run to
disk, the REST API serves it, the dashboard renders it and writes one audited
command back, and the agent calls its first tool under an autonomy tier. The
scripted demo walks all of it in eleven beats, and the quickstart gate times it
from a clean export of the commit.

The tag also carries the first of phase P2: flow metrics and the twin's
reconcile loop, the `twinflow-lss` statistical core checked against NIST and
e-Handbook reference values, the `twinflow-accuracy` grounding and
verification checks behind the agent's answers, and the recorded shift
published as a page that needs no install.

Take one brick: every `twinflow-*` package installs alone, and each one's
`tests/test_brick_isolated.py` proves it.

### Added

- publish the recorded shift as a page that needs no install
- arm the statistical validation gates
- validate the statistics against published references
- add the statistical core package
- reach a hosted model through the structured-output seam
- count tokens and cost per answered question
- verify an answer by executing it
- ground every answer in an execution trace
- check grounding before an answer is published
- play a recorded run through every panel
- compute flow metrics and reconcile the twin against reality
- arm the quickstart and release budget gates
- start the historian and give the agent a command line
- start the device services on the session they can honestly hold
- measure the twelve payload assertions the codec puts in reach
- encode a Sparkplug payload onto the wire, from the specification
- let a recorded run outlive the process that made it
- reach a broker over mTLS through the production adapter
- add the NETWORK seam and the bus that stands behind it in simulation
- start the two garage services whose code is already here
- measure the Sparkplug conformance gap against the specification
- measure the ritual rather than assume its ceiling
- arm the documentation gate on the clauses its source states
- arm the accessibility gate against axe-core
- publish the tagged-release contract and schedule the owed number
- run the ten-minute demo headless and arm its gate
- ship the stub on an accessibility floor
- serve the surface the dashboard reads through
- ship the first tool and the autonomy tier it runs under
- record an append-only log under the historian name
- publish two devices and speak Sparkplug B
- model one receiving and putaway station
- give the unified namespace one owner
- recover a missed entry and keep the omission loud
- register the cross-language RNG parity gate
- close P0 and specify the fifteen gates P2 now owes
- publish an index of every test in the tree
- let a gate name every test that proves it
- read the body category the commit convention already requires
- let a fix name the test that already covers it
- arm the contributor agreement and the layer map
- express the Purdue split in the garage compose
- publish the layer map and hold every package to a row
- give the agreement checks one home and arm their gate
- run the regression gate over the branch
- make a fix carry the test that catches it
- sign what the release builds and audit the workflows that build it
- check that done means delivered and that no script is orphaned
- give DET-002 the second platform it asserts
- project the plan onto the tracker and generate the gate document
- make the plan own every number a release defers
- hold a deferred metric to the work package that owes it

### Changed

- take Cpm's root through math.hypot and close the meter before asserting
- name the query result band ResultPlausibilityBand
- type the accuracy stack cleanly under ty
- give the keyed digest and the generated form one definition each
- give the canonical serialization one definition
- hold the log hash and count duplicates in one pass
- resolve the interpreter once, from the virtualenv

### Fixed

- narrow the types ty reports and align the markdown tables
- keep hidden directories out of the test index
- let the dashboard's origin read the surface from a browser
- install the kernel mqtt extra in the dev environment
- claim the replay demo metrics on the work package that measures them
- satisfy the remaining eight edge-node assertions
- repair three conformance failures in the session model
- assert what the tests assume, so ty can read it
- give ty the types the runtime already guarantees
- refuse a path that leaves the repository before joining it
- run the matrix legs in the shell their scripts are written in
- exempt a bot account from the signature check
- exempt the pull request merge ref from the subject gate
- publish one event for one command
- hold every Sparkplug identifier to the grammar it renders into
- hold the local model path to the loopback interface
- demand a client certificate on both broker listeners
- point the audit and the SBOM at this project
- let only this dashboard's own page write
- compare the approver to the requester by identity
- recover two entries and file two under Security
- scope the ARCH-5 claim to the half that ships
- give the unit tier the history its two history checks read
- give the tier latency metric the package that measures it
- refuse a topic type that takes a page out of the linter
- close three checks that cannot fail
- create the labels the issues carry and refuse a tracker it could not read
- tell an unprojected tracker apart from one that disagrees
- name what WP-P0-10 leaves in the checkout
- render a gate document the documentation gates accept

### Security

- give the IP hygiene gate a job that always runs
- hold the workflows to pinned inputs, attested output, and a scan

## [0.1.0] - 2026-08-13

The contracts that fix what a recorded run is, and the pipeline that produces
every tag from here. There is no product at this tag: no station, no device, no
dashboard. What there is instead is the set of decisions that a later phase
cannot change without invalidating the runs already recorded, which is why they
land first.

A run seed derives every stochastic stream, the event envelope carries a
producer and a dense sequence, the schema registry publishes both, and a config
that fails to load says which line is wrong and what to write instead. Twelve
gates stand at this phase exit and ten of them run a command; the two that
measure cross-platform divergence report it and assert no bound until a
two-platform run sets one.

Take one brick: `twinflow-schemas`, `twinflow-rng`, `twinflow-kernel`,
`twinflow-config`, and `twinflow-roadmap` each install alone.

### Added

- let a metric marker name the release that owes its number
- reject a double dash standing in for punctuation
- record SCN-F1 and prove the two-run hash match
- assert the five source constraints and run a phase's exit set
- pin the reference runner and give every job a budget
- block a shell or workflow error at the commit that writes it
- check spelling in the tree and in the commit message
- cut every tag from one pipeline, starting at the first
- run the roadmap gate everywhere the other gates run
- validate the plan and prove every idea is placed
- record the plan as data the build can check
- assert the log invariants and the release policy
- enforce the license allowlist against the resolved tree
- open the environment seam and the metric identifier space
- validate a facility profile and say what to fix
- publish the schema registry and the compatibility differ
- enforce the package boundary rules
- add the sim clock and the clock port
- add the three rng lint rules and the two-hash-seed check
- freeze the cross-language known-answer corpus
- add the append-only stream registry
- fix the name-addressed derivation byte for byte
- add the rng leaf package
- settle the event envelope before any schema publishes
- add the schema leaf package

### Changed

### Deprecated

### Removed

### Fixed

- call the phase-exit runner and record the work it ran
- carry the Apache-2.0 text to the byte
- give the local actionlint the shellcheck it needs to match CI
- run shellcheck and actionlint locally, and on shell files only
- confine the files the spelling gate opens to this repository
- pass the roadmap subcommand through to the tool
- resolve the comment judge through uv where uv is present
- build the judged message path from the repository root
- confine the judged commit message to this repository
- make uvx ty check pass on prose-gate.py
- reconcile justfile, contributing guide, and ci-local.sh
- stop two sections spelling the rng derivation differently
- carry the bit-generator change through every section that names it
- switch the bit generator to pcg64dxsm before the corpus freezes
- name the vendored fonts and correct the asset count
- skip the type check and tests until a package exists
- stop ruff reformatting the code samples inside the design documents
- name each source in the text instead of pointing at a ledger

### Security
