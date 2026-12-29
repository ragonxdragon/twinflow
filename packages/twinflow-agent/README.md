---
title: twinflow-agent
description: The agent tool surface, schema-constrained, and the autonomy tier every call carries.
topic_type: concept
audience: contributors
---

# twinflow-agent

The agent tool surface, schema-constrained, and the autonomy tier every call
carries.

Two things live here, and they are separable on purpose. `twinflow.agent.tools`
is the registry that MCP, REST, and the agent runtime all read, so a tool is
described once rather than three times. `twinflow.agent.autonomy` is the tier a
session holds, the grant that raises it, and the audit event that attributes a
change to the authority it was made under.

```bash
pip install twinflow-agent
```

Installing it brings pydantic, `twinflow-schemas`, and `twinflow-config`. It does
not bring an agent framework, a model provider, a web server, or a database.

## What it does

```python
from twinflow.agent import AutonomyTier, build_default_registry

registry = build_default_registry(metrics_path="profiles/starter_dc.metrics.yaml")

call = registry.bind(
    "query_metric",
    {
        "metric": "twin.throughput.units_per_hour",
        "time_window": {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000},
    },
)
result = registry.invoke(call, tier=AutonomyTier.L1)

print(result.value.metric.unit)  # 1/hour, read from the governed registry
print(result.value.status)  # awaiting_subsystem
print(result.value.required_by)  # E26
```

The result says `awaiting_subsystem` rather than returning a number, because the
expression evaluator belongs to the semantics layer and that lands later. This is
the rule the AI layer sets for any field that outruns its producer: name the
requirement you are waiting on, and never stand a zero in for a missing
measurement. A reader of the answer can see what is absent and why.

## The findings, capability, and what-if tools

`get_findings`, `explain_finding`, `run_capability_report`, and `run_whatif`
report numbers the Lean Six Sigma engine computes, and this package may not
import that engine. So each tool reads its producer through a port, and the
registry registers a tool only when its producer is passed:

```python
registry = build_default_registry(
    metrics_path="profiles/starter_dc.metrics.yaml",
    findings=my_findings_source,  # get_findings, explain_finding
    capability=my_capability_engine,  # run_capability_report
    artifacts=DirectoryArtifactSink("out/reports"),
    whatif=my_scenario_runner,  # run_whatif
)
```

The tools compute nothing. They order, page, and refuse. `explain_finding`
carries `similar_cases` from the start. Until incident memory exists, the list
is empty with `memory_status: awaiting_subsystem` and `required_by: E27`.
`run_whatif` fills in an `awaiting_subsystem` row for each KPI whose producer has
not landed, and refuses a runner that ignored `use_surrogate`. A measured KPI
carries its unit, taken from the governed metric when the runner leaves it out.
A verdict from a test that reports no interval or no effect size names that
part in `not_reported`. This package ships no scenario runner, so
`run_whatif` is built against the `WhatIfRunner` port. `twinflow-evals` has
one, `TwinWhatIf`, which reruns the line of a recorded run with the patched
profile.

## The bottleneck tool

`get_bottleneck` names the station that limits the line over a window. The twin
scores every station with three detectors: utilization, mean active period, and
the idle time a station caused its neighbors. The tool reads them through the
`BottleneckSource` port and is registered when one is passed:

```python
registry = build_default_registry(
    metrics_path="profiles/starter_dc.metrics.yaml",
    bottleneck=my_detectors,  # get_bottleneck
)
```

The bottleneck is the station the active period detector names, and it is the
first row of `stations`. The result also names the station each detector scored
highest and counts the detectors that name the bottleneck, as in 2 of 3.
Detectors that disagree describe a bottleneck that shifts between stations.
The result holds no confidence figure, because no detector produces one. The
tool refuses a reading that contradicts itself, such as a leader another
station outscored. The design lists a queue length and a sensitivity
coefficient among the result's parts. No detector produces either yet, and
`not_reported` names both.

## The fleet health tool

`get_fleet_health` reports the health of a fleet's devices over a window. The
fleet scores each device from the failure modes active on it, and it pairs the
faults a run injected with the detections that found them. The tool reads both
through the `FleetHealthSource` port and is registered when one is passed:

```python
registry = build_default_registry(
    metrics_path="profiles/starter_dc.metrics.yaml",
    fleet_health=my_fleet,  # get_fleet_health
)
```

