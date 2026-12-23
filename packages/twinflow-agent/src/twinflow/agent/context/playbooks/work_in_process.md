---
title: Work in process playbook
description: The ids of the pallets or units still unfinished at the end of a run or window, for a question that asks which ones and never how many.
topic_type: reference
audience: contributors
route: work_in_process
example: Which pallets were still on the floor at the end of the shift? List their ids.
tools: get_work_in_process
max_steps: 1
choose: window
---

# Work in process

## Plan

- Plan one `get_work_in_process` step.
- `window` is the whole run, unless the question names another window. The units are read at the end of the window.

## Answer

- When `total` is 0, say that no unit was in the system, and write no id.
- When `unit_ids` is a listing, state `total` as how many there are, say that the ids are listed with the answer, and write no id.
- Otherwise write every id in `unit_ids`, in the order given, and state `total` as how many there are.
- When `truncated` is true, say that the list holds the oldest of `total` units.
- Write each id exactly as the result writes it.
