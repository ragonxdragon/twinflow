"""The device registry: the projection, the lifecycle of 3.4, and INV-HS-6."""

from __future__ import annotations

import pytest

from twinflow.fleet import (
    CertIssued,
    CertRenewed,
    CertRevoked,
    ComplianceViolation,
    DeviceBooted,
    DeviceBufferReported,
    DeviceConfigReported,
    DeviceEnrolled,
    DeviceHeld,
    DeviceRegistry,
    DeviceRetired,
    DeviceSpec,
    DeviceStateChanged,
    HealthScore,
    HealthScored,
    RatedMode,
    RegistryError,
)


def _spec(device_id: str = "conv-02-motor", **overrides) -> DeviceSpec:
    fields = {
        "device_id": device_id,
        "edge_node_id": "conv-02",
        "type_id": "motor",
        "serial": f"SN-{device_id}",
        "hardware_rev": "b",
        "uns_path": f"acme/dc-01/sortation/conv-02/{device_id}",
        "desired_config_hash": "aa" * 32,
    }
    return DeviceSpec(**{**fields, **overrides})


def _enrolled(seq: int = 0, at: float = 10.0, device_id: str = "conv-02-motor") -> DeviceEnrolled:
    return DeviceEnrolled(
        sim_ts=at,
        producer_id="fleet",
        seq=seq,
        device_id=device_id,
        serial=f"SN-{device_id}",
        cert_fingerprint="c1" * 32,
        uns_path=f"acme/dc-01/sortation/conv-02/{device_id}",
        edge_node_id="conv-02",
    )


def _scored(seq: int, at: float, score: float, *, severity: int | None = None) -> HealthScored:
    modes = ()
    if severity is not None:
        modes = (
            RatedMode(
                mode_id="bearing_wear", detector_id="pdm.trend", s=severity, o=1, d=1,
                rpn=severity, confidence=1.0, evidence="", prior_used=(),
            ),
        )  # fmt: skip
    return HealthScored(
        sim_ts=at,
        producer_id="fleet",
        seq=seq,
        device_id="conv-02-motor",
        score=HealthScore(
            device_id="conv-02-motor", health_score=score, active_modes=modes, prior_used=()
        ),
    )


def _registry() -> DeviceRegistry:
    registry = DeviceRegistry([_spec()])
    registry.apply(_enrolled())
    return registry


def test_a_declared_device_starts_unprovisioned_with_what_config_said():
    record = DeviceRegistry([_spec()]).get("conv-02-motor")

    assert record.lifecycle_state == "unprovisioned"
    assert (record.type_id, record.serial, record.hardware_rev) == (
        "motor", "SN-conv-02-motor", "b",
    )  # fmt: skip
    assert record.health_score is None
    assert record.events_applied == 0


def test_enrollment_moves_a_device_to_enrolled_and_records_its_certificate():
    record = _registry().get("conv-02-motor")

    assert record.lifecycle_state == "enrolled"
    assert record.cert_fingerprint == "c1" * 32
    assert (record.events_applied, record.lifecycle_transitions) == (1, 1)


def test_an_enrollment_under_another_serial_is_refused():
    registry = DeviceRegistry([_spec()])

    with pytest.raises(RegistryError, match="declared with serial"):
        registry.apply(_enrolled().model_copy(update={"serial": "SN-other"}))


