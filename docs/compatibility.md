---
title: Compatibility
description: What each twinflow release promises about schemas, recorded runs, configs, and the REST API below 1.0.0, what it does not promise, and the check behind each promise.
topic_type: reference
audience: contributors
---

# Compatibility

This page lists what a twinflow release promises to a reader of its data and
its interfaces, and what it does not promise. Every row names the code or the
test that holds it, or says that nothing holds it yet.
[Migration story](migration.md) is the procedure that goes with it.

## Contents

1. [Version numbers below 1.0.0](#1-version-numbers-below-100)
2. [What is promised below 1.0.0](#2-what-is-promised-below-100)
3. [What is not promised below 1.0.0](#3-what-is-not-promised-below-100)
4. [The compatibility table](#4-the-compatibility-table)
5. [Schema change rules](#5-schema-change-rules)
6. [The recorded run directory](#6-the-recorded-run-directory)
7. [Open gaps](#7-open-gaps)

## 1. Version numbers below 1.0.0

| Rule                                                                            | Source                                                                                                             |
| ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| Releases follow Semantic Versioning 2.0.0                                       | The header of `CHANGELOG.md`                                                                                       |
| One minor version per phase, and v1.0.0 at the end of phase P5                  | [Roadmap](https://github.com/ragonxdragon/twinflow/blob/main/ROADMAP.md) section 3                                 |
| Until P5 completes, a minor bump carries the weight a major carries after 1.0.0 | [Foundations section 5.8](design/foundations.md#58-versioning-and-releases-c9)                                     |
| Every package carries one version, lockstep across the workspace                | Foundations section 5.8; every `__version__` in `packages/` reads `0.1.0`, on `main` and at each of the three tags |
| Each event schema subject has its own `MAJOR.MINOR`, separate from the release  | Foundations section 5.5, and `schemas/registry.yaml`                                                               |

Semantic Versioning 2.0.0 item 4 says a major version of zero is for initial
development. Under it, anything can change at any time, and the public API is
not stable. twinflow is at major zero. The rows in section 2 are the
exceptions this repository holds itself to anyway, and each one is a check
rather than an intention.

There are three tags: `v0.1.0`, `v0.2.0`, and `v0.3.0`. Everything on `main`
after `v0.3.0` is unreleased.

## 2. What is promised below 1.0.0

| Promise                                                                                     | Held by                                                                                 | Test or command                                                                                         |
| ------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| A published schema file equals a fresh generation from its model                            | `tools/gen_schemas.py --check`                                                          | Run by `scripts/ci-local.sh`, the `justfile`, and `.github/workflows/release.yml`                       |
| Within one subject major, no change in the rejected rows of section 5 is accepted           | `compare_schemas` in `packages/twinflow-schemas/src/twinflow/schemas/compat.py`         | `packages/twinflow-schemas/tests/test_schema_registry.py`, gate `VAL-GATE-SCH-001`                      |
| Every schema file on disk is named in `schemas/registry.yaml`                               | The registry manifest                                                                   | `test_the_registry_lists_every_published_file`                                                          |
| Every event carries the CloudEvents 1.0.2 envelope, with an unknown attribute refused       | `Envelope` in `packages/twinflow-schemas/src/twinflow/schemas/envelope.py`              | `test_envelope_rejects_an_unknown_field` in `packages/twinflow-schemas/tests/test_envelope.py`          |
| The canonical event order is sim time, then producer as bytes, then sequence as an integer  | `Envelope.total_order_key`, doctrine D-07                                               | `test_total_order_key_is_sim_ts_then_producer_then_seq` and `test_seq_orders_numerically_not_lexically` |
| A recorded run loads only when its log hash, event count, and snapshot match its sidecar    | `read_run` in `packages/twinflow-storage/src/twinflow/storage/adapters/files.py`        | `packages/twinflow-storage/tests/test_adapters.py`                                                      |
| Every shipped profile validates against facility schema major 1                             | `load_facility` against `schemas/config/facility/v1.json`                               | `test_every_shipped_profile_validates` in `packages/twinflow-config/tests/test_config_validation.py`    |
| REST routes live under `/api/v1`, and `/healthz`, `/readyz`, and `/version` stay outside it | `API_PREFIX` and `UNVERSIONED_PATHS` in `packages/twinflow-api/src/twinflow/api/app.py` | `test_healthz_readyz_and_version_sit_outside_the_versioned_prefix`                                      |
| A declared route that is not built answers `TF-A020`, not an empty `200`                    | `NOT_INSTALLED` in the same module                                                      | `test_every_route_this_phase_did_not_build_says_so_with_tf_a020`                                        |
| An API error is an RFC 9457 problem document carrying a `TF-A` code                         | `packages/twinflow-api/src/twinflow/api/problems.py`                                    | `test_both_metric_answers_are_problem_documents_carrying_their_code`                                    |
| Event pages use an opaque cursor in canonical order, and an `offset` parameter is refused   | `page_of` and `_refuse_offset`                                                          | `test_walking_the_cursor_sees_the_whole_log_once` and `test_offset_pagination_is_not_offered`           |

## 3. What is not promised below 1.0.0

| Not promised                                         | Why, and what would change it                                                                                                                                                                                                                                                                                      |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| A stable Python API between minor releases           | Foundations 5.8 assigns the check to gate `SEMVER-1` and the tool griffe. Neither is in the tree: the root `pyproject.toml` lists griffe as a dependency still to arrive                                                                                                                                           |
| A stable REST response shape between minor releases  | Gate `SEMVER-2` diffs a committed `api/openapi.v1.json`. That file and its `just api-spec` recipe do not exist                                                                                                                                                                                                     |
| An older release reading a run a newer release wrote | `Envelope` forbids unknown attributes, so an older reader refuses a newer attribute. This is deliberate and stays so after 1.0.0                                                                                                                                                                                   |
| A stable run directory layout                        | The layout carries no format version. See section 6                                                                                                                                                                                                                                                                |
| A payload schema for every event                     | Envelope v1 declares `data` as a free object. Four event payloads have a published schema on `main`: the rows from `iot/device_boot` to `integration/webhook_delivery_attempted` of the first table in section 4. The two `repo` rows after them are artifact records with no envelope. The other events have none |
| A stable MCP tool list between releases              | The MCP server is in the tree, in `packages/twinflow-agent/src/twinflow/agent/mcp.py`. Each tool names the release it arrived in, and no gate compares the tools of one release with the next. Work package WP-P3-01 stays `planned`                                                                               |
| A schema snapshot id per release                     | Foundations 5.7 designs one. `schemas/registry.yaml` has no such field yet                                                                                                                                                                                                                                         |

## 4. The compatibility table

Foundations section 5.7 places this table in `CHANGELOG.md` and gives gate
`SEMVER-3` the job of checking it against the registry. Neither the table in
`CHANGELOG.md` nor the gate exists yet, so the table lives here until they do.
Every cell is read from the tag or from the tree.

The first table has one row for each subject of `schemas/registry.yaml`, in
the order of that file, and the version of the subject at each release.

| Subject                                  | v0.1.0 | v0.2.0 | v0.3.0 | Unreleased |
| ---------------------------------------- | ------ | ------ | ------ | ---------- |
| `envelope`                               | 1.0    | 1.0    | 1.0    | 1.0        |
| `config/metrics`                         | 1.0    | 1.0    | 1.0    | 1.0        |
| `config/sensor_catalog`                  | absent | absent | absent | 1.0        |
| `config/sensor_capabilities`             | absent | absent | absent | 1.0        |
| `config/sensor_fault_schedule`           | absent | absent | absent | 1.0        |
| `config/facility`                        | 1.0    | 1.0    | 1.0    | 1.0        |
| `ops/release_tagged`                     | absent | 1.0    | 1.0    | 1.0        |
| `agent/eval_result`                      | absent | absent | 1.0    | 1.0        |
| `telemetry/sensor_reading`               | absent | absent | absent | 1.0        |
| `iot/device_boot`                        | absent | absent | absent | 1.0        |
| `iot/fault_injected`                     | absent | absent | absent | 1.0        |
| `fleet/fault_detected`                   | absent | absent | absent | 1.0        |
| `integration/webhook_delivery_attempted` | absent | absent | absent | 1.0        |
| `repo/loadtest_sample`                   | absent | absent | absent | 1.0        |
| `repo/loadtest_summary`                  | absent | absent | absent | 1.0        |

The second table has what each release reads and serves.

| Release    | Run directory | REST      | Reads runs from                | Reads configs from                                |
| ---------- | ------------- | --------- | ------------------------------ | ------------------------------------------------- |
| v0.1.0     | absent        | absent    | No run format exists           | Facility `version: "1"`                           |
| v0.2.0     | four files    | `/api/v1` | Run directories in this format | Facility `version: "1"`, v0.1.0 profiles included |
| v0.3.0     | four files    | `/api/v1` | Run directories in this format | Facility `version: "1"`, v0.1.0 profiles included |
| Unreleased | four files    | `/api/v1` | Run directories in this format | Facility `version: "1"`, v0.1.0 profiles included |

How to check each cell:

- The subject table comes from `git show <tag>:schemas/registry.yaml` for
  each tag and from `schemas/registry.yaml` on `main`.
  `tests/test_compatibility_page.py` reads the same files and fails when a
  cell disagrees, when a subject has no row, or when a tag has no column.
- No published file changed after the release that added it.
  `git diff --stat v0.1.0 -- schemas/envelope schemas/config/facility schemas/config/metrics`,
  `git diff --stat v0.2.0 -- schemas/ops`, and
  `git diff --stat v0.3.0 -- schemas/agent` each print nothing.
- The run directory and REST columns for v0.1.0 come from
  `git ls-tree -r --name-only v0.1.0`. Neither
  `packages/twinflow-storage/src/twinflow/storage/adapters/files.py` nor
  `packages/twinflow-api` is in the tag. Both are in v0.2.0.
- The run directory is the same four files from v0.2.0 on.
  `git diff --stat v0.2.0 -- packages/twinflow-storage/src/twinflow/storage/adapters/files.py`
  prints nothing, so the writer and the reader of a run are the ones v0.2.0
  shipped.
- The config column rests on
  [Migration story section 4](migration.md#4-moving-a-facility-config-forward):
  the facility schema differ reports no incompatible change from v0.1.0, and
  `profiles/starter_dc.yaml` is unchanged since the tag.

## 5. Schema change rules

These are the rules `compare_schemas` applies within one subject major. Each
row names the test in `packages/twinflow-schemas/tests/test_schema_registry.py`
that holds it.

| Change                                                      | Within a major                               | Test                                                          |
| ----------------------------------------------------------- | -------------------------------------------- | ------------------------------------------------------------- |
| Add an optional property with a default                     | Allowed                                      | `test_adding_an_optional_property_with_a_default_is_allowed`  |
| Add a required property                                     | Rejected                                     | `test_adding_a_required_property_is_rejected`                 |
| Remove a property                                           | Rejected                                     | `test_removing_a_property_is_rejected`                        |
| Rename a property                                           | Rejected, read as a removal plus an addition | `test_renaming_a_property_reads_as_a_removal_and_an_addition` |
| Make an optional property required                          | Rejected                                     | `test_making_an_optional_property_required_is_rejected`       |
| Make a required property optional                           | Rejected                                     | `test_making_a_required_property_optional_is_rejected`        |
| Change a type                                               | Rejected                                     | `test_changing_a_type_is_rejected`                            |
| Narrow a numeric or length bound                            | Rejected                                     | `test_narrowing_a_range_is_rejected`                          |
| Widen a bound on a field without `x-twinflow-open-range`    | Rejected                                     | `test_widening_a_closed_range_is_rejected`                    |
| Widen a bound on a field with `x-twinflow-open-range: true` | Allowed                                      | `test_widening_an_open_range_is_allowed`                      |
| Add an enum member without `x-twinflow-open-enum`           | Rejected                                     | `test_adding_an_enum_member_is_rejected_on_a_closed_enum`     |
| Add an enum member with `x-twinflow-open-enum: true`        | Allowed                                      | `test_adding_an_enum_member_is_allowed_on_an_open_enum`       |
| Remove an enum member                                       | Rejected, open enum or not                   | `test_removing_an_enum_member_is_rejected_even_when_open`     |
| Change a string `pattern`                                   | Rejected                                     | No test. The rule is in `compat.py` only                      |
| Add a property with no default that is not nullable         | Rejected                                     | No test. The rule is in `compat.py` only                      |

Two differences from the table in foundations section 5.5 are worth knowing.
Foundations allows a widened string pattern on an open-range field, and
`compat.py` rejects every pattern change. The code is the stricter of the two,
and it is what runs. Foundations also lists adding and deprecating a subject;
those are registry edits, and the differ does not see them.

A change the differ rejects needs a new major. The steps are in
[Migration story section 5](migration.md#5-making-a-breaking-schema-change).

## 6. The recorded run directory

`write_run` writes one directory per run, named by run id, under the historian
root. `read_run` reads it back. Both are in
`packages/twinflow-storage/src/twinflow/storage/adapters/files.py`.

| File              | Holds                                                                                         | Inside the log hash   |
| ----------------- | --------------------------------------------------------------------------------------------- | --------------------- |
| `snapshot.json`   | The config snapshot of doctrine D-01: run id, seed, mode, config and schema hashes, tick rate | No, hashed separately |
| `events.jsonl`    | One canonical JSON envelope per line, in appended order                                       | Yes                   |
| `arrivals.jsonl`  | The sim instant each event reached the historian, keyed by event id                           | No                    |
| `provenance.json` | The sidecar: wall-clock start and finish, host, package versions, event count, log hash       | No                    |

The wall-clock instants and the host name stay out of the hashed files on
purpose. Doctrine D-01 requires two runs of one config on two machines to
compare equal, and a host name inside the hash makes that false.

The layout has no version field. A reader identifies it by the four file names,
which are module constants (`SNAPSHOT_FILE`, `EVENTS_FILE`, `ARRIVALS_FILE`,
`PROVENANCE_FILE`). Changing a name, adding a required file, or changing what a
file holds is a breaking change to every recorded run. No gate catches it, so
it is a review item.

## 7. Open gaps

- Gates `SEMVER-1`, `SEMVER-2`, `SEMVER-3`, `SCHEMA-2`, `SCHEMA-5`, `SCHEMA-9`,
  and `MIG-2` from foundations sections 5.5, 5.7, and 5.8 are not built.
- `compare_schemas` compares top-level `properties` only. A change inside a
  nested object passes it.
- No CI job runs the differ against the previous tag.
  `tests/test_compatibility_page.py` holds the subject table of section 4 to
  the registry of each tag. The second table was checked by hand.
- No tag changed `__version__`. Every package reads `0.1.0` at `v0.2.0` and
  at `v0.3.0`, so the lockstep version does not say which release a package
  is from.
- `scripts/checks/release-gate.py` maps a `Removed` heading in `CHANGELOG.md`
  to a required major bump and has no rule for major zero. Read literally, a
  removal before P5 asks for v1.0.0, which disagrees with the foundations
  rule in section 1. Until the gate changes, record a removal below 1.0.0 as a
  deprecation.
- Gate `VAL-GATE-REL-001` in `gates.yaml` asserts that the compatibility table
  is complete. `release-gate.py` checks the CHANGELOG section, the bump, and
  the metric markers. It does not read this table.