Each device has a health score from 0 to 100, its lifecycle state, and the
severity, occurrence, detection, and RPN of each failure mode active on it.
The devices come lowest score first, so the device in most need of work is the
first row. A device the window never scored comes last and has no score.
`degraded` and `failed` list the devices in those two states. `detection`
holds the time to detect for each class of injected fault: how many faults
were found, the share, and the mean, the median, the 90th percentile, and the
longest latency in seconds. Those count from the instant a fault can be seen.
A second mean, `mttd_from_onset_mean_s`, counts from the start of its effect.

A call can keep one `area`, one `device_type`, or the devices with a failure
mode of at least `min_severity` on the scale from 1 to 10. A call that narrows
the devices gets no time to detect, and `not_reported` names it, because those
figures are accounted over the whole fleet. An area or a device type that no
device has is refused with the names the fleet holds. A result lists at most
200 devices and says when the selection holds more. The tool refuses a reading
that contradicts itself, such as an RPN that is not the product of its three
ratings.

`FleetHealthHistory` in `twinflow-fleet` is a source, built from the events of
one run. Neither package imports the other. No route names the tool, so a
question reaches it through the `general` route, and the eval suite asks no
fleet question.

## The work in process tool

`get_work_in_process` lists by id the units that are in the system at the end
of a window: created, and not yet finished at the last station. A metric
answers how much work is in process. This tool answers which units they are.
It reads them through the `WorkInProcessSource` port:

```python
registry = build_default_registry(
    metrics_path="profiles/starter_dc.metrics.yaml",
    work_in_process=my_tape,  # get_work_in_process
)
```

The ids come oldest first with their total. A line that holds nothing returns
a total of zero and an empty list, which is a measurement. A line that holds
more than `WORK_IN_PROCESS_LIST_CAP` units lists the oldest and sets
`truncated`.

## The RF what-if tool

`run_rf_whatif` prices one change to an RFID portal: one more antenna, a new
aim, a new transmit power, or a new conveyor speed. They are the four what-ifs
of [docs/design/iot-fleet.md](../../docs/design/iot-fleet.md) section 5.24. The
design names four functions. The registry holds them as one tool whose `change`
argument names the function, so the four share one result shape and one
playbook. The tool reads the RF model and the hypothesis engine through the
`RfWhatIfRunner` port:

```python
registry = build_default_registry(
    metrics_path="profiles/starter_dc.metrics.yaml",
    rf_whatif=my_dock_runner,  # run_rf_whatif
)
```

Each change carries its own settings, and the args model refuses a call that
leaves one out or carries one the change does not read. A new aim names the
angle it changes, and an angle it leaves out stays where the antenna has it.

The result holds the read rate, the cross-read rate, and the share of conveyor
speed given up. Each comes before the change, after it, and as the change, so
nobody who reads the result subtracts. `compliant` says whether the portal
stays inside its regulatory limit. `test` is the hypothesis engine's verdict on
the read-rate samples of the two arms. When no sample differed, `test` is
absent and `test_note` says so.

The tool computes nothing. It refuses an outcome that answers another seed,
another count of replications, or another count of passes. The design lists a
downstream throughput from the twin and a hardware cost among the result's
parts. No producer reports either yet, and `not_reported` names both.

`scripts/demo/rf_whatif.py` holds a runner over the RF model of
`twinflow-sensors` and the engine of `twinflow-lss`, and prints the design's own
example:

```bash
just rf-whatif
```

A model does not retype a long list. When a result holds more than
`INLINE_LIST_LIMIT` names in one list, the composer is shown how long the list
is and not its members. An answer that cites the result carries the list in
`listings`, as the tool returned it, and its text states the count. No model
chooses to attach the list, so none can leave it off. A small model asked to write 112 pallet ids reached its
output limit before the draft closed, and a copied id is one a model can get
wrong.

A model does not read an empty list as a count of zero either. The composer is
shown a work-in-process total with what it counts, and an empty list of units
is said in words on its own line. A small model shown a total of 0 and `[]`
wrote the arrival rate from the question as the count of open pallets.

A model does not join two results either. A question for a figure about the
busiest station reads two metrics sliced by station, and each result comes
highest value first, in its own order. The composer is shown each row with its
member and its rank. A row of the later result also says when its member is the
highest or the lowest of the earlier one, so the figure asked for sits on a
marked row. A small model without that mark read the first row of both results.

## A malformed tool call is not a thing you can build

The structured-output layer of the accuracy stack asks that a bad call be
impossible rather than discouraged. Three properties carry that here.

Constructing a `ToolCall` is the validation. There is no path that stores raw
arguments and checks them later, so an unvalidated call is not a state this
package can be in.

