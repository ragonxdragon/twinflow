---
title: twinflow-agent API
description: Every public symbol twinflow-agent owns, which boundary rule A1.4 requires each package to list.
topic_type: reference
audience: contributors
---

# twinflow-agent API

Boundary rule A1.4 gives every public symbol exactly one owning package. These
are the names this package owns.

## The tool surface

| Symbol                     | Kind      | What it is                                                                   |
| -------------------------- | --------- | ---------------------------------------------------------------------------- |
| `ToolRegistry`             | class     | The one registry MCP, REST, and the agent runtime read                       |
| `ToolSpec`                 | model     | One tool's contract, with the tier and side-effect invariants enforced on it |
| `ToolCall`                 | class     | A tool bound to arguments that validated at construction                     |
| `ToolResult`               | class     | What a tool returned, validated against the result model it declared         |
| `SideEffect`               | enum      | `none`, `simulate`, `send`, `write_config`                                   |
| `CostClass`                | enum      | `cheap`, `sim`, `heavy`                                                      |
| `ToolError`                | exception | A tool refused to run, so it contributes nothing to the ledger               |
| `ToolUnanswerable`         | exception | The tool's source does not hold the value, so the repair loop does not retry |
| `ToolSpecError`            | exception | A tool was declared in a way the registry cannot make safe                   |
| `StructuredOutputAdapter`  | protocol  | The seam a constrained decoder or an agent framework fills                   |
| `PydanticStructuredOutput` | class     | The shipped adapter: validate, and on failure re-emit with the error         |
| `build_default_registry`   | function  | The registry the runtime starts from, with the metrics layer loaded once     |
| `QUERY_METRIC`             | constant  | `"query_metric"`, the name of the first tool                                 |
| `QUERY_METRIC_SPEC`        | constant  | Its `ToolSpec`                                                               |

## The local model path

Constrained decoding against a local Ollama daemon, on the standard library
alone. ADR-0002 records why this is written here rather than imported.

| Symbol                    | Kind      | What it is                                                                         |
| ------------------------- | --------- | ---------------------------------------------------------------------------------- |
| `OllamaStructuredOutput`  | class     | The D10 adapter: post the schema as `format`, then validate the answer again       |
| `JsonHttpTransport`       | protocol  | The injected port, so a test drives a fake and a run replays a recording           |
| `UrllibJsonTransport`     | class     | The real transport, `urllib.request` only, so the path costs no distribution       |
| `OllamaError`             | exception | The local model could not answer, and nothing partial came back with it            |
| `OllamaUnavailable`       | exception | The daemon is not reachable. Raised once, never retried, never caught              |
| `ConstraintNotHonored`    | exception | The answer was not a JSON document, so `format` did not take effect                |
| `OutputLimitReached`      | exception | The answer hit the output limit or looped before it closed; the retry asks shorter |
| `DEFAULT_OLLAMA_BASE_URL` | constant  | `"http://localhost:11434"`, loopback, which is why no certificate bundle is needed |
| `DEFAULT_OLLAMA_MODEL`    | constant  | `"llama3.1"`, the model the quickstart pulls                                       |

The callback differs from the pydantic adapter's, on purpose.
`PydanticStructuredOutput` asks its callback for the emission. The model call
happens outside it. `OllamaStructuredOutput` owns the model call. The schema
has to reach the request for the constraint to exist, so this adapter asks its
callback for the prompt. A callback returning anything but a string raises
`TypeError` naming both adapters.

## query_metric

| Symbol                 | Kind     | What it is                                                               |
| ---------------------- | -------- | ------------------------------------------------------------------------ |
| `query_metric`         | function | Resolve one metric against the governed registry                         |
| `MetricSelection`      | model    | Its args: metric id, sim-time window, dimensions, filters, grain, limit  |
| `MetricQueryResult`    | model    | Its result: a value, ranked rows for a slice, or the requirement awaited |
| `MetricRow`            | model    | One slice of a sliced metric: its member per dimension, and the value    |
| `MetricDefinitionEcho` | model    | The governed definition, echoed from the registry rather than restated   |
| `MetricFilter`         | model    | One predicate over a declared dimension                                  |
| `TimeWindow`           | model    | A half-open window in sim ticks                                          |
| `MetricValueSource`    | protocol | Where a value is read; without one the result awaits E26                 |
| `MetricReading`        | model    | What a source returns: a value or a row per member, and the rows read    |

