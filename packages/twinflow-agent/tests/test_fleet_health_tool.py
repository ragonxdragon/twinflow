"""`get_fleet_health`, held to its contract in ai-layer section 5.2 (requirement 7).

The tool reads the fleet's scores through a port, so every test here drives a
fake producer that hands over the shape the real one does. The claims under
test are the tool's own: the devices it selects, the order it imposes, the
counts it makes, and the readings it refuses. It scores no device.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.agent import (
    FLEET_HEALTH_LIST_CAP,
    FLEET_WIDE_PARTS,
    FMEA_RATING_MAX,
    FMEA_RATING_MIN,
    GET_FLEET_HEALTH,
    GET_FLEET_HEALTH_SPEC,
    RETRIEVAL_TOOLS,
    AutonomyTier,
    ExecutionTrace,
    FleetHealthQuery,
    FleetHealthReading,
    FleetHealthResult,
    FleetHealthSource,
    GuardedRegistry,
    SideEffect,
    ToolError,
    build_default_registry,
    get_fleet_health,
)
from twinflow.agent.answer import _row_names
from twinflow.agent.mcp import WRITTEN_TEXT_TOOLS
from twinflow.privacy import Boundary, Origin

METRICS = "profiles/starter_dc.metrics.yaml"
WINDOW = {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000}


def mode(mode_id: str, detector: str, s: int, o: int, d: int, confidence: str) -> dict[str, Any]:
    return {
        "mode_id": mode_id,
        "detector_id": detector,
        "severity": s,
        "occurrence": o,
        "detection": d,
        "rpn": s * o * d,
        "confidence": confidence,
    }


def device(
    device_id: str, kind: str, area: str, state: str, score: str | None, *modes: dict[str, Any]
) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "device_type": kind,
        "area": area,
        "lifecycle_state": state,
        "health_score": score,
        "active_modes": list(modes),
    }


WORN = mode("bearing_wear", "pdm.trend", 8, 10, 10, "0.5")
MISMATCHED = mode("ant_vswr", "rf.vswr", 9, 4, 5, "0.4")


def detection(fault_class: str, injected: int, detected: int, **latencies: str) -> dict[str, Any]:
    return {
        "fault_class": fault_class,
        "n_injected": injected,
        "n_detected": detected,
        "detection_rate": detected / injected,
        "censored_n": injected - detected,
        **latencies,
    }


BEARING = detection(
    "F-MECH-BEARING",
    3,
    2,
    mttd_from_onset_mean_s="350.0",
    mttd_mean_s="300.0",
    p50_s="300.0",
    p90_s="500.0",
    max_s="550.0",
)
VSWR = detection(
    "F-RF-VSWR",
    1,
    1,
    mttd_from_onset_mean_s="20.0",
    mttd_mean_s="20.0",
    p50_s="20.0",
    p90_s="20.0",
    max_s="20.0",
)


def reading(**overrides: Any) -> dict[str, Any]:
    """Four devices in two areas: one degraded, one failed, one healthy, one never scored."""
    payload: dict[str, Any] = {
        "devices": [
            device("conv-04-motor", "motor", "sortation", "enrolled", None),
            device("dock-3-portal-a", "rfid_reader", "receiving", "failed", "92.8", MISMATCHED),
            device("conv-02-motor", "motor", "sortation", "degraded", "60.0", WORN),
            device("dock-1-scale", "scale", "receiving", "healthy", "100.0"),
        ],
        "detection": [VSWR, BEARING],
    }
    payload.update(overrides)
    return payload


class FakeFleet:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.windows: list[Any] = []

    def fleet_health(self, window: Any) -> Any:
        self.windows.append(window)
        return self.payload


def ask(payload: Any = None, **args: Any) -> FleetHealthResult:
    return get_fleet_health(
        FleetHealthQuery.model_validate({"window": WINDOW, **args}),
        source=FakeFleet(reading() if payload is None else payload),
    )


def ids(out: FleetHealthResult) -> list[str]:
    return [row.device_id for row in out.devices]


def test_the_devices_come_lowest_score_first_and_the_unscored_come_last():
    out = ask()

    assert ids(out) == ["conv-02-motor", "dock-3-portal-a", "dock-1-scale", "conv-04-motor"]
    assert [row.health_score for row in out.devices] == [
        Decimal("60.0"),
        Decimal("92.8"),
        Decimal("100.0"),
        None,
    ]
    assert (out.devices_in_fleet, out.devices_selected, out.truncated) == (4, 4, False)
    assert out.devices[0].active_modes[0].rpn == 800


def test_a_tie_on_the_score_goes_to_the_first_id():
    tied = [
        device("vib-02", "vibration", "sortation", "healthy", "100.0"),
        device("vib-01", "vibration", "sortation", "healthy", "100"),
        device("vib-03", "vibration", "sortation", "healthy", "99.5"),
    ]

    assert ids(ask(reading(devices=tied, detection=[]))) == ["vib-03", "vib-01", "vib-02"]


def test_the_degraded_and_the_failed_are_listed_and_counted():
    out = ask()

    assert (out.degraded, out.degraded_total) == (("conv-02-motor",), 1)
    assert (out.failed, out.failed_total) == (("dock-3-portal-a",), 1)


def test_the_window_asked_about_reaches_the_source_and_the_result():
    source = FakeFleet(reading())
    out = get_fleet_health(FleetHealthQuery.model_validate({"window": WINDOW}), source=source)

    assert [w.model_dump() for w in source.windows] == [WINDOW]
    assert out.window.model_dump() == WINDOW


def test_the_time_to_detect_is_listed_by_fault_class_for_the_whole_fleet():
    out = ask()

    assert [row.fault_class for row in out.detection] == ["F-MECH-BEARING", "F-RF-VSWR"]
    bearing = out.detection[0]
    assert (bearing.n_injected, bearing.n_detected, bearing.censored_n) == (3, 2, 1)
    assert bearing.p90_s == Decimal("500.0")
    assert out.not_reported == ()


@pytest.mark.parametrize(
    ("args", "selected"),
    [
        ({"area": "sortation"}, ["conv-02-motor", "conv-04-motor"]),
        ({"area": "receiving"}, ["dock-3-portal-a", "dock-1-scale"]),
        ({"device_type": "motor"}, ["conv-02-motor", "conv-04-motor"]),
        ({"area": "receiving", "device_type": "scale"}, ["dock-1-scale"]),
        ({"area": "sortation", "device_type": "scale"}, []),
        ({"min_severity": 1}, ["conv-02-motor", "dock-3-portal-a"]),
        ({"min_severity": 8}, ["conv-02-motor", "dock-3-portal-a"]),
        ({"min_severity": 9}, ["dock-3-portal-a"]),
        ({"min_severity": 10}, []),
        ({"area": "sortation", "min_severity": 9}, []),
    ],
)
def test_a_call_keeps_the_devices_it_names(args, selected):
    out = ask(**args)

    assert ids(out) == selected
    assert (out.devices_in_fleet, out.devices_selected) == (4, len(selected))
    assert (out.area, out.device_type, out.min_severity) == (
        args.get("area"),
        args.get("device_type"),
        args.get("min_severity"),
    )


@pytest.mark.parametrize(
    "args", [{"area": "sortation"}, {"device_type": "motor"}, {"min_severity": 1}]
)
def test_a_call_that_narrows_the_devices_gets_no_time_to_detect_and_is_told_so(args):
    """The accountant pairs faults and detections over the whole fleet. Beside
    one area's devices its figures would read as that area's."""
    out = ask(**args)

    assert out.detection == ()
    assert out.not_reported == FLEET_WIDE_PARTS == ("time_to_detect",)


def test_the_lists_of_a_narrowed_call_hold_the_selected_devices_only():
    out = ask(area="receiving")

    assert (out.degraded, out.degraded_total) == ((), 0)
    assert (out.failed, out.failed_total) == (("dock-3-portal-a",), 1)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            {"area": "shipping"},
            "no device of the fleet has the area 'shipping'. The fleet holds "
            "['receiving', 'sortation']",
        ),
        (
            {"device_type": "camera"},
            "no device of the fleet has the device_type 'camera'. The fleet holds "
            "['motor', 'rfid_reader', 'scale']",
        ),
    ],
)
def test_a_name_no_device_has_is_refused_with_the_names_the_fleet_holds(args, message):
    with pytest.raises(ToolError) as refused:
        ask(**args)

    assert message in str(refused.value)


def test_a_fleet_larger_than_the_cap_is_cut_from_the_healthy_end_and_says_so():
    many = [
        device(f"vib-{index:03d}", "vibration", "sortation", "degraded", str(index / 4))
        for index in range(FLEET_HEALTH_LIST_CAP + 5)
    ]
    out = ask(reading(devices=many, detection=[]))

    assert FLEET_HEALTH_LIST_CAP == 200
    assert (len(out.devices), out.devices_selected, out.truncated) == (
        FLEET_HEALTH_LIST_CAP,
        FLEET_HEALTH_LIST_CAP + 5,
        True,
    )
    assert ids(out)[0] == "vib-000" and ids(out)[-1] == f"vib-{FLEET_HEALTH_LIST_CAP - 1:03d}"
    assert (len(out.degraded), out.degraded_total) == (
        FLEET_HEALTH_LIST_CAP,
        FLEET_HEALTH_LIST_CAP + 5,
    )


def test_a_rate_a_producer_divided_in_floating_point_is_the_share_of_its_counts():
    out = ask(reading(detection=[BEARING]))

    assert BEARING["detection_rate"] == 2 / 3
    assert out.detection[0].detection_rate == Decimal("0.6666666666666666")


def change(target: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {**target, **fields}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"devices": [reading()["devices"][2], reading()["devices"][2]]},
            "a device is listed once, and ['conv-02-motor'] is listed more than once",
        ),
        (
            {"devices": [device("m", "motor", "a", "degraded", "60.0", WORN, WORN)]},
            "device 'm' lists a failure mode twice",
        ),
        (
            {"devices": [device("m", "motor", "a", "degraded", "60.0", change(WORN, rpn=801))]},
            "rates 'bearing_wear' 8 x 10 x 10, which is 800, and reports an RPN of 801",
        ),
        (
            {"devices": [device("m", "motor", "a", "enrolled", None, WORN)]},
            "device 'm' has no health score and lists ['bearing_wear']",
        ),
        ({"detection": [VSWR, VSWR]}, "a fault class is listed once"),
        (
            {"detection": [change(VSWR, n_detected=2, censored_n=0)]},
            "reports 2 detected of 1 injected",
        ),
        (
            {"detection": [change(BEARING, censored_n=0)]},
            "reports 0 censored, and 3 injected less 2 detected is 1",
        ),
        (
            {"detection": [change(BEARING, detection_rate="0.5")]},
            "reports a detection rate of 0.5, and 2 of 3 is",
        ),
        (
            {"detection": [change(BEARING, p90_s=None)]},
            "detected a fault and leaves a time to detect out",
        ),
        (
            {"detection": [change(detection("F-RF-VSWR", 1, 0), max_s="20.0")]},
            "detected no fault and reports a time to detect",
        ),
        (
            {"detection": [change(BEARING, p50_s="501.0")]},
            "which are out of order",
        ),
        (
            {"detection": [change(BEARING, mttd_from_onset_mean_s=None)]},
            "detected a fault and leaves a time to detect out",
        ),
        (
            {"detection": [change(BEARING, mttd_from_onset_mean_s="299.0")]},
            "a mean of 299.0 s from the start of the effect, under the 300.0 s",
        ),
        (
            {"detection": [change(BEARING, mttd_mean_s="551.0", mttd_from_onset_mean_s="551.0")]},
            "which are out of order",
        ),
    ],
)
def test_a_reading_that_contradicts_itself_is_refused(overrides, message):
    with pytest.raises(ToolError) as refused:
        ask(reading(**overrides))

    assert "the fleet health source contradicts itself" in str(refused.value)
    assert message in str(refused.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"devices": []},
        {"devices": [device("m", "motor", "a", "healthy", "100.5")]},
        {"devices": [device("m", "motor", "a", "healthy", "-1")]},
        {"devices": [device("m", "motor", "", "healthy", "90")]},
        {"devices": [{"device_id": "m", "health_score": "90"}]},
        {"devices": [device("m", "motor", "a", "degraded", "60", change(WORN, severity=11))]},
        {"devices": [device("m", "motor", "a", "degraded", "60", change(WORN, confidence="0"))]},
        {"detection": [change(VSWR, n_injected=0)]},
        {"detection": [change(VSWR, detection_rate="1.5")]},
        {"detection": [change(VSWR, subject="fleet.mttd.v1")]},
    ],
)
def test_a_reading_outside_its_shape_is_refused(overrides):
    with pytest.raises(ValidationError):
        ask(reading(**overrides))


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"devices_selected": 3}, "the result lists 4 of 3 selected devices in a fleet of 4"),
        ({"devices_in_fleet": 3}, "the result lists 4 of 4 selected devices in a fleet of 3"),
        ({"truncated": True}, "truncated is true when the selection holds more than the list"),
        ({"degraded": []}, "the degraded devices among the rows are ['conv-02-motor']"),
        ({"failed_total": 2}, "the failed devices among the rows are ['dock-3-portal-a']"),
        ({"not_reported": ["time_to_detect"]}, "the time to detect is reported for the whole"),
        ({"area": "sortation"}, "the time to detect is reported for the whole fleet"),
    ],
)
def test_a_result_that_contradicts_itself_cannot_be_built(update, message):
    built = ask().model_dump(mode="json")

    with pytest.raises(ValidationError) as refused:
        FleetHealthResult.model_validate({**built, **update})

    assert message in str(refused.value)


def test_a_result_whose_rows_are_out_of_order_cannot_be_built():
    built = ask().model_dump(mode="json")
    built["devices"] = list(reversed(built["devices"]))

    with pytest.raises(ValidationError, match="ordered lowest health score first"):
        FleetHealthResult.model_validate(built)

    built = ask().model_dump(mode="json")
    built["detection"] = list(reversed(built["detection"]))

    with pytest.raises(ValidationError, match="the fault classes are listed in order"):
        FleetHealthResult.model_validate(built)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"window": {"start_sim_ticks": 5, "end_sim_ticks": 5}},
        {"window": WINDOW, "area": ""},
        {"window": WINDOW, "device_type": ""},
        {"window": WINDOW, "min_severity": FMEA_RATING_MIN - 1},
        {"window": WINDOW, "min_severity": FMEA_RATING_MAX + 1},
        {"window": WINDOW, "min_severity": "high"},
        {"window": WINDOW, "site": "dc-01"},
    ],
)
def test_the_args_refuse_a_malformed_call(bad):
    with pytest.raises(ValidationError):
        FleetHealthQuery.model_validate(bad)


def test_a_reading_is_the_payload_a_model_or_a_mapping_carries():
    as_model = FleetHealthReading.model_validate(reading())

    assert ask(as_model) == ask(reading())


def test_the_tool_is_registered_with_its_producer_and_not_without_it(repo_root):
    source = FakeFleet(reading())
    assert isinstance(source, FleetHealthSource)

    bare = build_default_registry(metrics_path=repo_root / METRICS)
    held = build_default_registry(metrics_path=repo_root / METRICS, fleet_health=source)

    assert GET_FLEET_HEALTH not in bare.names()
    assert set(held.names()) - set(bare.names()) == {GET_FLEET_HEALTH}
    assert held.spec(GET_FLEET_HEALTH) is GET_FLEET_HEALTH_SPEC
    assert GET_FLEET_HEALTH_SPEC.tier is AutonomyTier.L1
    assert GET_FLEET_HEALTH_SPEC.side_effects is SideEffect.NONE


def test_the_trace_holds_each_latency_in_seconds_and_each_device_by_id(repo_root):
    registry = build_default_registry(
        metrics_path=repo_root / METRICS, fleet_health=FakeFleet(reading())
    )
    call = registry.bind(GET_FLEET_HEALTH, {"window": WINDOW})
    trace = ExecutionTrace()
    trace.record_tool(registry.invoke(call, tier=AutonomyTier.L1))

    numerals = {n.path: n for n in trace.numerals()}
    assert numerals["detection[0].p90_s"].unit == "s"
    assert numerals["detection[0].mttd_mean_s"].unit == "s"
    assert numerals["detection[0].mttd_from_onset_mean_s"].unit == "s"
    assert numerals["detection[0].detection_rate"].unit == "ratio"
    assert numerals["devices[0].health_score"].unit is None
    assert numerals["devices[0].active_modes[0].rpn"].unit is None
    assert numerals["devices[0].health_score"].value == Decimal("60.0")
    named = {name for _, name in trace.identifiers()}
    assert {"conv-02-motor", "dock-3-portal-a", "bearing_wear", "F-RF-VSWR"} <= named


def test_the_composer_is_shown_what_each_number_is_about():
    names = _row_names(ask())

    assert names["devices[0].health_score"] == " (conv-02-motor, degraded, the lowest score)"
    assert names["devices[1].health_score"] == " (dock-3-portal-a, failed)"
    assert names["devices[0].active_modes[0].rpn"] == " (conv-02-motor, bearing_wear)"
    assert names["devices[1].active_modes[0].severity"] == " (dock-3-portal-a, ant_vswr)"
    assert names["detection[0].p90_s"] == " (F-MECH-BEARING)"
    assert names["detection[1].n_injected"] == " (F-RF-VSWR)"
    assert "detection[0].fault_class" not in names


def test_a_fleet_result_is_text_someone_wrote_at_the_privacy_boundary_and_over_mcp(repo_root):
    """A device registry names its devices. A name that holds private text is
    retrieved text: the boundary replaces it and records where it came from,
    and the MCP server marks the same tools' results."""
    named = reading(
        devices=[device("m-01", "motor", "ops@example.org", "healthy", "100.0")], detection=[]
    )
    boundary = Boundary()
    registry = GuardedRegistry(
        build_default_registry(metrics_path=repo_root / METRICS, fleet_health=FakeFleet(named)),
        boundary,
    )
    result = registry.invoke(
        registry.bind(GET_FLEET_HEALTH, {"window": WINDOW}), tier=AutonomyTier.L1
    )

    assert result.value.devices[0].area == "<EMAIL_A>"
    entry = boundary.vault.get("<EMAIL_A>")
    assert entry is not None and entry.origins == frozenset({Origin.RETRIEVED})
    assert GET_FLEET_HEALTH in RETRIEVAL_TOOLS
    assert WRITTEN_TEXT_TOOLS == RETRIEVAL_TOOLS