def test_device_events_fill_in_firmware_counters_config_and_last_seen():
    registry = _registry()
    registry.replay(
        [
            DeviceBooted(
                sim_ts=20.0, producer_id="conv-02", seq=1, device_id="conv-02-motor",
                reset_reason="poweron", boot_count=3, crash_loop_count=1, brownout_count=2,
                firmware_version="1.4.0", firmware_hash="f0" * 32, ota_slot="a",
            ),
            DeviceBufferReported(
                sim_ts=30.0, producer_id="conv-02", seq=2, device_id="conv-02-motor",
                buffered_records=4, dropped_records_total=17,
            ),
            DeviceConfigReported(
                sim_ts=40.0, producer_id="conv-02", seq=3, device_id="conv-02-motor",
                reported_version=5, config_hash="bb" * 32,
            ),
            DeviceHeld(
                sim_ts=50.0, producer_id="conv-02", seq=4, device_id="conv-02-motor",
                consecutive_failures=6, hold_until_sim_ts=650.0,
            ),
        ]
    )  # fmt: skip

    record = registry.get("conv-02-motor")

    assert (record.boot_count, record.crash_loop_count, record.brownout_count) == (3, 1, 2)
    assert (record.firmware_version, record.ota_slot) == ("1.4.0", "a")
    assert record.sf_dropped_records == 17
    assert (record.reported_version, record.config_drift) == (5, True)
    assert record.last_seen == 50.0
    assert record.held(now=100.0)
    assert not record.held(now=650.0)


def test_the_counters_never_go_down_when_a_device_reports_a_lower_value():
    registry = _registry()
    boot = DeviceBooted(
        sim_ts=20.0, producer_id="conv-02", seq=1, device_id="conv-02-motor",
        reset_reason="poweron", boot_count=9, crash_loop_count=4, brownout_count=2,
        firmware_version="1.4.0", firmware_hash="f0" * 32, ota_slot="a",
    )  # fmt: skip
    registry.apply(boot)
    registry.apply(boot.model_copy(update={"sim_ts": 21.0, "boot_count": 1, "crash_loop_count": 0}))
    registry.apply(
        DeviceBufferReported(
            sim_ts=22.0,
            producer_id="conv-02",
            seq=2,
            device_id="conv-02-motor",
            buffered_records=0,
            dropped_records_total=5,
        )  # fmt: skip
    )
    registry.apply(
        DeviceBufferReported(
            sim_ts=23.0,
            producer_id="conv-02",
            seq=3,
            device_id="conv-02-motor",
            buffered_records=0,
            dropped_records_total=2,
        )  # fmt: skip
    )

    record = registry.get("conv-02-motor")

    assert (record.boot_count, record.crash_loop_count, record.sf_dropped_records) == (9, 4, 5)


def test_an_enrolled_device_becomes_healthy_at_its_first_score():
    registry = _registry()

    record = registry.apply(_scored(1, 100.0, 96.0))

    assert (record.lifecycle_state, record.health_score) == ("healthy", 96.0)


def test_a_low_score_degrades_a_device_only_after_it_holds_for_the_dwell_time():
    registry = _registry()
    registry.apply(_scored(1, 100.0, 96.0))

    first = registry.apply(_scored(2, 200.0, 65.0))
    still = registry.apply(_scored(3, 499.0, 65.0))
    degraded = registry.apply(_scored(4, 500.0, 65.0))

    assert (first.lifecycle_state, first.pending_state, first.pending_since) == (
        "healthy", "degraded", 200.0,
    )  # fmt: skip
    assert still.lifecycle_state == "healthy"
    assert (degraded.lifecycle_state, degraded.pending_state) == ("degraded", None)


def test_a_score_that_recovers_inside_the_dwell_time_cancels_the_move():
    registry = _registry()
    registry.apply(_scored(1, 100.0, 96.0))
    registry.apply(_scored(2, 200.0, 65.0))
    registry.apply(_scored(3, 300.0, 72.0))

    record = registry.apply(_scored(4, 600.0, 65.0))

    assert (record.lifecycle_state, record.pending_since) == ("healthy", 600.0)


def test_a_degraded_device_recovers_only_above_the_hysteresis_band():
    registry = _registry()
    registry.replay([_scored(1, 100.0, 96.0), _scored(2, 200.0, 65.0), _scored(3, 500.0, 65.0)])

    inside_band = registry.apply(_scored(4, 600.0, 72.0))
    registry.apply(_scored(5, 700.0, 75.0))
    recovered = registry.apply(_scored(6, 1000.0, 80.0))

    assert (inside_band.lifecycle_state, inside_band.pending_state) == ("degraded", None)
    assert recovered.lifecycle_state == "healthy"


