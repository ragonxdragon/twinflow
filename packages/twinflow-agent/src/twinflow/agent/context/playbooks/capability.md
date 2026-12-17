---
title: Capability playbook
description: A process capability study of one metric against its spec limits, such as Cp, Cpk, Pp, Ppk, or defects per million.
topic_type: reference
audience: contributors
route: capability
example: What is the Cpk of the cycle time against its spec limits?
tools: run_capability_report
max_steps: 1
---

# Capability

## Plan

- Plan one `run_capability_report` step for the metric the question names.
- `window` is the whole run, unless the question names another window.
- Leave `spec_limits` null, unless the question states limits.

## Answer

- Quote the capability figures as the result reports them.
- Give the interval when the question asks how sure the figure is.