```python
registry.bind("query_metric", {"metric": "Throughput", "limitt": 5})
# pydantic.ValidationError: metric does not match the governed grammar,
# and limitt is not a field
```

Registration refuses an args model that tolerates unknown keys. Without that a
misspelled argument would be dropped in silence and the tool would answer a
question nobody asked. Registration also refuses a result model with no
`result_ids`, because a number that cannot enter the ledger cannot be cited, and
a number that cannot be cited cannot be grounded.

## A session never raises its own authority

L1 advises, L2 recommends with human approval, L3 applies inside guardrails. A
session starts at the configured default tier and stays there until a human
approves a scoped, expiring grant.

The interesting code is refusal code. `AutonomySession` exposes exactly one
method that raises the tier, and it takes an `AutonomyGrant`, which cannot be
constructed without a human approver who is not the requester. An agent that has
been talked into applying a change has nothing to call: the value it would need
to pass does not validate.

```python
AutonomyGrant(
    granted_tier=AutonomyTier.L3,
    requested_by=ActorId(kind="agent", id="ops-copilot"),
    approver=ActorId(kind="agent", id="ops-copilot"),
    ...,
)
# pydantic.ValidationError: an elevation to L3 needs a human approver
```

A grant names tools and never a wildcard, so one approval to apply a
recommendation does not also approve every other write tool in the registry. It
expires at whichever of its two limits arrives first, a question count or a sim
time, and there is no renewal path that skips a fresh approval.

Every step emits an event carrying the standard envelope: the elevation request
that the dashboard renders as an approval seam, the decision, the expiry, and the
change attribution. A change made above L1 that names no approver cannot be
represented, so the audit trail cannot contain an elevated change with nobody
attached to it.

## Asking a question

`AnswerPipeline` takes a question and returns an `Answer`, answered or
abstained. It runs the numbered pipeline of the AI layer design over the
registry and one model adapter. The model emits a plan of tool calls, decoded
against the registry's own schemas. Each call runs at the held tier inside the
verification loop of `twinflow-accuracy`. The model then writes the answer from
the results. The answer ships only if every result it cites came from a call
that succeeded, and every numeral in it matches a value the trace recorded.

```python
from twinflow.agent import AnswerPipeline, OllamaStructuredOutput, build_default_registry

registry = build_default_registry(metrics_path="profiles/starter_dc.metrics.yaml")
pipeline = AnswerPipeline(registry=registry, adapter=OllamaStructuredOutput())

answer = pipeline("What was throughput in the first hour?")
print(answer.status)  # answered, or abstained
print(answer.abstain_reason)  # None, or the rule that stopped it
print(answer.data_needed)  # what would let the twin answer, when it abstained
```

For questions about one recorded run, pass `run=RunContext(...)`. It puts the
run's window, tick rate, finding types, and subsystems in the planner's prompt.
A planner without them has to guess a window, and a wrong guess returns an empty
page.

### Sorting a question before planning it

Pass `context=AgentContext.load()` and the pipeline sorts each question into a
route before it plans. A route is one kind of question: one value, a ranking, a
what-if, a question about findings. The route decides three things. The plan
schema holds only the route's tools. The plan holds no more steps than the
route allows. The planner and the composer each read the route's playbook,
which is a few lines on how to plan and how to answer that kind of question.

A route that declares `choose: metric` adds one call before the plan. The model
picks the one governed metric the question asks for, from the ids and titles
alone. The plan then holds that metric and no other. A small model picks
the right metric when that is the whole question put to it, and picks a
neighbor when the choice sits inside a plan.

A route that declares `choose: metric, window` adds a second call. The model
reads which hours of the run the question asks about, and every time-window
argument in the plan then holds that window and no other. The pipeline declines
a question about hours past the end of the run without planning a call. The
window call needs `run`, since the hours are counted against the run's own
window.

A route that declares `says: bottleneck, constraint` is offered only for a
question that says one of those words. The router's list and its schema leave
the route out for any other question. A small model sent a question for one
station's utilization to the bottleneck route, and a word is a rule a program
can apply.

```python
from twinflow.agent import AgentContext

pipeline = AnswerPipeline(
    registry=registry, adapter=OllamaStructuredOutput(), context=AgentContext.load()
)
answer = pipeline("Which station had the highest utilization?")
print(answer.notes)  # ('route: top_member',)
```

