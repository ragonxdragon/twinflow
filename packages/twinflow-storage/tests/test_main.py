"""The historian process: what it records off the bus, and what it writes.

`main` is not called with a real broker here. The recorder is driven over the
kernel's in-memory `Network`, which is the point of the port: the subscription
the process opens can be played without a socket.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from twinflow.kernel import Frame, InMemoryBus, SimClock
from twinflow.storage import Historian, read_run
from twinflow.storage.__main__ import (
    EVENT_TYPE,
    IDENTITY,
    SPARKPLUG_FILTER,
    ConfigurationError,
    Recorder,
    listen,
    parse_broker,
    snapshot_for,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PROFILE = REPO_ROOT / "profiles" / "micro_fulfillment.yaml"
BIRTH = "spBv1.0/dc-01:receiving:inbound-line-01/NBIRTH/temp-01"


@pytest.fixture
def recorder() -> Recorder:
    clock = SimClock()
    snapshot = snapshot_for(PROFILE, run_id="garage-test")
    return Recorder(Historian(clock=clock, snapshot=snapshot), clock)


def played(recorder: Recorder, *frames: Frame) -> None:
    bus = InMemoryBus()
    listen(recorder, bus.client(), IDENTITY)
    device = bus.client()
    device.connect("temp-01")
    for frame in frames:
        device.publish(frame)


def test_the_snapshot_is_a_function_of_the_profile():
    """Two historians on one profile record runs whose snapshots agree."""
    a = snapshot_for(PROFILE, run_id="r")
    b = snapshot_for(PROFILE, run_id="r")
    assert a.snapshot_hash() == b.snapshot_hash()
    assert a.mode == "production"
    assert a.profile == "micro_fulfillment.yaml"


def test_every_sparkplug_frame_becomes_one_event_in_order(recorder: Recorder):
    played(
        recorder, Frame(topic=BIRTH, payload=b"\x08\x01"), Frame(topic=BIRTH, payload=b"\x08\x02")
    )

    events = recorder.historian.events()
    assert [event.twinflowseq for event in events] == ["0", "1"]
    assert {event.type for event in events} == {EVENT_TYPE}
    assert events[0].subject == BIRTH


def test_the_payload_is_recorded_as_the_bytes_that_crossed_the_wire(recorder: Recorder):
    payload = bytes(range(16))
    played(recorder, Frame(topic=BIRTH, payload=payload))

    (event,) = recorder.historian.events()
    assert base64.b64decode(event.data["payload_b64"]) == payload


def test_a_frame_outside_the_sparkplug_namespace_is_not_recorded(recorder: Recorder):
    played(recorder, Frame(topic="twinflow/dc-01/receiving/x/y/z", payload=b"1"))
    assert recorder.historian.events() == ()
    assert SPARKPLUG_FILTER == "spBv1.0/#"


def test_a_closed_run_reads_back_with_the_hash_it_was_written_with(
    recorder: Recorder, tmp_path: Path
):
    """The `api` service reads this directory. What it loads has to be the run
    the historian recorded, byte for byte."""
    played(recorder, Frame(topic=BIRTH, payload=b"\x08\x01"))

    directory = recorder.close(tmp_path, started=None, finished=None)
    loaded = read_run(directory)

    assert loaded.hash() == recorder.historian.hash()
    assert len(loaded) == 1


def test_a_frame_after_close_is_dropped_rather_than_appended_to_a_sealed_log(
    recorder: Recorder, tmp_path: Path
):
    recorder.close(tmp_path, started=None, finished=None)
    recorder.record(Frame(topic=BIRTH, payload=b"late"))
    assert len(recorder.historian) == 0


@pytest.mark.parametrize("url", ["mqtt://broker:8884", "mqtts://broker", "mqtts://:8884"])
def test_a_broker_address_that_is_not_mqtts_with_a_port_is_refused(url: str):
    with pytest.raises(ConfigurationError):
        parse_broker(url)


def test_an_mqtts_address_parses_to_host_and_port():
    assert parse_broker("mqtts://broker:8884") == ("broker", 8884)
