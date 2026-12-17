---
title: ADR-0004 The agent sorts a question into a context route before it plans
description: Adds a context folder of routes and playbooks that narrows each plan to one kind of question, and builds no model-tier router and no eval-class classifier.
topic_type: concept
audience: contributors
---

# ADR-0004 The agent sorts a question into a context route before it plans

## Status

`accepted`, 2026-12-17.

## Context

Section 5.1 of `docs/design/ai-layer.md` gives the answer pipeline a second
step, "Classify and route". A cheap classifier assigns a `question_class` from
the eval taxonomy, and the router (E45) picks the cheapest model tier whose
recorded eval accuracy for that class clears the policy bar. Neither half
existed in this tree. `AnswerPipeline` went from the question to a plan over
every registered tool, with one prompt that held every rule for every kind of
question.

That shape fails with the local model decision D10 requires the no-key demo to
run on, an 8B model at 4-bit quantization. Three failures were reproduced with
the model's own requests and replies on the page, each on a question the tools
can answer.

1. Given every tool, the model plans to the step limit. It adds calls the
   question did not ask for and filters it invented. One of those calls is
   refused, and a refused step ends the answer.
2. Inside a plan, the model picks a neighbor of the metric the question asks
   for. Asked for the takt time, it plans a throughput metric under four
   wordings of the plan prompt. Asked only which metric the question names, with
   the ids and titles in front of it, it picks the takt metric.
3. Inside a plan, the model writes the whole-run window whatever hours the
   question names. A question about an hour the run never reached then comes
   back answered, which is the worst outcome the pipeline has.

Four things constrain the answer.

Every model call is schema-constrained and validated a second time, per
ADR-0002. A classifier has to be one more call of that kind, and never a
free-text call whose answer is parsed.

The eval taxonomy is not a usable class set for the agent. Its classes say how
a case is scored: `adversarial`, `abstain_required`, `multi_hop`. They do not
say which tools a question needs, and a deployment that asks its own questions
has no such classes. An agent that sorts by them is fitted to the suite that
grades it.

The model-tier router needs recorded accuracy for each class on more than one
tier. One local model has been run through the suite, so the router has nothing
to choose between.

A deployment registers tools of its own. The rules for a kind of question need
a home a deployment can add to without editing this package.

## Decision

The pipeline sorts each question into one route of a context folder before it
plans. The folder ships in `twinflow-agent` as `context/CONTEXT.md`, the
routing table, and `context/playbooks/<route>.md`, one file to a route. A
playbook's front matter declares the route: the questions that take it, one
example, the tools its plan may hold, and the most steps. It also names what
the pipeline settles in a call of its own before the plan, which is the metric,
the time window, or neither. Its body holds a few lines for the planner and a
few for the composer.

The model that plans also makes the choice, as a schema-constrained call that
restates what the question asks for and then names a route. The plan schema is
then narrowed to the route's tools, its step bound,
the chosen metric, and the chosen window, so a plan outside the route cannot be
decoded. Exactly one route holds every tool. It is the route a question takes
when no other fits, and the route the pipeline takes when the choice does not
validate. Routing is on when a pipeline is given a context and off otherwise.
The model-tier router, its cold-start rule, and `agent.route.selected` stay
unbuilt.

## Alternatives considered

| Alternative                                                                 | Why it lost                                                                                                                                                                           |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Keep one plan prompt and add the missing rules to it                        | The three failures above happened with the rule already in the prompt. A longer prompt gives a small model more to skip, and the plan schema still admits every tool and every window |
| Classify into the eval taxonomy's `question_class`, as section 5.1 words it | The classes describe scoring, not tools. Routing by them answers the test in the prompt, and a deployment's questions have no such class                                              |
| Sort the question in code, by keyword or pattern                            | It costs no model call and repeats exactly. It breaks on a rephrased question, and each new tool means new matching code in place of a new file                                       |
| Build the E45 model-tier router now                                         | It selects on recorded per-class accuracy across tiers, and one tier is recorded. A router with one choice is a constant                                                              |
| Let the model call one tool at a time and read each result before the next  | Section 5.1 fixes plan-then-execute so a plan is validated whole before anything runs. A loop also spends a model call on every step, and the local model is slow                     |
| Hold the routes as Python constants                                         | A deployment adding a route would patch the package. A folder is data, and `AgentContext.load(folder)` reads one a deployment owns                                                    |
| Read the front matter with a YAML library                                   | The files are this package's own and their shape is fixed. A parser of `key: value` lines is a few lines, and a library is a dependency for the sake of a few keys                    |
| Run a larger local model and leave the pipeline alone                       | The narrowing costs a larger model nothing and the three failures are cheaper to make impossible than to make unlikely. The demo also has to run on the hardware a reader has         |