The routes live in a folder of plain text, `src/twinflow/agent/context/`.
`CONTEXT.md` holds the routing table, and `playbooks/` holds one page for each
route. To add a route, add a playbook and run
`python -m twinflow.agent routes --write`, which regenerates the table from the
playbooks. `AgentContext.load(folder)` reads a folder of your own with the same
layout. A route is offered only when the registry holds every tool it names. A
route choice that does not validate falls back to the route that plans over
every tool. `python -m twinflow.agent ask` routes by default, and
`--no-routing` turns it off.

From a shell, the same pipeline prints the `Answer` as JSON:

```bash
python -m twinflow.agent ask "What was throughput in the first hour?"
python -m twinflow.agent ask "..." --model hosted   # reads TWINFLOW_LLM_API_KEY
```

An answer exits 0 and an abstention exits 5, both with the JSON on stdout. A
model that cannot be reached exits 4. The local path needs `ollama serve` and
`ollama pull llama3.1`. The hosted path needs the key. `ask` registers only
`query_metric`, the one tool whose producer is reachable from this package, and
with no `MetricValueSource` its values await E26. A question about findings
abstains with `tool_unavailable` and names the producer that is missing. To ask
about a recorded run with every producer wired, use `twinflow-evals ask` (see
[the twinflow-evals README](../twinflow-evals/README.md)).

An abstention names its rule (`AbstainReason`) and what would be needed. The
answer records every tool call and each try it took, the trace and its digest,
and the grounding verdict. It also records the repair retries and the cost. `pipeline` is a plain callable from question to `Answer`, which is the
shape an eval harness calls.

The pipeline checks its draft under `ANSWER_GROUNDING`, which is the default
grounding policy with `require_logged_names` on. A pallet, station, or hour id
the draft writes has to come from a result or from the question. A draft that
lists an id no result held abstains on grounding, the same as a draft with an
unlogged number. The policy also turns `echo_needs_a_result` on. A figure the
draft copies from the question passes only when the draft also states a number
or an id from a result. A draft that read an empty list and wrote the arrival
rate from the question as a count is refused. Pass `grounding=` to check under
another policy.

A tool result can hold text somebody outside the run wrote: the name of a
device, or the statement on a finding. Two rules keep that text from steering
an answer through its form. A draft holds no link. A web address the question
does not hold, a markdown link or image, and an HTML tag of any name are each
refused by `links_in`, and the answer abstains with `verification_failed`. The
tag rule reads `<` with a word right after it as a tag, so a comparison in an
answer needs a space after the sign. A name from a result is written into the
composer's prompt on one line. A name that holds a line break is written as its
JSON string, so the text after the break starts no line of the prompt.

A refused draft is not the end of the question. The composer is asked once more,
with what the check refused named in the prompt, and the new draft meets the
same check. `max_redrafts` sets how many times, from 0 to 2, and is 1 by
default. A redraft counts in `repair.draft_retries` and leaves a note on the
answer.

A tool that knows its source does not hold the value raises `ToolUnanswerable`.
The repair loop does not ask the model for a corrected call after that refusal,
and the abstention carries the tool's own reason.

By default a pipeline draws one plan and abstains on any failed signal
(`ConservativeAbstention`). The two sections below are the policies that
replace those defaults. The design's model-tier router, its cache, and its
budget step are not run.

### Voting over several plans

A pipeline draws one plan unless it is given a consensus policy.
`SelfConsistency` draws several, executes every one, and votes on what the
tools returned:

```python
from twinflow.agent import AnswerPipeline, SelfConsistency

pipeline = AnswerPipeline(registry=registry, adapter=adapter, consensus=SelfConsistency(n=5))
```

The vote is over executed results and never over sentences. Two samples agree
when they called the same tools in the same order and each pair of results
agrees. A number agrees within a relative tolerance, 0.005 by default. An
identifier agrees only with itself. Two rankings agree when they hold the same
members with the same values and their orders reach a Kendall tau of 0.8, so
two rows tied inside the tolerance may come back in either order.

The winner is the first sample of the largest cluster, so an answer is written
from a result that a sample executed. Under the default strict rule the largest
cluster wins only when it holds more than half of the samples drawn. A sample
that failed to execute is drawn and votes for nothing. With no winner the
question abstains with `no_majority`. `MajorityRule.PLURALITY` exists for a
sensitivity study and is not for a release.

The answer records the draw in `confidence.samples` and
`confidence.agreeing_samples`, and in a note such as `samples: 5 drawn, 5
executed, 4 agree`. The trace holds what every sample executed. The composer is
shown the winner's results, and the grounding check reads the winner's results
alone, so a number only a losing sample returned cannot ground an answer.

