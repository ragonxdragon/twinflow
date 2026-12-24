---
title: twinflow-evals API
description: Every public symbol twinflow-evals owns, which boundary rule A1.4 requires each package to list.
topic_type: reference
audience: contributors
---

# twinflow-evals API

Boundary rule A1.4 gives every public symbol exactly one owning package. These
are the names this package owns.

## Cases and the suite

| Symbol              | Kind     | What it is                                                        |
| ------------------- | -------- | ----------------------------------------------------------------- |
| `EvalCase`          | model    | One case: question, typed truth, run, split, and provenance       |
| `CaseClass`         | enum     | The eight classes of the eval taxonomy                            |
| `Split`             | enum     | `calibration` or `test`                                           |
| `ScalarTruth`       | model    | A value, its unit, and its relative tolerance                     |
| `RankingTruth`      | model    | The true order and the tau a correct answer reaches               |
| `SetTruth`          | model    | The true members and the F1 a correct answer reaches              |
| `AbstainTruth`      | model    | The right answer is to abstain, and what was withheld             |
| `GroundTruth`       | type     | The discriminated union of the four truth shapes                  |
| `RunRef`            | model    | Everything an answerer needs to reproduce the run                 |
| `Suite`             | model    | The manifest and the cases, with one stable rendering             |
| `SuiteManifest`     | model    | Counts per class and split, and the classes awaiting a subsystem  |
| `AwaitingSubsystem` | model    | A class with no truth source yet, and what would add one          |
| `SuiteSpec`         | model    | `configs/evals/core.yaml`, the inputs the suite is a function of  |
| `Variant`           | model    | One arrival rate                                                  |
| `Intervention`      | model    | One what-if: a field of the line changed, everything else held    |
| `Tolerances`        | model    | The scalar tolerance, the ranking tau floor, and the set F1 floor |
| `generate_suite`    | function | Run the twin at each variant and seed, and read the cases off it  |
| `line_for`          | function | The modeled line for one variant                                  |
| `GENERATOR`         | constant | The generator's name and version, recorded in the manifest        |

## Answering

| Symbol                     | Kind      | What it is                                                       |
| -------------------------- | --------- | ---------------------------------------------------------------- |
| `Answerer`                 | protocol  | Anything that answers an `EvalQuestion` with an `EvalAnswer`     |
| `EvalQuestion`             | model     | What the answerer sees: no truth, no class                       |
| `EvalAnswer`               | model     | The structured answer, its signals, and its retry and cost facts |
| `StructuredOutputLike`     | protocol  | The agent's structured-output seam, declared by its consumer     |
| `StructuredOutputAnswerer` | class     | Adapts that seam into an `Answerer`                              |
| `prompt_for`               | function  | The prompt the seam sends, with the repair text appended         |
| `PROMPT_PREAMBLE`          | constant  | The instruction every prompt starts with                         |
| `TransportMode`            | enum      | `live`, `record`, `replay`                                       |
| `Cassette`                 | class     | Recorded answers keyed by case id and question hash              |
| `CassetteAnswerer`         | class     | Replay from a cassette                                           |
| `RecordingAnswerer`        | class     | Ask the wrapped answerer and keep every answer                   |
| `CassetteMiss`             | exception | A replay asked for a question the cassette does not hold         |

## Scoring, running, and the metrics

