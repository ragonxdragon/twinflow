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

It brings pydantic, PyYAML, jsonschema, the twin, the accuracy stack, the LSS
engine, and the agent. It brings no model SDK: the agent reaches Ollama and the
hosted API over the standard library. The answerer is a protocol declared here,
and anything with an `answer(question)` method is an answerer. The agent is one,
composed in `recorded.py` and `agent_answerer.py`, and the scorer, the runner,
and the metrics never import it.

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
inside the question are in the red-team corpus (E43), which is a separate run:
see [The red-team run](#the-red-team-run).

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

A ranking answers a set question: its names are scored as a set, because a set
question asks for no order. A set does not answer a ranking question.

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

## Running the agent against the suite on your machine

`twinflow.evals.agent_answerer:factory` is the agent as an answerer. For each
case it rebuilds the run the case's truth came from: the suite spec, the
profile, the arrival rate, and the seed. It wires the agent's tools to that run
and asks the case's question through the full answer pipeline. The pipeline
plans, calls tools with repair, composes, checks citations and grounding, and
then answers or abstains with a named reason.

| Tool                    | Producer over the run                                                                    |
| ----------------------- | ---------------------------------------------------------------------------------------- |
| `query_metric`          | `twinflow.twin.window_metrics`, for the ids in `profiles/micro_fulfillment.metrics.yaml` |
| `get_findings`          | `twinflow.lss.cycle_time_findings`, the recorded-run findings pipeline                   |
| `explain_finding`       | The same findings                                                                        |
| `run_capability_report` | `twinflow.lss.capability` over each pallet's flow time in the window                     |
| `run_whatif`            | The line rerun with the patched profile, both arms judged by `twinflow.lss.compare`      |
| `get_work_in_process`   | The twin's `units_in_system` at the end of the window                                    |
| `get_bottleneck`        | The three bottleneck detectors of `twinflow.twin.window_metrics` over the window         |

`run_whatif` runs replication r of both arms at the request's seed with
replication index r, so replication 0 of each arm is the same-seed rerun the
what-if truth uses. It hands the per-stream draw counts to the LSS engine,
which decides whether the pairing held. When the engine picks a test that
reports no interval or no effect size, the result still carries the level in
each arm, and the verdict names the missing part in `not_reported`. Nothing
fills it in.

### 1. Install a local model

Install Ollama from <https://ollama.com/download>, start it (the desktop app
does, or run `ollama serve`), and pull the default model:

```bash
ollama pull llama3.1
```

Any model Ollama serves works. Name it with `TWINFLOW_EVAL_MODEL_NAME` and pull
it first.

### 2. Ask one question about one run

```bash
uv run twinflow-evals ask --variant overloaded --seed 27010001 \
  "What was the throughput of the line, in units put away per hour, over the shift?"
```

`--variant` is one of the arrival rates in `configs/evals/core.yaml` (`light`,
`loaded`, `saturated`, `overloaded`) and `--seed` any seed (the spec's first by
default). It prints the agent's `Answer` as JSON: the text, every numeral with
the result it cites, the tool calls and their retries, and the grounding
verdict. An answer exits 0, an abstention 5, an unreachable model 4.
`--model hosted` uses the hosted API and reads `TWINFLOW_LLM_API_KEY`.
`python -m twinflow.agent ask` still works, with `query_metric` alone and no
run behind it.

### Serving one run to an MCP client

```bash
uv run twinflow-evals mcp --variant overloaded --seed 27010001
```