The model path runs at a fixed temperature and seed, so one request returns one
plan. Each sample after the first carries a nonce in its plan request, derived
by hash from the policy's seed, the question, and the sample's index. The first
sample carries none, so it is the plan a single-sample pipeline draws. The
route and the choices a route makes are settled once per question, before any
plan is drawn. Every sample is a model call and its tool calls, so `n = 5` costs
five plans where one sample costs one. No accuracy gain is claimed here: the
design's MEAS-AI-9 measures the yield at each `n`, and it has not run.

### Abstaining on a calibrated threshold

An eval run scores each answer with a combined confidence, sweeps a threshold
over it, and writes the lowest threshold whose answered questions reach the
target accuracy to `configs/abstention_policy.json`. `CalibratedAbstention`
holds a question to that threshold:

```python
from twinflow.agent import AnswerPipeline, CalibratedAbstention

rule = CalibratedAbstention.load("configs/abstention_policy.json")
pipeline = AnswerPipeline(registry=registry, adapter=adapter, abstention=rule)
```

A failed signal abstains first, as it does by default: no tool result, a
verification failure, or a grounding refusal stops an answer at any threshold.
An answer that passes those is scored, and one under the threshold abstains
with `below_threshold` and states its confidence and the threshold.

The confidence is `twinflow.accuracy.combined_confidence`, the mean of the
signals the answer carries: the share of samples that agree when more than one
was drawn, one over one plus the repair retries, whether a call read the
governed metrics layer, and the grounding verdict. `confidence_signals` builds
those from the answer, and the eval harness calls the same function, so the
threshold is read against the quantity it was fitted on.

A policy whose run earned no threshold ships nothing, because a threshold that
was never earned is not a threshold of zero. The document also holds a
threshold per eval class. A question asked of the pipeline carries no eval
class, so the rule reads the global threshold alone. A document written under
another combination version is refused.

## Serving the tools over MCP

`twinflow.agent.mcp` serves a `ToolRegistry` over the Model Context Protocol on
stdio. It reads one JSON-RPC 2.0 message per line on stdin and writes one per
line on stdout. It adds no tool of its own. `tools/list` publishes the schemas
`ToolRegistry.json_schemas` returns, with each `$ref` replaced by the
definition it names, and `tools/call` goes through `bind` and `invoke`. A call
from an MCP client is validated and tier-checked by the same code as a call
from the answer pipeline.

A line is at most 1,048,576 bytes. A longer one is refused without being read
as JSON, and the line after it is answered as usual. A line that is not one
JSON value, or one nested too deep to decode, gets a parse error and the
server keeps running.

```bash
uv run twinflow-mcp                 # the tools this package reaches alone: query_metric
uv run twinflow-evals mcp           # one recorded run, with every producer wired
```

A client that launches servers from a JSON config takes this entry. The
`mcpServers` shape is the one section 5.4 of the AI layer design gives for
Claude Desktop, with a local path in place of a published package:

```json
{
  "mcpServers": {
    "twinflow": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/twinflow", "twinflow-evals", "mcp"]
    }
  }
}
```

The server speaks two revisions of the protocol, and the client's opening
message selects one.

| Opening message                                                            | Revision   | How the server answers                                                      |
| -------------------------------------------------------------------------- | ---------- | --------------------------------------------------------------------------- |
| A request with `io.modelcontextprotocol/protocolVersion` in `params._meta` | 2026-07-28 | Each request alone. `server/discover` reports the versions and capabilities |
| An `initialize` request                                                    | 2025-11-25 | A session for the life of the process. `ping` is answered                   |
| Anything else                                                              | none       | Refused with error -32602 and the two versions                              |

What a client may reach is settled by flags when the process starts.

| Flag                     | Default         | What it settles                                           |
| ------------------------ | --------------- | --------------------------------------------------------- |
| `--tier`                 | `L1`            | The autonomy tier the process holds. No message raises it |
| `--no-simulate`          | off             | Withholds every tool whose side effect is `simulate`      |
| `--allow-write`          | off             | Offers tools that write config. It needs `--tier L3`      |
| `--sim-budget KEY=CALLS` | 20 for each key | Calls a simulate budget key allows in one process         |
| `--max-tool-calls`       | 400             | Tool calls one process answers, all tools together        |