def test_a_score_below_the_failure_threshold_fails_a_device_at_once():
    registry = _registry()
    registry.apply(_scored(1, 100.0, 96.0))

    record = registry.apply(_scored(2, 200.0, 39.9))

    assert record.lifecycle_state == "failed"


def test_a_mode_of_severity_9_fails_a_device_whatever_its_score():
    registry = _registry()

    record = registry.apply(_scored(1, 100.0, 99.1, severity=9))

    assert record.lifecycle_state == "failed"


def test_a_failed_device_leaves_failed_the_way_a_degraded_one_recovers():
    registry = _registry()
    registry.replay([_scored(1, 100.0, 96.0), _scored(2, 200.0, 20.0)])

    middling = registry.apply(_scored(3, 300.0, 60.0))
    registry.apply(_scored(4, 400.0, 90.0))
    recovered = registry.apply(_scored(5, 700.0, 90.0))

    assert middling.lifecycle_state == "failed"
    assert recovered.lifecycle_state == "healthy"


def test_inv_hs_6_a_constant_fault_gives_a_bounded_number_of_transitions():
    registry = _registry()
    registry.apply(_scored(1, 100.0, 96.0))
    # A score held on the degraded threshold with a wobble either side of it,
    # sampled every minute for a week.
    wobble = [69.5, 70.5]
    events = [_scored(2 + i, 160.0 + 60.0 * i, wobble[i % 2]) for i in range(7 * 24 * 60)]

    registry.replay(events)
    flapping = registry.get("conv-02-motor")

    # Enrolled, then healthy. The wobble never holds below the threshold for
    # the dwell time, so it adds none.
    assert flapping.lifecycle_transitions == 2

    steady = _registry()
    steady.apply(_scored(1, 100.0, 96.0))
    steady.replay([_scored(2 + i, 160.0 + 60.0 * i, 55.0) for i in range(7 * 24 * 60)])

    # A fault that holds degrades the device once and leaves it there.
    assert steady.get("conv-02-motor").lifecycle_transitions == 3
    assert steady.get("conv-02-motor").lifecycle_state == "degraded"


def test_a_revoked_certificate_a_quarantine_rule_and_a_duplicate_client_each_quarantine():
    for seq, event in enumerate(
        [
            CertRevoked(
                sim_ts=50.0, producer_id="fleet", seq=1, device_id="conv-02-motor",
                fingerprint="c1" * 32, reason="key_compromise",
            ),
            ComplianceViolation(
                sim_ts=50.0, producer_id="fleet", seq=1, device_id="conv-02-motor",
                rule_id="fw-min", path="/firmware/version", severity=8, remediation="quarantine",
            ),
            DeviceStateChanged(
                sim_ts=50.0, producer_id="conv-02", seq=1, device_id="conv-02-motor",
                from_state="online", to_state="offline", reason="duplicate_client_id",
            ),
        ]
    ):  # fmt: skip
        registry = _registry()
        record = registry.apply(event)
        assert record.lifecycle_state == "quarantined", seq
        # A good score does not release it.
        assert registry.apply(_scored(2, 100.0, 99.0)).lifecycle_state == "quarantined"


def test_a_violation_that_does_not_ask_for_quarantine_and_a_stale_revocation_change_nothing():
    registry = _registry()
    registry.apply(
        ComplianceViolation(
            sim_ts=50.0,
            producer_id="fleet",
            seq=1,
            device_id="conv-02-motor",
            rule_id="ntp",
            path="/time/server",
            severity=3,
            remediation="push",
        )  # fmt: skip
    )
    registry.apply(
        CertRenewed(
            sim_ts=60.0,
            producer_id="fleet",
            seq=2,
            device_id="conv-02-motor",
            old_fingerprint="c1" * 32,
            fingerprint="c2" * 32,
            not_before=60.0,
            not_after=9000.0,
        )  # fmt: skip
    )
    record = registry.apply(
        CertRevoked(
            sim_ts=70.0,
            producer_id="fleet",
            seq=3,
            device_id="conv-02-motor",
            fingerprint="c1" * 32,
            reason="superseded",
        )  # fmt: skip
    )

    assert record.lifecycle_state == "enrolled"
    assert (record.cert_fingerprint, record.cert_not_after, record.cert_revoked) == (
        "c2" * 32, 9000.0, False,
    )  # fmt: skip