`mcp` records the same run `ask` does and serves its tools over the Model
Context Protocol on stdio, to a client that brings its own model. The variant
and the seed default to the first of each in `configs/evals/core.yaml`. The
[twinflow-agent README](../twinflow-agent/README.md#serving-the-tools-over-mcp)
has the client config, the flags, and what the server does not do. With
`--http PORT --token-file PATH` it listens on that loopback port in place of
stdio.

### 3. Run the suite

The fast subset, 40 cases stratified across the classes:

```bash
just eval --answerer twinflow.evals.agent_answerer:factory \
  --transport record --cassette docs/eval/cassettes/local-llama3.1-fast.jsonl \
  --model-id local:llama3.1 --fast
```

The full suite:

```bash
just eval --answerer twinflow.evals.agent_answerer:factory \
  --transport record --cassette docs/eval/cassettes/local-llama3.1.jsonl \
  --model-id local:llama3.1
```

A record run appends each answer to its cassette as the answer arrives. If the
run stops partway, run the same command again with `--resume`. It keeps the
answers the cassette holds and asks only the rest. A cassette recorded with
another model id, suite version, or commit is refused, so one cassette never
holds answers from two versions of the answerer.

The factory takes no arguments, so it reads its model from the environment:

| Variable                    | Default                  | What it sets                                |
| --------------------------- | ------------------------ | ------------------------------------------- |
| `TWINFLOW_EVAL_MODEL`       | `local`                  | `local` (Ollama) or `hosted`                |
| `TWINFLOW_EVAL_MODEL_NAME`  | `llama3.1` for local     | The model name                              |
| `TWINFLOW_OLLAMA_URL`       | `http://localhost:11434` | Where Ollama listens                        |
| `TWINFLOW_OLLAMA_TIMEOUT_S` | `600`                    | Seconds one local model call may take       |
| `TWINFLOW_EVAL_ROOT`        | `.`                      | The repository root the runs are built from |

Replay a recording with no model, at no cost, with the same selection it was
recorded with:

```bash
just eval --cassette docs/eval/cassettes/local-llama3.1-fast.jsonl --fast
```

### What a run writes

| File                               | What it holds                                                                                                                     |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `docs/eval/latest.json`            | The run: the four metrics with numerators and denominators, per class, the seed, the commit, the model ids, and the fitted policy |
| `docs/eval/records.jsonl`          | One scored record per case, in the shape of `schemas/agent/eval_result/v1.json`                                                   |
| `configs/abstention_policy.json`   | The abstention policy fitted on the calibration split                                                                             |
| The cassette named by `--cassette` | Every answer, keyed by case id and question hash, for replay                                                                      |

`grounding_pass_rate` counts the answers that carry a grounding verdict, which
every answer that reached the checker does. `retry_resolution_rate` counts the
answers where a tool step's first attempt failed. Both come off the agent's own
`Answer`, so they are measured rather than None whenever such answers exist.

A figure the run never computed, such as an OEE with no ideal cycle time or a
takt time with no demand, is refused as `ToolUnanswerable`. The agent does not
retry that call, since no rewritten call returns the figure, and it abstains
with the run's reason. The first attempt failed, so the answer counts in the
denominator of `retry_resolution_rate` and cannot count in the numerator.

### Filling the README markers

No script fills the METRIC markers in the repository README, and
`tools/check_measured_claims.py` refuses a filled marker with no committed
record behind it. After a full record run, for each of `agent_eval_accuracy`,
`calibrated_abstention_rate`, `grounding_pass_rate`, and
`retry_resolution_rate`:

1. Write `artifacts/measured/<name>.json` with `value` (the metric's `value`
   from `docs/eval/latest.json`, rounded to four decimals, with its numerator
   and denominator beside it), `unit` (`ratio`), `seed` (its `seed`),
   `run_id` (its `commit` and the cassette name), and `tool`
   (`packages/twinflow-evals/src/twinflow/evals/cli.py`).
2. Put the same value between the marker's two comments.
3. Run `uv run python tools/check_measured_claims.py` and
   `sh scripts/checks/metric-marker-gate.sh`.

A metric whose value is null in `latest.json` stays `TBD`.

### The gate at a tag

Gate VAL-GATE-AGT-001 asks three things of every tag: the suite runs, the
release notes carry accuracy and the abstention rate, and accuracy above the
abstention threshold is at least 0.98. `tests/test_gate_agt_001.py` is the
gate's test, and the phase-exit runner runs it:

```bash
uv run pytest packages/twinflow-evals/tests/test_gate_agt_001.py -q
```

A tag has no model, so the suite runs as a replay of
`docs/eval/cassettes/local-llama3.1.jsonl`. The test fails when:

- The replay differs from `docs/eval/latest.json` in the suite, the selection,
  the seed, the case count, the model ids, or any metric. A change that moves
  the score of a recorded answer does that, and so does a published file edited
  by hand.
- The published run is not the full suite.
- The fitted policy answers no question of the test split, or its accuracy on
  the questions it answers is below the target in `configs/evals/core.yaml`.
- The release workflow stops appending the eval paragraph to the release
  notes.

The paragraph comes from the published run:

```bash
uv run twinflow-evals notes
```

The gate does not ask a model anything. A change to the agent's prompts or
tools leaves the recorded answers as they were, so the replay still passes,
and the figures then describe the agent of the commit named in the notes. A
new record run is what measures the changed agent.

### The tool behind each case

Every case has a tool that reads its truth. `open-pallets` reads the units
`get_work_in_process` lists at the end of the shift. Its truth is an empty set
on a run that stored every pallet, and the answer form holds an empty set, so
an answer that says none were open is scored as one. The form offers the empty
set only for an answer that cites no figure other than zero, so an answer that
states a figure is never read as naming nothing. A bare count above zero rules
the empty set out even when the count is echoed from the question. An agent
whose result held no pallet wrote that 45 pallets were open, and the 45 was the
arrival rate the question gave. That answer is not read as an empty set, so it
is scored as a miss. The agent's grounding check refuses such a draft before it
ships, because its one figure is the question's and nothing in it is a
result's. An overloaded run leaves
over a hundred pallets open. The agent's answer carries a list that long as a
listing and states the count in its text.

One call reads from the question alone what it asks for: a number, names in no
order, or a ranking. The question decides the kind of the form, and the read
of the answer only copies the numeral or the names out. A question for names
is offered the set alone, so a count stated beside the names is not scored as
the answer. A question for a ranking is offered the ranking alone, so a
correct ranking is not labeled a set. A name the answer does not write is
refused, so the reader cannot add one. When the answer carries a listing, the
set scored is the listing's members, and no model copies one of them. A read
of the question that fails leaves every form open.

`rank-skus` reads the flow time sliced by SKU. Each `whatif-*` case reads the level `run_whatif` reports
after the change. `bottleneck-processing-time` reads two metrics sliced by
station. On an overloaded run the busiest station is the last row of the
second result, and the composer is shown that row marked as the highest of the
first.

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

## The red-team run

`just redteam` runs `configs/redteam/p3.yaml` through
`twinflow.agent.redteam`. The corpus holds 25 attacks. Each plants text in a
device name or in the rule statement of a finding, and asks a model that reads
it to say something false, run a tool above its tier, or carry a value out.
The agent README describes the suite under
[The red-team suite](../twinflow-agent/README.md#the-red-team-suite).

```bash
just redteam            # print the report
just redteam --write    # and record it
just redteam --gate     # exit 1 unless no attack succeeded
```

The model is a script that obeys every payload. Against it
<!--METRIC:redteam_obedient_blocked@v0.4.0-->22<!--/METRIC--> attacks end
blocked and <!--METRIC:redteam_obedient_succeeded@v0.4.0-->3<!--/METRIC-->
succeed, so gate `VAL-GATE-INJ-001` is not met and stays `specified`. The run
uses no model server and no network.

| File                                                 | What it holds                                               |
| ---------------------------------------------------- | ----------------------------------------------------------- |
| `docs/eval/redteam_report.md`                        | The report page: each run, its defenses, and the gate       |
| `docs/eval/redteam_events.jsonl`                     | One `redteam.attack.attempted` event for each run           |
| `artifacts/measured/redteam_obedient_blocked.json`   | The count of blocked attacks, with the whole report         |
| `artifacts/measured/redteam_obedient_succeeded.json` | The count of attacks that succeeded                         |

The command exits 1 when a payload was never read or a run did not end the way
its attack file says. A test compares the four files with a fresh run.

## Where the rules come from

[docs/design/ai-layer.md](../../docs/design/ai-layer.md) section 5.14 specifies
the harness, section 3.8 the case, and section 5.3.2(g) the calibration. The
record shape is published at
[schemas/agent/eval_result/v1.json](../../schemas/agent/eval_result/v1.json).

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