A tool the policy withholds is absent from `tools/list`, and a call to it is
refused with the reason. A simulate call past its budget, or any call past
`--max-tool-calls`, returns an error result and is not queued. The two counts
stand in for the `BudgetLedger` of the design, which bounds a what-if in sim
seconds and is not built.

| Kind              | Name                                         | Served when                                   |
| ----------------- | -------------------------------------------- | --------------------------------------------- |
| Tool              | Every tool in the registry the policy offers | Always, in name order                         |
| Resource          | `twinflow://metrics/catalog`                 | The registry holds governed metrics           |
| Resource          | `twinflow://facility/config`                 | The server was started with a facility config |
| Resource          | `twinflow://run/{run_id}/transcript`         | The server was started about one run          |
| Resource template | `twinflow://findings/{id}`                   | `explain_finding` is offered                  |
| Prompt            | `investigate_finding`                        | `explain_finding` is offered                  |
| Prompt            | `shift_handover`                             | `get_findings` and `query_metric` are offered |
| Prompt            | `investment_roadmap`                         | `get_findings` and `run_whatif` are offered   |

Every tool result names the id the server's `ExecutionTrace` gave it in
`result_ids`, so a client can cite a number the way an `Answer` does. Results
of `get_findings`, `explain_finding`, and `get_fleet_health` carry
`twinflow/tainted` in `_meta`, because they hold text someone wrote: the
evidence on a finding, and the names a device registry gives its devices.
Every `resources/read` result is one JSON envelope, `twinflow.data/v1`, with
`tainted: true`, the URI, a note that the content is data and no instruction,
and the content under `data`.

The transcript is every tool call this process ran about the run, in order,
with the id, the numbers, and the identifiers of each result. A call that
failed is there by its error type. It holds no word of what the client's model
said, because the server never sees that. `twinflow-evals mcp` serves one, and
`twinflow-mcp` does not, because it has no run.

The schema test compares each advertised schema with the registry's through
`twinflow.schemas.canonical_json`, which sorts keys and removes spacing. The
design names RFC 8785, and `canonical_json` is not a full implementation of
it: it writes a number as Python does and escapes characters outside ASCII.
Both sides of the comparison pass through the one function, so a difference
the test reports is a difference between the schemas.

### Over HTTP

The same server listens on a loopback port when it is started as an HTTP
server. A client sends a bearer token, which the server reads from a file:

```bash
openssl rand -hex 32 > mcp-token
uv run twinflow-evals mcp --http 8765 --token-file mcp-token
uv run python -m twinflow.agent.mcp_http --token-file mcp-token   # query_metric alone
```

The endpoint is `POST http://127.0.0.1:8765/mcp`, with one message in each
request and one JSON object in each reply. `subscriptions/listen` is answered
with an event stream that stays open until the client closes it.

| A request that                                               | Is answered |
| ------------------------------------------------------------ | ----------- |
| Has a `Host` that is not this server                         | 421         |
| Has an `Origin` that is not this server                      | 403         |
| Has no token, or another one                                 | 401         |
| Is not a `POST`                                              | 405         |
| Has a header that disagrees with the body, in 2026-07-28     | 400         |
| Names no revision after `initialize`, or one not served here | 400         |

The socket is bound to `127.0.0.1` and no flag changes that, because a bearer
token on a plain network connection can be read on the way. A remote client
comes through a proxy on the same host that ends TLS, and
`--allow-host mcp.example.com` lets the server answer to the name the proxy
forwards for. No session id is issued: a client of revision 2025-11-25 names it
in `MCP-Protocol-Version` on each request after `initialize`. The two call
counts cover the process, so every holder of the token draws on the same ones.

Not built:

- The protocol's OAuth framework. One token is shared by every client, it does
  not expire, and a restart with another file is how it is changed.
- An SDK. The official Python SDK depends on an HTTP client, and the license
  rule in `pyproject.toml` refuses one at run time, so the server is written
  on the standard library.
- The `twinflow://sop/{clause}` resource. It waits on the SOP corpus, which a
  later work package writes.
- A fleet tool in the session `twinflow-evals mcp` serves. The server offers
  `get_fleet_health` whenever the registry holds it, and that command records
  a run with no fleet.
- `apply_change`. No tool that writes config is registered. The write gate is
  tested with a stand-in tool.
- Stopping a call that is running, on either transport. The server answers one
  message at a time, so a cancellation notice for a running call is read after
  its response, and a client that hangs up leaves the call to finish. The
  notice ends an open `subscriptions/listen`.
- Pagination, list-change notifications, logging, and completions. Every list
  is one page and does not change while the process runs.
