---
title: twinflow-dashboard
description: The single-file dashboard, the recorded run it plays, the accessibility floor it is held to, and the part of that floor a Python tier cannot reach.
topic_type: concept
audience: contributors
---

# twinflow-dashboard

One HTML file, served byte for byte off disk. No build step, no npm, no node at
run time. The page reads `twinflow-api` over HTTP from the browser, and this
process serves the file, a bootstrap document, and the one write path the browser
has.

## Install

```bash
pip install twinflow-dashboard
```

## Use

```python
from datetime import UTC, datetime

from twinflow.dashboard import DashboardConfig, create_app

config = DashboardConfig(
    run_id="run_01j...",
    epoch=datetime(2026, 1, 1, tzinfo=UTC),
    api_base_url="http://127.0.0.1:8000",
)
app = create_app(config, clock=lambda: 0)
```

From a checkout, `just dashboard` records one shift, starts the REST API and this
dashboard on loopback, and prints the address.

## What the page shows

The page reads one run and plays it. Play, the position slider, and the clock
speed move a playhead through simulated time, and every panel is a fold of the
event log up to that instant: the station states and units in process, the cycle
time of each pallet, the latest device readings, and the log itself. The run
panel carries the seed, the profile, and the log hash. Nothing on the page is a
placeholder number.

The findings panel lists what control charts found in the run's cycle times, each
at the instant it was detected, with the rule that fired and the pallets behind
it. A run that nothing checked says so in place of an empty list.

Events arrive from one of two sources, and the panels do not know which:

- The REST API, named by `api_base_url`. The API has to allow this page's
  origin; its README names the setting.
- A recorded bundle on a static host, when `config.json` carries a `bundle` path
  to a `replay.manifest.v1` document. The page reads `run`, and the `path` and
  `sha256` of each entry in `chunks`, and refuses a chunk whose bytes do not
  match its hash. Keyframes and frame deltas are not read yet. A bundle that
  names a `transcript` adds a panel of recorded agent answers, under the
  transcript's own statement of what they are. The page runs no model.

`just demo-site` writes the second kind: this page, its `config.json`, and one
recorded shift, in a directory any static host can serve. `twinflow-replay`
records and publishes it, finding this page through the `twinflow.viewer_assets`
entry point this package registers, and the Pages workflow serves it at
<https://ragonxdragon.github.io/twinflow/replay/>. The published page differs
from the packaged file by one line, the content security policy that a static
host cannot send as a header. The event log in the bundle reproduces the log
hash the page shows.

When a loaded run's first frame is drawn, the page sets the User Timing mark
`tf-first-frame`. The first-frame harness of `BG-LOAD-1` times the page to it.

## Routes

| Route          | Method | Notes                                                           |
| -------------- | ------ | --------------------------------------------------------------- |
| `/`            | GET    | `assets/index.html`, unchanged, with a content security policy  |
| `/config.json` | GET    | The deployment facts the page reads on load                     |
| `/healthz`     | GET    | Liveness, plus the sim instant read from the injected clock     |
| `/api/command` | POST   | 202 with the assigned `(producer_id, seq)`, or 422 with reasons |

Nothing is substituted into the HTML at serve time. The browser test tier of the
design page extracts the shipped `<script>` blocks and evaluates them in
`node:vm`, and that only tests the shipped artifact while the file under test is
the file being served.

## Why the API is over HTTP and not an import

Requirement R32: building the dashboard against internal calls and inserting an
API later rewrites every dashboard test. `twinflow.api` and `twinflow.dashboard`
are peers in the `apps` tier of boundary rule A1.2, neither imports the other,
and `tests/test_brick_isolated.py` asserts it from both sides so the rule does not
depend on `.importlinter` having been regenerated.

## Gate VAL-GATE-A11Y-001, and exactly how far this package takes it

The gate asserts four things:

> axe-core reports zero critical and zero serious violations, the demo path is
> completable by keyboard alone, severity is encoded by shape and by text and
> never by color alone, and reduced motion is honored.

| Clause                            | Status in this release                                   |
| --------------------------------- | -------------------------------------------------------- |
| Zero critical and serious in axe  | Checked by the browser tier in `tests/browser/`          |
| Demo path completable by keyboard | Reachability and focus order checked; completability not |
| Severity never by color alone     | Checked against the rendered markup                      |
| Reduced motion honored            | Checked against the stylesheet                           |

