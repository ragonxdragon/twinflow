---
title: Bottleneck playbook
description: The question asks for the bottleneck or the constraint by that word, meaning which station limits the line and how sure the detectors are.
topic_type: reference
audience: contributors
route: bottleneck
says: bottleneck, constraint
example: Where is the constraint on the line, and do the detectors agree on it?
tools: get_bottleneck
max_steps: 1
choose: window
---

# Bottleneck

## Plan

- Plan one `get_bottleneck` step.
- `window` is the whole run, unless the question names another window.

## Answer

- Name the station in `bottleneck`. It is the first row of `stations`.
- State that station's mean active period with its unit. That score is what names it.
- For how sure or how confident, state `detectors_naming_bottleneck` of `detectors`, as in "2 of 3 detectors name it".
- When `detectors_agree` is false, name the station each other detector in `leaders` names.
- Do not call any number a confidence or a probability. The result holds neither.
