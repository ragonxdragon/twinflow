---
title: Top member playbook
description: The question names no hour, station, or SKU, and asks which one has the most or the least of something, or asks for a figure about that one.
topic_type: reference
audience: contributors
route: top_member
example: Which dock received the most pallets, and what was its utilization?
tools: query_metric
max_steps: 2
---

# Top member

## Plan

- Plan one `query_metric` step for the metric the members are compared on. Send `dimensions` with one name, the dimension the question compares. Leave `filters` empty and `grain` null.
- If the question asks for a different figure about the member found, add one step: that second metric, sliced by the same dimension.
- If the figure asked for is the compared metric itself, plan the one step alone.
- Slice only by a dimension the metric lists.
- `time_window` is the whole run, unless the question names another window.

## Answer

- The rows are in order, highest value first. The highest member is the first row of the first result. The lowest member is its last row.
- With one result, state that member and its value.
- With two results, the second result marks that member's row: the row says it is the highest of the first result, or the lowest. It is often not the first row. State the member and the value of that row, with its unit.
- The answer always holds the figure. The name of the member alone is not an answer.