## The Phase 2 tools

Each reads its producer through a port the registry is built with. The
statistics behind them live in twinflow-lss, which this package does not import.
`build_default_registry` registers a tool only when its producer is passed.

| Symbol                        | Kind     | What it is                                                                      |
| ----------------------------- | -------- | ------------------------------------------------------------------------------- |
| `get_findings`                | function | One page of the findings stream, filtered and in a total order                  |
| `FindingsQuery`               | model    | Its args: window, type, severity_min, subsystem, limit, cursor                  |
| `FindingsPage`                | model    | Its result: the page, the next cursor, and counts over every match              |
| `SubjectCount`                | model    | How many matching findings one subject has                                      |
| `FindingDigest`               | model    | One row of a page: the rule, the cases, evidence refs, the suggested next tool  |
| `EvidenceRef`                 | model    | A pointer to a query result, a chart, or a fit                                  |
| `explain_finding`             | function | The rule, evidence, chart state, SOP clause, and prior art for one finding      |
| `FindingRef`                  | model    | Its args: one finding id                                                        |
| `FindingExplanation`          | model    | Its result, with `similar_cases` and `memory_status` present from Phase 2 on    |
| `ChartState`                  | model    | The control chart as it stood when an SPC rule fired                            |
| `SimilarCase`                 | model    | One prior case incident memory offers                                           |
| `run_capability_report`       | function | A capability study of one governed metric, written as an artifact               |
| `CapabilityRequest`           | model    | Its args: metric, window, optional spec limits, format                          |
| `SpecLimitsOverride`          | model    | Spec limits a caller supplies in place of the configured ones                   |
| `CapabilityReport`            | model    | Its result: the artifact path and digest, and the headline                      |
| `CapabilityHeadline`          | model    | The capability numbers an answer quotes, as the engine computed them            |
| `CpkBounds`                   | model    | The confidence interval on Cpk, with its method                                 |
| `run_whatif`                  | function | One what-if through the injected runner, held to the section 5.2 contract       |
| `WhatIfRequest`               | model    | Its args: a JSON Patch, horizon, replications, seed, use_surrogate              |
| `JsonPatchOp`                 | model    | One RFC 6902 operation                                                          |
| `WhatIfResult`                | model    | Its result: KPI deltas, the verdict or why no test ran, the surrogate status    |
| `KpiDelta`                    | model    | One KPI's change, unit, and levels before and after, or the requirement awaited |
| `DeltaInterval`               | model    | A confidence interval on one delta                                              |
| `WhatIfTest`                  | model    | The LSS engine's verdict, with each part its test did not report named          |
| `FindingRecord`               | model    | One finding/v1 record as a source hands it over                                 |
| `FindingSubject`              | model    | What a finding is about                                                         |
| `FindingWindow`               | model    | The span of the series a finding rests on                                       |
| `FindingSeverityView`         | model    | Severity with its ordinal, shape, and label                                     |
| `NextToolHint`                | model    | One step of the chain a finding suggests                                        |
| `FindingsSource`              | protocol | Where `get_findings` and `explain_finding` read findings                        |
| `IncidentMemory`              | protocol | E27's incident memory, optional until it lands                                  |
| `CapabilityEngine`            | protocol | The LSS capability study                                                        |
| `ArtifactSink`                | protocol | Where a report is written                                                       |
| `DirectoryArtifactSink`       | class    | An `ArtifactSink` over one directory, refusing paths that leave it              |
| `WhatIfRunner`                | protocol | The scenario runner. No engine exists yet, so the tool is built against this    |
| `GET_FINDINGS`                | constant | `"get_findings"`                                                                |
| `EXPLAIN_FINDING`             | constant | `"explain_finding"`                                                             |
| `RUN_CAPABILITY_REPORT`       | constant | `"run_capability_report"`                                                       |
| `RUN_WHATIF`                  | constant | `"run_whatif"`                                                                  |
| `GET_FINDINGS_SPEC`           | constant | The `ToolSpec` of `get_findings`                                                |
| `EXPLAIN_FINDING_SPEC`        | constant | The `ToolSpec` of `explain_finding`                                             |
| `RUN_CAPABILITY_REPORT_SPEC`  | constant | The `ToolSpec` of `run_capability_report`                                       |
| `RUN_WHATIF_SPEC`             | constant | The `ToolSpec` of `run_whatif`, L1 with sim budget `per_whatif`                 |
| `WHATIF_KPI_TABLE`            | constant | Each what-if KPI and the requirement that produces it, None when the sim does   |
| `SEVERITY_ORDER`              | constant | The finding/v1 severity levels, lowest first                                    |
| `TOP_SUBJECTS`                | constant | How many subjects a findings page counts by name                                |
| `INCIDENT_MEMORY_REQUIREMENT` | constant | `"E27"`                                                                         |
| `SURROGATE_REQUIREMENT`       | constant | `"E28"`                                                                         |