## Consequences

What this buys. A question about one number cannot be planned as a what-if,
because the schema the decoder is held to has no what-if member. The same holds
for a metric the question did not ask for and a window it did not name. The
planner reads one short playbook in place of every rule. A question about hours
past the end of the run is declined before any call is planned. The answer's
notes carry the route, the metric, and the window, so a reader of one answer
sees how its question was sorted. The rules for a kind of question live in one
file, and the table in `CONTEXT.md` is generated from those files. A pipeline
with no context behaves as it did.

What it costs. A routed question spends one to three more model calls before
its plan: the route, then the metric and the window on the routes that ask for
them. On the local model each call is slow, so a routed answer takes longer.

A wrong route is a wrong plan space. A question sorted into the wrong route
cannot reach the tool it needs, and nothing in the pipeline detects that. It
ends as an abstention, or as a confident answer to a different question. The
unrouted pipeline had more ways to fail and this one way it did not have.

The choice depends on wording. The router reads each route's description and
example, and an edit to either one moves questions between routes. Adding a
route can take questions from a route that used to answer them. No test holds
the routing of a given model, because a test of that needs the model.

The playbooks were written while reading failures on the quick subset of the
eval suite. Each example is a question about another facility, and none is an
eval question. The kinds of question are still the kinds that subset holds, so
a score on that subset overstates what the routes do for a question of some
other kind.

The window choice counts hours from the start of the run. A run a few minutes
long, or many days long, is awkward to ask about in that unit.

Section 5.1 and the code now differ on what a class is. The design's class
comes from the eval taxonomy. The built one is a route of the agent's own.

The obligation this creates. The recorded demo answers are keyed by the whole
request, so an edit to a playbook, a route description, or a prompt is a miss
on replay until the answers are recorded again. An example in a playbook is
never a question from the eval suite.

The strongest argument against this decision. It is prompt engineering for one
small model. A capable hosted model plans correctly over every tool, and for it
the extra calls are cost with no return. The routes also freeze a guess about
which kinds of question exist, and a question that fits none is planned by the
fallback, which is the pipeline this record set out to improve.

The reply is that routing is a constructor argument. A deployment with a model
that does not need it passes no context and pays nothing. The fallback is no
worse than what stood before, and the narrowing on the other routes is what
turns the three failures in the context section from unlikely into
undecodable.

Either of two changes reopens this decision. The first is the E45 router
landing, since it needs a class for each question, and that class is either
these routes or a replacement for them. The second is a recorded eval run in
which a model scores lower routed than unrouted, which would make the context
a cost for that model.

## Validation

`packages/twinflow-agent/tests/test_routing.py` holds the folder.
`test_the_routing_table_in_context_md_is_the_one_the_playbooks_generate` fails
when `CONTEXT.md` and the playbooks disagree.
`test_the_shipped_context_loads_with_one_fallback_route` and
`test_every_shipped_route_names_designed_tools_and_fits_a_plan` hold the
fallback rule and the step bound.
`test_a_folder_that_breaks_a_rule_is_refused_naming_it` holds the refusals.

`packages/twinflow-agent/tests/test_answer.py` holds the narrowing. The schema
rejects a scripted plan that names a tool outside its route, a metric other
than the chosen one, or a window other than the chosen one. A route choice that
does not validate takes the fallback.

`test_no_route_example_is_an_eval_question` in
`packages/twinflow-evals/tests/test_agent_answerer.py` compares every shipped
example with every question in the suite.

The recorded demo answers are held by `tests/test_build_replay.py`, which
replays them and fails on a request the recording does not hold.

One thing nothing holds. Whether the router sorts a question correctly depends
on the model, and no check in the build runs a model. The eval suite measures
the result end to end, and a routing regression shows there as a lower score
and nowhere earlier.