The first row is the important one, and it is the reason there are two tiers.
axe-core is JavaScript and needs a real DOM, which the Python unit tier does not
have. A hand-written subset of axe rules would be a subset chosen by the same
hand that wrote the markup, and doctrine D-11 refuses to let a validation gate
rest on this repository being a reference for itself. So the rule set is the
published one, run unmodified:

```sh
npm --prefix packages/twinflow-dashboard/tests/browser ci
node --test packages/twinflow-dashboard/tests/browser/view.test.mjs
node packages/twinflow-dashboard/tests/browser/axe-gate.mjs --selftest
node packages/twinflow-dashboard/tests/browser/axe-gate.mjs
```

`axe-gate.mjs` serves `src/twinflow/dashboard/assets/index.html` over loopback
and loads it in headless chromium. It runs axe-core over ten states. Four
are the light and dark palettes at both contrast settings. The other six take
each palette with its hidden panels open, with the settings dialog open, and with
a recorded run loaded. A violation axe-core
rates critical or serious in any state fails the run. That is the gate's own
falsifying condition, quoted from its registry row.

`view.test.mjs` runs the shipped script block in `node:vm` and checks the fold,
seeking in both directions, both event sources, and the refusal of an edited
chunk.

`--selftest` audits a temporary copy of the page with one image stripped of its
alt attribute. It fails when axe-core does not report that image, so a green run
is a run that could have gone red.

`axe-core` is MPL-2.0 and `playwright` is Apache-2.0. Both are pinned to an
exact version in `tests/browser/package-lock.json` and both are development
dependencies: the wheel builds from `src/twinflow` only, nothing under `src/`
imports them, and the run-time dependency list below is unchanged by them. That
is the `Development only` row of the CONTRIBUTING.md allowlist, and the
`Shipped at run time` row still reads Refused.

What the Python tier checks, and what each check goes red on:

- Every landmark of the frame is present and in the tab order section 10 fixes.
  Remove a region and the assertion names the gap.
- No element carries a positive `tabindex`, and the skip link is the first
  focusable element.
- Every demo step names a control that exists and that the tab order reaches.
  Delete the control or set `tabindex="-1"` and the assertion names the step.
- The five severities stay pairwise distinct once color is removed. Give two of
  them the same glyph and the assertion names the pair.
- Every glyph is `role="img"` with a `<title>` equal to the word the row prints.
- Every duration token is zeroed both by `prefers-reduced-motion: reduce` and by
  the in-interface override, and no transition or animation carries a literal
  duration, so nothing can bypass the preference.
- The one continuous animation, the conveyor flow, stops under reduced motion,
  and its information is also carried by a static arrow and a printed number.

## Contract tests CT-UI-2 and CT-UI-3

Both are three-way checks in the design and this release can carry two of the
three sides: the Python tables here against the hand-written JavaScript in
`index.html`. Neither is generated from the other, so a drift between them is a
real defect and the comparison is not self-reference.

The third side, `/schemas/lss/finding.v1.json` and `/schemas/ui/command/v1.json`,
does not exist yet. Publishing those is outside this package's boundary and is
recorded below.

## Dependencies

`starlette`, `uvicorn`, `pydantic`, `twinflow-schemas`, and nothing else, which
is the list section 2.1 of the design page fixes. No HTTP client: the browser
reads the API and this process serves a file. The Python test tier adds no
dependency either, driving the ASGI application directly rather than through a
client library built on `httpx`, which pulls the MPL-2.0 `certifi`.

The browser tier is the one place a name outside that list appears. It appears
in `tests/browser/package.json` rather than in `pyproject.toml`, because node is
a development tool here and not a runtime. `pip install twinflow-dashboard`
followed by `twinflow-dashboard demo` still installs four names and needs no
node at all.

## What the orchestrator still owes this package

- `schemas/ui/command/v1.json` and `schemas/lss/finding.v1.json`, so `CT-UI-2`
  and `CT-UI-3` become the three-way checks the design specifies.
- A CI job that runs `just a11y` on every push. Today the browser tier runs from
  a checkout and at the phase exit of a release, so a push can break it unseen.
- An `ACCESSIBILITY.md`, which section 10 of the design page says is where the
  deliberate divergence between visual order and DOM order is recorded.
