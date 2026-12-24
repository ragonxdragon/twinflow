"""A data message of a session goes through the wire codec.

A metric in an NDATA or a DDATA leaves its datatype out (the conformance row
`tck-id-payloads-metric-datatype-not-req`), and the value field a number goes
in depends on the datatype. The codec is given the datatype each alias was
born with, writes the value in the field of that datatype, and leaves field 4
off the wire. A reader is given the same table, because the bytes of a signed
value do not say that it is signed.
"""

from __future__ import annotations

import dataclasses

import pytest

from twinflow.kernel import SimClock
from twinflow.sensors import (
    REBIRTH_METRIC,
    DataType,
    EdgeNodeSession,
    HostAppSession,
    Metric,
    MetricSpec,
    Payload,
    WireError,
    decode_metric,
    decode_payload,
    encode_metric,
    encode_payload,
)

GROUP = "twinflow:dc-01:conveyance"
NODE = "line-01"
DEVICE = "drive-01"
#: 2026-01-01T00:00:00Z.
EPOCH_MS = 1_767_225_600_000

NODE_METRICS = (MetricSpec(name="uptime_s", datatype=DataType.UInt64, unit="s"),)
DEVICE_METRICS = (
    MetricSpec(name="speed", datatype=DataType.Double, unit="m/s"),
    MetricSpec(name="offset", datatype=DataType.Int32, unit="1"),
    MetricSpec(name="total", datatype=DataType.Int64, unit="1"),
    MetricSpec(name="pulses", datatype=DataType.UInt32, unit="1"),
    MetricSpec(name="running", datatype=DataType.Boolean, unit="1"),
    MetricSpec(name="recipe", datatype=DataType.String, unit="1"),
)
CHANGED = {
    "speed": 1.25,
    "offset": -5,
    "total": -(2**40),
    "pulses": 4_000_000_000,
    "running": True,
    "recipe": "line-01",
}


def _session() -> EdgeNodeSession:
    session = EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=NODE,
        clock=SimClock(tick_hz=1_000),
        node_metrics=NODE_METRICS,
        devices={DEVICE: DEVICE_METRICS},
        epoch_ms=EPOCH_MS,
    )
    session.connect()
    session.node_birth()
    session.device_birth(DEVICE)
    return session


# ------------------------------------------------------------- the session's table


def test_a_session_names_the_datatype_each_alias_was_born_with():
    session = _session()

    table = session.datatypes()

    aliases = session.alias_table()
    assert set(table) == set(aliases.values())
    assert table[aliases[(DEVICE, "offset")]] is DataType.Int32
    assert table[aliases[(DEVICE, "speed")]] is DataType.Double
    assert table[aliases[(None, "uptime_s")]] is DataType.UInt64
    assert table[aliases[(None, "bdSeq")]] is DataType.Int64


# ---------------------------------------------------------------------- encoding


def test_a_device_data_message_of_a_session_round_trips():
    session = _session()
    message = session.device_data(DEVICE, CHANGED)
    table = session.datatypes()

    restored = decode_payload(encode_payload(message.payload, datatypes=table), datatypes=table)

    assert restored == message.payload


def test_a_node_data_message_of_a_session_round_trips():
    session = _session()
    message = session.node_data({"uptime_s": 2**63 + 1})
    table = session.datatypes()

    restored = decode_payload(encode_payload(message.payload, datatypes=table), datatypes=table)

    assert restored == message.payload


def test_a_data_message_with_no_table_is_refused_by_name():
    session = _session()
    message = session.device_data(DEVICE, CHANGED)

    with pytest.raises(WireError, match="carries no datatype and none is given"):
        encode_payload(message.payload)


def test_an_alias_the_table_does_not_hold_is_refused():
    with pytest.raises(WireError, match="metric 9 carries no datatype"):
        encode_payload(
            Payload(timestamp=1, metrics=(Metric(value=1, alias=9),), seq=0),
            datatypes={3: DataType.Int32},
        )


def test_the_datatype_given_stays_off_the_wire():
    """Alias 1 at field 2, then the value 7 at field 10, and no field 4."""
    assert encode_metric(Metric(value=7, alias=1), datatype=DataType.Int32) == b"\x10\x01\x50\x07"


def test_the_datatype_given_picks_the_value_field():
    as_int = encode_metric(Metric(value=7, alias=1), datatype=DataType.UInt32)
    as_long = encode_metric(Metric(value=7, alias=1), datatype=DataType.UInt64)

    assert as_int == b"\x10\x01\x50\x07"
    assert as_long == b"\x10\x01\x58\x07"


def test_a_birth_metric_still_writes_its_own_datatype():
    plain = encode_metric(Metric(value=7, alias=1, datatype=DataType.Int32))
    given = encode_metric(
        Metric(value=7, alias=1, datatype=DataType.Int32), datatype=DataType.Int32
    )

    assert plain == given == b"\x10\x01\x20\x03\x50\x07"


