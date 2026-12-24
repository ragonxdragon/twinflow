---
title: Agent context
description: The routing table the answer pipeline sorts a question by before it plans a tool call, with one row for each playbook.
topic_type: reference
audience: contributors
---

# Agent context

The answer pipeline sorts each question into one route before it plans. The route decides which tools the plan may hold, how many steps it may hold, and which playbook the planner and the composer read. A route may also have the pipeline choose the metric in a call of its own, before the plan.

## Layers

| Layer     | Where                         | What it holds                                                                    |
| --------- | ----------------------------- | -------------------------------------------------------------------------------- |
| Routing   | this page                     | Which playbook a question loads                                                  |
| Playbooks | `playbooks/`                  | How to plan and how to answer one kind of question                               |
| Run facts | `RunContext`, from the caller | The window, the tick rate, and the names a run supplies                          |
| Metrics   | the governed metrics registry | Each metric's id, title, unit, and slices                                        |
| Checks    | `answer.py`                   | Schema validation, step repair, verification, grounding, and the abstention rule |

The first two layers are text the model reads. The last three are code and data the pipeline holds whether the model reads them or not.

## Routes

The table is generated from the front matter of each playbook. To change a row, edit the playbook and run `python -m twinflow.agent routes --write`.

<!-- routes:begin -->

| Route             | Questions that take it                                                                                                                               | Tools                             | Most steps | Chosen first   |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------- | ---------- | -------------- |
| `bottleneck`      | The question asks for the bottleneck or the constraint by that word, meaning which station limits the line and how sure the detectors are.           | `get_bottleneck`                  | 1          | window         |
| `capability`      | A process capability study of one metric against its spec limits, such as Cp, Cpk, Pp, Ppk, or defects per million.                                  | `run_capability_report`           | 1          | nothing        |
| `findings`        | What went wrong in the run, meaning which findings were raised, how many, how severe, at which station, or why one was raised.                       | `get_findings`, `explain_finding` | 2          | nothing        |
| `general`         | Any other question, a question that needs two different tools, or a question no tool here can answer.                                                | every registered tool             | 8          | nothing        |
| `ranking`         | The question asks for every hour, station, or SKU in order by one metric, such as a ranking from most to least.                                      | `query_metric`                    | 1          | metric         |
| `rf_what_if`      | The effect of a change to an RFID portal, meaning its read rate with an antenna added, re-aimed, or set to another power, or with a slower conveyor. | `run_rf_whatif`                   | 1          | nothing        |
| `single_value`    | One figure, such as a count, a rate, or a mean, for the whole run, or for a station or an hour the question names outright.                          | `query_metric`                    | 1          | metric, window |
| `top_member`      | The question names no hour, station, or SKU, and asks which one has the most or the least of something, or asks for a figure about that one.         | `query_metric`                    | 2          | nothing        |
| `what_if`         | The effect of a change to the facility configuration, meaning the value a figure would have if one setting were different.                           | `run_whatif`                      | 1          | nothing        |
| `work_in_process` | The ids of the pallets or units still unfinished at the end of a run or window, for a question that asks which ones and never how many.              | `get_work_in_process`             | 1          | window         |

<!-- routes:end -->

## Add a route

1. Add `playbooks/<route>.md` with the front matter keys `route`, `description`, `tools`, and `max_steps`.
2. Add `choose: metric` when every question on the route asks about one metric. Add `window` to that list when a question on the route can name its own hours, as in `choose: metric, window`.
3. Add `says: word, word` when a question for the route is known by a word, as in `says: bottleneck, constraint`. The route is then offered only for a question that says one of the words.
4. Write `## Plan` for the planner and `## Answer` for the composer.
5. Run `python -m twinflow.agent routes --write`.

The router reads `description` and `example` and nothing else, so write both for the model that sorts the question. Say what the question asks for, in the words a question would use.

A route is offered only when the registry holds every tool it names. Exactly one route declares `tools: all`. It is the route a question takes when no other fits.