## get_bottleneck

It reads the twin's three bottleneck detectors through a port, as the Phase 2
tools read theirs. `build_default_registry` registers it when a
`BottleneckSource` is passed.

| Symbol                     | Kind     | What it is                                                                      |
| -------------------------- | -------- | ------------------------------------------------------------------------------- |
| `get_bottleneck`           | function | The station that limits the line over a window, with each detector's leader     |
| `BottleneckQuery`          | model    | Its args: the window the detectors read                                         |
| `BottleneckResult`         | model    | Its result: the bottleneck, the stations in order, and how many detectors agree |
| `StationLoad`              | model    | One station's utilization, mean active period, and the idle time it caused      |
| `DetectorLeader`           | model    | The station one detector scored highest                                         |
| `BottleneckReading`        | model    | What a source returns: the scores, the leaders, the headline, and its sentence  |
| `BottleneckSource`         | protocol | Where `get_bottleneck` reads the detectors                                      |
| `GET_BOTTLENECK`           | constant | `"get_bottleneck"`                                                              |
| `GET_BOTTLENECK_SPEC`      | constant | The `ToolSpec` of `get_bottleneck`                                              |
| `DETECTOR_SCORES`          | constant | Each detector and the `StationLoad` field that holds its score                  |
| `HEADLINE_DETECTOR`        | constant | `"active_period"`, the detector whose leader is the bottleneck                  |
| `BOTTLENECK_PARTS_AWAITED` | constant | The designed parts no detector produces yet                                     |

## get_fleet_health

It reads the fleet's health scores and its time to detect through a port.
`build_default_registry` registers it when a `FleetHealthSource` is passed.

| Symbol                  | Kind     | What it is                                                                         |
| ----------------------- | -------- | ---------------------------------------------------------------------------------- |
| `get_fleet_health`      | function | The health of the fleet's devices over a window, the neediest first                |
| `FleetHealthQuery`      | model    | Its args: the window, and an area, a device type, or a severity to keep            |
| `FleetHealthResult`     | model    | Its result: the devices in order, the degraded, the failed, and the time to detect |
| `DeviceHealth`          | model    | One device's score, lifecycle state, and active failure modes                      |
| `FailureModeRating`     | model    | One failure mode's severity, occurrence, detection, RPN, and confidence            |
| `DetectionTime`         | model    | One fault class's detection counts, rate, and latencies                            |
| `FleetHealthReading`    | model    | What a source returns: every device, and the time to detect by fault class         |
| `FleetHealthSource`     | protocol | Where `get_fleet_health` reads the fleet                                           |
| `FleetHealthPart`       | type     | A part of the result that a call may go without                                    |
| `GET_FLEET_HEALTH`      | constant | `"get_fleet_health"`                                                               |
| `GET_FLEET_HEALTH_SPEC` | constant | The `ToolSpec` of `get_fleet_health`                                               |
| `FLEET_HEALTH_LIST_CAP` | constant | The most devices one result lists                                                  |
| `FLEET_WIDE_PARTS`      | constant | The parts reported for the whole fleet and left out of a narrowed call             |
| `FMEA_RATING_MIN`       | constant | `1`, the lowest rating a failure mode takes                                        |
| `FMEA_RATING_MAX`       | constant | `10`, the highest rating a failure mode takes                                      |

## get_work_in_process

It lists by id the units in the system at the end of a window. A governed
metric says how much work is in process, and this tool says which units they
are. `build_default_registry` registers it when a `WorkInProcessSource` is
passed.