def test_a_datatype_given_that_differs_from_the_one_carried_is_refused():
    with pytest.raises(WireError, match="carries datatype Int32 and the datatype given"):
        encode_metric(Metric(value=7, alias=1, datatype=DataType.Int32), datatype=DataType.Int64)


def test_a_birth_encoded_with_the_table_of_its_session_is_unchanged():
    session = EdgeNodeSession(
        group_id=GROUP,
        edge_node_id=NODE,
        clock=SimClock(tick_hz=1_000),
        node_metrics=NODE_METRICS,
        devices={DEVICE: DEVICE_METRICS},
        epoch_ms=EPOCH_MS,
    )
    session.connect()
    birth = session.node_birth()

    assert encode_payload(birth.payload, datatypes=session.datatypes()) == encode_payload(
        birth.payload
    )


def test_a_null_data_metric_is_written_with_the_flag_and_no_value():
    encoded = encode_metric(Metric(value=None, alias=1), datatype=DataType.Double)

    assert encoded == b"\x10\x01\x38\x01"
    restored = decode_metric(encoded, datatype=DataType.Double)
    assert restored.value is None
    assert restored.datatype is None


# ---------------------------------------------------------------------- decoding


def test_a_metric_with_no_field_four_decodes_with_no_datatype():
    restored = decode_metric(b"\x10\x01\x69" + b"\x00" * 8)

    assert restored.datatype is None
    assert restored.value == 0.0


def test_a_negative_value_in_a_data_metric_is_read_with_the_datatype_given():
    encoded = encode_metric(Metric(value=-5, alias=1), datatype=DataType.Int32)

    assert decode_metric(encoded, datatype=DataType.Int32).value == -5


def test_a_whole_number_with_no_datatype_is_refused_and_not_guessed():
    """The field stores minus five as 4,294,967,291, and nothing in the bytes
    says which of the two the producer wrote."""
    encoded = encode_metric(Metric(value=-5, alias=1), datatype=DataType.Int32)

    with pytest.raises(WireError, match="metric 1 holds a whole number with no datatype"):
        decode_metric(encoded)
    with pytest.raises(WireError, match="metric 1 holds a whole number with no datatype"):
        decode_payload(
            encode_payload(
                Payload(timestamp=1, metrics=(Metric(value=-5, alias=1),), seq=0),
                datatypes={1: DataType.Int32},
            ),
            datatypes={2: DataType.Int32},
        )


@pytest.mark.parametrize(
    ("datatype", "value"),
    [
        (DataType.Double, 1.25),
        (DataType.Float, 0.5),
        (DataType.Boolean, True),
        (DataType.String, "line-01"),
    ],
)
def test_a_value_whose_field_says_what_it_is_decodes_with_no_datatype(datatype, value):
    encoded = encode_metric(Metric(value=value, alias=1), datatype=datatype)

    assert decode_metric(encoded).value == value


def test_the_datatype_on_the_wire_is_the_one_a_reader_uses():
    """A birth carries its datatype, and a table that says otherwise does not
    change how the birth is read."""
    encoded = encode_metric(Metric(value=-5, alias=1, datatype=DataType.Int32))

    restored = decode_metric(encoded, datatype=DataType.UInt32)

    assert restored.value == -5
    assert restored.datatype is DataType.Int32


# ------------------------------------------------------------------ to a host


def test_the_bytes_of_a_data_message_reach_a_host_through_its_own_table():
    session = _session()
    clock = SimClock(tick_hz=1_000)
    host = HostAppSession(host_id="scada-01", clock=clock, epoch_ms=EPOCH_MS)
    host.connect()
    host.subscribe()
    host.birth()
    # The births are replayed to the host: `_session` has published them.
    for birth in session.rebirth():
        wire = encode_payload(birth.payload)
        assert host.receive(dataclasses.replace(birth, payload=decode_payload(wire))) == ()
    # The rebirth metric is born with a name and no alias, so the births give
    # the host every alias of the session but that one.
    born = session.datatypes()
    del born[session.alias_table()[(None, REBIRTH_METRIC)]]
    assert host.datatypes(GROUP, NODE) == born

    message = session.device_data(DEVICE, CHANGED)
    wire = encode_payload(message.payload, datatypes=session.datatypes())
    heard = decode_payload(wire, datatypes=host.datatypes(GROUP, NODE))
    assert host.receive(dataclasses.replace(message, payload=heard)) == ()

    (device,) = host.node(GROUP, NODE).devices
    assert {metric.name: metric.value for metric in device.metrics} == CHANGED


def test_a_host_names_no_datatypes_for_a_node_it_has_not_heard():
    host = HostAppSession(host_id="scada-01", clock=SimClock(tick_hz=1_000), epoch_ms=EPOCH_MS)

    with pytest.raises(KeyError, match="heard nothing"):
        host.datatypes(GROUP, NODE)
