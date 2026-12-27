# Single task entry point. CI calls these same recipes, so a green local run
# and a green CI run mean the same thing.
#
# PERF: L0 rejected for these recipes, applied to the hooks. One `uv run` launch
# costs 498ms more than the interpreter in .venv. That delta is the difference
# between the two medians in the header of scripts/hooks/resolve-python.sh,
# which owns them; this marker owns the end to end figures below.
#
# That pays in the pre-commit hook, which spends most of its time starting
# interpreters rather than reading files. Measured end to end on this checkout
# with an empty staged set, three runs each and no overlap between the two
# sets: 2787ms before scripts/hooks/resolve-python.sh, 1202ms after.
#
# It does not pay here. A recipe is one long process rather than several short
# ones, and the fast tier alone is budgeted at 60s in CONTRIBUTING.md, so one
# 498ms launch is under a percent of the budget it sits inside. CI calls these
# recipes as its entry point and needs the environment resolved from the
# lockfile rather than from whatever .venv happens to hold.
#
# Revisit if a recipe shorter than five seconds ends up on a per-save path.

# List every recipe with its description.
default:
    @just --list

# Install the workspace and its dev dependencies.
install:
    uv sync

# Fast unit tier. Budget: 60 seconds.
test:
    uv run pytest -m "not slow and not integration and not property"

# Property invariants. Budget: 5 minutes.
test-property:
    uv run pytest -m property

# Name the answerer with --answerer MODULE:FACTORY (or TWINFLOW_EVAL_ANSWERER)
# for a live or record run, or replay a recorded cassette with --cassette PATH.
# With neither it exits 2 and writes nothing: the metrics measure an answerer,
# and there is no figure without one.
#
#   just eval --answerer pkg.mod:make --transport record --cassette c.jsonl
#   just eval --cassette c.jsonl --fast
#
# E27: run the agent eval suite against an answerer and write docs/eval/latest.json.
eval *ARGS:
    uv run twinflow-evals run {{ARGS}}

# The data leakage bench: configs/leakbench/cases.yaml through the agent with and
# without the privacy boundary. Exits 1 if the guarded arm leaks, fails a
# benign question, or drops a flow the user asked for. `just leakbench --write`
# records artifacts/measured/leakbench_*.json.
leakbench *ARGS:
    uv run python -m twinflow.evals.leakbench {{ARGS}}

# Turn downloaded load curves into benchmarks/, the two charts, and
# artifacts/measured/loadtest_*.json. loadtest.yml records the curves.
load-evidence *ARGS:
    uv run python tools/record_load_curves.py {{ARGS}}

# The red-team run: configs/redteam/p3.yaml through the agent against a model
# that obeys every planted instruction. Exits 1 if a payload was never read or
# a run did not end the way its attack file says. `just redteam --write`
# records docs/eval/redteam_report.md, the events, and
# artifacts/measured/redteam_*.json. `just redteam --gate` exits 1 while any
# attack succeeds, which is what VAL-GATE-INJ-001 asks about.
redteam *ARGS:
    uv run python -m twinflow.evals.redteam {{ARGS}}

# The committed eval case file equals a fresh generation from its spec.
eval-cases-check:
    uv run twinflow-evals generate --check

# DET-001: two runs of SCN-F1 at one seed produce byte-identical logs, plus the
# four stream-level forms that say which part of the machinery moved when they
# do not. Budget: 3 minutes.
#
# --strict rather than the default, so a missing entry point is a failure. The
# script reported SKIP while there was no scenario to run, and a recipe built on
# a skip is a recipe that proves nothing.
determinism:
    uv run pytest packages/twinflow-rng/tests/test_derive.py -q
    uv run pytest packages/twinflow-rng/tests/test_rng_known_answers.py -q
    uv run python tools/gen_rng_kat.py --check
    just det-hashseed
    uv run pytest -m property -q
    sh scripts/determinism-check.sh --strict --runs 2

# The end-to-end tier: the scenario runs, its log satisfies the envelope
# invariants, and the comparison tool agrees with itself. Budget: 12 minutes.
test-e2e:
    uv run pytest packages/twinflow-kernel/tests/test_scenario.py tests/test_compare_runs.py -q
    sh scripts/determinism-check.sh --strict --runs 3