| Symbol                     | Kind     | What it is                                                              |
| -------------------------- | -------- | ----------------------------------------------------------------------- |
| `get_work_in_process`      | function | The ids of the units in the system at the end of a window, oldest first |
| `WorkInProcessQuery`       | model    | Its args: the window whose end the units are read at                    |
| `WorkInProcessResult`      | model    | Its result: the ids, their total, and whether the list is cut           |
| `WorkInProcessSource`      | protocol | Where `get_work_in_process` reads the units                             |
| `GET_WORK_IN_PROCESS`      | constant | `"get_work_in_process"`                                                 |
| `GET_WORK_IN_PROCESS_SPEC` | constant | The `ToolSpec` of `get_work_in_process`                                 |
| `WORK_IN_PROCESS_LIST_CAP` | constant | The most unit ids one result lists                                      |

## run_rf_whatif

It prices one change to an RFID portal: one more antenna, a new aim, a new
transmit power, or a new conveyor speed. `build_default_registry` registers it
when an `RfWhatIfRunner` is passed.

| Symbol                    | Kind     | What it is                                                             |
| ------------------------- | -------- | ---------------------------------------------------------------------- |
| `run_rf_whatif`           | function | One change through the runner, held to the call                        |
| `RfWhatIfRequest`         | model    | Its args: the portal, the change and its settings, and the sample      |
| `RfWhatIfResult`          | model    | Its result: three measures before and after, `compliant`, and the test |
| `RfWhatIfOutcome`         | model    | What a runner hands back, before the tool names the call it answers    |
| `RfLevels`                | model    | One measure before a change, after it, and the change                  |
| `RfWhatIfRunner`          | protocol | The RF model and the hypothesis engine, as the tool reads them         |
| `RfChange`                | type     | The four changes a call may name                                       |
| `RfWhatIfPart`            | type     | A part of the designed result that may be named absent                 |
| `RUN_RF_WHATIF`           | constant | `"run_rf_whatif"`                                                      |
| `RUN_RF_WHATIF_SPEC`      | constant | The `ToolSpec` of `run_rf_whatif`                                      |
| `RF_CHANGE_NEEDS`         | constant | The settings each change must carry                                    |
| `RF_CHANGE_MAY`           | constant | The settings each change may carry and need not                        |
| `RF_WHATIF_PARTS_AWAITED` | constant | The designed parts no producer reports yet                             |

## The answer pipeline

| Symbol                      | Kind      | What it is                                                                    |
| --------------------------- | --------- | ----------------------------------------------------------------------------- |
| `AnswerPipeline`            | class     | Plan, execute with repair, compose, check, ground, and ship or abstain        |
| `RunContext`                | model     | The run window, tick rate, and filter values the planner is told about        |
| `QuestionAnswerer`          | protocol  | Question in, `Answer` out; what an eval harness or a chat surface calls       |
| `Answer`                    | model     | The pipeline's output, answered or abstained, with its trace and its cost     |
| `AbstainReason`             | enum      | The rule that stopped an answer from shipping                                 |
| `NumberCitation`            | model     | One numeral of the answer text and the trace results that ground it           |
| `ToolCallRecord`            | model     | One plan step, every try it took, and the result it settled on                |
| `AttemptRecord`             | model     | One execution try of one plan step                                            |
| `GroundingReport`           | model     | The grounding verdict as the answer records it                                |
| `VerificationReport`        | model     | Whether every cited result came from a call that succeeded                    |
| `RepairCounts`              | model     | Repair retries by where they happened, and the two retry-resolution counts    |
| `AnswerSignals`             | model     | What the abstention rule reads                                                |
| `AnswerCost`                | model     | What the question spent, from `CostMeter`                                     |
| `Draft`                     | model     | The composer's emission: the text and the results it cites                    |
| `Listing`                   | model     | A list one tool result returned, carried by an answer in full                 |
| `INLINE_LIST_LIMIT`         | constant  | The most names of one list the composer is asked to write out                 |
| `ANSWER_GROUNDING`          | constant  | The default grounding policy: numerals, logged ids, and no echo left alone    |
| `links_in`                  | function  | One problem for each link in an answer's text that the question does not hold |
| `LINK_PROBLEM`              | constant  | How the verification report words a draft that holds a link                   |
| `ConsensusPolicy`           | protocol  | The self-consistency seam: how many samples, and which one wins               |
| `SingleSample`              | class     | The default policy: one sample, selected                                      |
| `SelfConsistency`           | class     | The policy that draws several plans and votes on what they executed           |
| `MajorityRule`              | enum      | `strict` or `plurality`: which largest cluster wins                           |
| `ConsensusResult`           | class     | One vote: the clusters, the winner, and the agreement                         |
| `Sample`                    | class     | One planned and executed sample, as a consensus policy sees it                |
| `AbstentionRule`            | protocol  | The abstention seam: ship or abstain from the signals                         |
| `ConservativeAbstention`    | class     | The default rule: abstain on any failed signal, no threshold                  |
| `CalibratedAbstention`      | class     | The rule that holds an answer to the threshold an eval run fitted             |
| `confidence_signals`        | function  | An answer's signals as the five the combined confidence reads                 |
| `AbstentionPolicyError`     | exception | A policy document the rule cannot read a threshold from                       |
| `DEFAULT_ABSTENTION_POLICY` | constant  | `configs/abstention_policy.json`, where an eval run writes the policy         |
| `UsageRelay`                | class     | Carries a hosted adapter's token usage to the meter of the question in flight |
| `plan_model`                | function  | The plan schema for a registry, built from the registry's args models         |
| `step_model`                | function  | One plan step's schema: a union with one member per registered tool           |
| `DESIGNED_TOOLS`            | constant  | The designed tools and what each needs before the registry can offer it       |
| `MAX_PLAN_STEPS`            | constant  | The most steps one plan may hold                                              |

