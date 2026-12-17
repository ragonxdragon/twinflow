---
title: What-if playbook
description: The effect of a change to the facility configuration, meaning the value a figure would have if one setting were different.
topic_type: reference
audience: contributors
route: what_if
example: What would the throughput be if dock 2 had a third door?
tools: run_whatif
max_steps: 1
---

# What-if

## Plan

- Plan one `run_whatif` step and no other step.
- `config_change` holds one operation: `op` is `replace`, `path` is the path of the setting, and `value` is the new setting. Take the path from the run context. The new setting is the current one changed as the question says.
- `horizon` is the last tick of the run.
- `replications` is 30, unless the question names a number.
- `seed` is the seed of the run, unless the question names another.

## Answer

- Find the row of `kpi_deltas` whose `metric` is the figure the question asks about.
- The row reports the figure before and after the change. `variant_at_seed` is the figure after the change in the run at this seed. `variant_mean` is the mean after the change over the replications.
- When the question holds the seed or the arrivals unchanged, answer with `variant_at_seed`. Otherwise answer with `variant_mean`.
- Do not add the change to a baseline yourself. The row holds the level.
- If a test ran, give its verdict. If the result says no test ran, say the change moved nothing.
