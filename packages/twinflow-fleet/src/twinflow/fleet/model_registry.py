"""The model registry: each model as a versioned record, and the lineage that ties it to its data.

docs/design/ai-layer.md 5.12, item E43a. A model is registered once per
version as a `ModelRecord`. The record pins what a retrain needs to give the
same model again (D-04): the dataset card, the feature spec, the code commit,
the seed, and the digest of the artifact that came out.

Lineage is a graph of six kinds of node, and each edge is written when the
thing downstream of it is recorded:

    dataset card -> feature spec -> training run -> model -> deployment -> prediction batch

`lineage` reads the graph forward from a model. `why` reads it back from a
prediction batch to the data that trained the model that made it.

The registry is projected from events in the canonical total order
`(sim_ts, producer_id, seq)` (D-07), as the device registry is. `apply`
refuses an event that sorts at or before the last one, and `replay` sorts a
batch before applying it. The same events give the same registry.

A reference to a model pins a version: `resolve("pdm-iforest@1.2.0")`. A
reference with no version, or with a tag in place of one, is refused, because
a floating reference lets the same config load two different models (D-04).
`latest` exists as a question a person asks, and no reference resolves
through it.

Three choices here go past what 5.12 and the event inventory of 4.1 state:

- The design names a package `twinflow-mlops`. The code is this module, which
  is where work package WP-P3-08 in `roadmap.yaml` places it.
- `mlops.model.deployed.v1` and `mlops.prediction.batch.v1` are not in the
  inventory. Lineage needs a deployment node and a prediction batch node, and
  no listed subject carries either.
- A version is three numbers, `MAJOR.MINOR.PATCH`. The pre-release and build
  tags of Semantic Versioning are refused.

Not built, and owned by E43b: drift monitors, shadow scoring, promotion,
rollback, and retraining triggers. Every record here has status `candidate`,
and nothing in this module changes it. The `twinflow-mlops` command line is
not built.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ModelFamily = Literal[
    "pdm", "forecast", "cv", "surrogate", "dispatcher", "slm", "cascade", "router"
]

ModelStatus = Literal["candidate", "shadow", "champion", "retired"]

LineageKind = Literal[
    "dataset_card", "feature_spec", "training_run", "model", "deployment", "prediction_batch"
]

#: A model id is also one label of an RNG stream name, so it holds no dot.
_ID = r"^[a-z0-9][a-z0-9-]{2,63}$"
_VERSION = r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$"
_SHA256 = r"^[0-9a-f]{64}$"
_COMMIT = r"^[0-9a-f]{7,40}$"


class ModelRegistryError(ValueError):
    """An event, a reference, or a query the model registry cannot honor."""


def artifact_digest(payload: bytes) -> str:
    """The sha256 of a model artifact's bytes, as a `ModelRecord` carries it."""
    return hashlib.sha256(payload).hexdigest()


