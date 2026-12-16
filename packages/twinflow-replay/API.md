---
title: twinflow-replay API
description: Every public symbol twinflow-replay owns, which boundary rule A1.4 requires each package to list.
topic_type: reference
audience: contributors
---

# twinflow-replay API

Boundary rule A1.4 gives every public symbol exactly one owning package. These
are the names this package owns. Gate `IMPORT-3` fails when `__all__` and this
package's declared ownership disagree.

## Operations

| Symbol             | Kind     | What it is                                                       |
| ------------------ | -------- | ---------------------------------------------------------------- |
| `record`           | function | Run a seeded shift through a runner and return it as a bundle    |
| `check`            | function | Check a bundle on disk against its manifest                      |
| `publish`          | function | Write a bundle and its viewer as a static site                   |
| `build_bundle`     | function | Lay recorded envelopes out as a bundle, and measure it           |
| `installed_runner` | function | The runner registered on `twinflow.runners`, or a named failure  |
| `ReplayConfig`     | class    | The seed, configuration, horizon, run identity, and size budget  |
| `SimRunner`        | protocol | What `record` asks of a simulator                                |

## The bundle

| Symbol           | Kind  | What it is                                                  |
| ---------------- | ----- | ----------------------------------------------------------- |
| `Bundle`         | class | A manifest and the bytes of every file it names             |
| `BundleManifest` | class | `replay.manifest.v1`                                        |
| `RunRecord`      | class | The run a bundle records                                    |
| `Counts`         | class | Frames, envelopes, findings, devices, and agent turns       |
| `Chunk`          | class | One gzipped chunk, with its hash and ranges                 |
| `Keyframe`       | class | A seek target. No release records one yet                   |
| `FileEntry`      | class | A file named by size and hash                               |
| `Question`       | class | A recorded question. No release records one yet             |
| `Budget`         | class | `BG-BUNDLE-1`, the gzipped size against its limit           |
| `CheckReport`    | class | What `check` found: problems, warnings, and the size        |
| `ReplayError`    | class | A bundle that cannot be written, read, or published         |
| `BundleTooLarge` | class | A bundle over its `BG-BUNDLE-1` budget                      |

## Constants

| Symbol                    | What it is                                                     |
| ------------------------- | -------------------------------------------------------------- |
| `MANIFEST_SCHEMA`         | `replay.manifest.v1`                                           |
| `MANIFEST_FILENAME`       | `manifest.json`                                                |
| `DEFAULT_BUDGET_BYTES_GZ` | 25 MiB, the `BG-BUNDLE-1` budget the design chooses            |
| `BUNDLE_DIRECTORY`        | `bundle`, where `publish` writes the bundle under the site     |
| `STATIC_POLICY`           | The content security policy a static host carries in markup    |
| `POLICY_META`             | That policy as the `<meta>` line `publish` adds to the page    |
| `RUNNER_GROUP`            | `twinflow.runners`                                             |
| `VIEWER_GROUP`            | `twinflow.viewer_assets`                                       |
| `NO_RUNNER`               | The named failure when no runner is installed                  |
| `NO_VIEWER`               | The named failure when no viewer asset provider is installed   |
