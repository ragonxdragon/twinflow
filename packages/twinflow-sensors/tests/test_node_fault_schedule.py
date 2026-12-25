"""The node faults of a fault schedule: the faults that act on an edge node as a whole.

docs/design/variability-and-faults.md C.2 and docs/design/iot-fleet.md 5.12.
A schedule file lists the faults of one channel under `faults` and the
faults of an edge node, its uplink, its connection, and its clock under
`node_faults`. This file holds the second list against each rule of the
load, against the artifact, and against the module of each fault class,
which has to take what the load let through.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from twinflow.config import ConfigError, Diagnostic
from twinflow.kernel import SimClock
from twinflow.rng import generator_for
from twinflow.sensors import (
    CLOCK_DRIFT_MODE_ID,
    CLOCKDRIFT_FAULT_ID,
    CRASHLOOP_FAULT_ID,
    DETECTOR_MODE_GUESS,
    DROP_FAULT_ID,
    FAULT_CATALOG_IDS,
    FAULT_SCHEDULE_STREAM,
    LATENCY_FAULT_ID,
    NODE_FAULT_MODES,
    REORDER_FAULT_ID,
    CatalogDeviceError,
    DevicePlacement,
    FaultGroundTruth,
    FaultInstance,
    LatencyPath,
    ReorderPath,
    ScheduledNodeFault,
    SensorCatalog,
    SensorFaultSchedule,
    catalog_fleet,
    clock_trajectory,
    down_windows,
    load_fault_schedule,
    load_sensor_catalog,
    materialize_fault_schedule,
    node_fault_mode,
    node_mode_compatibility,
    read_fault_ground_truth,
    schedule_labels,
    write_fault_run_files,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
HOUR = 3600.0
DAY = 86400.0

SCHEDULE = """\
format: 1
faults: []
node_faults:
  - instance_id: F-DEV-CLOCKDRIFT.0001
    edge_node_id: line-01
    mode_id: clock_drift_ppm
    onset_s: 21600
    clear_s: 43200
    params: { skew_ppm: 200, auth_tolerance_s: 30 }
  - instance_id: F-NET-LATENCY.0001
    edge_node_id: line-01
    mode_id: uplink_latency_inflation
    onset_s: 7200
    clear_s: 10800
    params: { median_multiplier: 8, sigma_log_delta: 0.0 }
  - instance_id: F-NET-REORDER.0001
    edge_node_id: line-02
    mode_id: out_of_order_delivery
    onset_s: 7200
    params: { reorder_p: 0.2, max_displacement: 3 }
  - instance_id: F-DEV-DROP.0001
    edge_node_id: line-02
    mode_id: link_flap
    onset_s: 3600
    clear_s: 7200
    params: { mean_up_s: 600, mean_down_s: 120 }
  - instance_id: F-DEV-CRASHLOOP.0001
    edge_node_id: line-02
    mode_id: watchdog_reset
    onset_s: 7200
    clear_s: 9000
    params: { crash_period_s: 300, boot_time_s: 20, jitter_s: 5 }
"""

HEAD = "format: 1\nfaults: []\nnode_faults:\n"

NODE_FAULT = """\
  - instance_id: {instance_id}
    edge_node_id: {edge_node_id}
    mode_id: {mode_id}
    onset_s: {onset_s}
