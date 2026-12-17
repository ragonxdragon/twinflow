---
title: Findings playbook
description: What went wrong in the run, meaning which findings were raised, how many, how severe, at which station, or why one was raised.
topic_type: reference
audience: contributors
route: findings
example: Which findings did the run raise at the scan portal?
tools: get_findings, explain_finding
max_steps: 2
---

# Findings

## Plan

- Plan one `get_findings` step over the whole run, unless the question names another window.
- Leave `type`, `severity_min`, and `subsystem` null, unless the question asks for that type, severity, or subsystem.
- Plan `explain_finding` only when the question gives a finding id.

## Answer

- Report counts and names as the result gives them. Do not add counts together.
- Name a station, a rule, or a case as the result writes it.