def test_retiring_a_device_revokes_its_certificate_and_ends_its_record():
    registry = _registry()
    registry.apply(
        CertIssued(
            sim_ts=20.0,
            producer_id="fleet",
            seq=1,
            device_id="conv-02-motor",
            fingerprint="c1" * 32,
            not_before=20.0,
            not_after=9000.0,
        )  # fmt: skip
    )
    retired = registry.apply(
        DeviceRetired(
            sim_ts=30.0,
            producer_id="fleet",
            seq=2,
            device_id="conv-02-motor",
            retired_by="operator",
        )  # fmt: skip
    )
    after = registry.apply(_scored(3, 100.0, 10.0))

    assert (retired.lifecycle_state, retired.cert_revoked) == ("retired", True)
    assert (after.lifecycle_state, after.health_score) == ("retired", None)
    assert after.events_applied == retired.events_applied + 1


def test_an_event_that_does_not_sort_after_the_last_one_is_refused():
    registry = _registry()
    registry.apply(_scored(5, 100.0, 96.0))

    with pytest.raises(RegistryError, match="does not sort after"):
        registry.apply(_scored(4, 100.0, 96.0))
    with pytest.raises(RegistryError, match="is not in the registry"):
        registry.apply(_enrolled(seq=9, at=200.0, device_id="conv-09-motor"))


def test_the_same_events_in_any_arrival_order_give_the_same_records():
    events = [
        _enrolled(),
        _scored(1, 100.0, 96.0),
        _scored(2, 200.0, 65.0),
        _scored(3, 500.0, 65.0),
        _scored(4, 900.0, 30.0),
    ]
    forward = DeviceRegistry([_spec()])
    forward.replay(events)
    backward = DeviceRegistry([_spec()])
    backward.replay(reversed(events))

    assert forward.records() == backward.records()
    assert forward.get("conv-02-motor").lifecycle_state == "failed"


def test_a_registry_restored_from_a_checkpoint_continues_to_the_same_records():
    events = [_enrolled(), _scored(1, 100.0, 96.0), _scored(2, 200.0, 65.0)]
    rest = [_scored(3, 500.0, 65.0), _scored(4, 900.0, 80.0)]
    whole = DeviceRegistry([_spec()])
    whole.replay([*events, *rest])
    first_half = DeviceRegistry([_spec()])
    first_half.replay(events)

    restored = DeviceRegistry.restore(first_half.checkpoint())
    restored.replay(rest)

    assert restored.records() == whole.records()
    assert restored.checkpoint() == whole.checkpoint()


def test_records_come_back_sorted_and_can_be_read_by_state():
    registry = DeviceRegistry([_spec("conv-03-motor"), _spec("conv-02-motor")])
    registry.apply(_enrolled(device_id="conv-03-motor"))

    assert [record.device_id for record in registry.records()] == [
        "conv-02-motor", "conv-03-motor",
    ]  # fmt: skip
    assert [r.device_id for r in registry.in_state("enrolled")] == ["conv-03-motor"]
    assert [r.device_id for r in registry.in_state("unprovisioned")] == ["conv-02-motor"]


def test_a_fleet_that_repeats_a_device_id_a_serial_or_a_path_is_refused():
    with pytest.raises(RegistryError, match="declared twice"):
        DeviceRegistry([_spec(), _spec()])
    with pytest.raises(RegistryError, match="serial must be unique"):
        DeviceRegistry([_spec(), _spec("conv-03-motor", serial="SN-conv-02-motor")])
    with pytest.raises(ValueError, match="String should match pattern"):
        _spec("Conv/02")