"""

#: Parameters each mode takes, as a line of the file.
PARAMS = {
    "out_of_order_delivery": "params: { reorder_p: 0.2, max_displacement: 3 }",
    "uplink_latency_inflation": "params: { median_multiplier: 8, sigma_log_delta: 0.0 }",
    "link_flap": "params: { mean_up_s: 600, mean_down_s: 120 }",
    "watchdog_reset": "params: { crash_period_s: 300, boot_time_s: 20, jitter_s: 5 }",
    "panic_loop": (
        "params: { crash_period_s: 300, boot_time_s: 20, jitter_s: 5, "
        "free_heap_min_bytes: 40000, heap_jitter_bytes: 500 }"
    ),
    "heap_leak": (
        "params: { crash_period_s: 300, boot_time_s: 20, jitter_s: 5, "
        "free_heap_min_bytes: 40000, heap_drop_bytes: 2000, heap_jitter_bytes: 500 }"
    ),
    "clock_drift_ppm": "params: { skew_ppm: 200 }",
    "clock_step": "params: { jump_s: 45 }",
    "sntp_unreachable": "",
}


@pytest.fixture(scope="module")
def catalog() -> SensorCatalog:
    return load_sensor_catalog(REPO_ROOT / "catalog" / "sensors")


def _streams(stream: str) -> Any:
    return generator_for(stream, base_seed=11)


def _write(root: Path, text: str, name: str = "schedule.yaml") -> Path:
    path = root / name
    path.write_text(text, encoding="utf-8")
    return path


def _node_fault(
    instance_id: str = "F-DEV-CLOCKDRIFT.0001",
    edge_node_id: str = "line-01",
    mode_id: str = "clock_drift_ppm",
    onset_s: float = 21600,
    extra: str | None = None,
) -> str:
    """One listed node fault, with the parameters its mode takes unless `extra` says other."""
    lines = PARAMS.get(mode_id, "") if extra is None else extra
    return NODE_FAULT.format(
        instance_id=instance_id, edge_node_id=edge_node_id, mode_id=mode_id, onset_s=onset_s
    ) + "".join(f"    {line}\n" for line in lines.splitlines())


def _refused(root: Path, catalog: SensorCatalog, text: str, **arguments) -> list[Diagnostic]:
    with pytest.raises(ConfigError) as caught:
        load_fault_schedule(_write(root, text), catalog, **arguments)
    return caught.value.diagnostics


# A schedule that lists node faults.


def test_the_node_faults_of_a_schedule_are_listed_by_onset_and_then_by_instance_id(
    tmp_path, catalog
):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    assert schedule.faults == ()
    assert [fault.instance_id for fault in schedule.node_faults] == [
        "F-DEV-DROP.0001",
        "F-DEV-CRASHLOOP.0001",
        "F-NET-LATENCY.0001",
        "F-NET-REORDER.0001",
        "F-DEV-CLOCKDRIFT.0001",
    ]
    assert schedule.node_faults[-1] == ScheduledNodeFault(
        instance_id="F-DEV-CLOCKDRIFT.0001",
        edge_node_id="line-01",
        mode_id="clock_drift_ppm",
        catalog_id="F-DEV-CLOCKDRIFT",
        onset_s=21600.0,
        clear_s=43200.0,
        params=(("auth_tolerance_s", 30), ("skew_ppm", 200)),
        source="explicit",
    )
    assert schedule.node_faults[3].clear_s is None


def test_the_faults_of_a_node_are_the_instances_of_that_node(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    assert schedule.for_node("line-01") == (
        FaultInstance(
            "F-NET-LATENCY.0001",
            "uplink_latency_inflation",
            7200.0,
            10800.0,
            (("median_multiplier", 8), ("sigma_log_delta", 0.0)),
        ),
        FaultInstance(
            "F-DEV-CLOCKDRIFT.0001",
            "clock_drift_ppm",
            21600.0,
            43200.0,
            (("auth_tolerance_s", 30), ("skew_ppm", 200)),
        ),
    )
    assert [fault.instance_id for fault in schedule.for_node("line-02")] == [
        "F-DEV-DROP.0001",
        "F-DEV-CRASHLOOP.0001",
        "F-NET-REORDER.0001",
    ]
    assert schedule.for_node("line-03") == ()


def test_the_faults_of_one_class_are_the_ones_its_module_takes(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    classes = [REORDER_FAULT_ID, LATENCY_FAULT_ID, DROP_FAULT_ID, CRASHLOOP_FAULT_ID]

    # Each class of a node is asked for by its id, and the classes of a node
    # are every fault of the node.
    for edge_node_id in ("line-01", "line-02"):
        by_class = [
            fault
            for fault_id in (*classes, CLOCKDRIFT_FAULT_ID)
            for fault in schedule.for_node(edge_node_id, fault_id)
        ]
        assert sorted(by_class, key=lambda fault: fault.instance_id) == sorted(
            schedule.for_node(edge_node_id), key=lambda fault: fault.instance_id
        )

    # The module of each class takes what the load let through.
    ReorderPath(schedule.for_node("line-02", REORDER_FAULT_ID), _streams)
    LatencyPath("line-01", _streams, faults=schedule.for_node("line-01", LATENCY_FAULT_ID))
    clock = clock_trajectory(until_s=DAY, faults=schedule.for_node("line-01", CLOCKDRIFT_FAULT_ID))
    assert clock.crossings[0].instance_id == "F-DEV-CLOCKDRIFT.0001"
    (flap,) = schedule.for_node("line-02", DROP_FAULT_ID)
    (loop,) = schedule.for_node("line-02", CRASHLOOP_FAULT_ID)
    assert down_windows(flap, _streams, until_s=DAY)
    assert len(down_windows(loop, _streams, until_s=DAY)) == 6


def test_a_schedule_holds_sensor_faults_and_node_faults_side_by_side(tmp_path, catalog):
    text = (
        "format: 1\n"
        "faults:\n"
        "  - instance_id: F-DEV-DRIFT.0001\n"
        "    device_id: conv-00-motor\n"
        "    type_id: rtd_pt100\n"
        "    mode_id: excess_drift\n"
        "    onset_s: 864000\n"
        "    params: { drift_rate_per_day: 0.5 }\n"
        "node_faults:\n" + _node_fault()
    )

    schedule = load_fault_schedule(_write(tmp_path, text), catalog)

    assert [fault.instance_id for fault in schedule.faults] == ["F-DEV-DRIFT.0001"]
    assert [fault.instance_id for fault in schedule.node_faults] == ["F-DEV-CLOCKDRIFT.0001"]
    assert schedule.for_device("conv-00-motor")[0].mode_id == "excess_drift"
    assert schedule.for_node("conv-00-motor") == ()


@pytest.mark.parametrize("mode", NODE_FAULT_MODES, ids=lambda mode: mode.mode_id)
def test_every_mode_that_is_built_loads_with_the_parameters_it_takes(tmp_path, catalog, mode):
    text = HEAD + _node_fault(f"{mode.fault_id}.0001", mode_id=mode.mode_id)

    schedule = load_fault_schedule(_write(tmp_path, text), catalog)

    (fault,) = schedule.node_faults
    assert (fault.mode_id, fault.catalog_id) == (mode.mode_id, mode.fault_id)


# The rules of the load.


def test_two_node_faults_with_one_instance_id_are_refused(tmp_path, catalog):
    text = HEAD + _node_fault() + _node_fault(edge_node_id="line-02")

    (finding,) = _refused(tmp_path, catalog, text)

    assert finding.code == "TF-C520"
    assert "two faults are named F-DEV-CLOCKDRIFT.0001" in finding.message
    assert (finding.line, finding.notes) == (9, ("the first is on line 4",))


def test_an_instance_id_is_unique_across_the_two_lists(tmp_path, catalog):
    text = (
        "format: 1\n"
        "faults:\n"
        "  - instance_id: F-DEV-DRIFT.0001\n"
        "    device_id: conv-00-motor\n"
        "    type_id: rtd_pt100\n"
        "    mode_id: excess_drift\n"
        "    onset_s: 864000\n"
        "    params: { drift_rate_per_day: 0.5 }\n"
        "node_faults:\n" + _node_fault("F-DEV-DRIFT.0001")
    )

    findings = _refused(tmp_path, catalog, text)

    assert sorted(finding.code for finding in findings) == ["TF-C520", "TF-C523"]


def test_two_faults_of_one_id_are_found_in_an_artifact_of_one_line(tmp_path, catalog):
    fault = {
        "instance_id": "F-DEV-CLOCKDRIFT.0001",
        "edge_node_id": "line-01",
        "mode_id": "clock_step",
        "onset_s": 100.0,
        "clear_s": 200.0,
        "params": {"jump_s": 45},
    }
    document = {
        "format": 1,
        "faults": [],
        "node_faults": [fault, {**fault, "onset_s": 300.0, "clear_s": 400.0}],
    }
    path = _write(tmp_path, json.dumps(document) + "\n", "fault_schedule.json")

    with pytest.raises(ConfigError) as caught:
        load_fault_schedule(path, catalog)

    assert [finding.code for finding in caught.value.diagnostics] == ["TF-C520"]


def test_a_mode_that_is_not_built_is_refused_with_the_nearest_one(tmp_path, catalog):
    text = HEAD + _node_fault(mode_id="clock_drfit_ppm", extra="params: { skew_ppm: 200 }")

    (finding,) = _refused(tmp_path, catalog, text)

    assert finding.code == "TF-C528"
    assert "'clock_drfit_ppm', which is not a node fault mode that is built" in finding.message
    assert finding.suggestion == "did you mean clock_drift_ppm?"


@pytest.mark.parametrize("mode_id", ["rtc_corrupt", "excess_drift", "broker_restart"])
def test_a_mode_of_the_design_that_has_no_code_is_refused(tmp_path, catalog, mode_id):
    text = HEAD + _node_fault(mode_id=mode_id, extra="")

    (finding,) = _refused(tmp_path, catalog, text)

    assert finding.code == "TF-C528"
    assert finding.notes == ("a fault on one channel of a device is listed under faults",)


@pytest.mark.parametrize(
    "instance_id", ["F-NET-REORDER.0001", "F-DEV-CLOCKDRIFT.1", "F-DEV-CLOCKDRIFT", "clock.0001"]
)
def test_a_node_fault_id_that_does_not_carry_its_class_and_a_serial_is_refused(
    tmp_path, catalog, instance_id
):
    (finding,) = _refused(tmp_path, catalog, HEAD + _node_fault(instance_id))

    assert finding.code == "TF-C523"
    assert "is an instance of F-DEV-CLOCKDRIFT" in finding.message
    assert "name it F-DEV-CLOCKDRIFT.0001" in (finding.suggestion or "")


@pytest.mark.parametrize("clear_s", ["21600", "100"])
def test_a_node_fault_that_clears_at_or_before_its_onset_is_refused(tmp_path, catalog, clear_s):
    extra = f"clear_s: {clear_s}\nparams: {{ skew_ppm: 200 }}"

    (finding,) = _refused(tmp_path, catalog, HEAD + _node_fault(extra=extra))

    assert finding.code == "TF-C524"


@pytest.mark.parametrize("extra", ["clear_s: .inf", "clear_s: .nan"])
def test_a_node_fault_time_that_is_not_finite_is_refused(tmp_path, catalog, extra):
    (finding,) = _refused(tmp_path, catalog, HEAD + _node_fault(extra=extra))

    assert finding.code == "TF-C524"
    assert "not a finite number of seconds" in finding.message


def test_a_node_fault_inside_the_baseline_window_is_refused_unless_the_file_opts_in(
    tmp_path, catalog
):
    text = HEAD + _node_fault(onset_s=3600)

    (finding,) = _refused(tmp_path, catalog, text, baseline_until_s=DAY)
    opted = load_fault_schedule(
        _write(tmp_path, "faults_in_baseline: true\n" + text), catalog, baseline_until_s=DAY
    )
    after = load_fault_schedule(
        _write(tmp_path, HEAD + _node_fault(onset_s=DAY)), catalog, baseline_until_s=DAY
    )

    assert finding.code == "TF-C526"
    assert "inside the baseline window that ends at 86400 s" in finding.message
    assert opted.faults_in_baseline is True
    assert len(opted.node_faults) == len(after.node_faults) == 1


@pytest.mark.parametrize(
    ("mode_id", "extra", "said"),
    [
        ("out_of_order_delivery", "params: { reorder_p: 0.2 }", "missing ['max_displacement']"),
        (
            "out_of_order_delivery",
            "params: { reorder_p: 0.2, max_displacement: 2.5 }",
            "a whole number of 1 or more",
        ),
        (
            "uplink_latency_inflation",
            "params: { median_multiplier: 0.5, sigma_log_delta: 0.0 }",
            "it is at least 1",
        ),
        (
            "uplink_latency_inflation",
            "params: { median_multiplier: 2, sigma_log_delta: 0.0, ramp_h: -1 }",
            "a ramp takes 0 hours or more",
        ),
        (
            "link_flap",
            "params: { mean_up_s: 600, mean_down_s: 120, duty: 1 }",
            "not known ['duty']",
        ),
        (
            "watchdog_reset",
            "params: { crash_period_s: 20, boot_time_s: 20, jitter_s: 0 }",
            "less than its crash_period_s",
        ),
        ("clock_drift_ppm", "", "takes skew_ppm"),
        ("clock_step", "params: { jump_s: 0 }", "jump_s"),
        ("sntp_unreachable", "params: { skew_ppm: 12 }", "takes no parameter of its own"),
    ],
)
def test_parameters_the_module_of_a_mode_refuses_are_refused_at_load(
    tmp_path, catalog, mode_id, extra, said
):
    mode = node_fault_mode(mode_id)
    assert mode is not None
    text = HEAD + _node_fault(f"{mode.fault_id}.0001", mode_id=mode_id, extra=extra)

    (finding,) = _refused(tmp_path, catalog, text)

    assert finding.code == "TF-C529"
    assert said in finding.message
    assert finding.suggestion == f"give the parameters a {mode_id} instance takes"


def test_a_latency_fault_of_a_file_may_give_the_hours_of_its_ramp(tmp_path, catalog):
    text = HEAD + _node_fault(
        "F-NET-LATENCY.0001",
        mode_id="uplink_latency_inflation",
        extra="params: { median_multiplier: 8, sigma_log_delta: 0.0, ramp_h: 2 }",
    )

    schedule = load_fault_schedule(_write(tmp_path, text), catalog)

    (fault,) = schedule.for_node("line-01", LATENCY_FAULT_ID)
    assert dict(fault.params)["ramp_h"] == 2
    path = LatencyPath("line-01", _streams, faults=[fault])
    assert path.ground_truth()[0]["ramp_h"] == 2.0


def test_a_clock_fault_that_starts_before_the_run_is_refused_at_load(tmp_path, catalog):
    (finding,) = _refused(tmp_path, catalog, HEAD + _node_fault(onset_s=-60))

    assert finding.code == "TF-C529"
    assert "starts at -60 s, before the run does" in finding.message
    # The module of the class refuses the same instance, so the load is not
    # stricter than the run.
    with pytest.raises(ValueError, match="F-DEV-CLOCKDRIFT.0001"):
        clock_trajectory(
            until_s=DAY,
            faults=[
                FaultInstance(
                    "F-DEV-CLOCKDRIFT.0001", CLOCK_DRIFT_MODE_ID, -60.0, None, (("skew_ppm", 200),)
                )
            ],
        )


def test_a_node_fault_on_an_edge_node_the_fleet_does_not_hold_is_refused(tmp_path, catalog):
    text = HEAD + _node_fault(edge_node_id="line-10")

    (finding,) = _refused(tmp_path, catalog, text, edge_nodes=["line-01", "dock-02"])
    unchecked = load_fault_schedule(_write(tmp_path, text), catalog)

    assert finding.code == "TF-C530"
    assert "is on edge node 'line-10', which is not in the fleet" in finding.message
    assert finding.suggestion == "did you mean line-01?"
    assert unchecked.node_faults[0].edge_node_id == "line-10"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("clock_drift_ppm", "clock_step"),
        ("sntp_unreachable", "clock_drift_ppm"),
        ("link_flap", "watchdog_reset"),
        ("uplink_latency_inflation", "uplink_latency_inflation"),
        ("out_of_order_delivery", "out_of_order_delivery"),
    ],
)
def test_two_faults_on_one_part_of_a_node_at_one_instant_are_refused(
    tmp_path, catalog, first, second
):
    one, two = node_fault_mode(first), node_fault_mode(second)
    assert one is not None and two is not None
    text = (
        HEAD
        + _node_fault(
            f"{one.fault_id}.0001",
            mode_id=first,
            onset_s=3600,
            extra=f"clear_s: 7200\n{PARAMS[first]}",
        )
        + _node_fault(f"{two.fault_id}.0002", mode_id=second, onset_s=7199)
    )

    (finding,) = _refused(tmp_path, catalog, text)

    assert finding.code == "TF-C531"
    assert f"{two.fault_id}.0002 starts at 7199 s on the {one.acts_on} of line-01" in (
        finding.message
    )
    assert f"{one.fault_id}.0001 acts on it and clears at 7200 s" in finding.message
    # The finding points at the onset of the second fault: three lines of
    # head, the first fault, and three lines of the second above it.
    assert finding.line == 3 + (6 if PARAMS[first] else 5) + 4


def test_a_fault_that_does_not_clear_leaves_no_room_for_a_second_on_its_part(tmp_path, catalog):
    text = (
        HEAD
        + _node_fault(onset_s=3600)
        + _node_fault("F-DEV-CLOCKDRIFT.0002", mode_id="clock_step", onset_s=DAY)
    )

    (finding,) = _refused(tmp_path, catalog, text)

    assert finding.code == "TF-C531"
    assert "F-DEV-CLOCKDRIFT.0001 acts on it and does not clear" in finding.message


def test_faults_that_do_not_meet_load_side_by_side(tmp_path, catalog):
    cleared = "clear_s: 7200\n"
    text = (
        HEAD
        # One clock fault starts at the instant the one before it clears.
        + _node_fault(onset_s=3600, extra=cleared + PARAMS["clock_drift_ppm"])
        + _node_fault("F-DEV-CLOCKDRIFT.0002", mode_id="clock_step", onset_s=7200)
        # Another part of the same node, at the same time.
        + _node_fault(
            "F-NET-LATENCY.0001",
            mode_id="uplink_latency_inflation",
            onset_s=3600,
            extra=cleared + PARAMS["uplink_latency_inflation"],
        )
        + _node_fault(
            "F-DEV-DROP.0001",
            mode_id="link_flap",
            onset_s=3600,
            extra=cleared + PARAMS["link_flap"],
        )
        # The same part of another node, at the same time.
        + _node_fault(
            "F-DEV-CLOCKDRIFT.0003",
            edge_node_id="line-02",
            onset_s=3600,
            extra=cleared + PARAMS["clock_drift_ppm"],
        )
    )

    schedule = load_fault_schedule(_write(tmp_path, text), catalog)

    assert len(schedule.node_faults) == 5
    # The clock of the node takes the two that meet at one instant.
    clock_trajectory(until_s=DAY, faults=schedule.for_node("line-01", CLOCKDRIFT_FAULT_ID))


def test_every_finding_of_the_node_faults_is_reported_at_once(tmp_path, catalog):
    text = (
        HEAD
        + _node_fault(mode_id="rtc_corrupt", extra="")
        + _node_fault("F-NET-REORDER.0001", edge_node_id="line-10", extra="clear_s: 100")
        + _node_fault("F-DEV-CLOCKDRIFT.0002", onset_s=3600, extra="params: { jump_s: 45 }")
    )

    findings = _refused(tmp_path, catalog, text, edge_nodes=["line-01"], baseline_until_s=2 * HOUR)

    assert [finding.code for finding in findings] == [
        "TF-C528",
        "TF-C524",
        "TF-C530",
        "TF-C523",
        "TF-C526",
        "TF-C529",
    ]
    assert [finding.line for finding in findings] == [6, 12, 9, 8, 16, 17]


@pytest.mark.parametrize(
    "text",
    [
        HEAD + _node_fault(extra="params: { skew_ppm: 200 }\nchannel_id: value"),
        HEAD + "  - instance_id: F-DEV-CLOCKDRIFT.0001\n    mode_id: clock_step\n    onset_s: 1\n",
        HEAD + _node_fault(edge_node_id="line/01"),
        HEAD + _node_fault(extra="params: { skew_ppm: 200 }\nschedule_source: stochastic"),
        "format: 1\nfaults: []\nnode_faults: {}\n",
    ],
)
def test_node_faults_that_break_the_published_schema_are_refused(tmp_path, catalog, text):
    findings = _refused(tmp_path, catalog, text)

    assert findings
    assert not any(finding.code.startswith("TF-C52") for finding in findings)


# The artifact.


def test_the_artifact_carries_the_node_faults_in_the_order_of_the_schedule(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    text = schedule.to_json()
    document = json.loads(text)

    assert text.endswith("\n") and "\n" not in text[:-1]
    assert list(document) == ["faults", "faults_in_baseline", "format", "node_faults"]
    assert [fault["instance_id"] for fault in document["node_faults"]] == [
        fault.instance_id for fault in schedule.node_faults
    ]
    assert document["node_faults"][0] == {
        "clear_s": 7200.0,
        "edge_node_id": "line-02",
        "instance_id": "F-DEV-DROP.0001",
        "mode_id": "link_flap",
        "onset_s": 3600.0,
        "params": {"mean_down_s": 120, "mean_up_s": 600},
        "schedule_source": "explicit",
    }
    assert "clear_s" not in document["node_faults"][3]


def test_an_artifact_with_node_faults_reads_back_to_an_equal_schedule(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    again = load_fault_schedule(
        _write(tmp_path, schedule.to_json(), "fault_schedule.json"),
        catalog,
        edge_nodes=["line-01", "line-02"],
    )

    assert again == schedule
    assert again.to_json() == schedule.to_json()
    assert again.digest() == schedule.digest()


def test_a_schedule_with_no_node_fault_is_written_with_no_such_key(tmp_path, catalog):
    empty = load_fault_schedule(_write(tmp_path, HEAD.replace("node_faults:\n", "")), catalog)
    listed_empty = load_fault_schedule(
        _write(tmp_path, "format: 1\nfaults: []\nnode_faults: []\n"), catalog
    )

    assert empty.to_json() == '{"faults":[],"faults_in_baseline":false,"format":1}\n'
    assert listed_empty.to_json() == empty.to_json()
    assert SensorFaultSchedule().node_faults == ()


def test_the_digest_moves_when_a_node_fault_does(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    later = load_fault_schedule(
        _write(tmp_path, SCHEDULE.replace("onset_s: 21600", "onset_s: 21601")), catalog
    )
    stronger = load_fault_schedule(
        _write(tmp_path, SCHEDULE.replace("skew_ppm: 200", "skew_ppm: 201")), catalog
    )
    without = SensorFaultSchedule(schedule.faults, schedule.faults_in_baseline)

    assert len({schedule.digest(), later.digest(), stronger.digest(), without.digest()}) == 4


def test_the_order_a_file_lists_its_node_faults_in_does_not_reach_the_artifact(tmp_path, catalog):
    head, *blocks = SCHEDULE.split("  - instance_id: ")
    backward = head + "".join("  - instance_id: " + block for block in reversed(blocks))

    assert backward != SCHEDULE
    assert (
        load_fault_schedule(_write(tmp_path, backward), catalog).digest()
        == load_fault_schedule(_write(tmp_path, SCHEDULE), catalog).digest()
    )


# What reads a schedule.


def test_the_list_of_node_fault_modes_is_the_nine_that_are_built():
    modes = [mode.mode_id for mode in NODE_FAULT_MODES]
    schema = json.loads(
        (REPO_ROOT / "schemas" / "config" / "sensor_catalog" / "v1.json").read_text("utf-8")
    )
    device_faults = schema["$defs"]["entry"]["properties"]["device_faults"]["items"]["enum"]

    assert modes == [
        "out_of_order_delivery",
        "uplink_latency_inflation",
        "link_flap",
        "watchdog_reset",
        "panic_loop",
        "heap_leak",
        "clock_drift_ppm",
        "clock_step",
        "sntp_unreachable",
    ]
    # Each is a whole-device mode of iot-fleet.md 5.12, and its class is a
    # class of the fault catalog.
    assert all(mode in device_faults for mode in modes)
    assert all(mode.fault_id in FAULT_CATALOG_IDS for mode in NODE_FAULT_MODES)
    assert {mode.acts_on for mode in NODE_FAULT_MODES} == {
        "order",
        "latency",
        "connection",
        "clock",
    }
    assert node_fault_mode("link_flap") is NODE_FAULT_MODES[2]
    assert node_fault_mode("rtc_corrupt") is None


def test_the_labels_of_a_schedule_name_its_node_faults(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    assert schedule_labels(schedule) == (
        "F-DEV-CLOCKDRIFT",
        "F-DEV-CLOCKDRIFT.0001",
        "F-DEV-CRASHLOOP",
        "F-DEV-CRASHLOOP.0001",
        "F-DEV-DROP",
        "F-DEV-DROP.0001",
        "F-NET-LATENCY",
        "F-NET-LATENCY.0001",
        "F-NET-REORDER",
        "F-NET-REORDER.0001",
    )


def test_a_fleet_refuses_a_node_fault_on_an_edge_node_it_does_not_have(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    placements = [DevicePlacement("m01-vib", "vibration_velocity_iso", "line-01")]

    with pytest.raises(CatalogDeviceError, match="on edge node 'line-02', which no placement"):
        catalog_fleet(
            catalog,
            "twinflow:dc-01:conveyance",
            placements,
            _streams,
            clock=SimClock(tick_hz=1_000),
            schedule=schedule,
        )

    nodes = catalog_fleet(
        catalog,
        "twinflow:dc-01:conveyance",
        [*placements, DevicePlacement("m02-vib", "vibration_velocity_iso", "line-02")],
        _streams,
        clock=SimClock(tick_hz=1_000),
        schedule=schedule,
    )
    assert [node.ids.edge_node_id for node in nodes] == ["line-01", "line-02"]


def test_no_node_fault_is_sampled(catalog):
    rng = generator_for(FAULT_SCHEDULE_STREAM, base_seed=11)

    sampled = materialize_fault_schedule(
        catalog, {"conv-00-motor": "rtd_pt100"}, rng, horizon_s=365 * DAY
    )

    assert sampled.node_faults == ()


# The answer key.

#: The instant a run shows each fault of SCHEDULE at, as its caller found it.
SHOWN = {
    "F-DEV-DROP.0001": 3600.0,
    "F-DEV-CRASHLOOP.0001": 7203.5,
    "F-NET-LATENCY.0001": 7200.031,
    "F-NET-REORDER.0001": None,
    "F-DEV-CLOCKDRIFT.0001": 22500.028,
}


def test_the_answer_key_of_the_node_faults_is_one_record_a_fault_in_its_order(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    truth = schedule.node_ground_truth(SHOWN)

    assert [record.instance_id for record in truth] == [
        fault.instance_id for fault in schedule.node_faults
    ]
    assert truth[-1] == FaultGroundTruth(
        fault_id="F-DEV-CLOCKDRIFT",
        instance_id="F-DEV-CLOCKDRIFT.0001",
        device_id="line-01",
        channel_id=None,
        mode_id="clock_drift_ppm",
        catalog_id="F-DEV-CLOCKDRIFT",
        params=(("auth_tolerance_s", 30), ("skew_ppm", 200)),
        inject_sim_ts=21600.0,
        detectable_from_sim_ts=22500.028,
        clear_sim_ts=43200.0,
        schedule_source="explicit",
    )
    # A fault the run does not show has no detectable instant, and one that
    # does not clear has no clear.
    assert (truth[3].detectable_from_sim_ts, truth[3].clear_sim_ts) == (None, None)
    assert json.loads(json.dumps(truth[0].as_record()))["channel_id"] is None
    # The sensor faults of a schedule are answered apart.
    assert schedule.ground_truth(catalog) == ()


def test_a_schedule_with_no_node_fault_has_an_empty_node_answer_key():
    assert SensorFaultSchedule().node_ground_truth({}) == ()


def test_the_answer_key_needs_an_instant_for_each_node_fault(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    short = {key: value for key, value in SHOWN.items() if "DROP" not in key and "LAT" not in key}

    with pytest.raises(ValueError, match="none was given for F-DEV-DROP.0001, F-NET-LATENCY.0001"):
        schedule.node_ground_truth(short)


def test_an_instant_for_a_fault_the_schedule_does_not_hold_is_refused(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    with pytest.raises(ValueError, match="F-DEV-DROP.0002, which is not a node fault"):
        schedule.node_ground_truth({**SHOWN, "F-DEV-DROP.0002": 3600.0})
    with pytest.raises(ValueError, match="its node faults are none"):
        SensorFaultSchedule().node_ground_truth({"F-DEV-DROP.0001": 3600.0})


@pytest.mark.parametrize(
    ("shown_s", "said"),
    [
        (3599.0, "show at 3599 s, before its onset at 3600 s"),
        (float("inf"), "not a finite number of seconds"),
        (float("nan"), "not a finite number of seconds"),
        (True, "not a finite number of seconds"),
    ],
)
def test_an_instant_that_cannot_be_when_a_fault_shows_is_refused(tmp_path, catalog, shown_s, said):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    with pytest.raises(ValueError, match=said):
        schedule.node_ground_truth({**SHOWN, "F-DEV-DROP.0001": shown_s})


def test_a_fault_may_show_at_the_instant_of_its_onset_and_after_its_clear(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)

    # A message sent just before a fault clears arrives after it.
    truth = schedule.node_ground_truth(
        {**SHOWN, "F-DEV-DROP.0001": 3600.0, "F-NET-LATENCY.0001": 10800.4}
    )

    assert truth[0].detectable_from_sim_ts == truth[0].inject_sim_ts == 3600.0
    assert truth[2].detectable_from_sim_ts == 10800.4 > 10800.0 == truth[2].clear_sim_ts


def test_the_run_files_hold_the_key_of_the_node_faults(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    run_dir = tmp_path / "run"

    files = write_fault_run_files(run_dir, schedule, catalog, node_detectable_from=SHOWN)
    records = read_fault_ground_truth(run_dir)

    assert files.faults == 5
    assert files.schedule_sha256 == schedule.digest()
    assert [record["instance_id"] for record in records] == [
        fault.instance_id for fault in schedule.node_faults
    ]
    assert records[2] == {
        "catalog_id": "F-NET-LATENCY",
        "channel_id": None,
        "clear_sim_ts": 10800.0,
        "detectable_from_sim_ts": 7200.031,
        "device_id": "line-01",
        "fault_id": "F-NET-LATENCY",
        "inject_sim_ts": 7200.0,
        "instance_id": "F-NET-LATENCY.0001",
        "mode_id": "uplink_latency_inflation",
        "params": {"median_multiplier": 8, "sigma_log_delta": 0.0},
        "schedule_source": "explicit",
    }


def test_the_run_files_list_sensor_faults_and_node_faults_in_one_order(tmp_path, catalog):
    text = (
        "format: 1\n"
        "faults:\n"
        "  - instance_id: F-DEV-DRIFT.0001\n"
        "    device_id: conv-00-motor\n"
        "    type_id: rtd_pt100\n"
        "    mode_id: excess_drift\n"
        "    onset_s: 10000\n"
        "    params: { drift_rate_per_day: 0.5 }\n"
        "node_faults:\n"
        + _node_fault(onset_s=21600)
        + _node_fault("F-DEV-CLOCKDRIFT.0002", edge_node_id="line-02", onset_s=3600)
    )
    schedule = load_fault_schedule(_write(tmp_path, text), catalog)
    shown: dict[str, float | None] = {
        "F-DEV-CLOCKDRIFT.0001": 22500.0,
        "F-DEV-CLOCKDRIFT.0002": 4500.0,
    }

    write_fault_run_files(tmp_path / "run", schedule, catalog, node_detectable_from=shown)

    assert [
        (record["instance_id"], record["device_id"], record["channel_id"])
        for record in read_fault_ground_truth(tmp_path / "run")
    ] == [
        ("F-DEV-CLOCKDRIFT.0002", "line-02", None),
        ("F-DEV-DRIFT.0001", "conv-00-motor", "temperature"),
        ("F-DEV-CLOCKDRIFT.0001", "line-01", None),
    ]


def test_the_run_files_of_a_node_fault_need_the_instant_it_shows_at(tmp_path, catalog):
    schedule = load_fault_schedule(_write(tmp_path, SCHEDULE), catalog)
    run_dir = tmp_path / "run"

    with pytest.raises(ValueError, match="holds 5 node fault.*no node_detectable_from"):
        write_fault_run_files(run_dir, schedule, catalog)
    with pytest.raises(ValueError, match="none was given for F-NET-REORDER.0001"):
        write_fault_run_files(
            run_dir,
            schedule,
            catalog,
            node_detectable_from={
                key: value for key, value in SHOWN.items() if "REORDER" not in key
            },
        )

    # A key that cannot be built leaves the directory as it was.
    assert not run_dir.exists()


# The compatibility rule.


def test_a_guess_stands_for_the_other_modes_of_its_fault_class():
    rule = node_mode_compatibility()

    assert rule == {
        "clock_drift_ppm": ("clock_step", "sntp_unreachable"),
        "clock_step": ("clock_drift_ppm", "sntp_unreachable"),
        "heap_leak": ("panic_loop", "watchdog_reset"),
        "panic_loop": ("heap_leak", "watchdog_reset"),
        "sntp_unreachable": ("clock_drift_ppm", "clock_step"),
        "watchdog_reset": ("heap_leak", "panic_loop"),
    }
    classes = {mode.mode_id: mode.fault_id for mode in NODE_FAULT_MODES}
    for guess, modes in rule.items():
        assert {classes[mode] for mode in modes} == {classes[guess]}
    # The one mode of a class stands for itself and has no entry.
    assert set(classes) - set(rule) == {
        "link_flap",
        "out_of_order_delivery",
        "uplink_latency_inflation",
    }


def test_every_mode_a_listener_guesses_is_a_built_mode():
    assert set(DETECTOR_MODE_GUESS.values()) <= {mode.mode_id for mode in NODE_FAULT_MODES}


def test_a_guess_that_is_no_built_mode_takes_the_class_its_caller_gives():
    rule = node_mode_compatibility({"crash_loop": CRASHLOOP_FAULT_ID, "silence": DROP_FAULT_ID})

    assert rule["crash_loop"] == ("heap_leak", "panic_loop", "watchdog_reset")
    assert rule["silence"] == ("link_flap",)
    assert list(rule) == sorted(rule)
    built = {guess: modes for guess, modes in rule.items() if guess in node_mode_compatibility()}
    assert built == node_mode_compatibility()


def test_what_the_compatibility_rule_refuses():
    with pytest.raises(ValueError, match="'heap_leak' is a node fault mode, of the class"):
        node_mode_compatibility({"heap_leak": CLOCKDRIFT_FAULT_ID})
    with pytest.raises(ValueError, match="no node fault mode of the class 'F-DEV-GHOST'"):
        node_mode_compatibility({"ghost": "F-DEV-GHOST"})