def feature_spec_hash(features: Sequence[str]) -> str:
    """The sha256 of a feature list, in the order the model reads its columns.

    The order is part of the spec: the same names in another order feed the
    model other columns, and hash differently.
    """
    names = list(features)
    if not names or any(not name for name in names):
        raise ModelRegistryError("a feature spec names at least one feature, each by a name")
    if len(set(names)) != len(names):
        raise ModelRegistryError("a feature spec names each feature once")
    encoded = json.dumps(names, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _version_key(version: str) -> tuple[int, int, int]:
    major, minor, patch = version.split(".")
    return (int(major), int(minor), int(patch))


class _Described(BaseModel):
    """The fields a registration event and a record share: what the model is and came from."""

    model_config = ConfigDict(frozen=True)

    model_id: str = Field(pattern=_ID)
    family: ModelFamily
    version: str = Field(pattern=_VERSION)
    framework: str = Field(min_length=1)
    training_run_id: str = Field(min_length=1)
    dataset_card_id: str = Field(min_length=1)
    feature_spec_hash: str = Field(pattern=_SHA256)
    code_commit: str = Field(pattern=_COMMIT)
    seed: int = Field(ge=0)
    metrics: dict[str, float] = Field(default_factory=dict)
    artifact_sha256: str = Field(pattern=_SHA256)
    license: str = Field(min_length=1)

    @field_validator("metrics")
    @classmethod
    def _finite_named_metrics(cls, metrics: dict[str, float]) -> dict[str, float]:
        for name, value in metrics.items():
            if not name:
                raise ValueError("a metric has a name")
            if not math.isfinite(value):
                raise ValueError(f"metric {name!r} is not finite")
        return metrics

    @property
    def ref(self) -> str:
        """The pinned reference to this version: `model_id@version`."""
        return f"{self.model_id}@{self.version}"

    @property
    def seed_stream(self) -> str:
        """The RNG stream a retrain draws from (iot-fleet.md 5.29)."""
        return f"model.train.{self.model_id}.seed"


class ModelRecord(_Described):
    """One version of one model: what it is, what it came from, and its status."""

    status: ModelStatus = "candidate"
    promoted_at: float | None = None
    retired_at: float | None = None


class _Event(BaseModel):
    model_config = ConfigDict(frozen=True)

    sim_ts: float
    producer_id: str = Field(min_length=1)
    seq: int = Field(ge=0)

    @property
    def order(self) -> tuple[float, str, int]:
        return (self.sim_ts, self.producer_id, self.seq)


class ModelRegistered(_Event, _Described):
    """`mlops.model.registered.v1`: a `ModelRecord` without its status fields."""

    subject: Literal["mlops.model.registered.v1"] = "mlops.model.registered.v1"

    def record(self) -> ModelRecord:
        """The record this event registers, at status `candidate`."""
        described = {name: getattr(self, name) for name in _Described.model_fields}
        return ModelRecord(**described)


class ModelDeployed(_Event):
    """`mlops.model.deployed.v1`: one version of a model put somewhere to predict."""

    subject: Literal["mlops.model.deployed.v1"] = "mlops.model.deployed.v1"
    model_id: str = Field(pattern=_ID)
    version: str = Field(pattern=_VERSION)
    deployment_id: str = Field(min_length=1)


class PredictionBatchRecorded(_Event):
    """`mlops.prediction.batch.v1`: a batch of predictions one deployment made."""

    subject: Literal["mlops.prediction.batch.v1"] = "mlops.prediction.batch.v1"
    deployment_id: str = Field(min_length=1)
    batch_id: str = Field(min_length=1)
    n_predictions: int = Field(ge=1)


ModelRegistryEvent = Annotated[
    ModelRegistered | ModelDeployed | PredictionBatchRecorded, Field(discriminator="subject")
]


class LineageNode(BaseModel):
    """One node of the lineage graph. A model's id is its pinned reference."""

    model_config = ConfigDict(frozen=True)

    kind: LineageKind
    id: str


class DeploymentLineage(BaseModel):
    """One deployment of a model version and the prediction batches it made."""

    model_config = ConfigDict(frozen=True)

    deployment_id: str
    deployed_at: float
    #: In the order they were recorded.
    batch_ids: tuple[str, ...]


class ModelLineage(BaseModel):
    """The lineage of one model version, upstream and downstream."""

    model_config = ConfigDict(frozen=True)

    record: ModelRecord
    #: In the order they were deployed.
    deployments: tuple[DeploymentLineage, ...]

    def upstream(self) -> tuple[LineageNode, ...]:
        """From the dataset card to the model."""
        return (
            LineageNode(kind="dataset_card", id=self.record.dataset_card_id),
            LineageNode(kind="feature_spec", id=self.record.feature_spec_hash),
            LineageNode(kind="training_run", id=self.record.training_run_id),
            LineageNode(kind="model", id=self.record.ref),
        )

    def nodes(self) -> tuple[LineageNode, ...]:
        """Every node, upstream first, then each deployment followed by its batches."""
        found = list(self.upstream())
        for deployment in self.deployments:
            found.append(LineageNode(kind="deployment", id=deployment.deployment_id))
            found.extend(
                LineageNode(kind="prediction_batch", id=batch) for batch in deployment.batch_ids
            )
        return tuple(found)


class _Deployment(BaseModel):
    ref: tuple[str, str]
    deployed_at: float
    batch_ids: list[str] = Field(default_factory=list)


class ModelRegistry:
    """Every registered model version, and the lineage graph around each."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], ModelRecord] = {}
        self._deployments: dict[str, _Deployment] = {}
        self._batches: dict[str, str] = {}
        self._last_order: tuple[float, str, int] | None = None

    # -- writes ---------------------------------------------------------------

    def replay(self, events: Iterable[ModelRegistryEvent]) -> None:
        """Apply a batch in the canonical total order."""
        for event in sorted(events, key=lambda e: e.order):
            self.apply(event)

    def apply(self, event: ModelRegistryEvent) -> None:
        """Apply one event. A refused event leaves the registry as it was."""
        if self._last_order is not None and event.order <= self._last_order:
            raise ModelRegistryError(
                f"{event.subject} at {event.order} does not sort after the last applied "
                f"event at {self._last_order}"
            )
        if isinstance(event, ModelRegistered):
            self._register(event)
        elif isinstance(event, ModelDeployed):
            self._deploy(event)
        else:
            self._record_batch(event)
        self._last_order = event.order

    def _register(self, event: ModelRegistered) -> None:
        key = (event.model_id, event.version)
        if key in self._records:
            # A version names one artifact for good. A second registration
            # would let the same reference mean two models.
            raise ModelRegistryError(f"{event.ref} is registered already")
        self._records[key] = event.record()

    def _deploy(self, event: ModelDeployed) -> None:
        key = (event.model_id, event.version)
        if key not in self._records:
            raise ModelRegistryError(
                f"deployment {event.deployment_id!r} names {event.model_id}@{event.version}, "
                "which is not registered"
            )
        if event.deployment_id in self._deployments:
            raise ModelRegistryError(f"deployment {event.deployment_id!r} is recorded already")
        self._deployments[event.deployment_id] = _Deployment(ref=key, deployed_at=event.sim_ts)

    def _record_batch(self, event: PredictionBatchRecorded) -> None:
        deployment = self._deployments.get(event.deployment_id)
        if deployment is None:
            raise ModelRegistryError(
                f"prediction batch {event.batch_id!r} names deployment "
                f"{event.deployment_id!r}, which is not recorded"
            )
        if event.batch_id in self._batches:
            raise ModelRegistryError(f"prediction batch {event.batch_id!r} is recorded already")
        deployment.batch_ids.append(event.batch_id)
        self._batches[event.batch_id] = event.deployment_id

    # -- reads ----------------------------------------------------------------

    def get(self, model_id: str, version: str) -> ModelRecord:
        try:
            return self._records[(model_id, version)]
        except KeyError:
            raise ModelRegistryError(f"{model_id}@{version} is not registered") from None

    def resolve(self, ref: str) -> ModelRecord:
        """The record a pinned reference names: `model_id@MAJOR.MINOR.PATCH`."""
        model_id, at, version = ref.partition("@")
        if not at or not version:
            raise ModelRegistryError(
                f"{ref!r} pins no version; a model reference reads model_id@MAJOR.MINOR.PATCH"
            )
        if re.fullmatch(_VERSION, version) is None:
            raise ModelRegistryError(
                f"{ref!r} carries {version!r} where a version goes; a floating tag is refused"
            )
        return self.get(model_id, version)

    def records(self) -> tuple[ModelRecord, ...]:
        """Every record, by model id and then by version."""
        return tuple(
            self._records[key]
            for key in sorted(self._records, key=lambda k: (k[0], _version_key(k[1])))
        )

    def versions(self, model_id: str) -> tuple[ModelRecord, ...]:
        """Every registered version of one model, lowest first."""
        return tuple(record for record in self.records() if record.model_id == model_id)

    def latest(self, model_id: str) -> ModelRecord:
        """The highest registered version of one model."""
        found = self.versions(model_id)
        if not found:
            raise ModelRegistryError(f"no version of {model_id} is registered")
        return found[-1]

    def trained_on(self, dataset_card_id: str) -> tuple[ModelRecord, ...]:
        """Every model version trained on one dataset card."""
        return tuple(
            record for record in self.records() if record.dataset_card_id == dataset_card_id
        )

    def lineage(self, model_id: str, version: str) -> ModelLineage:
        """What one model version came from and where it went."""
        record = self.get(model_id, version)
        deployments = tuple(
            DeploymentLineage(
                deployment_id=deployment_id,
                deployed_at=deployment.deployed_at,
                batch_ids=tuple(deployment.batch_ids),
            )
            for deployment_id, deployment in self._deployments.items()
            if deployment.ref == (model_id, version)
        )
        return ModelLineage(record=record, deployments=deployments)

    def why(self, batch_id: str) -> tuple[LineageNode, ...]:
        """From a prediction batch back to the dataset card behind it."""
        deployment_id = self._batches.get(batch_id)
        if deployment_id is None:
            raise ModelRegistryError(f"prediction batch {batch_id!r} is not recorded")
        record = self._records[self._deployments[deployment_id].ref]
        return (
            LineageNode(kind="prediction_batch", id=batch_id),
            LineageNode(kind="deployment", id=deployment_id),
            LineageNode(kind="model", id=record.ref),
            LineageNode(kind="training_run", id=record.training_run_id),
            LineageNode(kind="feature_spec", id=record.feature_spec_hash),
            LineageNode(kind="dataset_card", id=record.dataset_card_id),
        )