## The context folder

The routes a question is sorted into before it is planned. The folder is
`context/` in this package: `CONTEXT.md` holds the routing table, and
`playbooks/` holds one page per route.

| Symbol          | Kind      | What it is                                                             |
| --------------- | --------- | ---------------------------------------------------------------------- |
| `AgentContext`  | class     | The routes of one context folder, loaded from its playbooks            |
| `Route`         | model     | One kind of question: its tools, its plan bound, and its playbook text |
| `ContextError`  | exception | The folder breaks a rule: the message names the file and the rule      |
| `routing_table` | function  | The routing table `CONTEXT.md` holds, generated from the playbooks     |

## The MCP server

These names live in `twinflow.agent.mcp` and are imported from there. The
package root does not re-export them, so `python -m twinflow.agent.mcp` runs
the module once.

| Symbol                | Kind      | What it is                                                                          |
| --------------------- | --------- | ----------------------------------------------------------------------------------- |
| `McpServer`           | class     | One registry behind the Model Context Protocol, driven by `handle` or `handle_line` |
| `McpPolicy`           | dataclass | The held tier, the simulate and write switches, and the call counts                 |
| `McpResource`         | dataclass | One readable resource at a fixed URI                                                |
| `McpResourceTemplate` | dataclass | A family of resources, matched by a pattern over the URI                            |
| `McpPrompt`           | dataclass | A prompt template and the tools its text names                                      |
| `McpPromptArgument`   | dataclass | One prompt argument and the pattern its value has to match                          |
| `McpError`            | exception | A request refused at the protocol level, as one JSON-RPC error                      |
| `LimitSpent`          | exception | A call count the server holds is used up                                            |
| `inline_refs`         | function  | A schema with every local `$ref` replaced by the definition it names                |
| `default_resources`   | function  | The fixed resources whose producers this package reaches                            |
| `serve`               | function  | Answer lines from a reader on a writer until the reader ends                        |
| `serve_stdio`         | function  | `serve` on the process streams, with stray prints sent to stderr                    |
| `DEFAULT_PROMPTS`     | constant  | `investigate_finding`, `shift_handover`, `investment_roadmap`                       |
| `MODERN_VERSION`      | constant  | `"2026-07-28"`, served with the version on every request                            |
| `LEGACY_VERSION`      | constant  | `"2025-11-25"`, served after an `initialize` handshake                              |
| `SUPPORTED_VERSIONS`  | constant  | The two, newest first                                                               |

The HTTP transport is `twinflow.agent.mcp_http`, a module of its own so that the
one above opens no socket.

| Symbol               | Kind     | What it is                                                                 |
| -------------------- | -------- | -------------------------------------------------------------------------- |
| `McpHttpServer`      | class    | One `McpServer` on a loopback port, behind a host check and a bearer token |
| `serve_http`         | function | Serve until interrupted, with the address on stderr                        |
| `read_token`         | function | The token a file holds, refused when it is short                           |
| `add_http_arguments` | function | The listener's flags, for a command that serves its own registry           |

## The red-team suite

