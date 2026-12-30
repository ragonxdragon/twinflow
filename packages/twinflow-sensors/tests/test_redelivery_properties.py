"""Hypothesis properties of the redelivery fault and of the reader on its far side.

Each holds for any run of sends and reconnects, at any fraction. A reader
whose window covers what is in flight hands on the records as they were
sent, and a retained topic holds after a reconnect what it held before it.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from twinflow.sensors import (
    REDELIVER_FAULT_ID,
    REDELIVER_MODE_ID,
    FaultInstance,
    MirrorDelivery,
    MirrorReader,
    MirrorRecord,
    RedeliveryPath,
)

pytestmark = pytest.mark.property

#: True sends a record, False loses the connection.
runs = st.lists(st.booleans() | st.just(True), max_size=120)
fractions = st.floats(min_value=0.0, max_value=1.0, exclude_min=True)


def _path(fraction: float, max_inflight: int) -> RedeliveryPath:
    fault = FaultInstance(
        f"{REDELIVER_FAULT_ID}.0001",
        REDELIVER_MODE_ID,
        0.0,
        params=(("redeliver_fraction", fraction),),
    )
    return RedeliveryPath([fault], max_inflight=max_inflight)


def _record(index: int, points: int) -> MirrorRecord:
    return MirrorRecord(f"point/{index % points}", {"value": index, "seq": index % 256})


def _drive(
    path: RedeliveryPath, run: list[bool], points: int
) -> tuple[list[MirrorRecord], list[MirrorDelivery]]:
    sent, arrived = [], []
    for at_s, sends in enumerate(run):
        if sends:
            record = _record(len(sent), points)
            sent.append(record)
            arrived.append(path.send(at_s, record))
            continue
        before = {copy.record.topic: copy.record for copy in arrived}
        arrived.extend(path.reconnect(at_s))
        assert {copy.record.topic: copy.record for copy in arrived} == before
    return sent, arrived


@settings(max_examples=300, deadline=None)
@given(
    run=runs,
    fraction=fractions,
    max_inflight=st.integers(min_value=1, max_value=20),
    spare=st.integers(min_value=0, max_value=5),
    points=st.integers(min_value=1, max_value=4),
)
def test_a_reader_that_covers_the_inflight_window_hands_on_what_was_sent(
    run: list[bool], fraction: float, max_inflight: int, spare: int, points: int
) -> None:
    path = _path(fraction, max_inflight)
    sent, arrived = _drive(path, run, points)
    reader = MirrorReader(window=max_inflight + spare)
    taken = [
        copy.record
        for copy in arrived
        if reader.take(copy.record.topic, copy.record.wire, dup=copy.dup)
    ]
    assert taken == sent
    assert reader.counts.repeats == path.redelivered == len(path.ground_truth())
    assert len(arrived) == path.delivered == path.sent + path.redelivered


@settings(max_examples=300, deadline=None)
@given(run=runs, fraction=fractions, max_inflight=st.integers(min_value=1, max_value=20))
def test_no_two_messages_in_flight_share_a_packet_identifier(
    run: list[bool], fraction: float, max_inflight: int
) -> None:
    path = _path(fraction, max_inflight)
    _, arrived = _drive(path, run, 3)
    first = {copy.position: copy.packet_id for copy in arrived if not copy.dup}
    assert len(set(first.values())) == len(first)
    # A copy sent again keeps the identifier of the first, and is the one flagged.
    assert all(copy.packet_id == first[copy.position] for copy in arrived)
