"""`get_bottleneck`, held to its contract in ai-layer section 5.2 (requirement 7).

The tool reads the twin's three detectors through a port, so every test here
drives a fake producer that hands over the shape the real one does. The claims
under test are the tool's own: the order it imposes, the count it makes, and
the readings it refuses. It scores no station.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from twinflow.agent import (
    BOTTLENECK_PARTS_AWAITED,
    DETECTOR_SCORES,
    GET_BOTTLENECK,
    GET_BOTTLENECK_SPEC,
    AutonomyTier,
    BottleneckQuery,
    BottleneckReading,
    BottleneckResult,
    BottleneckSource,
    ExecutionTrace,
    SideEffect,
    TimeWindow,
    ToolError,
    build_default_registry,
    get_bottleneck,
)

METRICS = "profiles/starter_dc.metrics.yaml"
WINDOW = {"start_sim_ticks": 0, "end_sim_ticks": 3_600_000_000}
SENTENCE = "putaway-01 has the longest mean active period, 164.1 s; the detectors disagree"


def load(station: str, utilization: str, active: str, caused: str) -> dict[str, Any]:
    return {
        "station": station,
        "utilization": utilization,
        "mean_active_period_s": active,
        "caused_idle_s": caused,
    }


def leaders(active: str, blocking: str, utilization: str) -> list[dict[str, str]]:
    return [
        {"detector": "active_period", "station": active},
        {"detector": "blocking_starving", "station": blocking},
        {"detector": "utilization", "station": utilization},
    ]


def reading(**overrides: Any) -> dict[str, Any]:
    """Two stations the detectors split on: putaway by two, the dock by one."""
    payload: dict[str, Any] = {
        "stations": [
            load("dock-01", "0.61", "48.4", "310.0"),
            load("putaway-01", "0.88", "164.1", "0.0"),
        ],
        "leaders": leaders("putaway-01", "dock-01", "putaway-01"),
        "bottleneck": "putaway-01",
        "rationale": SENTENCE,
    }
    payload.update(overrides)
    return payload


QUERY = BottleneckQuery.model_validate({"window": WINDOW})


class FakeDetectors:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.windows: list[TimeWindow] = []

    def bottleneck(self, window: TimeWindow) -> Any:
        self.windows.append(window)
        return self.payload


def ask(payload: dict[str, Any]) -> BottleneckResult:
    return get_bottleneck(
        BottleneckQuery.model_validate({"window": WINDOW}), source=FakeDetectors(payload)
    )


def test_the_bottleneck_is_the_first_station_and_the_detectors_that_name_it_are_counted():
    out = ask(reading())

    assert out.bottleneck == "putaway-01"
    assert [row.station for row in out.stations] == ["putaway-01", "dock-01"]
    assert out.stations[0].mean_active_period_s == Decimal("164.1")
    assert (out.detectors, out.detectors_naming_bottleneck, out.detectors_agree) == (3, 2, False)
    assert [leader.detector for leader in out.leaders] == list(DETECTOR_SCORES)
    assert out.headline_detector == "active_period"
    assert out.rationale == SENTENCE


def test_the_window_asked_about_reaches_the_source_and_the_result():
    source = FakeDetectors(reading())
    out = get_bottleneck(BottleneckQuery.model_validate({"window": WINDOW}), source=source)

    assert [w.model_dump() for w in source.windows] == [WINDOW]
    assert out.window.model_dump() == WINDOW


def test_detectors_that_all_name_one_station_agree():
    stations = [
        load("dock-01", "0.61", "48.4", "0.0"),
        load("putaway-01", "0.88", "164.1", "310.0"),
    ]
    out = ask(reading(stations=stations, leaders=leaders("putaway-01", "putaway-01", "putaway-01")))

    assert (out.detectors_naming_bottleneck, out.detectors_agree) == (3, True)


def test_the_parts_no_detector_produces_are_named_and_not_left_out():
    """Section 5.2 lists a queue length and a sensitivity coefficient. Neither
    has a producer, and a field that was only missing would read as a result
    that never had one."""
    out = ask(reading())

    assert out.not_reported == BOTTLENECK_PARTS_AWAITED == ("queue_length", "sensitivity")
    assert not {"queue_length", "sensitivity"} & set(BottleneckResult.model_fields)


def test_a_tie_on_the_headline_score_goes_to_the_first_name():
    tied = [load("putaway-01", "0.88", "50", "0.0"), load("dock-01", "0.61", "50", "310.0")]
    out = ask(
        reading(
            stations=tied, leaders=leaders("dock-01", "dock-01", "putaway-01"), bottleneck="dock-01"
        )
    )
    assert [row.station for row in out.stations] == ["dock-01", "putaway-01"]

    with pytest.raises(ToolError, match="tie on mean_active_period_s"):
        ask(reading(stations=tied, leaders=leaders("putaway-01", "dock-01", "putaway-01")))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"leaders": leaders("putaway-01", "dock-01", "putaway-01")[:2]}, "one leader for each of"),
        (
            {"leaders": [*leaders("putaway-01", "dock-01", "putaway-01")[:2]] * 2},
            "one leader for each of",
        ),
        (
            {"leaders": leaders("putaway-01", "dock-09", "putaway-01")},
            "names 'dock-09', which is not among the stations",
        ),
        (
            {"leaders": leaders("putaway-01", "dock-01", "dock-01")},
            "utilization detector names 'dock-01' with utilization 0.61, and another station "
            "scored 0.88",
        ),
        (
            {"bottleneck": "dock-01"},
            "names 'dock-01' as the bottleneck, and its active_period detector names 'putaway-01'",
        ),
        (
            {"stations": [load("dock-01", "0.61", "48.4", "310.0")] * 2},
            "listed a station twice",
        ),
    ],
)
def test_a_reading_that_contradicts_itself_is_refused(overrides, message):
    """An answer built on such a reading states whichever half the composer
    happened to read, so the tool refuses it whole."""
    with pytest.raises(ToolError, match=message):
        ask(reading(**overrides))


@pytest.mark.parametrize(
    "stations",
    [
        [load("dock-01", "1.2", "48.4", "310.0")],
        [load("dock-01", "0.61", "-1", "310.0")],
        [],
        [{"station": "dock-01", "utilization": "0.61"}],
    ],
)
def test_a_reading_outside_its_shape_is_refused(stations):
    with pytest.raises(ValidationError):
        ask(reading(stations=stations))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"detectors_agree": True}, "detectors_agree is true when every detector names"),
        ({"detectors_naming_bottleneck": 3}, "2 of 3 detectors name 'putaway-01'"),
        ({"bottleneck": "dock-01"}, "the bottleneck is the first station"),
        ({"not_reported": ["sensitivity", "sensitivity"]}, "names a part twice"),
    ],
)
def test_a_result_that_contradicts_itself_cannot_be_built(change, message):
    held = ask(reading()).model_dump(mode="json")
    with pytest.raises(ValidationError, match=message):
        BottleneckResult.model_validate({**held, **change})

    with pytest.raises(ValidationError, match="highest first"):
        BottleneckResult.model_validate({**held, "stations": held["stations"][::-1]})


@pytest.mark.parametrize("bad", [{}, {"window": WINDOW, "scope": "line"}, {"window": None}])
def test_the_args_refuse_a_malformed_call(bad):
    with pytest.raises(ValidationError):
        BottleneckQuery.model_validate(bad)


def test_the_tool_is_registered_with_its_producer_and_not_without_it(repo_root):
    source = FakeDetectors(reading())
    assert isinstance(source, BottleneckSource)

    bare = build_default_registry(metrics_path=repo_root / METRICS)
    held = build_default_registry(metrics_path=repo_root / METRICS, bottleneck=source)

    assert GET_BOTTLENECK not in bare.names()
    assert GET_BOTTLENECK in held.names()
    assert held.spec(GET_BOTTLENECK) is GET_BOTTLENECK_SPEC
    assert GET_BOTTLENECK_SPEC.tier is AutonomyTier.L1
    assert GET_BOTTLENECK_SPEC.side_effects is SideEffect.NONE


def test_the_trace_holds_each_station_score_in_its_unit(repo_root):
    registry = build_default_registry(
        metrics_path=repo_root / METRICS, bottleneck=FakeDetectors(reading())
    )
    call = registry.bind(GET_BOTTLENECK, {"window": WINDOW})
    trace = ExecutionTrace()
    trace.record_tool(registry.invoke(call, tier=AutonomyTier.L1))

    units = {n.path: n.unit for n in trace.numerals()}
    assert units["stations[0].utilization"] == "ratio"
    assert units["stations[0].mean_active_period_s"] == "s"
    assert units["stations[1].caused_idle_s"] == "s"
    assert units["detectors"] is None and units["detectors_naming_bottleneck"] is None
    assert "putaway-01" in {name for _, name in trace.identifiers()}


def rankings(**overrides: Any) -> dict[str, Any]:
    """The reading above as a producer that ranks would hand it over."""
    held: dict[str, Any] = {
        "active_period": [("putaway-01", 164.1), ("dock-01", 48.4)],
        "blocking_starving": [("dock-01", 310.0), ("putaway-01", 0.0)],
        "utilization": [("putaway-01", 0.88), ("dock-01", 0.61)],
        "bottleneck": "putaway-01",
        "rationale": SENTENCE,
    }
    held.update(overrides)
    return held


def test_a_reading_is_built_from_the_three_rankings_a_producer_publishes():
    """The twin publishes each detector as a ranking, highest first. The
    leader of a detector is the head of its ranking, and a float score arrives
    as the decimal it prints as."""
    built = BottleneckReading.from_rankings(**rankings())

    assert built == BottleneckReading.model_validate(reading())
    assert built.stations[0].utilization == Decimal("0.61")
    assert get_bottleneck(QUERY, source=FakeDetectors(built)).detectors_naming_bottleneck == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"utilization": [("putaway-01", 0.88)]},
        {"utilization": [("putaway-01", 0.88), ("putaway-01", 0.61)]},
        {"blocking_starving": [("dock-01", 310.0), ("dock-02", 0.0)]},
    ],
)
def test_rankings_that_do_not_score_every_station_once_are_refused(overrides):
    with pytest.raises(ValueError, match="every detector scores each of"):
        BottleneckReading.from_rankings(**rankings(**overrides))


def test_rankings_with_no_station_are_refused():
    empty = rankings(active_period=[], blocking_starving=[], utilization=[])
    with pytest.raises(ValueError, match="names no bottleneck"):
        BottleneckReading.from_rankings(**empty)
