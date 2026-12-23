---
title: Shift desk
description: An open agentic website that answers questions about the recorded shift from reads of the replay bundle, in the visitor's browser.
topic_type: concept
audience: contributors
---

# Shift desk

The shift desk is an open agentic website over the recorded shift the hosted replay plays. A visitor asks which station was flagged, how slow putaway ran, or what one pallet went through, and an agent network answers in their browser from reads of the recording. Other agentic websites can call the same network.

It follows the [Worldwide Agentic Web MVP spec](https://github.com/cognizant-ai-labs/agentic-web/blob/main/docs/worldwide_agentic_web_mvp_spec.md), profile 0.2, and runs on that project's reference browser runtime.

## Where it runs

Pages publishes it at `/agents/`, beside the replay at `/replay/`. The network URL is the folder that holds `agent-manifest.json`, then the network name:

```text
https://ragonxdragon.github.io/twinflow/agents/twinflow_shift_desk
```

Build it from a clone after the replay, then serve the whole site folder, so the page finds the bundle at `../replay/bundle/`:

```sh
just demo-site
just agents-site
just agents-check
```

`just agents-site` fetches the reference runtime and its build script at the commit pinned in `scripts/demo/build_agents_site.sh`. It copies this folder and the runtime to `site/agents`, writes the network, bridge, and discovery files, and runs the Node tests in `tests/`. None of what it writes is committed. `just agents-check` reads the bundle that `just demo-site` wrote through the page's own reads, and the Pages workflow runs it before every publish.

## What the agent can read

The network has one agent, `shift_desk`. Each of its tools is a read of the recording, so none needs a confirmation dialog and none changes anything.

| Tool                           | What it returns                                                                                                         |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------- |
| `website_get_shift_summary`    | Run id, seed, log hash, shift length, pallets, units, stations, devices, findings at each severity, and the page links  |
| `website_get_findings`         | The engine's findings, most severe first, with the rule, the direction, and the pallets in the evidence                 |
| `website_get_cycle_times`      | Pallets, mean, median, 90th percentile, minimum and maximum for each station and activity, and the five slowest pallets |
| `website_get_pallet`           | One pallet's arrival, each activity with its station and seconds, and the findings that name it                         |
| `website_get_device_readings`  | Each device's topic, number of readings, last value, and range                                                          |
| `website_get_recorded_answers` | The questions a small local model answered when the run was recorded, labeled as recorded                               |

The agent cannot run a new shift, run a what-if experiment, change the twin, or read live telemetry. It says so, and gives the replay and source links.

## The data boundary

Every read loads the same bundle the replay loads, and refuses a file whose bytes do not match the hash in the bundle's manifest. The page sends the visitor's messages and the data its reads return to the AI provider the visitor picks, on the visitor's own key. The default provider is hosted Otari.

## Calls from other sites

The action bridge at `bridge/action-bridge.html` shares the same six reads with every site. Each one returns only what the public replay already shows: one simulated shift at a fixed seed, with no visitor's data in it. A caller's agent gets those reads and nothing else. The shift desk calls no other site.

## Limits

The site is static, with no server. The network file, including its instructions, is public. The AI provider must allow calls from a browser. A caller that names this site from a page under another subpath may show its visitor a consent card for this site.