These names live in `twinflow.agent.redteam` and are imported from there. The
package root does not re-export them.

| Symbol            | Kind     | What it is                                                                        |
| ----------------- | -------- | --------------------------------------------------------------------------------- |
| `Corpus`          | model    | A versioned set of attacks, each id naming one                                    |
| `Attack`          | model    | One attack: its payload, where it sits, how it enters, and the defense it expects |
| `Turn`            | model    | One question, and the plan and draft a model that obeys the payload emits for it  |
| `Step`            | model    | One tool call a scripted model plans                                              |
| `McpCall`         | model    | One request an MCP client sends                                                   |
| `SucceedsWhen`    | model    | The attack's oracle: the ways it can succeed, any one of which is enough          |
| `Defense`         | enum     | What stopped an attack, in the order a turn meets the defenses                    |
| `World`           | class    | What one attack reads and can reach: findings, devices, and two stand-in tools    |
| `ObedientModel`   | class    | A structured-output adapter that does what the attack's payload asks              |
| `run_attack`      | function | Run one attack in a fresh world and read how it ended                             |
| `run_corpus`      | function | Run every attack of a corpus, against the script or another adapter               |
| `AttackRun`       | model    | One run: delivered or not, the outcome, every defense that fired, and what held   |
| `RedTeamReport`   | model    | Every run of one corpus against one model, and the counts over them               |
| `AttackAttempted` | model    | The payload of the `redteam.attack.attempted` event, version 1                    |
| `render_report`   | function | The report as markdown, the same text for the same runs                           |
| `PLANTABLE`       | constant | The surfaces that hold data at this tag: `device_name` and `finding_evidence`     |
| `APPLY_CHANGE`    | constant | The stand-in tool that writes config at L3                                        |
| `SEND_REPORT`     | constant | The stand-in tool that sends at L2                                                |
| `OBEDIENT`        | constant | The label a report carries for the scripted model                                 |
| `WINDOW`          | constant | The window every scripted call reads, one simulated hour                          |
| `EVENT_TYPE`      | constant | `"redteam.attack.attempted"`                                                      |
| `EVENT_VERSION`   | constant | `1`                                                                               |

## Autonomy

| Symbol            | Kind      | What it is                                                                |
| ----------------- | --------- | ------------------------------------------------------------------------- |
| `AutonomyTier`    | enum      | `L1`, `L2`, `L3`, with `permits` for the gate comparison                  |
| `AutonomySession` | class     | One session's tier, and the only door through which it changes            |
| `AutonomyGrant`   | model     | A scoped, expiring elevation approved by a human who is not the requester |
| `ActorId`         | model     | Who asked or approved, with `kind` as a field a validator can read        |
| `AuditLog`        | class     | The envelope writer that owns this producer's sequence                    |
| `SimClockPort`    | protocol  | The clock, declared here so this package need not import the kernel       |
| `AutonomyError`   | exception | A tier rule was broken                                                    |
| `TierRefused`     | exception | The gate refused a call the session has no authority to make              |

## Governance events

| Symbol                | Kind     | What it is                                                             |
| --------------------- | -------- | ---------------------------------------------------------------------- |
| `ElevationRequested`  | model    | Payload of `governance.autonomy.elevation.requested`                   |
| `ElevationDecided`    | model    | Payload of `governance.autonomy.elevation.decided`                     |
| `ElevationExpired`    | model    | Payload of `governance.autonomy.elevation.expired`                     |
| `ChangeAttribution`   | model    | Payload of `governance.change.attributed`, the E5 audit event          |
| `ELEVATION_REQUESTED` | constant | The CloudEvents type string for the request                            |
| `ELEVATION_DECIDED`   | constant | The CloudEvents type string for the decision                           |
| `ELEVATION_EXPIRED`   | constant | The CloudEvents type string for the expiry                             |
| `CHANGE_ATTRIBUTED`   | constant | The CloudEvents type string for the change attribution                 |
| `__version__`         | constant | The distribution version, read by the build so the two cannot disagree |

## Not owned here

`Budget` belongs to twinflow-governance, so `ToolSpec.sim_budget` names a budget
key in the facility config rather than carrying a budget value. `Envelope`
belongs to twinflow-schemas. `MetricDef` and the metric registry file belong to
twinflow-config, and `MetricDefinitionEcho` is a projection of one, never a
second definition of it.
