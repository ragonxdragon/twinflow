"""The latency of a path, and the fault that inflates it.

docs/design/variability-and-faults.md B.3 gives the publish-to-historian
latency as a lognormal with a median of 15 ms and a `sigma_log` of 0.7. C.4
gives the fault class F-NET-LATENCY the parameters `median_multiplier`,
`sigma_log_delta`, and `duty_cycle`, and says of its signature that the mean
may move less than the 99th percentile.

A `LatencyPath` gives every message of an edge node a latency from that
lognormal and keeps the order of the messages. A fault instance multiplies
the median and adds to the `sigma_log` of the messages it acts on, with the
draw each message has with no fault.
"""

from __future__ import annotations

import math
import re
import statistics
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.kernel import SimClock, SimInstant
from twinflow.rng import generator_for
from twinflow.sensors import (
    INGEST_LATENCY_MEDIAN_S,
    INGEST_LATENCY_SIGMA_LOG,
    LATENCY_FAULT_ID,
    LATENCY_MODE_ID,
    CatalogDevice,
    CatalogEdgeNode,
    DeliveredMessage,
    FaultInstance,
    HostAppSession,
    LatencyPath,
    Message,
    MessageType,
    Payload,
    SampleContext,
    SparkplugIds,
    TransportFaultError,
    fault_stream,
    label_leaks,
    latency_stream,
    load_sensor_catalog,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FAULT_DESIGN = REPO_ROOT / "docs" / "design" / "variability-and-faults.md"
IOT_DESIGN = REPO_ROOT / "docs" / "design" / "iot-fleet.md"
SEED = 11
GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000
INSTANCE = "F-NET-LATENCY.0001"
PATH_STREAM = "telemetry.ingest.line-01.latency"
FAULT_STREAM = "fault.F-NET-LATENCY.0001.progression"


class Streams:
    """The generator of a named stream of one seed, with the names asked for."""

    def __init__(self, seed: int = SEED) -> None:
        self._seed = seed
        self.asked: list[str] = []

    def __call__(self, stream: str) -> Any:
        self.asked.append(stream)
        return generator_for(stream, base_seed=self._seed)


class Scripted:
    """Generators that return the draws they are given, by stream."""

    def __init__(self, normal: list[float], uniform: list[float] | None = None) -> None:
        self._normal = list(normal)
        self._uniform = list(uniform or [])
        self.taken: list[str] = []

    def __call__(self, stream: str) -> Any:
        return self

    def normal(self, loc: float, scale: float) -> float:
        assert (loc, scale) == (0.0, 1.0)
        self.taken.append("normal")
        return self._normal.pop(0)

    def random(self) -> float:
        self.taken.append("random")
        return self._uniform.pop(0)


def inflate(
    onset_s: float = 0.0,
    clear_s: float | None = None,
    *,
    instance_id: str = INSTANCE,
    **params: Any,
) -> FaultInstance:
    given_params = {"median_multiplier": 4.0, "sigma_log_delta": 0.3, **params}
    return FaultInstance(
        instance_id, LATENCY_MODE_ID, onset_s, clear_s, tuple(sorted(given_params.items()))
    )


def message(seq: int) -> Message:
    topic = f"spBv1.0/{GROUP}/DDATA/{NODE}/m01-vib"
    return Message(topic, MessageType.DDATA, Payload(EPOCH_MS + seq, (), seq % 256), 0, False)


def run(path: LatencyPath, count: int, gap_s: float = 1.0) -> list[DeliveredMessage]:
    return [path.send(index * gap_s, message(index)) for index in range(count)]


def latencies(deliveries: list[DeliveredMessage]) -> list[float]:
    return [delivery.arrived_s - delivery.sent_s for delivery in deliveries]


def _row(path: Path, start: str) -> list[str]:
    (row,) = [
        line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(start)
    ]
    return [cell.strip() for cell in row.strip().strip("|").split("|")]


# ---------------------------------------------------------- the design rows


def test_the_defaults_are_the_publish_to_historian_row_of_the_design():
    row = _row(FAULT_DESIGN, "| Publish-to-historian latency ")
    ((median_ms, sigma_log),) = re.findall(r"^median (\d+) ms, sigma_log ([\d.]+)$", row[2])

    assert row[1] == "`lognormal`"
    assert float(median_ms) / 1_000.0 == INGEST_LATENCY_MEDIAN_S
    assert float(sigma_log) == INGEST_LATENCY_SIGMA_LOG


def test_the_fault_takes_the_parameters_the_fault_table_gives():
    row = _row(FAULT_DESIGN, f"| {LATENCY_FAULT_ID} ")

    assert re.findall(r"`([a-z_]+)`", row[4]) == [
        "median_multiplier",
        "sigma_log_delta",
        "duty_cycle",
    ]
    path = LatencyPath(NODE, Streams(), faults=[inflate(duty_cycle=0.5)])
    (record,) = path.ground_truth()
    assert {"median_multiplier", "sigma_log_delta", "duty_cycle"} <= set(record)


def test_the_mode_is_the_one_the_fault_mapping_table_gives_the_class():
    row = _row(IOT_DESIGN, "| transport degradation ")

    assert f"`{LATENCY_MODE_ID}`" in row[1]
    assert LATENCY_FAULT_ID in row[2]


# --------------------------------------------------------------- the latency


def test_the_latency_of_a_message_is_the_lognormal_of_its_draw():
    path = LatencyPath(NODE, Scripted([0.0, 1.0, -2.0]))

    first, second, third = run(path, 3)

    assert first.arrived_s - first.sent_s == pytest.approx(0.015)
    assert second.arrived_s - second.sent_s == pytest.approx(0.015 * math.exp(0.7))
    assert third.arrived_s - third.sent_s == pytest.approx(0.015 * math.exp(-1.4))


def test_a_delivery_is_the_message_that_was_sent_in_the_place_it_was_sent():
    path = LatencyPath(NODE, Streams())
    sent = [message(index) for index in range(50)]

    deliveries = [path.send(float(index), item) for index, item in enumerate(sent)]

    assert [delivery.position for delivery in deliveries] == list(range(50))
    assert [delivery.arrival for delivery in deliveries] == list(range(50))
    assert [delivery.sent_s for delivery in deliveries] == [float(index) for index in range(50)]
    assert all(delivery.message is item for delivery, item in zip(deliveries, sent, strict=True))
    assert not any(delivery.late for delivery in deliveries)
    assert all(delivery.instance_id is None for delivery in deliveries)
    assert (path.sent, path.inflated) == (50, 0)


def test_the_median_and_the_spread_of_a_long_run_are_the_ones_given():
    path = LatencyPath(NODE, Streams())

    logs = [math.log(latency) for latency in latencies(run(path, 20_000))]

    assert math.exp(statistics.median(logs)) == pytest.approx(0.015, rel=0.03)
    assert statistics.stdev(logs) == pytest.approx(0.7, rel=0.03)


def test_a_path_takes_its_own_median_and_spread():
    path = LatencyPath(NODE, Scripted([1.0]), median_s=0.042, sigma_log=0.55)

    (delivery,) = run(path, 1)

    assert delivery.arrived_s - delivery.sent_s == pytest.approx(0.042 * math.exp(0.55))


def test_a_spread_of_zero_gives_every_message_the_median():
    path = LatencyPath(NODE, Streams(), sigma_log=0.0)

    assert latencies(run(path, 20)) == pytest.approx([0.015] * 20)


# ------------------------------------------------------------------ the order


def test_a_message_never_arrives_before_one_sent_earlier():
    """Three messages sent at one instant. The first is slow, and the two
    behind it arrive when it does."""
    path = LatencyPath(NODE, Scripted([3.0, -1.0, 0.0]))

    slow, quick, usual = (path.send(0.0, message(index)) for index in range(3))

    assert slow.arrived_s == pytest.approx(0.015 * math.exp(2.1))
    assert quick.arrived_s == usual.arrived_s == slow.arrived_s


@settings(max_examples=50)
@given(
    gaps=st.lists(st.floats(min_value=0.0, max_value=0.05), min_size=1, max_size=60),
    seed=st.integers(min_value=0, max_value=1_000),
)
def test_arrivals_keep_the_order_of_the_sends_and_none_is_before_its_send(gaps, seed):
    path = LatencyPath(NODE, Streams(seed), faults=[inflate(duty_cycle=0.5)])
    at_s = 0.0
    deliveries = []
    for index, gap in enumerate(gaps):
        at_s += gap
        deliveries.append(path.send(at_s, message(index)))

    arrivals = [delivery.arrived_s for delivery in deliveries]
    assert arrivals == sorted(arrivals)
    assert all(delivery.arrived_s > delivery.sent_s for delivery in deliveries)


# ------------------------------------------------------------------ the fault


def test_an_instance_multiplies_the_median_and_adds_to_the_spread_of_the_same_draw():
    path = LatencyPath(NODE, Scripted([1.0]), faults=[inflate()])

    (delivery,) = run(path, 1)

    assert delivery.arrived_s - delivery.sent_s == pytest.approx(0.015 * 4.0 * math.exp(1.0))
    assert delivery.instance_id == INSTANCE
    assert path.inflated == 1


def test_a_run_with_a_fault_and_a_run_without_are_paired_message_by_message():
    healthy = latencies(run(LatencyPath(NODE, Streams()), 400))
    faulted_run = run(LatencyPath(NODE, Streams(), faults=[inflate(100.0, 300.0)]), 400)
    faulted = latencies(faulted_run)

    for index, (before, after) in enumerate(zip(healthy, faulted, strict=True)):
        if 100 <= index < 300:
            draw = math.log(before / 0.015) / 0.7
            assert after == pytest.approx(0.015 * 4.0 * math.exp(1.0 * draw))
        else:
            assert after == before
    acted = [delivery.position for delivery in faulted_run if delivery.instance_id]
    assert acted == list(range(100, 300))


def test_the_mean_moves_less_than_the_99th_percentile():
    """The signature C.4 gives the class. With no change to the median, a
    heavier tail moves the 99th percentile by more than it moves the mean."""
    healthy = sorted(latencies(run(LatencyPath(NODE, Streams()), 20_000)))
    fault = inflate(median_multiplier=1.0, sigma_log_delta=0.3)
    faulted = sorted(latencies(run(LatencyPath(NODE, Streams(), faults=[fault]), 20_000)))

    mean_ratio = statistics.fmean(faulted) / statistics.fmean(healthy)
    p99_ratio = faulted[19_800] / healthy[19_800]
    median_ratio = faulted[10_000] / healthy[10_000]

    z99 = statistics.NormalDist().inv_cdf(0.99)
    assert median_ratio == pytest.approx(1.0, rel=0.02)
    assert mean_ratio == pytest.approx(math.exp((1.0**2 - 0.7**2) / 2), rel=0.05)
    assert p99_ratio == pytest.approx(math.exp(z99 * 0.3), rel=0.02)
    assert 1.0 < mean_ratio < p99_ratio


def test_a_duty_cycle_below_one_acts_on_that_share_of_the_sends_of_the_window():
    path = LatencyPath(NODE, Streams(), faults=[inflate(duty_cycle=0.25)])

    deliveries = run(path, 20_000)

    assert path.inflated == sum(1 for delivery in deliveries if delivery.instance_id)
    assert path.inflated / 20_000 == pytest.approx(0.25, abs=0.01)


def test_a_duty_cycle_decides_each_send_by_one_draw_below_the_share():
    streams = Scripted([0.0, 0.0, 0.0], [0.24, 0.25, 0.9])
    path = LatencyPath(NODE, streams, faults=[inflate(duty_cycle=0.25)])

    acted = [delivery.instance_id for delivery in run(path, 3)]

    assert acted == [INSTANCE, None, None]
    assert streams.taken == ["normal", "random"] * 3


def test_a_duty_cycle_of_one_takes_no_draw_of_its_own():
    streams = Streams()
    path = LatencyPath(NODE, streams, faults=[inflate()])

    run(path, 10)

    assert streams.asked == [PATH_STREAM]


def test_a_send_outside_the_window_takes_no_draw_from_the_stream_of_the_instance():
    streams = Streams()
    path = LatencyPath(NODE, streams, faults=[inflate(5.0, 8.0, duty_cycle=0.5)])

    run(path, 5)
    assert streams.asked == [PATH_STREAM]
    run_from = [path.send(float(index), message(index)) for index in range(5, 10)]

    assert streams.asked == [PATH_STREAM, FAULT_STREAM]
    assert all(delivery.instance_id is None for delivery in run_from[3:])


def test_a_ramp_grows_the_multiplier_and_the_addition_on_a_straight_line():
    path = LatencyPath(NODE, Scripted([1.0] * 6), faults=[inflate(ramp_h=1.0)])

    deliveries = run(path, 6, gap_s=900.0)

    shares = [0.0, 0.25, 0.5, 0.75, 1.0, 1.0]
    assert latencies(deliveries) == pytest.approx(
        [0.015 * (1.0 + share * 3.0) * math.exp(0.7 + share * 0.3) for share in shares]
    )


def test_a_send_at_the_onset_of_a_ramp_is_not_acted_on():
    path = LatencyPath(NODE, Scripted([1.0] * 3), faults=[inflate(900.0, ramp_h=1.0)])

    before, at_onset, after = run(path, 3, gap_s=900.0)

    assert latencies([before, at_onset]) == pytest.approx([0.015 * math.exp(0.7)] * 2)
    assert (before.instance_id, at_onset.instance_id, after.instance_id) == (None, None, INSTANCE)
    assert path.inflated == 1
    assert path.ground_truth()[0]["positions"] == (2,)


def test_a_ramp_of_zero_hours_is_a_step():
    def arrivals(**params: Any) -> list[float]:
        path = LatencyPath(NODE, Streams(), faults=[inflate(100.0, 300.0, **params)])
        return [delivery.arrived_s for delivery in run(path, 400)]

    assert arrivals(ramp_h=0.0) == arrivals()
    assert arrivals(ramp_h=0) == arrivals()


def test_past_its_ramp_an_instance_delays_a_message_as_a_step_does():
    step = run(LatencyPath(NODE, Streams(), faults=[inflate(100.0)]), 400)
    ramp = run(LatencyPath(NODE, Streams(), faults=[inflate(100.0, ramp_h=100.0 / 3600.0)]), 400)

    assert latencies(ramp[:100]) == latencies(step[:100])
    assert latencies(ramp[201:]) == latencies(step[201:])
    assert latencies(ramp[101:199]) != latencies(step[101:199])


def test_an_instance_that_clears_in_its_ramp_never_reaches_its_parameters():
    path = LatencyPath(NODE, Scripted([0.0] * 4), faults=[inflate(0.0, 1800.0, ramp_h=1.0)])

    deliveries = run(path, 4, gap_s=900.0)

    assert latencies(deliveries) == pytest.approx([0.015, 0.015 * 1.75, 0.015, 0.015])
    assert [delivery.instance_id for delivery in deliveries] == [None, INSTANCE, None, None]


def test_a_ramp_takes_the_draws_a_step_takes():
    def acted(**params: Any) -> tuple[list[str], set[int]]:
        streams = Streams()
        path = LatencyPath(NODE, streams, faults=[inflate(10.0, 40.0, duty_cycle=0.5, **params)])
        run(path, 60)
        return streams.asked, set(path.ground_truth()[0]["positions"])

    step_streams, step_positions = acted()
    ramp_streams, ramp_positions = acted(ramp_h=20.0 / 3600.0)

    assert ramp_streams == step_streams == [PATH_STREAM, FAULT_STREAM]
    assert ramp_positions == step_positions - {10}
    assert len(ramp_positions) > 5


def test_the_duty_draw_of_a_send_at_the_onset_of_a_ramp_is_taken():
    streams = Scripted([0.0, 0.0], [0.1, 0.1])
    path = LatencyPath(NODE, streams, faults=[inflate(duty_cycle=0.5, ramp_h=1.0)])

    acted = [delivery.instance_id for delivery in run(path, 2, gap_s=900.0)]

    assert acted == [None, INSTANCE]
    assert streams.taken == ["normal", "random"] * 2


@settings(max_examples=50)
@given(
    gaps=st.lists(st.floats(min_value=0.0, max_value=0.05), min_size=1, max_size=60),
    seed=st.integers(min_value=0, max_value=1_000),
    ramp_s=st.floats(min_value=0.01, max_value=5.0),
)
def test_a_ramp_of_the_median_delays_a_message_between_no_fault_and_a_step(gaps, seed, ramp_s):
    def arrivals(faults: list[FaultInstance]) -> list[float]:
        path = LatencyPath(NODE, Streams(seed), faults=faults)
        at_s, arrived = 0.0, []
        for index, gap in enumerate(gaps):
            at_s += gap
            arrived.append(path.send(at_s, message(index)).arrived_s)
        return arrived

    clean = arrivals([])
    ramp = arrivals([inflate(sigma_log_delta=0.0, ramp_h=ramp_s / 3600.0)])
    step = arrivals([inflate(sigma_log_delta=0.0)])

    assert all(low <= mid <= high for low, mid, high in zip(clean, ramp, step, strict=True))


def test_the_streams_are_the_ones_the_naming_grammar_gives():
    assert latency_stream(NODE) == PATH_STREAM
    assert LatencyPath(NODE, Streams()).stream == PATH_STREAM
    assert fault_stream(LATENCY_FAULT_ID, INSTANCE) == FAULT_STREAM


def test_two_runs_of_one_seed_have_the_same_arrivals_and_another_seed_does_not():
    def arrivals(seed: int) -> list[float]:
        path = LatencyPath(NODE, Streams(seed), faults=[inflate(duty_cycle=0.5)])
        return [delivery.arrived_s for delivery in run(path, 200)]

    assert arrivals(SEED) == arrivals(SEED)
    assert arrivals(SEED) != arrivals(SEED + 1)


# ------------------------------------------------------------ the answer key


def test_the_answer_key_gives_the_window_the_parameters_and_the_sends_acted_on():
    first = inflate(10.0, 20.0)
    second = inflate(
        30.0, None, instance_id="F-NET-LATENCY.0002", median_multiplier=2.0, duty_cycle=0.5
    )
    path = LatencyPath(NODE, Streams(), faults=[second, first])

    deliveries = run(path, 60)

    early, late = path.ground_truth()
    assert early == {
        "fault_id": "F-NET-LATENCY",
        "mode_id": "uplink_latency_inflation",
        "instance_id": INSTANCE,
        "onset_s": 10.0,
        "clear_s": 20.0,
        "median_multiplier": 4.0,
        "sigma_log_delta": 0.3,
        "duty_cycle": 1.0,
        "ramp_h": 0.0,
        "median_s": pytest.approx(0.06),
        "sigma_log": pytest.approx(1.0),
        "positions": tuple(range(10, 20)),
    }
    assert (late["instance_id"], late["clear_s"]) == ("F-NET-LATENCY.0002", None)
    assert late["positions"] == tuple(
        delivery.position for delivery in deliveries if delivery.instance_id == late["instance_id"]
    )
    assert 0 < len(late["positions"]) < 30
    assert [fault.instance_id for fault in path.faults] == [INSTANCE, "F-NET-LATENCY.0002"]


def test_the_answer_key_of_a_ramp_gives_its_hours_and_the_parameters_at_its_end():
    path = LatencyPath(NODE, Streams(), faults=[inflate(10.0, ramp_h=2.0)])

    (record,) = path.ground_truth()

    assert record["ramp_h"] == 2.0
    assert (record["median_multiplier"], record["sigma_log_delta"]) == (4.0, 0.3)
    assert (record["median_s"], record["sigma_log"]) == (pytest.approx(0.06), pytest.approx(1.0))


def test_no_fault_label_is_in_what_arrives_and_the_answer_key_holds_them():
    labels = (INSTANCE, LATENCY_FAULT_ID, LATENCY_MODE_ID)
    path = LatencyPath(NODE, Streams(), faults=[inflate()])

    arrived = [delivery.message for delivery in run(path, 100)]

    assert label_leaks(arrived, labels=labels) == ()
    assert label_leaks(path.ground_truth(), labels=labels)


# -------------------------------------------------------------- the refusals


def test_a_fault_of_another_mode_is_refused():
    fault = FaultInstance(INSTANCE, "out_of_order_delivery", 0.0)

    with pytest.raises(TransportFaultError, match="a latency path takes"):
        LatencyPath(NODE, Streams(), faults=[fault])


@pytest.mark.parametrize(
    "params",
    [
        (("median_multiplier", 2.0),),
        (("sigma_log_delta", 0.3),),
        (("median_multiplier", 2.0), ("sigma_log_delta", 0.3), ("burst_len_mean", 2.0)),
    ],
)
def test_an_instance_names_its_two_parameters_and_no_unknown_one(params):
    fault = FaultInstance(INSTANCE, LATENCY_MODE_ID, 0.0, None, params)

    with pytest.raises(TransportFaultError, match="takes the parameters median_multiplier"):
        LatencyPath(NODE, Streams(), faults=[fault])


@pytest.mark.parametrize("value", [0.99, 0.0, -2.0])
def test_a_median_multiplier_is_at_least_one(value):
    with pytest.raises(TransportFaultError, match="it is at least 1"):
        LatencyPath(NODE, Streams(), faults=[inflate(median_multiplier=value)])


def test_a_sigma_log_delta_is_at_least_zero():
    with pytest.raises(TransportFaultError, match="it is at least 0"):
        LatencyPath(NODE, Streams(), faults=[inflate(sigma_log_delta=-0.1)])


def test_an_instance_that_changes_no_latency_is_refused():
    with pytest.raises(TransportFaultError, match="changes no latency"):
        LatencyPath(NODE, Streams(), faults=[inflate(median_multiplier=1.0, sigma_log_delta=0.0)])


@pytest.mark.parametrize("value", [0.0, -0.5, 1.01])
def test_a_duty_cycle_is_above_zero_and_at_most_one(value):
    with pytest.raises(TransportFaultError, match="a share above 0 and at most 1"):
        LatencyPath(NODE, Streams(), faults=[inflate(duty_cycle=value)])


@pytest.mark.parametrize("value", [-0.5, -1e-9])
def test_a_ramp_takes_zero_hours_or_more(value):
    with pytest.raises(TransportFaultError, match="a ramp takes 0 hours or more"):
        LatencyPath(NODE, Streams(), faults=[inflate(ramp_h=value)])


@pytest.mark.parametrize("name", ["median_multiplier", "sigma_log_delta", "duty_cycle", "ramp_h"])
@pytest.mark.parametrize("value", [math.nan, math.inf, True, "2"])
def test_a_parameter_that_is_not_a_finite_number_is_refused(name, value):
    with pytest.raises(TransportFaultError, match=f"has a {name} of"):
        LatencyPath(NODE, Streams(), faults=[inflate(**{name: value})])


def test_two_instances_that_act_at_the_same_time_are_refused():
    first = inflate(0.0, 10.0)
    second = inflate(9.0, 20.0, instance_id="F-NET-LATENCY.0002")

    with pytest.raises(TransportFaultError, match="act at the same time"):
        LatencyPath(NODE, Streams(), faults=[first, second])


def test_two_instances_of_one_id_are_refused():
    with pytest.raises(TransportFaultError, match="have the instance id"):
        LatencyPath(NODE, Streams(), faults=[inflate(0.0, 5.0), inflate(5.0, 9.0)])


@pytest.mark.parametrize("median_s", [0.0, -0.015, math.nan, math.inf, True])
def test_a_median_latency_is_above_zero(median_s):
    with pytest.raises(TransportFaultError, match="a median latency is a finite number"):
        LatencyPath(NODE, Streams(), median_s=median_s)


@pytest.mark.parametrize("sigma_log", [-0.1, math.nan, math.inf, True])
def test_a_sigma_log_is_at_least_zero(sigma_log):
    with pytest.raises(TransportFaultError, match="a sigma_log is a finite number"):
        LatencyPath(NODE, Streams(), sigma_log=sigma_log)


@pytest.mark.parametrize("entity_id", ["", "line.01", " line-01", "line-01 "])
def test_an_entity_id_with_a_dot_or_a_space_around_it_is_refused(entity_id):
    with pytest.raises(TransportFaultError, match="an entity id with no dot"):
        LatencyPath(entity_id, Streams())


def test_a_send_that_goes_back_in_time_is_refused_before_any_draw():
    streams = Scripted([0.0])
    path = LatencyPath(NODE, streams)
    path.send(10.0, message(0))

    with pytest.raises(TransportFaultError, match="a path takes its messages in time order"):
        path.send(9.0, message(1))
    with pytest.raises(TransportFaultError, match="a finite instant"):
        path.send(math.nan, message(1))

    assert streams.taken == ["normal"]
    assert path.sent == 1


# ------------------------------------------- an edge node, the path, a host


SHIPPED = REPO_ROOT / "catalog" / "sensors"
HOUR = 3600.0
QUARTER = 900.0


def _day(faults: list[FaultInstance]):
    """A day of six vibration sensors below one node, through a path to a host.

    The host takes each message at the instant it arrives, on the clock the
    node publishes by. Returns the path, the host, and every delivery.
    """
    catalog = load_sensor_catalog(SHIPPED)
    clock = SimClock(tick_hz=1_000)
    streams = Streams()
    devices = [
        CatalogDevice(
            catalog.entry("vibration_velocity_iso"),
            SparkplugIds(group_id=GROUP, edge_node_id=NODE, device_id=f"m{motor:02d}-vib"),
            streams,
        )
        for motor in range(1, 7)
    ]
    node = CatalogEdgeNode(GROUP, NODE, devices, clock=clock, epoch_ms=EPOCH_MS)
    host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS)
    host.connect()
    host.subscribe()
    host.birth()
    path = LatencyPath(NODE, Streams(), faults=faults)
    deliveries: list[DeliveredMessage] = []

    def publish(messages: tuple[Message, ...]) -> None:
        at_s = clock.now() / 1_000
        for delivery in [path.send(at_s, one) for one in messages]:
            clock.advance_to(SimInstant(math.ceil(delivery.arrived_s * 1_000)))
            assert host.receive(delivery.message) == ()
            deliveries.append(delivery)

    node.session.connect()
    publish(node.births())
    # The births arrive a few milliseconds into the day, and the clock does
    # not go back, so the first sample is a quarter of an hour in.
    for step in range(1, 97):
        clock.advance_to(SimInstant(int(step * QUARTER * 1_000)))
        context = SampleContext(at_s=step * QUARTER, state="running", environment=18.0)
        publish(node.sample(context).messages)
    return path, host, deliveries