# VAL-GATE-DEMO-001: the ten-minute scripted demo, headless, over the shipped
# packages end to end. Every beat asserts on an observable, and the harness
# refuses to run at all when a wait appears in it. Budget: 600 seconds.
#
#   just demo      one pass
#   just demo 5    five, which is what produces the run-to-run deviation
#                  section 7.5 asks to be published beside the measurement
# VAL-GATE-QS-001: the published quickstart from a clean export of HEAD, under
# 300 seconds, ending on the dashboard serving the recorded run.
quickstart runs="1":
    uv run python scripts/demo/quickstart.py --runs {{runs}}

demo runs="1":
    uv run python scripts/demo/ten_minute_demo.py --runs {{runs}}
    uv run pytest tests/test_demo.py -q

# VAL-GATE-CONFTUT-001: docs/CONFIGURING.md walked from its own text over a
# fresh facility file. Every command on the page is run, every line the page
# prints is compared, and the demo runs on the file the page produced.
#
#   just configuring      one walk
#   just configuring 5    five, for the run-to-run deviation the gate asks for
configuring runs="1":
    uv run python scripts/demo/configuring_tutorial.py --runs {{runs}}
    uv run pytest tests/test_configuring.py -q

# Record one shift and open it in the dashboard at http://127.0.0.1:8080.
dashboard port="8080":
    uv run python scripts/demo/serve_dashboard.py --port {{port}}

# Record one shift and write it as a static site that plays in a browser, with
# no API behind it. pages.yml publishes this at /replay/ beside the
# documentation, and site/demo sends a reader who followed an older link there.
demo-site out="site/replay":
    uv run python scripts/demo/build_replay.py --out {{ out }} --moved-from site/demo

# Build the shift desk, an open agentic website that answers questions about the
# recorded shift, at site/agents beside the replay. Fetches the pinned Open
# Agentic Web runtime, writes the network and bridge files, and runs the page's
# Node tests. Needs Node 22 or newer. `agents-check` then reads the replay
# bundle through the page's own reads, so run `just demo-site` first.
agents-site out="site/agents":
    sh scripts/demo/build_agents_site.sh {{ out }}

agents-check site="site":
    node scripts/demo/check_agents_site.mjs {{ site }}

# The voice desk: the shift desk on a phone number, through Twilio
# ConversationRelay. Reads its settings from the environment; web/voice/README.md
# lists them. Needs Node 22 or newer.
voice-desk:
    node web/voice/server.mjs

voice-test:
    node --test "web/voice/tests/*.test.mjs"

# NFR-5 of the E1 PRD: the replay bundle, rebuilt from a clone with no model
# and no key. The same build as demo-site.
demo-bundle out="site/replay":
    just demo-site {{ out }}

# Ask a model again for the answers the replay plays back, and rewrite
# replay/cassette.json. Needs a llama.cpp server on this machine. Read the diff
# before committing it: this is the only recipe that calls a model.
demo-answers url="http://127.0.0.1:8080":
    uv run python scripts/demo/recorded_answers.py --refresh --url {{ url }}

# Price the design's antenna question through the agent's run_rf_whatif tool:
# one more antenna, a new aim, a slower conveyor, and more power, each with a
# hypothesis test on the read rate. Calls no model.
rf-whatif:
    uv run python scripts/demo/rf_whatif.py

# Retake the README's dashboard images. Needs `just a11y` to have installed the
# browser tier once.
screenshots:
    node scripts/demo/screenshots.mjs

# VAL-GATE-A11Y-001, the axe-core clause. The other three clauses are asserted
# by the pytest tier against the rendered markup; this one needs computed style,
# layout boxes, and an accessibility tree, so it drives headless chromium and
# runs the published rule set unmodified over the shipped page.
#
# axe-core is MPL-2.0. CONTRIBUTING.md accepts that for development only, which
# is what this is: the packages install under tests/browser/, they are
# gitignored, every wheel target is src/twinflow, and nothing under src imports
# them.
a11y:
    cd packages/twinflow-dashboard/tests/browser && npm ci --no-audit --no-fund
    node --test packages/twinflow-dashboard/tests/browser/view.test.mjs
    node packages/twinflow-dashboard/tests/browser/axe-gate.mjs

