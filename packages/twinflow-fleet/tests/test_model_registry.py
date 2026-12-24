"""The model registry: versions, pinned references, and lineage read both ways.

docs/design/ai-layer.md 5.12, item E43a. The last tests register the two
detectors of the predictive-maintenance bakeoff, which is the comparison the
registry exists in this phase to record.
"""

from __future__ import annotations

import hashlib
import math
import random
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.fleet import (
    DeploymentLineage,
    IsolationForestDetector,
    LineageNode,
    ModelDeployed,
    ModelRecord,
    ModelRegistered,
    ModelRegistry,
    ModelRegistryError,
    PdmError,
    PredictionBatchRecorded,
    artifact_digest,
    feature_spec_hash,
)
from twinflow.rng import generator_for

FEATURES = ["rms", "kurtosis", "crest_factor", "bpfo_energy"]
SPEC = feature_spec_hash(FEATURES)
ARTIFACT = artifact_digest(b"forest-1")
COMMIT = "d0f70a942e600114bef56cb3ae5fa8b36808a884"


def registered(
    version: str = "1.0.0", *, seq: int = 0, sim_ts: float = 10.0, **changes: Any
) -> ModelRegistered:
    fields: dict[str, Any] = {
        "sim_ts": sim_ts,
        "producer_id": "trainer",
        "seq": seq,
        "model_id": "pdm-iforest",
        "family": "pdm",
        "version": version,
        "framework": "twinflow.fleet.pdm.IsolationForestDetector",
        "training_run_id": f"run-{version}",
        "dataset_card_id": "bearing-incidents-v1",
        "feature_spec_hash": SPEC,
        "code_commit": COMMIT,
        "seed": 20260101,
        "metrics": {"detection_rate": 0.9, "false_alarms": 2.0},
        "artifact_sha256": ARTIFACT,
        "license": "Apache-2.0",
    }
    return ModelRegistered.model_validate({**fields, **changes})


def deployed(deployment_id: str, version: str = "1.0.0", *, seq: int, sim_ts: float = 20.0):
    return ModelDeployed(
        sim_ts=sim_ts,
        producer_id="trainer",
        seq=seq,
        model_id="pdm-iforest",
        version=version,
        deployment_id=deployment_id,
    )


def batch(batch_id: str, deployment_id: str, *, seq: int, sim_ts: float = 30.0):
    return PredictionBatchRecorded(
        sim_ts=sim_ts,
        producer_id="edge-gw-1",
        seq=seq,
        deployment_id=deployment_id,
        batch_id=batch_id,
        n_predictions=96,
    )


def test_a_registered_version_is_read_back_as_a_candidate_record():
    registry = ModelRegistry()
    registry.apply(registered())

    record = registry.get("pdm-iforest", "1.0.0")

    assert record.ref == "pdm-iforest@1.0.0"
    assert (record.status, record.promoted_at, record.retired_at) == ("candidate", None, None)
    assert record.artifact_sha256 == ARTIFACT
    assert record.metrics == {"detection_rate": 0.9, "false_alarms": 2.0}
    assert registry.records() == (record,)


def test_the_registration_event_is_the_record_without_its_status_fields():
    """ai-layer.md 4.1: `ModelRecord` minus mutable status fields."""
    envelope = {"sim_ts", "producer_id", "seq", "subject"}
    status = {"status", "promoted_at", "retired_at"}

    assert set(ModelRegistered.model_fields) - envelope == set(ModelRecord.model_fields) - status
    assert registered().subject == "mlops.model.registered.v1"


def test_the_seed_stream_is_the_training_stream_of_the_rng_grammar():
    assert registered().record().seed_stream == "model.train.pdm-iforest.seed"


def test_a_version_is_registered_once_and_a_second_try_changes_nothing():
    registry = ModelRegistry()
    registry.apply(registered())
    other_artifact = registered(seq=1, artifact_sha256=artifact_digest(b"forest-2"))

    with pytest.raises(ModelRegistryError, match="registered already"):
        registry.apply(other_artifact)

    assert registry.get("pdm-iforest", "1.0.0").artifact_sha256 == ARTIFACT
    # The refused event did not advance the order, so its place is still free.
    registry.apply(registered("1.0.1", seq=1))


def test_a_pinned_reference_resolves_and_a_floating_one_is_refused():
    registry = ModelRegistry()
    registry.apply(registered("1.2.0"))

    assert registry.resolve("pdm-iforest@1.2.0").version == "1.2.0"
    for floating in (
        "pdm-iforest",
        "pdm-iforest@",
        "pdm-iforest@latest",
        "pdm-iforest@1.2",
        "pdm-iforest@v1.2.0",
        "pdm-iforest@1.2.0-rc.1",
    ):
        with pytest.raises(ModelRegistryError, match="version"):
            registry.resolve(floating)
    with pytest.raises(ModelRegistryError, match="not registered"):
        registry.resolve("pdm-iforest@9.9.9")