def test_a_host_hears_a_day_of_a_node_in_order_through_a_slow_uplink():
    fault = inflate(6 * HOUR, 18 * HOUR)

    path, host, deliveries = _day([fault])
    _, healthy_host, healthy = _day([])

    assert host.rebirth_requests == 0
    assert host.node(GROUP, NODE) == healthy_host.node(GROUP, NODE)
    assert [delivery.message for delivery in deliveries] == [
        delivery.message for delivery in healthy
    ]
    (record,) = path.ground_truth()
    acted = set(record["positions"])
    assert acted == {
        delivery.position for delivery in deliveries if 6 * HOUR <= delivery.sent_s < 18 * HOUR
    }
    inside = [d.arrived_s - d.sent_s for d in deliveries if d.position in acted]
    outside = [d.arrived_s - d.sent_s for d in deliveries if d.position not in acted]
    assert statistics.median(inside) > 2 * statistics.median(outside)
    assert all(
        slow.arrived_s >= usual.arrived_s for slow, usual in zip(deliveries, healthy, strict=True)
    )


# ------------------------------------------------- the figures the docs state


def _percentile(values: list[float], share: float) -> float:
    return sorted(values)[int(share * len(values))]


def test_the_figures_of_a_long_run_are_the_ones_the_readme_states():
    healthy = latencies(run(LatencyPath(NODE, Streams()), 20_000))
    tail = inflate(median_multiplier=1.0, sigma_log_delta=0.3)
    heavy = latencies(run(LatencyPath(NODE, Streams(), faults=[tail]), 20_000))

    assert round(1_000 * _percentile(healthy, 0.5), 2) == 14.87
    assert round(1_000 * statistics.fmean(healthy), 2) == 19.04
    assert round(1_000 * _percentile(healthy, 0.99), 1) == 77.4
    assert round(_percentile(heavy, 0.5) / _percentile(healthy, 0.5), 3) == 0.996
    assert round(statistics.fmean(heavy) / statistics.fmean(healthy), 3) == 1.289
    assert round(_percentile(heavy, 0.99) / _percentile(healthy, 0.99), 2) == 2.02
    z99 = statistics.NormalDist().inv_cdf(0.99)
    assert round(math.exp((1.0**2 - 0.7**2) / 2), 3) == 1.290
    assert round(math.exp(z99 * 0.3), 3) == 2.010


def test_the_figures_of_the_day_of_a_node_are_the_ones_the_readme_states():
    path, host, slow = _day([inflate(6 * HOUR, 18 * HOUR)])
    _, _, usual = _day([])

    acted = [index for index, delivery in enumerate(slow) if delivery.instance_id]
    others = [index for index, delivery in enumerate(slow) if not delivery.instance_id]
    assert (len(slow), len(acted), len(others)) == (583, 288, 295)
    assert path.inflated == 288
    assert host.rebirth_requests == 0

    def median_ms(deliveries: list[DeliveredMessage]) -> float:
        picked = [deliveries[index] for index in acted]
        return round(1_000 * statistics.median(latencies(picked)), 1)

    assert (median_ms(usual), median_ms(slow)) == (29.1, 154.4)
    assert all(slow[index].arrived_s == usual[index].arrived_s for index in others)
    held = sum(
        1
        for before, after in zip(usual, usual[1:], strict=False)
        if after.arrived_s == before.arrived_s
    )
    assert held == 359
