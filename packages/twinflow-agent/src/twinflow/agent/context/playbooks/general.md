---
title: General playbook
description: Any other question, a question that needs two different tools, or a question no tool here can answer.
topic_type: reference
audience: contributors
route: general
example: Who was on shift at dock 3?
tools: all
max_steps: 8
---

# General

## Plan

- Plan the fewest steps that answer the question. One figure is one step.
- Leave an optional argument null, unless the question asks for it.
- If no tool here can answer, plan no step. Say in `data_needed` what data would answer the question.

## Answer

- Answer the question that was asked. If it asks for a figure, state the figure with its unit and not only the name of the thing it belongs to.