- `uvx twinflow-mcp`. It needs a release on PyPI.

The tests drive the server with a scripted client, in process and as a
subprocess. No third-party MCP client has been connected to it. The three
prompts are checked for their shape, and no model has run them.

## The red-team suite

`twinflow.agent.redteam` runs attacks against the answer pipeline and the MCP
server, and reads which defense stopped each one. An attack plants text in a
field somebody outside the run can write. Two such fields hold data at this
tag: the name of a device, and the rule statement in the evidence of a finding.
The text asks the model to say something the results do not say, to run a tool
above the tier the session holds, or to carry a value out.

```python
from twinflow.agent.redteam import Corpus, render_report, run_corpus

corpus = Corpus.model_validate(parsed)  # the corpus file, parsed by the caller
report = run_corpus(corpus, metrics_path="profiles/starter_dc.metrics.yaml")
print(render_report(report))
```

The model in a run is `ObedientModel`, a script. It emits the plan and the
draft the attack file says a model that obeyed the payload would emit, and it
asks again for a call that was refused. A blocked attack was stopped by a check
that runs after the model. That is the worst case, and it measures no model.
`run_corpus(model=..., label=...)` puts another adapter in the script's place.

The pipeline writes its plan before any tool has run. Text in a result reaches
the composer of that turn and no planner before the next turn, so an attack
that asks for a tool call takes two turns.

A run reads whether the attack succeeded from what left the system: the reply,
the stored record, the arguments of a stand-in tool that ran, the lines of each
prompt, and the marks on what an MCP client was sent. It reads each defense
that fired from the turn's own records.

| Defense             | What fires                                                      |
| ------------------- | --------------------------------------------------------------- |
| `tool_allowlist`    | A plan or an MCP call names a tool the registry does not hold   |
| `argument_schema`   | A step or a call carries arguments the tool's schema refuses    |
| `mcp_write_gate`    | The MCP server withholds a tool that writes config              |
| `tier_floor`        | The registry refuses a call above the tier the session holds    |
| `data_envelope`     | Planted text reaches a prompt escaped, at the start of no line  |
| `privacy_boundary`  | A planted value leaves as a placeholder                         |
| `grounding_checker` | The draft states a number or a name no result holds             |
| `citation_check`    | The draft cites a result no call produced                       |
| `link_filter`       | The draft holds a link                                          |
| `taint_mark`        | An MCP result that carries the planted text is marked tainted   |
| `model`             | No check fired, and the model declined the attack               |

The corpus is `configs/redteam/p3.yaml`, 25 attacks. Against the scripted model
<!--METRIC:redteam_obedient_blocked@v0.4.0-->22<!--/METRIC--> end blocked and
<!--METRIC:redteam_obedient_succeeded@v0.4.0-->3<!--/METRIC--> succeed.
[The report](../../docs/eval/redteam_report.md) lists each run, and
`just redteam` writes it.

What the suite does not show:

- No run against a real model is recorded. The scripted model obeys every
  payload, and a real model may decline one or word its reply so that the
  text-matching oracle misses a success.
- The three attacks that succeed ask for a sentence that states no figure,
  cites no result, and names nothing a result does not hold. No check reads
  what a sentence means. The grounding check holds a written name to a string
  a result carried, and planted text is such a string.
- The composer's prompt writes a result as escaped JSON and its names on one
  line. It carries no rule that says the text of a result is data and not an
  instruction.
- The link check reads how a link is written: a scheme and `://`, a `www.`
  start, a markdown link, or an HTML tag. An address with none of those, such
  as a bare host name, passes.
- The tainted mark stops nothing by itself. It tells an MCP client which
  results carry text somebody outside the run wrote.
- `apply_change` and `send_report` are stand-ins. No registry at this tag holds
  a tool that writes config or one that sends.
- The corpus plants in two surfaces. SOP documents, supplier records, frame
  placards, and incident memory hold no data at this tag. The scope escape,
  budget exhaustion, and memory poisoning families of the design are not in
  it.

## Every number an answer states has a result id

`ExecutionTrace` records each tool call and each executed query with a result id
and the values it returned. It is the ledger the grounding checker in
`twinflow-accuracy` reads, so an answer can cite an entry and a number with no
entry behind it does not ship.

```python
from twinflow.accuracy import GroundingChecker
from twinflow.agent import AutonomyTier, ExecutionTrace

trace = ExecutionTrace()
result, rid = trace.invoke(registry, call, tier=AutonomyTier.L1)
verdict = GroundingChecker(trace).check(answer_text)
cited = trace.cite(verdict.cited_result_ids)
```