def test_versions_sort_as_numbers_and_latest_is_the_highest_whenever_it_arrived():
    registry = ModelRegistry()
    for seq, version in enumerate(["1.2.0", "1.10.0", "1.9.3", "0.4.0"]):
        registry.apply(registered(version, seq=seq))

    assert [r.version for r in registry.versions("pdm-iforest")] == [
        "0.4.0",
        "1.2.0",
        "1.9.3",
        "1.10.0",
    ]
    assert registry.latest("pdm-iforest").version == "1.10.0"
    with pytest.raises(ModelRegistryError, match="no version"):
        registry.latest("forecast-ets")


@pytest.mark.parametrize(
    "changes",
    [
        {"model_id": "pdm.iforest"},
        {"model_id": "PDM"},
        {"version": "1.0"},
        {"version": "1.0.0-rc.1"},
        {"version": "01.0.0"},
        {"family": "regression"},
        {"feature_spec_hash": "abc"},
        {"artifact_sha256": ARTIFACT.upper()},
        {"code_commit": "not-a-commit"},
        {"seed": -1},
        {"metrics": {"detection_rate": math.nan}},
        {"metrics": {"": 1.0}},
        {"license": ""},
        {"training_run_id": ""},
    ],
)
def test_a_registration_that_does_not_pin_its_model_is_refused(changes):
    with pytest.raises(ValidationError):
        registered(**changes)


def test_lineage_reads_forward_from_the_dataset_card_to_every_prediction_batch():
    registry = ModelRegistry()
    registry.replay(
        [
            registered(seq=0),
            deployed("edge-gw-1", seq=1),
            deployed("edge-gw-2", seq=2, sim_ts=25.0),
            batch("b-001", "edge-gw-1", seq=0),
            batch("b-002", "edge-gw-2", seq=1),
            batch("b-003", "edge-gw-1", seq=2),
        ]
    )

    lineage = registry.lineage("pdm-iforest", "1.0.0")

    assert lineage.upstream() == (
        LineageNode(kind="dataset_card", id="bearing-incidents-v1"),
        LineageNode(kind="feature_spec", id=SPEC),
        LineageNode(kind="training_run", id="run-1.0.0"),
        LineageNode(kind="model", id="pdm-iforest@1.0.0"),
    )
    assert lineage.deployments == (
        DeploymentLineage(
            deployment_id="edge-gw-1", deployed_at=20.0, batch_ids=("b-001", "b-003")
        ),
        DeploymentLineage(deployment_id="edge-gw-2", deployed_at=25.0, batch_ids=("b-002",)),
    )
    assert [node.id for node in lineage.nodes()[4:]] == [
        "edge-gw-1",
        "b-001",
        "b-003",
        "edge-gw-2",
        "b-002",
    ]


def test_why_walks_back_from_a_prediction_batch_to_the_data_behind_it():
    registry = ModelRegistry()
    registry.replay(
        [
            registered("1.0.0", seq=0),
            registered("1.1.0", seq=1, dataset_card_id="bearing-incidents-v2"),
            deployed("edge-gw-1", "1.0.0", seq=2),
            deployed("edge-gw-2", "1.1.0", seq=3),
            batch("b-001", "edge-gw-1", seq=0),
            batch("b-002", "edge-gw-2", seq=1),
        ]
    )

    assert registry.why("b-002") == (
        LineageNode(kind="prediction_batch", id="b-002"),
        LineageNode(kind="deployment", id="edge-gw-2"),
        LineageNode(kind="model", id="pdm-iforest@1.1.0"),
        LineageNode(kind="training_run", id="run-1.1.0"),
        LineageNode(kind="feature_spec", id=SPEC),
        LineageNode(kind="dataset_card", id="bearing-incidents-v2"),
    )
    assert registry.why("b-001")[-1].id == "bearing-incidents-v1"
    with pytest.raises(ModelRegistryError, match="not recorded"):
        registry.why("b-404")


def test_every_model_trained_on_a_dataset_card_is_found_from_the_card():
    registry = ModelRegistry()
    registry.replay(
        [
            registered("1.0.0", seq=0),
            registered("1.1.0", seq=1, dataset_card_id="bearing-incidents-v2"),
            registered("1.2.0", seq=2),
        ]
    )

    assert [r.version for r in registry.trained_on("bearing-incidents-v1")] == ["1.0.0", "1.2.0"]
    assert registry.trained_on("no-such-card") == ()


