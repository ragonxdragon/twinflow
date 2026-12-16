---
title: twinflow-replay
description: Record a simulated shift into a static, self-checking bundle, check a bundle, and publish a site that plays it in a browser.
topic_type: concept
audience: contributors, and adopters who want the bundle format alone
---

# twinflow-replay

A recorded run as files a static host can serve, and a check that says whether
those files are still the run they claim to be.

```bash
pip install twinflow-replay
```

Installing it brings pydantic and `twinflow-schemas`, and nothing else. `check`
needs no simulator and no viewer. `record` needs a runner and `publish` needs a
viewer, and both are found through entry points rather than imported:

| Group                     | Used by   | Registered by                                     |
| ------------------------- | --------- | ------------------------------------------------- |
| `twinflow.runners`        | `record`  | A simulator. Nothing in this release registers it |
| `twinflow.viewer_assets`  | `publish` | `twinflow-dashboard`, under the name `dashboard`  |

With neither installed, `record` fails with "no runner installed" and `publish`
with "no viewer asset provider installed: pip install twinflow-dashboard".

## The bundle

`replay.manifest.v1`, from section 4.4 of
[the dashboard and replay design](../../docs/design/dashboard-replay.md). A
bundle directory holds:

- `manifest.json`, sorted and indented.
- `events/NNNN.ndjson.gz`, the run's envelopes in canonical JSON, one sim hour
  to a chunk, gzipped at a fixed level with no timestamp.
- `findings.json`, the findings the run's judge produced.
- `transcript.json` and `cassette.json`, when the caller hands them in: the
  agent's recorded answers, and the model responses they were resolved from.

Every number in the manifest is counted or measured from those files. Each
chunk carries its size, its sha256, its envelope count, its sim-time range, and
the sequence range of each producer in it. The run carries the log hash its
envelopes hash to, so a reader can check a download without trusting the page.

`budget.bytes_gz` is gate `BG-BUNDLE-1`: the gzipped bytes of every file the
manifest names plus the manifest itself. `record` refuses a bundle over
`budget.limit_bytes_gz` and prints each file's share.

What the manifest does not carry yet, and says so with zero counts and empty
lists: view-model frames, keyframes, and media. Nothing in this release records
them.

## Check

```bash
twinflow-replay check site/replay/bundle
```

Checks every hash, size, count, and sequence range, recomputes the log hash
and the gzipped size, and fails on a file the manifest does not name. Exit
code 1 when the bundle is not intact.

## Record and publish

```python
from twinflow.replay import ReplayConfig, publish, record

bundle = record(config, runner, findings=report)
publish(bundle, out, base_path="/twinflow/replay/", viewer_config=bootstrap)
```

`publish` writes `index.html` (the viewer page with the content security policy
in a `<meta>` element, because a static host sends no headers), `config.json`,
and `bundle/` with the bundle, a dataset card, and `provenance.json`. Every
wall-clock and environment value lives in `provenance.json`, outside the
manifest, so two recordings of one seed are byte-identical everywhere else.

`just demo-site` records the scripted demo's shift this way, and the Pages
workflow publishes it at <https://ragonxdragon.github.io/twinflow/replay/>.
