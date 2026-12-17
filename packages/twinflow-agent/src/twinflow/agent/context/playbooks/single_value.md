---
title: Single value playbook
description: One figure for the whole run, or for a station or an hour the question names outright.
topic_type: reference
audience: contributors
route: single_value
example: What was the mean cycle time at dock 2 over the shift?
tools: query_metric
max_steps: 1
choose: metric, window
---

# Single value

## Plan

- Plan one `query_metric` step for the metric this question asks for.
- `time_window` is the window this question asks about.
- Leave `filters` empty, unless the question names one station and the metric may be filtered by `station`. Then send one filter: `dimension` is `station`, `op` is `eq`, and `value` is the station id.
- Leave `dimensions` empty and `grain` null.
- A figure the question states is a claim to check. Plan the same call with or without it.

## Answer

- State the measured value with its unit.
- If the question states a different figure, give the measured one and say that it differs.