def test_lineage_refuses_a_node_whose_parent_is_not_recorded():
    registry = ModelRegistry()
    registry.apply(registered(seq=0))

    with pytest.raises(ModelRegistryError, match="not registered"):
        registry.apply(deployed("edge-gw-1", "2.0.0", seq=1))
    with pytest.raises(ModelRegistryError, match="not recorded"):
        registry.apply(batch("b-001", "edge-gw-1", seq=0))

    registry.apply(deployed("edge-gw-1", seq=1))
    registry.apply(batch("b-001", "edge-gw-1", seq=0))
    with pytest.raises(ModelRegistryError, match="recorded already"):
        registry.apply(deployed("edge-gw-1", seq=3, sim_ts=40.0))
    with pytest.raises(ModelRegistryError, match="recorded already"):
        registry.apply(batch("b-001", "edge-gw-1", seq=4, sim_ts=40.0))

    assert registry.lineage("pdm-iforest", "1.0.0").deployments == (
        DeploymentLineage(deployment_id="edge-gw-1", deployed_at=20.0, batch_ids=("b-001",)),
    )


def test_an_event_that_sorts_at_or_before_the_last_one_is_refused():
    registry = ModelRegistry()
    registry.apply(registered("1.0.0", seq=5))

    with pytest.raises(ModelRegistryError, match="does not sort after"):
        registry.apply(registered("1.0.1", seq=5))
    with pytest.raises(ModelRegistryError, match="does not sort after"):
        registry.apply(registered("1.0.1", seq=9, sim_ts=1.0))


def test_the_same_events_in_any_order_give_the_same_registry():
    events = [
        registered("1.0.0", seq=0),
        registered("1.1.0", seq=1),
        deployed("edge-gw-1", "1.0.0", seq=2),
        deployed("edge-gw-2", "1.1.0", seq=3),
        batch("b-001", "edge-gw-1", seq=0),
        batch("b-002", "edge-gw-2", seq=1),
        batch("b-003", "edge-gw-1", seq=2),
    ]
    shuffled = list(events)
    random.Random(7).shuffle(shuffled)  # noqa: S311 a fixed shuffle, not a secret

    first, second = ModelRegistry(), ModelRegistry()
    first.replay(events)
    second.replay(shuffled)

    assert shuffled != events
    assert first.records() == second.records()
    for version in ("1.0.0", "1.1.0"):
        assert first.lineage("pdm-iforest", version) == second.lineage("pdm-iforest", version)


def test_the_feature_spec_hash_reads_the_order_and_refuses_a_spec_that_is_not_one():
    assert (
        feature_spec_hash(["rms", "kurtosis"]) == hashlib.sha256(b'["rms","kurtosis"]').hexdigest()
    )
    assert feature_spec_hash(["rms", "kurtosis"]) != feature_spec_hash(["kurtosis", "rms"])
    with pytest.raises(ModelRegistryError, match="at least one"):
        feature_spec_hash([])
    with pytest.raises(ModelRegistryError, match="at least one"):
        feature_spec_hash(["rms", ""])
    with pytest.raises(ModelRegistryError, match="once"):
        feature_spec_hash(["rms", "rms"])


def test_the_artifact_digest_is_sha256():
    # The digest of no bytes, from FIPS 180-4's own test vectors.
    assert artifact_digest(b"") == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


# The bakeoff's learned detector, registered.


def _rows(seed: int) -> list[list[float]]:
    rng = generator_for("sensor.vibration.conv-02-motor.noise", base_seed=seed)
    return [[float(value) for value in rng.normal(0.0, 1.0, len(FEATURES))] for _ in range(64)]


def _trained(seed: int) -> IsolationForestDetector:
    """A forest trained the way its record says: from the record's seed stream."""
    forest = IsolationForestDetector(n_trees=20, subsample=32)
    forest.fit(_rows(3), generator_for("model.train.pdm-iforest.seed", base_seed=seed))
    return forest


def test_a_retrain_from_the_recorded_seed_gives_the_artifact_the_record_pins():
    """D-04: the record holds enough to get the same model again."""
    registry = ModelRegistry()
    registry.apply(registered(seed=11, artifact_sha256=artifact_digest(_trained(11).artifact())))
    record = registry.resolve("pdm-iforest@1.0.0")

    retrained = IsolationForestDetector(n_trees=20, subsample=32)
    retrained.fit(_rows(3), generator_for(record.seed_stream, base_seed=record.seed))

    assert artifact_digest(retrained.artifact()) == record.artifact_sha256
    assert artifact_digest(_trained(12).artifact()) != record.artifact_sha256


def test_the_forest_artifact_holds_every_split_and_needs_a_fit():
    forest = _trained(11)

    assert forest.artifact() == _trained(11).artifact()
    assert forest.artifact().startswith(b'{"n_trees":20,"size":32,"subsample":32,"trees":[[[')
    with pytest.raises(PdmError, match="fitted"):
        IsolationForestDetector().artifact()
