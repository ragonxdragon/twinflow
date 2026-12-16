"""Write a bundle and its viewer as a static site (dashboard-replay.md 5.11).

The viewer is the dashboard's single file, found through the
`twinflow.viewer_assets` entry-point group rather than imported, because
boundary rule 2.5 forbids an import between this package and the dashboard.
A missing provider is a named failure.

A static host sends no response headers, so the content security policy
travels in the page as a `<meta>` element. `frame-ancestors` is left out of it
because a browser ignores that directive in markup, and `connect-src` names the
page's own origin and nothing else, which is the zero-third-party-origin rule
of `BG-CSP-1`.

The site
--------
    index.html            the dashboard page plus one policy line
    config.json           the page's bootstrap, pointed at the bundle
    .nojekyll
    bundle/manifest.json  and every file it names
    bundle/dataset_card.md
    bundle/provenance.json

`provenance.json` holds every wall-clock and environment value, outside the
manifest, so two `record` runs of one seed still produce identical bundles.
"""

from __future__ import annotations

import json
import os
import platform
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, distributions, entry_points
from pathlib import Path
from typing import Any

from twinflow.replay.bundle import MANIFEST_FILENAME, Bundle, ReplayError
from twinflow.schemas.log_invariants import pretty_json

#: The entry-point group a viewer registers its asset directory on.
VIEWER_GROUP = "twinflow.viewer_assets"

#: The provider `publish` resolves.
VIEWER_NAME = "dashboard"

#: Asserted verbatim by `T-A1-2` (section 2.5).
NO_VIEWER = "no viewer asset provider installed: pip install twinflow-dashboard"

#: The directory the bundle is written to, under the site root.
BUNDLE_DIRECTORY = "bundle"

#: The static-host policy. The dashboard's served policy, with the API origin
#: dropped from `connect-src` and `frame-ancestors` dropped because a browser
#: ignores it in markup.
STATIC_POLICY = (
    "default-src 'none'; "
    "script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "form-action 'none'; "
    "base-uri 'none'"
)

POLICY_META = f'    <meta http-equiv="Content-Security-Policy" content="{STATIC_POLICY}" />\n'

_CHARSET = '<meta charset="utf-8" />\n'


def viewer_directory(name: str = VIEWER_NAME) -> Path:
    """The asset directory the named viewer provider registers."""
    for point in entry_points(group=VIEWER_GROUP):
        if point.name == name:
            provider: Callable[[], Path] = point.load()
            return Path(provider())
    raise ReplayError(NO_VIEWER)


def static_page(page: str) -> str:
    """The viewer page with the static-host policy in its head."""
    if page.count(_CHARSET) != 1:
        raise ReplayError("the viewer page does not declare its charset exactly once")
    return page.replace(_CHARSET, _CHARSET + POLICY_META)


def dataset_card(bundle: Bundle, *, base_path: str) -> str:
    """Section 4.4.4: generation parameters, seed, config hash, license, and the
    synthetic-data declaration, written from the manifest."""
    manifest = bundle.manifest
    run = manifest.run.model_dump(mode="json")
    rows = "\n".join(f"| `{key}` | `{run[key]}` |" for key in sorted(run))
    return (
        "# Dataset card: one recorded shift\n\n"
        f"Every value in this bundle is synthetic ({run['synthetic']}). It was produced by "
        "twinflow's own simulator from a seed and a configuration, not collected from an "
        "operation, and no real company, facility, product, shipment, or person is depicted.\n\n"
        f"The viewer for this bundle is served at `{base_path}`.\n\n"
        "## Generation\n\n"
        "| Field | Value |\n| --- | --- |\n"
        f"{rows}\n\n"
        "## Contents\n\n"
        f"- `{MANIFEST_FILENAME}`: `{manifest.manifest_schema}`, tier `{manifest.tier}`\n"
        f"- {len(manifest.chunks)} chunks holding {manifest.counts.envelopes} envelopes\n"
        f"- {manifest.counts.findings} findings\n"
        f"- {manifest.budget.bytes_gz} bytes gzipped in total\n\n"
        "`twinflow-replay check <directory>` checks every hash and count above.\n\n"
        "## License\n\n"
        "Apache-2.0, the license of the software that generated it.\n"
    )


def provenance(extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Every value that differs between two builds of one seed."""
    versions: dict[str, str] = {}
    for dist in distributions():
        name = dist.metadata["Name"]
        if name and name.startswith("twinflow-"):
            versions[name] = dist.version
    server = os.environ.get("GITHUB_SERVER_URL")
    repository = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    # provenance.json is the one file wall-clock values are allowed into (4.4.4).
    stamp = datetime.now(UTC).isoformat()  # nondeterminism-ok: provenance sidecar
    record: dict[str, Any] = {
        "generated_at": stamp,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "packages": dict(sorted(versions.items())),
        "ci_run_url": f"{server}/{repository}/actions/runs/{run_id}"
        if server and repository and run_id
        else None,
        "commit": os.environ.get("GITHUB_SHA"),
        # GitHub spells the runner image variable in mixed case.
        "runner_image": os.environ.get("ImageVersion"),  # noqa: SIM112
    }
    record.update(extra or {})
    return record


def publish(
    bundle: Bundle,
    out: Path,
    *,
    base_path: str = "/",
    viewer_config: Mapping[str, Any] | None = None,
    provenance_extra: Mapping[str, Any] | None = None,
) -> None:
    """Write the site for one bundle into `out`, which must be absent or empty.

    `viewer_config` is the page's bootstrap. `publish` points it at the bundle
    and drops any API address, because a static site has no API behind it.
    """
    if not (base_path.startswith("/") and base_path.endswith("/")):
        raise ReplayError(f"base_path {base_path!r} starts and ends with a slash")
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty; remove it or name another directory")
    try:
        page = (viewer_directory() / "index.html").read_text(encoding="utf-8")
    except PackageNotFoundError as error:
        raise ReplayError(NO_VIEWER) from error

    config: dict[str, Any] = dict(viewer_config or {})
    config.pop("api_base_url", None)
    config.setdefault("mode", "replay")
    config.setdefault("tick_hz", bundle.manifest.run.tick_hz)
    config["bundle"] = f"{BUNDLE_DIRECTORY}/{MANIFEST_FILENAME}"

    bundle.write(out / BUNDLE_DIRECTORY)
    (out / BUNDLE_DIRECTORY / "dataset_card.md").write_text(
        dataset_card(bundle, base_path=base_path), encoding="utf-8"
    )
    (out / BUNDLE_DIRECTORY / "provenance.json").write_text(
        json.dumps({**provenance(provenance_extra), "base_path": base_path}, indent=2) + "\n",
        encoding="utf-8",
    )
    (out / "config.json").write_text(pretty_json(config), encoding="utf-8")
    (out / "index.html").write_text(static_page(page), encoding="utf-8")
    (out / ".nojekyll").write_bytes(b"")
