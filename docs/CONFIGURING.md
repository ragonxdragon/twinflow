---
title: Configuring your facility
description: How to start a facility file from the template, put your own measurements in it, check it, and run the twin on it.
topic_type: task
audience: users
---

# Configuring your facility

This page takes you from an empty directory to a twin that runs on your own
numbers. It covers facility schema version 1, which is the only version the
loader accepts. It is for a reader who knows their building and has not read
the code.

## Contents

1. [What a facility file is](#1-what-a-facility-file-is)
2. [Before you start](#2-before-you-start)
3. [Start from the template](#3-start-from-the-template)
4. [Measure your building](#4-measure-your-building)
5. [Check the file](#5-check-the-file)
6. [Run the twin on the file](#6-run-the-twin-on-the-file)
7. [What the twin cannot yet represent](#7-what-the-twin-cannot-yet-represent)
8. [Messages](#8-messages)
9. [How this page is tested](#9-how-this-page-is-tested)
10. [Related information](#10-related-information)

## 1. What a facility file is

A facility file is one YAML file that describes one site. It holds the name of
the site, its time zone, the stations, the flows of work into them, and the
length of the run. The loader checks the file against
`schemas/config/facility/v1.json` and refuses a key that the schema does not
declare.

A template is a facility file that the twin runs today. There is one template,
`micro`. It describes one receiving station that feeds one putaway station.
You start from a copy of it and replace its numbers with yours.

The twin runs that line and no other line yet. You can describe more of your
building in the file. Section 7 says what a run does with the rest.

## 2. Before you start

You need three things.

- A clone of this repository, with `uv sync --all-packages` run in it.
- A shell at the root of the repository. Every command on this page runs there.
- One shift of counts from your building. Section 4 lists the counts.

The design names two of these commands `tf facility init` and
`tf facility doctor`. The `tf` command is not built yet. The commands on this
page are the commands that exist.

## 3. Start from the template

1. Write the template as `facility.yaml`.

   ```sh
   uv run python -m twinflow.config facility init --template micro --out facility.yaml
   ```

   ```text
   wrote facility.yaml from the micro template
   ```

   The command does not write over a file that is already there. It prints
   the name of the file and exits with code 2.

2. Ask the doctor what the file holds.

   ```sh
   uv run python -m twinflow.config facility doctor facility.yaml
   ```

   ```text
   Still the micro template's value: 7
   Off the line the twin runs: none
   In this file and in no run: none
   ```

   The doctor reports seven values. Each one is a number or a name that
   belongs to the template and not to your building. It prints the line of
   each value and how to measure it.

## 4. Measure your building

Take the counts over one shift. Then open `facility.yaml` in an editor and
change each key in the table. The third column is a worked example: a
receiving dock that runs a ten-hour shift and took in 75 pallets.

| Key                                             | Template value                   | Worked example             | How to measure it                                          |
| ----------------------------------------------- | -------------------------------- | -------------------------- | ---------------------------------------------------------- |
| `facility.name`                                 | `Micro-fulfillment center dc-01` | `Northside receiving dock` | Use the name your reports use for the site                 |
| `facility.timezone`                             | `America/Chicago`                | `Europe/Dublin`            | Use the IANA zone the building keeps its shifts in         |
| `run.horizon_seconds`                           | `28800`                          | `36000`                    | Multiply the hours in the shift by 3600                    |
| `layout.stations[inbound-line-01].capacity`     | `1`                              | `2`                        | Count the pallets the dock unloads at the same time        |
| `layout.stations[putaway-01].capacity`          | `2`                              | `3`                        | Count the pallets the putaway station holds at one time    |
| `flows[inbound-receipts].arrival_rate_per_hour` | `6`                              | `7.5`                      | Divide the pallets that arrived by the hours in the shift  |
| `flows[putaway].arrival_rate_per_hour`          | `6`                              | `7.5`                      | Use the inbound rate, because receiving feeds this station |

Keep the two station ids and the two flow ids as the template has them. The
twin finds its line by those ids.

An arrival rate does not have to be a whole number. The twin spaces the
arrivals at the interval the rate gives.

## 5. Check the file

1. Load the file.

   ```sh
   uv run python -m twinflow.config validate facility.yaml
   ```

   ```text
   facility.yaml loads, with 0 warning(s)
   ```

   A file that does not load exits with code 1. The command prints every
   problem with its line, its column, and a suggestion. Correct each one and
   run the command again.

2. Ask the doctor again.

   ```sh
   uv run python -m twinflow.config facility doctor facility.yaml
   ```

   ```text
   Still the micro template's value: none
   Off the line the twin runs: none
   In this file and in no run: none
   ```

   A value that is the same in your building as in the template stays in the
   report. That is correct. The doctor exits with code 0 when the file loads,
   whatever it reports.

## 6. Run the twin on the file

1. Run the scripted demo on your file.

   ```sh
   uv run python scripts/demo/ten_minute_demo.py --profile facility.yaml
   ```

   ```text
   [tape_event] end tick = 36000000000
   [uns_topic] unique tags read = 75
   PASS: 11 beats, every one on an observable
   ```

   The demo loads the file, runs the line for the length of your shift, and
   replays the run to compare the two logs. With the worked example, the run
   ends at ten hours of ticks and reads 75 pallets at the dock.

2. Read your numbers back from beat 3. The two unit counts are the units on
   the pallets that the line moved in your shift.

## 7. What the twin cannot yet represent

The doctor prints this list at the end of every report. It has three parts.

### Stations and flows that no model runs

You can add a station or a flow that the template does not have. The file
loads. The doctor reports each one with code `TF-C412`, and a run leaves it
out. The twin runs the two stations of the template and no other station.

### Changes that a run refuses

A run needs both stations of the template, by their ids and their types. It
needs one flow into the receiving station, with a rate above zero. The doctor
reports a file that has left that line with code `TF-C411`. The demo refuses
such a file at beat 1 and names what it expected.

### Quantities that the schema does not carry

Facility schema version 1 has no key for the quantities in this table. You
cannot write them in the file. Every run takes them from the constants in
`scripts/demo/ten_minute_demo.py`, whatever your file says.

| Quantity                                                        | Constant in the demo script           |
| --------------------------------------------------------------- | ------------------------------------- |
| The service time of a station: the distribution and its numbers | `UNLOAD_TIME`, `PUTAWAY_TIME`         |
| The buffer between the two stations, in pallets                 | `STAGING_CAPACITY`                    |
| The SKU and quantity on each pallet, and the spacing of pallets | `arrival_trace`                       |
| The equipment on a line and the sensors on it                   | `PORTAL_PREFIX`, `TEMPERATURE_PREFIX` |

The topic names of the demo come from the last row. They keep the site id
`dc-01` whatever name your file gives the site.

## 8. Messages

| Message                                                   | Why it appears                                              | What to do                                                  |
| --------------------------------------------------------- | ----------------------------------------------------------- | ----------------------------------------------------------- |
| `facility.yaml is already there and was left as it is`    | `facility init` found a file at the path you named          | Name another file with `--out`, or move the file first      |
| `warning[TF-C401]: ... is still the micro template's ...` | A measured value equals the value in the template           | Measure it, or leave it if your building has the same value |
| `warning[TF-C411]: ...`                                   | The file changed a station or a flow that a run reads       | Follow the suggestion printed under the message             |
| `warning[TF-C412]: ... takes no part in a run`            | The file has a station or a flow that no model runs         | Keep it to describe the building, or remove it              |
| `facility.yaml does not load cleanly`                     | The demo found an error or a warning in the file            | Run `validate` and correct each line it prints              |
| `expected the two stations the walking skeleton models`   | The demo did not find both template stations in the file    | Put back the station ids `inbound-line-01` and `putaway-01` |
| `expected one flow into inbound-line-01`                  | The file has no flow into the receiving station, or has two | Keep one flow whose `station_id` is `inbound-line-01`       |
| `expected an arrival rate above zero on flow ...`         | The inbound flow has no `arrival_rate_per_hour`, or it is 0 | Set the rate you measured                                   |
| `error[TF-C...]` from `validate`                          | The file does not match the schema, or a reference dangles  | Follow the suggestion printed under the message             |

## 9. How this page is tested

Gate `VAL-GATE-CONFTUT-001` runs this page. `scripts/demo/configuring_tutorial.py`
reads the commands in the `sh` blocks and runs them in order on a fresh file.
It applies the worked example column of the table in section 4. It compares
each `text` block with what the command before it printed. Run
`just configuring` to run the gate.

The gate also asks for the wall time of five runs on the reference runner,
with their standard deviation. `just configuring 5` prints both. No measured
value is published on this page until that run happens on the reference
runner.

## 10. Related information

- [Foundations section 5.6](design/foundations.md#56-config-validation-c5):
  the stages of the loader and the code ranges of its messages.
- [Migration story](migration.md): how a facility file moves to a newer
  release.
- [Validation gates](gates.md): the text of `VAL-GATE-CONFTUT-001`.
- `packages/twinflow-config/README.md`: the package that owns the loader and
  the doctor.