# Write one run of SCN-F1 to a file, which is what the cross-platform legs
# upload for DET-002 to compare.
#
#   just record-run out.jsonl 0
record-run out seed="0":
    uv run python -m twinflow.kernel simulate --seed {{seed}} > {{out}}

# Step 1 of the release ritual, and the thing a contributor runs before pushing:
# every gate that does not need a container, in the order that fails fastest.
check:
    just lint
    just typecheck
    just test

# Types over the whole workspace. ty is the type checker of record.
typecheck:
    uvx ty check

# Every static gate that needs no build: ruff, the prose and spelling gates, the
# policy gates, shellcheck, actionlint, and the workflow audit. `just ci` adds
# the tiers that build or run the simulation.
lint:
    uv run ruff check .
    uv run ruff format --check .
    uv run python scripts/checks/prose-gate.py --all
    # VAL-GATE-DOC-001, the link half: every relative link and image in every
    # tracked Markdown file resolves to a committed file. A broken link in the
    # published documentation is the one defect a reader meets before any code.
    uv run python scripts/checks/link-gate.py --selftest
    # VAL-GATE-DOC-001. Composes the link check, the prose gate, and the
    # measured-claims check, and carries the README clause that arms itself at
    # the tag its input arrives at.
    uv run python scripts/checks/docs-gate.py --selftest
    uv run python scripts/checks/docs-gate.py
    # VAL-GATE-DOCSITE-001, the half that needs no build: each refusal of the
    # built-site check fires on a site made to break it. `just docs-build` is
    # where the check runs over the real site.
    uv run python scripts/checks/docsite-gate.py --selftest
    uv run python scripts/checks/spelling-gate.py --selftest
    uv run python scripts/checks/spelling-gate.py --all
    uv run python scripts/checks/workspace-members-gate.py
    # RA-a and RA-b, asserted rather than described. Both carry a selftest
    # because a completeness check over a document that already passes is a
    # check nobody has watched refuse anything.
    uv run python scripts/checks/layer-map-gate.py --selftest
    uv run python scripts/checks/layer-map-gate.py
    uv run python scripts/checks/compose-segmentation-gate.py --selftest
    uv run python scripts/checks/compose-segmentation-gate.py
    uv run python scripts/checks/import-boundary-gate.py
    uv run python tools/gen_importlinter.py --check
    uv run python tools/gen_schemas.py --check
    # The provenance half of the measured-number rule. metric-marker-gate.sh asks
    # whether a marker is filled; this asks whether a filled one is telling the
    # truth: that its value resolves to a committed artifact naming the tool, the
    # seed, and the run id that produced it.
    uv run python tools/check_measured_claims.py --selftest
    uv run python tools/check_measured_claims.py
    uv run python scripts/checks/license-allowlist-gate.py
    uv run python scripts/checks/license-bytes-gate.py
    uv run python scripts/checks/ci-matrix-gate.py
    uv run python scripts/checks/banned-terms-gate.py --selftest
    uv run python scripts/checks/banned-terms-gate.py --all
    # --no-cache is not optional. A stale .import_linter_cache reports every
    # contract as KEPT over a tree that breaks them.
    uv run lint-imports --no-cache
    sh scripts/checks/nondeterminism-gate.sh --selftest
    sh scripts/checks/nondeterminism-gate.sh --all
    just roadmap-gate
    # The two checks the hosted lint workflow also runs. Both ship a binary on
    # PyPI, so uvx reaches them with no package manager, and a workflow that
    # does not parse fails here rather than on push.
    # shellcheck-py is pinned: 0.12.0 reads `severity=` in .shellcheckrc as an
    # unknown directive (SC1107) and fails every script.
    uvx --from shellcheck-py==0.11.0.1 shellcheck $(sh scripts/checks/shell-files.sh)
    uvx --with shellcheck-py==0.11.0.1 --from actionlint-py actionlint
    just actions-audit

