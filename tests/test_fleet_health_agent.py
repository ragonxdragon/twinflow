"""`get_fleet_health` reads what twinflow-fleet actually produces.

twinflow-agent may not import twinflow-fleet and twinflow-fleet may not import
twinflow-agent, so the tool declares the shape it reads and the fleet declares
the report it writes. Each package's own suite tests one side against a
fixture. This test is the one place both sides meet: the fleet's
`FleetHealthHistory` is handed to the registry as the tool's source, and the
tool's result is held to the fleet's own scorer and accountant.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from twinflow.agent import (
    GET_FLEET_HEALTH,
    AutonomyTier,
    DetectionTime,
    DeviceHealth,
    ExecutionTrace,
    FailureModeRating,
    FleetHealthReading,
    FleetHealthResult,
    FleetHealthSource,
    ToolError,
    ToolRegistry,
    build_default_registry,
)
from twinflow.agent.mcp import MODERN_VERSION, McpServer
from twinflow.fleet import (
    DetectedFault,
    DetectionPrior,
    DetectionPriorEntry,
    DeviceEnrolled,
    DeviceHealthReport,
    DeviceSpec,
    FaultClassDetection,
    FleetHealthHistory,
    FleetHealthReport,
    FmeaMode,
    HealthScored,
    HealthScorer,
    InjectedFault,
    ModeRating,
    MttdAccountant,
    OccurrencePrior,
    OccurrencePriorEntry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
METRICS = REPO_ROOT / "profiles" / "starter_dc.metrics.yaml"
TICK_HZ = 1000
WINDOW = {"start_sim_ticks": 0, "end_sim_ticks": 1000 * TICK_HZ}
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
    "io.modelcontextprotocol/clientInfo": {"name": "scripted", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}

MOTOR, READER, SPARE = "conv-02-motor", "dock-3-portal-a", "conv-04-motor"
PLACES = {
    MOTOR: ("motor", "acme/dc-01/sortation/conv-02/conv-02-motor"),
    READER: ("rfid_reader", "acme/dc-01/receiving/dock-3/dock-3-portal-a"),
    SPARE: ("motor", "acme/dc-01/sortation/conv-04/conv-04-motor"),
}
BASIS = "repo-defined test prior"
SCORER = HealthScorer(
    occurrence_prior=OccurrencePrior(
        entries=(
            OccurrencePriorEntry(
                mode_id="bearing_wear", device_type="motor", rating=10, basis=BASIS
            ),
            OccurrencePriorEntry(
                mode_id="ant_vswr", device_type="rfid_reader", rating=4, basis=BASIS
            ),
        )
    ),
    detection_prior=DetectionPrior(
        entries=(
            DetectionPriorEntry(
                detector_id="pdm.trend", mode_id="bearing_wear", rating=10, basis=BASIS
            ),
            DetectionPriorEntry(detector_id="rf.vswr", mode_id="ant_vswr", rating=5, basis=BASIS),
        )
    ),
)
WORN = FmeaMode(mode_id="bearing_wear", detector_id="pdm.trend", severity=8, confidence=1.0)
MISMATCHED = FmeaMode(mode_id="ant_vswr", detector_id="rf.vswr", severity=9, confidence=0.8)
MOTOR_SCORE = SCORER.score(MOTOR, "motor", [WORN])
READER_SCORE = SCORER.score(READER, "rfid_reader", [MISMATCHED])

FAULTS = [
    InjectedFault(
        instance_id=f"F.{index:04d}",
        fault_id=fault_class,
        device_id=device,
        mode_id=mode,
        inject_sim_ts=inject,
        detectable_from_sim_ts=inject + 50.0,
    )
    for index, (fault_class, device, mode, inject) in enumerate(
        [
            ("F-MECH-BEARING", MOTOR, "bearing_wear", 300.0),
            ("F-MECH-BEARING", SPARE, "bearing_wear", 350.0),
            ("F-RF-VSWR", READER, "ant_vswr", 450.0),
        ]
    )
]
DETECTIONS = [
    DetectedFault(
        event_id="d1",
        detector_id="pdm.trend",
        device_id=MOTOR,
        mode_id_guess="bearing_wear",
        detect_sim_ts=400.0,
    ),
    DetectedFault(
        event_id="d2",
        detector_id="rf.vswr",
        device_id=READER,
        mode_id_guess="ant_vswr",
        detect_sim_ts=520.0,
    ),
]


def history() -> FleetHealthHistory:
    specs = [
        DeviceSpec(
            device_id=device,
            edge_node_id="edge-01",
            type_id=kind,
            serial=f"SN-{device}",
            uns_path=path,
        )
        for device, (kind, path) in PLACES.items()
    ]
    enrolled = [
        DeviceEnrolled(
            sim_ts=10.0 + seq,
            producer_id="fleet",
            seq=seq,
            device_id=device,
            serial=f"SN-{device}",
            cert_fingerprint="c1" * 32,
            uns_path=PLACES[device][1],
            edge_node_id="edge-01",
        )
        for seq, device in enumerate(PLACES)
    ]
    scored = [
        HealthScored(
            sim_ts=at, producer_id="fleet", seq=seq, device_id=score.device_id, score=score
        )
        for seq, (at, score) in enumerate(
            [
                (100.0, SCORER.score(MOTOR, "motor", [])),
                (400.0, MOTOR_SCORE),
                (500.0, READER_SCORE),
                (800.0, MOTOR_SCORE),
            ],
            start=len(enrolled),
        )
    ]
    return FleetHealthHistory(
        specs, [*enrolled, *scored], tick_hz=TICK_HZ, injected=FAULTS, detections=DETECTIONS
    )


@pytest.fixture
def registry() -> ToolRegistry:
    return build_default_registry(metrics_path=METRICS, fleet_health=history())


def call(registry: ToolRegistry, **args: Any) -> FleetHealthResult:
    bound = registry.bind(GET_FLEET_HEALTH, {"window": WINDOW, **args})
    out = registry.invoke(bound, tier=AutonomyTier.L1).value
    assert isinstance(out, FleetHealthResult)
    return out


def test_the_fleets_history_is_a_source_the_tool_accepts():
    assert isinstance(history(), FleetHealthSource)


@pytest.mark.parametrize(
    ("written", "read"),
    [
        (FleetHealthReport, FleetHealthReading),
        (DeviceHealthReport, DeviceHealth),
        (ModeRating, FailureModeRating),
        (FaultClassDetection, DetectionTime),
    ],
)
def test_every_field_the_fleet_writes_is_a_field_the_tool_reads(written, read):
    assert set(written.model_fields) == set(read.model_fields)


def test_the_tool_reports_the_scores_the_fleets_scorer_computed(registry):
    out = call(registry)

    assert [row.device_id for row in out.devices] == [MOTOR, READER, SPARE]
    motor, reader, spare = out.devices
    assert float(motor.health_score or 0) == MOTOR_SCORE.health_score == 60.0
    assert float(reader.health_score or 0) == READER_SCORE.health_score
    assert (spare.health_score, spare.active_modes) == (None, ())
    assert (motor.device_type, motor.area) == ("motor", "sortation")
    assert (reader.device_type, reader.area) == ("rfid_reader", "receiving")

    rated = MOTOR_SCORE.active_modes[0]
    listed = motor.active_modes[0]
    assert (listed.severity, listed.occurrence, listed.detection, listed.rpn) == (
        rated.s,
        rated.o,
        rated.d,
        rated.rpn,
    )
    assert (listed.mode_id, listed.detector_id) == (rated.mode_id, rated.detector_id)
    assert float(listed.confidence) == rated.confidence


def test_the_tool_lists_the_states_the_fleets_registry_reached(registry):
    out = call(registry)

    assert [row.lifecycle_state for row in out.devices] == ["degraded", "failed", "enrolled"]
    assert (out.degraded, out.failed) == ((MOTOR,), (READER,))
    assert (out.devices_in_fleet, out.devices_selected, out.truncated) == (3, 3, False)


def test_the_tool_reports_the_time_to_detect_the_fleets_accountant_computed(registry):
    out = call(registry)
    bearing, vswr = MttdAccountant().summarize(FAULTS, DETECTIONS)

    assert [row.fault_class for row in out.detection] == ["F-MECH-BEARING", "F-RF-VSWR"]
    assert (out.detection[0].n_injected, out.detection[0].n_detected) == (2, 1)
    assert out.detection[0].censored_n == bearing.censored_n == 1
    assert float(out.detection[0].detection_rate) == bearing.detection_rate == 0.5
    assert float(out.detection[0].p90_s or 0) == bearing.p90_s == 50.0
    assert float(out.detection[1].mttd_mean_s or 0) == vswr.mttd_mean_s == 20.0
    assert [float(row.mttd_from_onset_mean_s or 0) for row in out.detection] == [
        bearing.mttd_from_onset_mean_s,
        vswr.mttd_from_onset_mean_s,
    ]


def test_a_narrowed_call_reaches_the_fleets_areas_and_types(registry):
    assert [row.device_id for row in call(registry, area="sortation").devices] == [MOTOR, SPARE]
    assert [row.device_id for row in call(registry, device_type="rfid_reader").devices] == [READER]
    assert [row.device_id for row in call(registry, min_severity=9).devices] == [READER]
    assert call(registry, area="receiving").not_reported == ("time_to_detect",)

    with pytest.raises(ToolError, match="The fleet holds \\['receiving', 'sortation'\\]"):
        call(registry, area="shipping")


def test_a_window_reaches_the_fleet_in_seconds(registry):
    # The reader is scored at 500 s, which is tick 500,000 at 1,000 ticks a second.
    before = registry.bind(
        GET_FLEET_HEALTH, {"window": {"start_sim_ticks": 0, "end_sim_ticks": 500 * TICK_HZ}}
    )
    after = registry.bind(
        GET_FLEET_HEALTH, {"window": {"start_sim_ticks": 0, "end_sim_ticks": 500 * TICK_HZ + 1}}
    )
    states = []
    for bound in (before, after):
        devices = registry.invoke(bound, tier=AutonomyTier.L1).value.devices
        states.append({row.device_id: row.lifecycle_state for row in devices}[READER])

    assert states == ["enrolled", "failed"]


def test_the_ledger_holds_the_fleets_figures(registry):
    trace = ExecutionTrace()
    bound = registry.bind(GET_FLEET_HEALTH, {"window": WINDOW})
    trace.record_tool(registry.invoke(bound, tier=AutonomyTier.L1))

    numerals = {n.path: n for n in trace.numerals()}
    assert numerals["devices[0].health_score"].value == Decimal("60.0")
    assert numerals["devices[0].active_modes[0].rpn"].value == Decimal(800)
    assert (numerals["detection[1].max_s"].value, numerals["detection[1].max_s"].unit) == (
        Decimal("20.0"),
        "s",
    )
    assert {MOTOR, READER, SPARE} <= {name for _, name in trace.identifiers()}


def test_an_mcp_client_lists_the_tool_and_reads_the_same_result(registry):
    server = McpServer(registry)
    assert GET_FLEET_HEALTH in server.tool_names()

    (reply,) = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": GET_FLEET_HEALTH,
                "arguments": {"window": WINDOW, "min_severity": 8},
                "_meta": META,
            },
        }
    )

    result = reply["result"]
    assert result["isError"] is False
    # A device registry names its devices, so the result holds text someone wrote.
    assert result["_meta"]["twinflow/tainted"] is True
    held = result["structuredContent"]
    assert [row["device_id"] for row in held["devices"]] == [MOTOR, READER]
    assert held["devices"][0]["active_modes"][0]["rpn"] == 800
    assert held["not_reported"] == ["time_to_detect"]
    expected = call(registry, min_severity=8).model_dump(mode="json")
    assert {k: v for k, v in held.items() if k != "result_ids"} == {
        k: v for k, v in expected.items() if k != "result_ids"
    }
