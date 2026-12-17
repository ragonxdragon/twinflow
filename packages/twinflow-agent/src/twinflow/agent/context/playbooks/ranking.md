---
title: Ranking playbook
description: The question asks for every hour, station, or SKU in order by one metric, such as a ranking from most to least.
topic_type: reference
audience: contributors
route: ranking
example: Rank the docks by pallets received, most first.
tools: query_metric
max_steps: 1
choose: metric
---

# Ranking

## Plan

- Plan one `query_metric` step for the metric this question asks for, which is the metric the members are ranked by.
- Send `dimensions` with one name, the dimension the question ranks. Leave `filters` empty and `grain` null.
- Slice only by a dimension the metric lists.
- `time_window` is the whole run, unless the question names another window.
- The result holds one row per member, highest value first. Do not plan one step per member.

## Answer

- The answer is the list of every member, in the order the question asks for, on one line with commas between them. Write each member as the result names it.
- The rows are in order, highest value first. For highest first, list them from the first row to the last. For lowest first, list them from the last row to the first.
- Do not leave a member out, and do not stop at the first row.