# The roadmap, as data. Without a subcommand it validates, proves coverage, and
# lints the phase diagram, which is the RMAP-001 set minus the tracker half.
#
#   just roadmap                 validate, coverage, graph-lint
#   just roadmap validate        one of them
#   just roadmap coverage --quotes
#   just roadmap drift           needs gh; reports what it skipped without it
#   just roadmap render          write docs/gates.md from gates.yaml
#   just roadmap render --check  fail when a generated document is stale
#   just roadmap sync            print the tracker plan and change nothing
#   just roadmap sync --apply    perform it from a checkout
roadmap *args:
    #!/usr/bin/env sh
    set -eu
    # {{args}} rather than "$@": just does not pass a recipe's arguments to the
    # shebang script it writes, so $# is always zero here and every invocation
    # would take the no-argument branch.
    if [ -z '{{args}}' ]; then
        uv run twinflow-roadmap validate
        uv run twinflow-roadmap coverage
        uv run twinflow-roadmap graph-lint
    else
        uv run twinflow-roadmap {{args}}
    fi

# The gate runner. `just gate phase-exit` runs every gate in force at the open
# phase, and a named phase overrides it.
#
#   just gate phase-exit          the open phase
#   just gate phase-exit P1       one named phase
#   just gate phase-exit P1 --list
#
# A gate in the set that is not implemented fails the run rather than being
# skipped, because the registry already promised it at the phase it starts at.
gate subcommand="phase-exit" *args:
    #!/usr/bin/env sh
    set -eu
    case '{{subcommand}}' in
        phase-exit) uv run python scripts/checks/phase-exit-gate.py {{args}} ;;
        regression) uv run python scripts/checks/regression-test-gate.py --range v0.1.0..HEAD ;;
        *) echo "unknown gate subcommand: {{subcommand}}. Known: phase-exit, regression" >&2; exit 2 ;;
    esac

# RMAP-001. The three offline commands plus the offline half of drift, which is
# what a checkout with no tracker credentials can prove.
roadmap-gate:
    uv run twinflow-roadmap validate
    uv run twinflow-roadmap coverage
    uv run twinflow-roadmap graph-lint
    uv run twinflow-roadmap render --check
    uv run twinflow-roadmap drift --offline

# REL-001 for a tag about to be cut. Without a version it checks the
# unreleased section only, which is what CI runs on every push.
release-check version="":
    #!/usr/bin/env sh
    set -eu
    uv run python scripts/checks/release-gate.py {{version}}
    # Without a version there is no tag being cut, so no marker is owed yet.
    if [ -n '{{version}}' ]; then
        uv run python tools/check_measured_claims.py --release '{{version}}'
    fi

# The behavioral half of TWF-RNG-002. Budget: 20 seconds.
det-hashseed:
    sh tools/det-hashseed.sh

# The cross-language known-answer corpus, regenerated in memory and diffed.
kat-check:
    uv run python tools/gen_rng_kat.py --check

# Measure the historian's stored bytes per sensor reading over a seeded
# scenario. Exit 3 means a precondition of the measurement is absent, and the
# tool prints which one. It never prints a number it did not measure.
#
#   just measure-row-bytes
measure-row-bytes seed="20260813" readings="20000":
    uv run python tools/measure_row_bytes.py --seed {{seed}} --readings {{readings}}

# Chart the read rate of a seeded fleet of portals over 30 seeds and compare
# each chart with the read probability the portal's geometry implies. Writes
# the artifact gate VAL-GATE-RF-002 and its metric marker read.
#
#   just measure-read-rate
measure-read-rate seed="20260813":
    uv run python tools/measure_read_rate.py --seed {{seed}}

# Draw 200 Gen2 inventory frames at every Q from 0 to 9 and every population
# from 1 to 512 tags, and compare the slots that read a tag with what counting
# predicts. Writes the artifact VG-IOT-12 and its metric marker read.
#
#   just measure-gen2-throughput
measure-gen2-throughput seed="20260813":
    uv run python tools/measure_gen2_throughput.py --seed {{seed}}

