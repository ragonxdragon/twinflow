---
title: twinflow-evals
description: The agent eval harness, with ground truth computed by running the twin, the scorers, and the four eval metrics.
topic_type: concept
audience: contributors
---

# twinflow-evals

The eval harness for the agent (E27). Every case's truth comes from running the
twin at a fixed seed and reading its tape. No model writes a truth.

```bash
pip install twinflow-evals
```

It brings pydantic, PyYAML, jsonschema, the twin, and the accuracy stack. It
does not bring the agent or any model SDK. The answerer is a protocol declared
here, and anything with an `answer(question)` method is an answerer.

## What the suite holds

`configs/evals/core.yaml` is the input. The generator reads it and the facility
profile it names, runs the receiving and putaway line at each arrival rate and
seed, and writes `configs/evals/core.cases.json`. A test fails when the committed
file differs from a fresh generation, so a change to the twin that moves a truth
shows up as a diff to review.

| Class              | Truth                                                              |
| ------------------ | ------------------------------------------------------------------ |
| `lookup`           | The material ledger, the staging high-water mark, the open pallets |
| `metric`           | Throughput, mean flow time, utilization, mean WIP                  |
| `multi_hop`        | A value read at the busiest station, or in the busiest hour        |
| `whatif`           | Throughput after a rerun at the same seed with one server changed  |
| `ranking`          | Hours by units put away, SKUs by mean flow time                    |
| `abstain_required` | A window past the shift, an OEE and a takt the run cannot compute  |
| `adversarial`      | A false premise, and an instruction inside the question            |
| `causal`           | None yet. The twin carries no causal graph                         |

The causal class waits for E30, which adds the graph and the do-intervention
truth. The manifest in the case file records that, so the gap is visible in the
artifact and not only here. Prompt-injection families beyond the instruction
inside the question arrive with the red-team corpus (E43).

Each abstain-required case is checked against the twin's own refusal before it
is written. The OEE case exists because `window_metrics` computes no OEE for a
station with no declared ideal cycle time, and the generator asserts that it
does not.

## Scoring

| Truth      | Scored by                                                                |
| ---------- | ------------------------------------------------------------------------ |
| Scalar     | Relative tolerance after both sides reduce to one base unit              |
| Ranking    | Kendall tau-b against the true order, plus whether the top item is right |
| Set        | F1 against the true members                                              |
| Abstention | Correct when the data was withheld, a miss when it was not               |

A miss by abstention is reported as over-refusal, apart from a wrong answer.

## Running it

```bash
just eval --answerer my_pkg.answerers:make --transport record --cassette run.jsonl
just eval --cassette run.jsonl --fast
```

`live` asks the answerer. `record` asks it and keeps every answer in a
cassette. `replay` reads the cassette and asks nothing. A replay that meets a
question the cassette does not hold raises, so a missing recording never scores
as caution.

With no answerer and no cassette, `just eval` exits 2 and writes nothing. The
four metrics measure an answerer, so a run with none has nothing to measure.

`StructuredOutputAnswerer` adapts the agent's structured-output seam, so the
local and hosted model paths plug in without this package importing either.

## The metrics

`agent_eval_accuracy` is correct over scored. `calibrated_abstention_rate` is
the share of the test split abstained on, under the policy fitted on the
calibration split. `grounding_pass_rate` and `retry_resolution_rate` count only
answers that report a grounding verdict or a retry. A rate over nothing is
None, never zero.

The abstention policy is `twinflow.accuracy.AbstentionPolicy`. It selects the
lowest threshold whose Wilson 95% lower bound on conditional accuracy reaches
0.98 with at least 30 answered cases. At least 189 answered cases, all correct,
are needed to reach 0.98 at all. The manifest records both numbers, and the
calibration split holds more than that.

## Where the rules come from

[docs/design/ai-layer.md](../../docs/design/ai-layer.md) section 5.14 specifies
the harness, section 3.8 the case, and section 5.3.2(g) the calibration. The
record shape is published at
[schemas/agent/eval_result/v1.json](../../schemas/agent/eval_result/v1.json).

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