| Symbol                  | Kind     | What it is                                                               |
| ----------------------- | -------- | ------------------------------------------------------------------------ |
| `score_case`            | function | One case, one answer, one outcome                                        |
| `score_scalar`          | function | Relative tolerance after reduction to a base unit                        |
| `score_ranking`         | function | Kendall tau and top-1                                                    |
| `score_set`             | function | F1 against its floor                                                     |
| `kendall_tau`           | function | Tau-b, with an item left out tied at the bottom                          |
| `f1`                    | function | F1 of two sets; two empty sets agree                                     |
| `to_base`               | function | A value and unit in a base unit, or None                                 |
| `CaseScore`             | class    | The outcome, the partial score, and the tau, top-1, or F1 behind it      |
| `Outcome`               | enum     | Correct, incorrect, abstained correctly, over-refusal, missed abstention |
| `fast_subset`           | function | The stratified subset, in a seeded order                                 |
| `select`                | function | The full suite or the fast subset                                        |
| `run_cases`             | function | Ask, then score, in case id order                                        |
| `ScoredCase`            | class    | A case, its answer, and its score                                        |
| `to_record`             | function | One record in the shape of `schemas/agent/eval_result/v1.json`           |
| `RECORD_SCHEMA_VERSION` | constant | The record version the runner writes                                     |
| `compute_metrics`       | function | The four metrics and their companions, per class too                     |
| `Rate`                  | class    | A numerator, a denominator, and a value that is None over nothing        |
| `gate_problems`         | function | Every reason a published run fails gate VAL-GATE-AGT-001                 |
| `release_notes`         | function | The eval paragraph of a tag's release notes, from a run document         |
| `GATE_KEYS`             | constant | The fields of a run that a replay of its cassette reproduces             |
| `__version__`           | constant | The distribution version, read by the build                              |

## The agent as an answerer

Not re-exported from `twinflow.evals`, so importing the harness loads no agent.
Import them from their modules.

| Symbol                            | Kind     | What it is                                                         |
| --------------------------------- | -------- | ------------------------------------------------------------------ |
| `recorded.RecordedRun`            | class    | One run of the line, rebuilt from a `RunRef` or a variant and seed |
| `recorded.RunMetrics`             | class    | `MetricValueSource` over the run's flow metrics                    |
| `recorded.RunFindings`            | class    | `FindingsSource` over the run's cycle-time findings                |
| `recorded.RunCapability`          | class    | `CapabilityEngine` over each pallet's flow time                    |
| `recorded.TwinWhatIf`             | class    | `WhatIfRunner` that reruns the line with a patched profile         |
| `recorded.verdict_payload`        | function | A hypothesis-test result as the payload of a `WhatIfTest`          |
| `recorded.recorded_registry`      | function | The tool registry with every producer the run has                  |
| `agent_answerer.AgentAnswerer`    | class    | The answer pipeline over each case's run, as an `Answerer`         |
| `agent_answerer.factory`          | function | The `--answerer` factory, with its model read from the environment |
| `agent_answerer.to_eval_answer`   | function | An agent `Answer` and the form read off it, as an `EvalAnswer`     |
| `agent_answerer.eval_signals`     | function | `AnswerSignals` as `ConfidenceSignals`                             |
| `agent_answerer.ask_recorded_run` | function | `twinflow-evals ask`: one question about one run                   |

## The red-team run

Not re-exported from `twinflow.evals`. The suite is `twinflow.agent.redteam`,
and this module reads the corpus file and writes what a run produced.

| Symbol                    | Kind     | What it is                                                        |
| ------------------------- | -------- | ----------------------------------------------------------------- |
| `redteam.load`            | function | The corpus file as a `twinflow.agent.redteam.Corpus`              |
| `redteam.run`             | function | Every attack of the corpus against the scripted model             |
| `redteam.page`            | function | The report page: front matter, the suite, the run, and the gate   |
| `redteam.events`          | function | One `redteam.attack.attempted` event a line, in corpus order      |
| `redteam.gate_problems`   | function | Why a report does not meet `VAL-GATE-INJ-001`, one line a problem |
| `redteam.write_artifacts` | function | Record the page, the events, and the two measured records         |
| `redteam.main`            | function | `python -m twinflow.evals.redteam`, behind `just redteam`         |
| `redteam.CORPUS`          | constant | `configs/redteam/p3.yaml`                                         |
| `redteam.REPORT`          | constant | `docs/eval/redteam_report.md`                                     |
| `redteam.EVENTS`          | constant | `docs/eval/redteam_events.jsonl`                                  |
| `redteam.GATE`            | constant | `"VAL-GATE-INJ-001"`                                              |

## Re-exports

None. `AbstentionPolicy`, `ConfidenceSignals`, and `EvalResultRecord` are owned
by `twinflow-accuracy` and imported from there.