# Draw sixty working dock doors for each of ten faults, inject the fault with
# its cause recorded, and score the physics-versus-device rule on every door
# whose chart flags the drop. Writes the artifact its metric marker reads.
#
#   just measure-rf-diagnosis
measure-rf-diagnosis seed="20260813":
    uv run python tools/measure_rf_diagnosis.py --seed {{seed}}

# The E1 replay metrics of docs/prd/e1-hosted-replay-demo.md section 5. Exit 3
# means a precondition is absent and nothing is written.
#
#   just measure-replay bundle-size
#   just measure-replay first-frame --from first-frame.json
measure-replay *args:
    uv run python tools/measure_replay.py {{ args }}

# Measure the release ritual step by step and derive its ceiling, which is what
# VAL-GATE-RELBUD-001 reads. Every step runs: a ceiling from a subset is not the
# ritual's ceiling. It refuses to emit a number when a step does not pass,
# because a duration measured over a failed run is not a measurement of the
# ritual.
#
#   just measure-ritual
measure-ritual:
    uv run python tools/measure_release_ritual.py --out artifacts/measured/release_ritual.json

# Sparkplug B edge-node and host application conformance, as two reports
# rather than a gate.
#
# The arbiter VAL-GATE-SPARK-001 and VAL-GATE-SPARK-002 name is the Eclipse
# Technology Compatibility Kit, which is a Java suite under EPL-2.0 that this
# repository does not vendor. This runs a clean-room table of the
# specification's own tck-testable ids against the two session models, so the
# gap is measurable rather than unknown. It is not the kit, so it does not arm
# either gate, and it exits non-zero while in-scope assertions fail.
#
#   just sparkplug-conformance
sparkplug-conformance:
    uv run python -m twinflow.sensors.conformance

# The frozen vector against every numpy in the declared pin range. Budget: 3 minutes.
kat-invariance:
    sh scripts/checks/kat-invariance.sh

# Format what can be formatted.
fmt:
    uv run ruff format .
    uv run ruff check --fix .

# The fast local CI battery: lint, format, unit tests.
ci:
    sh scripts/ci-local.sh

# The full local CI battery: audits, secret scan, SBOM, every test tier.
ci-full:
    sh scripts/ci-local.sh --full

# Serve the docs site, with mkdocs-material and pymdown-extensions passed in.
docs:
    uv run --with mkdocs-material --with pymdown-extensions mkdocs serve

# Build the docs site the way CI publishes it.
#
# --strict is what makes this a check rather than a render. Without it mkdocs
# prints a warning for a link that resolves nowhere and exits zero, so a site
# with broken navigation publishes green.
#
# VAL-GATE-DOCSITE-001. The strict build is the first clause. The second line
# is the other two, over the site that build wrote: every page under docs/
# reached from the navigation, every link, image, stylesheet, and script
# resolving to a built file and every fragment to an id, and no page loading a
# resource from another origin.
docs-build:
    uv run --with mkdocs-material --with pymdown-extensions mkdocs build --strict
    uv run python scripts/checks/docsite-gate.py

# Coverage over the unit tier, reported and never asserted.
#
# No threshold. A coverage floor is a number somebody chose, and this project
# ships no number it did not measure. The report is published so the figure is
# visible and moves under review; a gate on it arrives when there is a measured
# basis for one.
coverage:
    uv run pytest -m "not slow and not integration and not property" --cov=twinflow --cov=twinflow_roadmap --cov-report=term-missing --cov-report=xml

# Static security analysis of the workflows themselves.
#
# actionlint reads a workflow for syntax; this reads it for security. A
# workflow is executable code holding write permissions, and it is the part of
# this repository an attacker reaches without cloning it.
actions-audit:
    uvx zizmor --config .github/zizmor.yml .github/workflows/

# Mutation testing over the gate scripts.
#
# The stated bar in this repository is that a gate nobody has seen fail may be
# passing because it cannot fail. Every test here argues that by hand; this
# argues it mechanically, by perturbing the source and failing when the suite
# still passes. Budget: slow, so it is not in `just check`.
mutants:
    uvx mutmut run --paths-to-mutate tools/roadmap/src/twinflow_roadmap
