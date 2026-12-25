---
title: Migration story
description: How a recorded run, a facility config, and an event schema move from one twinflow release to the next, and which parts of that path are built today.
topic_type: concept
audience: contributors
---

# Migration story

A twinflow release can change four contracts and one on-disk format. This page
says what happens to each when you move to a newer release, which of the
mechanisms in [foundations section 5.7](design/foundations.md#57-migrations-c6)
exist in the tree today, and what you do in the meantime.

[Compatibility](compatibility.md) is the companion page. It holds the table of
which release reads what, and the list of what is promised below 1.0.0. This
page is the procedure; that page is the reference.

## Contents

1. [What a release can change](#1-what-a-release-can-change)
2. [What is built and what is designed](#2-what-is-built-and-what-is-designed)
3. [Moving a recorded run forward](#3-moving-a-recorded-run-forward)
4. [Moving a facility config forward](#4-moving-a-facility-config-forward)
5. [Making a breaking schema change](#5-making-a-breaking-schema-change)
6. [Open gaps](#6-open-gaps)

## 1. What a release can change

Foundations section 5.8 names four versioned contracts. Each has its own
version carrier, and a migration story has to cover each one separately.

| Contract                  | Version carrier today                                                 | Where it lives                                                  |
| ------------------------- | --------------------------------------------------------------------- | --------------------------------------------------------------- |
| Python package public API | The release version, lockstep: every package reads `0.1.0`            | `__version__` in each `packages/*/src/twinflow/*/__init__.py`   |
| REST contract             | The URL major, `/api/v1`                                              | `API_PREFIX` in `packages/twinflow-api/src/twinflow/api/app.py` |
| Event schemas             | `MAJOR.MINOR` per subject                                             | `schemas/registry.yaml`                                         |
| Facility config           | The `version` key inside the file, whose only accepted value is `"1"` | `schemas/config/facility/v1.json`                               |

The MCP contract is the fifth row in the design. The server is in the tree on
stdio, in `packages/twinflow-agent/src/twinflow/agent/mcp.py`, and its carrier
is the `since_version` of each tool, which the server sends as
`twinflow/since_version`. No gate compares the tools of one release with the
next, and work package WP-P3-01 in `roadmap.yaml` stays `planned`.

The recorded run directory is not one of the four contracts, and it is the
artifact a user is most likely to hold across an upgrade. It is the four files
`write_run` produces in
`packages/twinflow-storage/src/twinflow/storage/adapters/files.py`:
`snapshot.json`, `events.jsonl`, `arrivals.jsonl`, and `provenance.json`.

## 2. What is built and what is designed

Foundations section 5.7 specifies a migration framework with three parts: store
migrations, upcasters for recorded runs, and a config upgrader. None of the
three is in the tree. The table separates the designed mechanism from the part
that runs today, so nobody plans an upgrade around a command that does not
exist.

| Designed in foundations 5.7                                                      | In the tree today                                                                                                                   |
| -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| Store migrations under `migrations/<domain>/`, applied by `tf historian migrate` | Not built. There is no `migrations/` directory and no historian table to migrate: the historian writes the four-file run directory  |
| An upcaster registry, `twinflow.schemas.upcast`, and gate `SCHEMA-5`             | Not built. No module or gate of that name exists                                                                                    |
| Archived golden logs under `tests/fixtures/logs/` replayed by gate `MIG-2`       | Not built. No archived log exists yet, because no tagged release has written a run directory                                        |
| A config upgrader, `tf config upgrade`                                           | Not built. Facility schema major 1 is the only major                                                                                |
| A CHANGELOG compatibility table checked by gate `SEMVER-3`                       | The table is in [Compatibility](compatibility.md#4-the-compatibility-table). `CHANGELOG.md` does not carry it, and no gate reads it |

What does run today is the part that refuses a change before it ships:

- `twinflow.schemas.compare_schemas` in
  `packages/twinflow-schemas/src/twinflow/schemas/compat.py` holds the
  compatibility rules of foundations section 5.5 as code.
  `tools/schema_diff.py` is its command line.
- `tools/gen_schemas.py --check` fails when a published schema file and the
  model it is generated from disagree. `scripts/ci-local.sh`, the `justfile`,
  and the release workflow all run it.
- `read_run` re-hashes every run directory it loads and refuses one whose log
  hash, event count, or snapshot does not match the sidecar.

Ruling R30 in `ROADMAP.md` places the migration story at P2, because from
v0.3.0 there are published recordings to promise compatibility with. In
`roadmap.yaml`, work package WP-P2-10 lists this page and the compatibility
page as its deliverables and nothing else. The upcaster code that R30 also
describes has no work package yet, which section 6 lists as a gap.

## 3. Moving a recorded run forward

### What a newer release does with an older run

`read_run` loads a run directory by parsing each line of `events.jsonl` into the
`Envelope` model of `twinflow.schemas`. That model is declared with
`extra="forbid"`. Two consequences follow, and both are tested in
`packages/twinflow-schemas/tests/test_envelope.py`:

- A newer reader loads an older log as long as the envelope gained no required
  attribute. Doctrine D-07 makes adding an envelope attribute a major version
  bump on every subject, so within envelope major 1 this holds by policy.
- An older reader refuses a newer log that carries an attribute it does not
  know (`test_envelope_rejects_an_unknown_field`). Forward compatibility is not
  offered. Read a run with the release that wrote it, or a later one.

The event payload in `data` is a free object in envelope v1. No per-subject
payload schema is checked at read time, so a payload change inside a subject
does not stop a run from loading. It can still change what a consumer computes
from it.

### What a run directory refuses

`read_run` raises `ArchiveError` and loads nothing when any of these hold. Each
case has a test in `packages/twinflow-storage/tests/test_adapters.py`.

| Condition                                               | Test                                                     |
| ------------------------------------------------------- | -------------------------------------------------------- |
| One of the four files is missing                        | `test_a_missing_file_is_refused_by_name`                 |
| The replayed log hash differs from `provenance.json`    | `test_an_edited_log_fails_the_hash_check`                |
| An event has no arrival record                          | `test_a_missing_arrival_is_refused_rather_than_invented` |
| The replayed event count differs from `provenance.json` | `test_an_event_count_that_disagrees_is_refused`          |

The API process reads every run under its historian root at start and refuses
to start when one fails, per the module docstring of
`packages/twinflow-api/src/twinflow/api/__main__.py`. One bad directory
therefore stops the whole `api` service rather than being skipped.

### The procedure today

1. Keep the run directory and note the release that wrote it. The directory
   carries no format version field, so the release tag is the only record of
   which format it is in.
2. Start the newer release over the same historian root. If `api` starts and
   `/readyz` answers ready, the run loaded and its log hash verified.
3. If it refuses, the refusal names the file and the reason. Move the directory
   out of the root and report the refusal as an issue against the newer
   release. A run that an older release wrote and a newer one rejects is a
   compatibility break, and [Compatibility](compatibility.md) says such a break
   needs an upcaster.
4. A simulation run can also be re-recorded from its profile and seed, because
   the facility schema describes the seed as producing byte-identical logs on
   one pinned platform. A garage-tier recording from a live broker has no seed
   that regenerates it, so keep the directory and the release that wrote it.

## 4. Moving a facility config forward

`schemas/config/facility/v1.json` declares `version` as a required string whose
only allowed value is `"1"`. `load_facility` in
`packages/twinflow-config/src/twinflow/config/_impl/loader.py` validates every
profile against that published file, so a config naming any other version is
refused at load with a schema error.

Within major 1, changes to the facility schema are held to the rules in
[Compatibility](compatibility.md#5-schema-change-rules). Running the differ
from the v0.1.0 tag to the current tree reports no incompatible change:

```bash
git show v0.1.0:schemas/config/facility/v1.json > facility-v010.json
uv run python tools/schema_diff.py facility-v010.json schemas/config/facility/v1.json
```

`profiles/starter_dc.yaml` is byte-identical to its v0.1.0 copy, and
`test_every_shipped_profile_validates` in
`packages/twinflow-config/tests/test_config_validation.py` loads every shipped
profile on every test run. A profile written for v0.1.0 therefore loads today
without an edit.

When facility major 2 exists, the upgrader of foundations section 5.7 is the
path: `tf config upgrade <path> --to 2.0`, preserving comments through ruamel
round-trip. Until then there is nothing to upgrade.

## 5. Making a breaking schema change

This is the contributor half. `tools/schema_diff.py` prints the same list when
it blocks a change, and foundations section 5.5 is the source.

1. Run `uv run python tools/schema_diff.py OLD.json NEW.json`. Exit code 0
   means the change is allowed within the major. Exit code 1 prints one line
   per incompatible change.
2. If any line prints, the change needs a new major. Write `vN.0.json` beside
   the current file and keep the current file in place. The header of
   `schemas/registry.yaml` says a historical version is never deleted, because
   a recorded run refers to the version it was written under.
3. Add the new version to `schemas/registry.yaml`, and set `parallel_until` on
   the superseded version to the release that ends the overlap window.
4. Ship an upcaster from every prior major in the same commit. The registry for
   it does not exist yet, so the first breaking change creates
   `twinflow.schemas.upcast` as foundations 5.7 specifies.
5. Add a row to the table in [Compatibility](compatibility.md#4-the-compatibility-table).

Steps 1 and 2 are checked today: the differ in step 1, and
`test_the_registry_lists_every_published_file` in step 2, which fails when a
schema file on disk is missing from the registry. Steps 3 to 5 are review
items until gates `SCHEMA-9`, `SCHEMA-5`, and `SEMVER-3` exist.

## 6. Open gaps

- No upcaster, store migration, or config upgrader exists, and no work package
  in `roadmap.yaml` delivers one. The first breaking change has to build the
  framework before it can ship.
- The run directory carries no format version. A future change to the layout
  has nothing to branch on except the set of files present.
- `compare_schemas` reads the top-level `properties` of a schema only. A change
  inside a nested object, such as a station inside the facility `layout`,
  passes the differ unchecked.
- No gate diffs a published schema against the previous tag. The differ is
  tested on constructed pairs in
  `packages/twinflow-schemas/tests/test_schema_registry.py`, and it runs against
  real history only when somebody runs it by hand, as in section 4.
- `test_the_registry_lists_every_published_file` compares the registry with the
  files on disk. Deleting a historical version together with its registry entry
  passes it.
- `read_run` verifies hashes, which catches an accidental edit or a truncated
  write. The hash is not a signature, so it does not detect a deliberate
  rewrite of all four files. [The threat model](design/threat-model.md#5-b3-historian-volume-to-api-process)
  lists this under tampering.