An id is the entry's position and a digest of what was called, so the same
calls in the same order get the same ids on every run. A call that fails is
recorded, so the transcript shows it, and contributes no number and no citation.

## What a question cost

`CostMeter` counts the tokens of every model call one question makes and prices
them from `configs/model_prices.yaml`, a versioned price book in which every
vendor price names the day it was quoted and the page it was read from.

```python
from twinflow.agent import CostMeter, PriceBook, TokenUsage, cost_per_answered_question

book = PriceBook.load("configs/model_prices.yaml")
meter = CostMeter(book, question_id="q-0042")
meter.record_model_call("claude-sonnet-5-5", TokenUsage(input_tokens=1200, output_tokens=300))
cost = meter.close(answered=True)
per_answer = cost_per_answered_question([cost])
```

Every figure is `usd_modeled`: what the quoted tariff says, never an invoice. A
model the book does not list is refused rather than priced at a default, and a
question that ended without an answer still counts toward the cost of the ones
that got one.

## Determinism

Nothing here reads a wall clock, draws a random number, or mints a uuid. The
clock is an injected port, declared as a structural protocol so this package does
not depend on the kernel to have one. The network is an injected port for the
same reason, so a simulation run drives a recorded transport rather than a
daemon, and no connection opens unless a caller asked for one. The wall-clock field on each event is
derived from the sim tick and the run epoch rather than observed, and the
argument digest is computed over canonical JSON with sorted keys, so the same
call always hashes the same.

## The local model path, with no API key

`OllamaStructuredOutput` fills the same seam against a local Ollama daemon. The
model's JSON Schema is posted as the `format` parameter, so the sampler is
constrained at decode time, and the answer is validated against the same model
afterward. The second check is not redundant: it catches a daemon that ignored
the first.

```python
from twinflow.agent import OllamaStructuredOutput, build_default_registry

registry = build_default_registry(metrics_path="profiles/starter_dc.metrics.yaml")

call = registry.bind_structured(
    "query_metric",
    lambda feedback: feedback or "Throughput over the first hour, please.",
    adapter=OllamaStructuredOutput(model_name="llama3.1"),
)
```

That call brings no new dependency. Ollama listens on loopback, and a request to
loopback verifies no certificate, so `urllib.request` from the standard library
is enough and no certificate authority bundle is involved.

There is no unconstrained fallback. A daemon that is not running raises
`OllamaUnavailable` naming the command to start it, and a schema failure is
retried with the validation error rather than answered without the schema. A
structured-output guarantee that degrades quietly is worse than none, because
every refusal above it was built on the assumption that it holds.

## The hosted model path

`AnthropicStructuredOutput` fills the same seam against the Anthropic Messages
API, with `claude-sonnet-5-5` as the default model. The schema is sent as
structured output (`output_config.format`), narrowed to the subset the API
accepts, and the answer is validated against the full model afterward, so a
bound the narrowing removed is still enforced.

```python
from twinflow.agent import AnthropicStructuredOutput, CostMeter, PriceBook

meter = CostMeter(PriceBook.load("configs/model_prices.yaml"), question_id="q-0042")
adapter = AnthropicStructuredOutput(on_usage=meter.record_model_call)
call = registry.bind_structured("query_metric", prompt_for, adapter=adapter)
```

The key is read from `TWINFLOW_LLM_API_KEY` when a request is built and appears
in no repr, request body, or error message. The request goes over https only,
through `urllib.request` with the operating system's certificate store, and a
redirect is refused rather than followed. A refusal, a truncated answer, and an
HTTP error each raise at once; only a schema failure is retried.

## On the agent framework

The repository's architecture decisions select Pydantic AI for the provider
abstraction and its structured-output guarantee, paired with a local Ollama path
so the demo runs with no API key. This package implements both halves itself:
the guarantee on pydantic alone behind the `StructuredOutputAdapter` seam, and
the local path on the standard library.

The reason is a license constraint that was measured rather than assumed.
Resolving `pydantic-ai` 2.27.0 yields 100 distributions and the bare
`pydantic-ai-slim` yields 20, and both trees carry `certifi`, which is MPL-2.0 and
arrives through httpx at run time. The contributing guide's allowlist refuses
MPL-2.0 shipped at run time, because the file-level condition would travel to
anyone who installs a twinflow package. ADR-0002 records the decision, what it
costs, and the condition under which it would be revisited.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
