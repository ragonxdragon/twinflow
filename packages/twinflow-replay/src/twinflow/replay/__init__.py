"""Record a shift into a static, seekable, self-checking bundle; check a bundle;
publish a static site that plays it.

docs/design/dashboard-replay.md section 2.2 is the brick's contract and section
4.4 the bundle format. The package depends on `twinflow-schemas` and pydantic
and on nothing else: `check` needs no simulator and no viewer, `record` finds a
runner and `publish` a viewer through entry points, each with a named failure
when none is installed.
"""

from __future__ import annotations

from twinflow.replay.bundle import (
    DEFAULT_BUDGET_BYTES_GZ,
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA,
    Budget,
    Bundle,
    BundleManifest,
    BundleTooLarge,
    CheckReport,
    Chunk,
    Counts,
    FileEntry,
    Keyframe,
    Question,
    ReplayError,
    RunRecord,
    build_bundle,
    check,
)
from twinflow.replay.publish import (
    BUNDLE_DIRECTORY,
    NO_VIEWER,
    POLICY_META,
    STATIC_POLICY,
    VIEWER_GROUP,
    publish,
)
from twinflow.replay.record import (
    NO_RUNNER,
    RUNNER_GROUP,
    ReplayConfig,
    SimRunner,
    installed_runner,
    record,
)

#: Read by tool.hatch.version, so this is the only place the version is written.
__version__ = "0.1.0"

__all__ = [
    "BUNDLE_DIRECTORY",
    "DEFAULT_BUDGET_BYTES_GZ",
    "MANIFEST_FILENAME",
    "MANIFEST_SCHEMA",
    "NO_RUNNER",
    "NO_VIEWER",
    "POLICY_META",
    "RUNNER_GROUP",
    "STATIC_POLICY",
    "VIEWER_GROUP",
    "Budget",
    "Bundle",
    "BundleManifest",
    "BundleTooLarge",
    "CheckReport",
    "Chunk",
    "Counts",
    "FileEntry",
    "Keyframe",
    "Question",
    "ReplayConfig",
    "ReplayError",
    "RunRecord",
    "SimRunner",
    "__version__",
    "build_bundle",
    "check",
    "installed_runner",
    "publish",
    "record",
]
