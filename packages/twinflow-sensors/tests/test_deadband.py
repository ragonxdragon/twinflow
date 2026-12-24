"""The tier-0 deadband: which samples of a channel a device publishes.

docs/design/iot-fleet.md 5.2 step 5 and 2.6. Each rule of the filter is held
on samples written by hand, the counters are held against INV-SF-1, and the
suppression rate is measured on the shipped `rtd_pt100` channel, sampled the
way a device samples it.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinflow.rng import generator_for
from twinflow.sensors import (
    BufferCounters,
    DeadbandDecision,
    DeadbandError,
    DeadbandFilter,
    DeadbandKind,
    DeadbandPolicy,
    SampleContext,
    bind_channel,
    deadband_for,
    drift_stream,
    load_sensor_catalog,
    noise_stream,
)

CATALOG = Path(__file__).resolve().parents[3] / "catalog" / "sensors"


def absolute(value: float, heartbeat: float | None = None) -> DeadbandPolicy:
    return DeadbandPolicy(DeadbandKind.ABSOLUTE, value, heartbeat)


def reasons(filter_: DeadbandFilter, samples: list[tuple[float, float]]) -> list[str]:
    return [filter_.offer(at_s, value).reason for at_s, value in samples]


# The policy.


def test_a_policy_with_no_arguments_publishes_everything() -> None:
    policy = DeadbandPolicy()

    assert policy.kind is DeadbandKind.NONE
    assert policy.band() == 0.0
    assert policy.max_publish_interval_s is None


def test_an_absolute_band_is_its_value_in_the_unit_of_the_channel() -> None:
    assert absolute(0.5).band() == 0.5
    assert absolute(0.5).band(span=200.0) == 0.5


def test_a_percent_band_is_that_share_of_the_span_of_the_range() -> None:
    policy = DeadbandPolicy(DeadbandKind.PERCENT, 0.5)

    assert policy.band(span=200.0) == pytest.approx(1.0, rel=1e-15)


def test_the_design_default_block_reads_as_a_policy() -> None:
    block = {"kind": "percent", "value": 0.5, "max_publish_interval_s": 60}

    policy = DeadbandPolicy.from_mapping(block)

    assert policy == DeadbandPolicy(DeadbandKind.PERCENT, 0.5, 60)


def test_a_kind_given_as_its_text_is_the_kind_it_names() -> None:
    policy = DeadbandPolicy(cast(Any, "absolute"), 1.0)

    assert policy.kind is DeadbandKind.ABSOLUTE
    assert policy == absolute(1.0)


def test_a_block_of_kind_none_needs_no_value() -> None:
    assert DeadbandPolicy.from_mapping({"kind": "none"}) == DeadbandPolicy()


@pytest.mark.parametrize(
    ("build", "words"),
    [
        (lambda: DeadbandPolicy(cast(Any, "absolut"), 1.0), "did you mean 'absolute'?"),
        (lambda: DeadbandPolicy(DeadbandKind.NONE, 0.5), "kind none has the value 0.5"),
        (lambda: absolute(0.0), "kind absolute has the value 0, which is not above 0"),
        (lambda: absolute(-1.0), "which is not above 0"),
        (lambda: absolute(math.nan), "which is not a number"),
        (lambda: absolute(True), "which is not a number"),
        (
            lambda: DeadbandPolicy(DeadbandKind.PERCENT, 101.0),
            "which is more than the whole range",
        ),
        (lambda: absolute(1.0, 0.0), "a max_publish_interval_s of 0, which is not above 0"),
        (lambda: absolute(1.0, math.inf), "which is not a number"),
        (lambda: DeadbandPolicy.from_mapping({}), "needs a kind: none, absolute, or percent"),
        (
            lambda: DeadbandPolicy.from_mapping({"kind": "percnt", "value": 1}),
            "did you mean 'percent'?",
        ),
        (
            lambda: DeadbandPolicy.from_mapping({"kind": "relative", "value": 1}),
            "the kinds are none, absolute, percent",
        ),
        (
            lambda: DeadbandPolicy.from_mapping({"kind": "absolute", "valu": 1}),
            "did you mean 'value'?",
        ),
        (
            lambda: DeadbandPolicy.from_mapping({"kind": "absolute", "value": "wide"}),
            "which is not a number",
        ),
        (
            lambda: DeadbandPolicy(DeadbandKind.PERCENT, 1.0).band(),
            "a percentage of the range of its channel, and no range was given",
        ),
        (
            lambda: DeadbandPolicy(DeadbandKind.PERCENT, 1.0).band(span=0.0),
            "was given a range 0 wide",
        ),
    ],
)
def test_a_policy_that_cannot_be_applied_is_refused_by_name(build, words: str) -> None:
    with pytest.raises(DeadbandError, match=words.replace("?", r"\?")):
        build()


# The filter.


def test_with_no_deadband_every_sample_is_published() -> None:
    filter_ = DeadbandFilter(DeadbandPolicy())

    assert reasons(filter_, [(0.0, 20.0), (60.0, 20.0), (120.0, 20.0)]) == ["no_deadband"] * 3
    assert filter_.counters == BufferCounters(generated=3, published=3)


def test_the_first_sample_is_published() -> None:
    decision = DeadbandFilter(absolute(1.0)).offer(0.0, 20.0)

    assert decision == DeadbandDecision(0.0, 20.0, True, "first", None)


def test_a_value_inside_the_band_is_suppressed_and_one_past_it_is_published() -> None:
    filter_ = DeadbandFilter(absolute(1.0))

    observed = reasons(filter_, [(0.0, 20.0), (60.0, 20.9), (120.0, 19.1), (180.0, 21.1)])

    assert observed == ["first", "inside_band", "inside_band", "change"]


def test_a_move_of_exactly_the_band_is_suppressed() -> None:
    filter_ = DeadbandFilter(absolute(0.5))

    assert reasons(filter_, [(0.0, 20.0), (60.0, 20.5), (120.0, 19.5)]) == [
        "first",
        "inside_band",
        "inside_band",
    ]


def test_the_comparison_is_with_the_last_value_published_and_not_the_last_sampled() -> None:
    """A creep of 0.4 a sample under a band of 1.0 still leaves the device."""
    filter_ = DeadbandFilter(absolute(1.0))
    samples = [(60.0 * index, 20.0 + 0.4 * index) for index in range(8)]

    decisions = [filter_.offer(at_s, value) for at_s, value in samples]

    assert [decision.reason for decision in decisions] == [
        "first",
        "inside_band",
        "inside_band",
        "change",
        "inside_band",
        "inside_band",
        "change",
        "inside_band",
    ]
    assert decisions[3].reference == 20.0
    assert decisions[6].reference == pytest.approx(21.2)


def test_a_suppressed_sample_does_not_move_the_reference() -> None:
    filter_ = DeadbandFilter(absolute(1.0))
    filter_.offer(0.0, 20.0)
    filter_.offer(60.0, 20.9)

    decision = filter_.offer(120.0, 21.05)

    assert decision.published
    assert decision.reference == 20.0


def test_the_heartbeat_publishes_a_sample_inside_the_band() -> None:
    filter_ = DeadbandFilter(absolute(1.0, heartbeat=180.0))
    samples = [(60.0 * index, 20.0) for index in range(8)]

    observed = reasons(filter_, samples)

    assert observed == [
        "first",
        "inside_band",
        "inside_band",
        "interval",
        "inside_band",
        "inside_band",
        "interval",
        "inside_band",
    ]


def test_the_heartbeat_counts_from_the_last_publish_of_either_kind() -> None:
    filter_ = DeadbandFilter(absolute(1.0, heartbeat=180.0))

    observed = reasons(
        filter_, [(0.0, 20.0), (120.0, 25.0), (180.0, 25.0), (240.0, 25.0), (300.0, 25.0)]
    )

    assert observed == ["first", "change", "inside_band", "inside_band", "interval"]


def test_a_change_is_named_a_change_when_the_heartbeat_is_due_as_well() -> None:
    filter_ = DeadbandFilter(absolute(1.0, heartbeat=60.0))

    assert reasons(filter_, [(0.0, 20.0), (60.0, 30.0)]) == ["first", "change"]


def test_a_value_that_becomes_not_a_number_is_published_once_and_then_held() -> None:
    filter_ = DeadbandFilter(absolute(1.0))

    observed = reasons(
        filter_, [(0.0, 20.0), (60.0, math.nan), (120.0, math.nan), (180.0, 20.0), (240.0, 20.2)]
    )

    assert observed == ["first", "change", "inside_band", "change", "inside_band"]


def test_a_decision_carries_the_value_of_a_suppressed_sample() -> None:
    """The caller writes it to the ground-truth stream, published or not."""
    filter_ = DeadbandFilter(absolute(1.0))
    filter_.offer(0.0, 20.0)

    decision = filter_.offer(60.0, 20.3)

    assert decision == DeadbandDecision(60.0, 20.3, False, "inside_band", 20.0)


def test_a_sample_the_device_did_not_report_is_not_offered() -> None:
    filter_ = DeadbandFilter(absolute(1.0))

    with pytest.raises(DeadbandError, match="is not generated and is not offered"):
        filter_.offer(0.0, cast(Any, None))

    assert filter_.counters.generated == 0


def test_samples_go_in_time_order() -> None:
    filter_ = DeadbandFilter(absolute(1.0))
    filter_.offer(60.0, 20.0)

    with pytest.raises(DeadbandError, match="at 0 s after one at 60 s"):
        filter_.offer(0.0, 20.0)


def test_two_samples_at_one_instant_are_both_taken() -> None:
    filter_ = DeadbandFilter(absolute(1.0))

    assert reasons(filter_, [(60.0, 20.0), (60.0, 22.0)]) == ["first", "change"]


# The counters.


def test_every_sample_offered_is_counted_once() -> None:
    filter_ = DeadbandFilter(absolute(1.0, heartbeat=180.0))
    for index in range(8):
        filter_.offer(60.0 * index, 20.0)

    counters = filter_.counters

    assert counters == BufferCounters(generated=8, published=3, deadbanded=5)
    assert counters.balanced
    assert counters.suppression_rate == pytest.approx(5 / 8)


def test_counters_that_lose_a_record_do_not_balance() -> None:
    assert not BufferCounters(generated=8, published=3, deadbanded=4).balanced
    assert BufferCounters(generated=8, published=3, dropped=1, buffered=2, deadbanded=2).balanced


def test_the_suppression_rate_of_no_records_is_not_a_number() -> None:
    assert BufferCounters().suppression_rate is None


def test_the_channels_of_one_device_share_its_counters() -> None:
    counters = BufferCounters()
    first = DeadbandFilter(absolute(1.0), counters=counters)
    second = DeadbandFilter(DeadbandPolicy(), counters=counters)
    for index in range(3):
        first.offer(60.0 * index, 20.0)
        second.offer(60.0 * index, 5.0)

    assert counters == BufferCounters(generated=6, published=4, deadbanded=2)
    assert first.counters is second.counters


@given(
    values=st.lists(st.floats(min_value=-50.0, max_value=50.0), min_size=1, max_size=60),
    band=st.floats(min_value=0.01, max_value=20.0),
    heartbeat=st.one_of(st.none(), st.floats(min_value=1.0, max_value=600.0)),
)
def test_the_counters_balance_for_any_series(
    values: list[float], band: float, heartbeat: float | None
) -> None:
    """INV-SF-1 with no buffer: generated is published plus deadbanded."""
    filter_ = DeadbandFilter(absolute(band, heartbeat))

    decisions = [filter_.offer(30.0 * index, value) for index, value in enumerate(values)]

    counters = filter_.counters
    assert counters.balanced
    assert counters.generated == len(values)
    assert counters.published == sum(decision.published for decision in decisions)
    assert counters.dropped == 0
    assert counters.buffered == 0


@given(
    values=st.lists(st.floats(min_value=-50.0, max_value=50.0), min_size=2, max_size=60),
    band=st.floats(min_value=0.01, max_value=20.0),
)
def test_a_subscriber_is_never_further_than_the_band_from_the_value(
    values: list[float], band: float
) -> None:
    """What the deadband promises: the last value published is within the band of every sample."""
    filter_ = DeadbandFilter(absolute(band))
    held: float | None = None

    for index, value in enumerate(values):
        decision = filter_.offer(30.0 * index, value)
        if decision.published:
            held = value
        assert held is not None
        assert abs(value - held) <= band


@given(
    values=st.lists(st.floats(min_value=-50.0, max_value=50.0), min_size=2, max_size=60),
    heartbeat=st.floats(min_value=30.0, max_value=600.0),
)
def test_a_channel_is_never_silent_for_longer_than_its_heartbeat(
    values: list[float], heartbeat: float
) -> None:
    filter_ = DeadbandFilter(absolute(1000.0, heartbeat))
    last: float | None = None

    for index, value in enumerate(values):
        at_s = 30.0 * index
        decision = filter_.offer(at_s, value)
        if decision.published:
            last = at_s
        assert last is not None
        assert at_s - last < heartbeat


# The catalog.


@pytest.mark.parametrize(
    ("type_id", "channel_id"),
    [("rtd_pt100", "temperature"), ("vibration_velocity_iso", "velocity_rms")],
)
def test_a_percent_deadband_on_a_channel_with_no_range_is_refused_by_name(
    type_id: str, channel_id: str
) -> None:
    """Both shipped channels declare no range, so the design default is refused on both."""
    entry = load_sensor_catalog(CATALOG).entry(type_id)

    with pytest.raises(DeadbandError, match=rf"{type_id}\.{channel_id} declares no range"):
        deadband_for(entry, channel_id, DeadbandPolicy(DeadbandKind.PERCENT, 0.5))


def test_an_absolute_deadband_binds_to_a_shipped_channel() -> None:
    entry = load_sensor_catalog(CATALOG).entry("rtd_pt100")
    counters = BufferCounters()

    filter_ = deadband_for(entry, "temperature", absolute(0.7), counters=counters)

    assert filter_.band == 0.7
    assert filter_.policy == absolute(0.7)
    assert filter_.counters is counters


def _rtd_series(days: int, seed: int) -> list[tuple[float, float]]:
    """The reported values of one healthy `rtd_pt100` in still air at 18 C, hourly."""
    entry = load_sensor_catalog(CATALOG).entry("rtd_pt100")
    channel = bind_channel(entry, "temperature")
    interval = 3600.0
    samples = channel.series(
        [SampleContext(at_s=index * interval, environment=18.0) for index in range(days * 24)],
        generator_for(noise_stream(channel.channel, "dev-1"), base_seed=seed),
        generator_for(drift_stream(channel.channel, "dev-1"), base_seed=seed),
    )
    return [(sample.at_s, sample.clean_value) for sample in samples]


#: The band in multiples of the channel's noise, 0.35 C, with the publishes and
#: the suppression rate measured on 2,160 hourly samples and a six-hour heartbeat.
MEASURED = {
    1.0: (1057, 0.5106),
    2.0: (543, 0.7486),
    3.0: (402, 0.8139),
}


@pytest.mark.parametrize("multiple", sorted(MEASURED))
def test_the_suppression_rate_on_the_shipped_rtd_is_the_measured_one(multiple: float) -> None:
    entry = load_sensor_catalog(CATALOG).entry("rtd_pt100")
    policy = absolute(multiple * 0.35, heartbeat=6 * 3600.0)
    filter_ = deadband_for(entry, "temperature", policy)

    for at_s, value in _rtd_series(days=90, seed=3):
        filter_.offer(at_s, value)

    published, rate = MEASURED[multiple]
    counters = filter_.counters
    assert counters.generated == 2160
    assert counters.balanced
    assert counters.published == published
    assert counters.suppression_rate == pytest.approx(rate, abs=1e-4)


def test_the_design_default_heartbeat_is_shorter_than_the_cadence_of_the_shipped_rtd() -> None:
    """At 60 s a channel sampled hourly is due at every sample, so nothing is suppressed."""
    entry = load_sensor_catalog(CATALOG).entry("rtd_pt100")
    filter_ = deadband_for(entry, "temperature", absolute(1.05, heartbeat=60.0))

    for at_s, value in _rtd_series(days=30, seed=3):
        filter_.offer(at_s, value)

    assert filter_.counters.deadbanded == 0
    assert filter_.counters.suppression_rate == 0.0
