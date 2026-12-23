---
title: RF what-if playbook
description: The effect of a change to an RFID portal, meaning its read rate with an antenna added, re-aimed, or set to another power, or with a slower conveyor.
topic_type: reference
audience: contributors
route: rf_what_if
example: What would the read rate of the dock portal be if its antenna pointed straight at the pallet?
tools: run_rf_whatif
max_steps: 1
---

# RF what-if

## Plan

- Plan one `run_rf_whatif` step and no other step.
- `portal_id` is the portal the question names. Take its id and the ids of its antennas from the run context.
- `change` is `reaim_antenna` for a new aim, `set_power` for a new transmit power, `add_antenna` for one more antenna, and `set_conveyor_speed` for a new conveyor speed.
- Fill the settings that change reads, and leave every other setting null.
- `replications` is 30 and `passes` is 200, unless the question names a number.
- `seed` is the seed of the run, unless the question names another.

## Answer

- `read_rate` holds the read rate before the change, the read rate after it, and the change. Each is a ratio.
- State the level or the change the question asks about. Do not subtract one level from another yourself.
- When the question asks what the change costs, give `cross_read_rate` and `throughput_cost` the same way.
- If `compliant` is false, say the portal would radiate over its regulatory limit.
- If a test ran, give its verdict. If the result says no test ran, say the samples of the two arms did not differ.
