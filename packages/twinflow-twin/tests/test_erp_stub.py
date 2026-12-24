"""The ERP stub of docs/design/production-quality.md 5.16.

The classifier is checked three ways: against each row of the design's matrix,
against arbitrary counts for totality, and against receipts simulated with one
known fault each, where the class is decided by the fault.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.twin import PalletArrival
from twinflow.twin.erp_stub import (
    VARIANCE_CLASSES,
    VARIANCE_CONSEQUENCES,
    Asn,
    AsnCarton,
    AsnItem,
    AsnPallet,
    BookLedger,
    ChannelReliability,
    ErpStubError,
    ObservedCount,
    ReceiptFault,
    asn_for_arrivals,
    classify_receipt_line,
    reconcile_asn,
    simulate_receipt,
)

SHIP = datetime(2026, 3, 2, 6, 0, tzinfo=UTC)
ETA = datetime(2026, 3, 3, 6, 0, tzinfo=UTC)
WINDOW_S = 4 * 3600.0
BOTH = ChannelReliability(rfid=0.9, cv=0.95)
PORTAL_ONLY = ChannelReliability(rfid=0.9)


def item(item_id: str = "sku-0001", lot: str = "lot-a", qty: int = 20, rev: str = "b") -> AsnItem:
    return AsnItem(item_id=item_id, item_revision=rev, lot=lot, qty=qty)


def notice(*pallets: AsnPallet) -> Asn:
    return Asn(
        asn_id="asn-0001",
        po_ref="po-7781",
        supplier_id="supplier-b",
        ship_datetime=SHIP,
        eta=ETA,
        carrier_scac="ABCD",
        hierarchy=pallets
        or (
            AsnPallet(
                sscc="plt-0042",
                cartons=(
                    AsnCarton(sscc_or_gtin="ctn-1", items=(item(),)),
                    AsnCarton(sscc_or_gtin="ctn-2", items=(item(),)),
                ),
            ),
            AsnPallet(
                sscc="plt-0043",
                cartons=(AsnCarton(sscc_or_gtin="ctn-3", items=(item("sku-0002", qty=12),)),),
            ),
        ),
    )


def reconcile(asn: Asn, observed, *, reliability=BOTH, after_s: float = 60.0, receipt="rcpt-1"):
    return reconcile_asn(
        asn,
        observed,
        receipt_id=receipt,
        now=ETA + timedelta(seconds=after_s),
        partial_arrival_window_s=WINDOW_S,
        reliability=reliability,
    )


def test_lines_sum_the_cartons_of_one_pallet():
    lines = notice().lines()

    assert [(line.sscc, line.item_id, line.expected_qty) for line in lines] == [
        ("plt-0042", "sku-0001", 40),
        ("plt-0043", "sku-0002", 12),
    ]


def test_the_published_payload_keeps_the_hierarchy_and_drops_unset_fields():
    payload = notice().expected_receipt()

    assert set(payload) == {
        "asn_id",
        "po_ref",
        "supplier_id",
        "ship_datetime",
        "eta",
        "carrier_scac",
        "hierarchy",
    }
    first = payload["hierarchy"][0]["cartons"][0]["items"][0]
    assert first == {
        "item_id": "sku-0001",
        "item_revision": "b",
        "lot": "lot-a",
        "qty": 20,
        "uom": "each",
    }


@pytest.mark.parametrize(
    "change",
    [
        {"eta": SHIP - timedelta(hours=1)},
        {"eta": datetime(2026, 3, 3, 6, 0)},
        {
            "hierarchy": (
                AsnPallet(sscc="plt-1", cartons=(AsnCarton(sscc_or_gtin="c1", items=(item(),)),)),
                AsnPallet(sscc="plt-1", cartons=(AsnCarton(sscc_or_gtin="c2", items=(item(),)),)),
            )
        },
        {
            "hierarchy": (
                AsnPallet(sscc="plt-1", cartons=(AsnCarton(sscc_or_gtin="c1", items=(item(),)),)),
                AsnPallet(sscc="plt-2", cartons=(AsnCarton(sscc_or_gtin="c1", items=(item(),)),)),
            )
        },
    ],
)
def test_a_notice_that_contradicts_itself_is_refused(change):
    fields = notice().model_dump()
    fields.update(change)

    with pytest.raises(ValidationError):
        Asn.model_validate(fields)


@pytest.mark.parametrize(
    ("rfid", "cv", "expected_class"),
    [
        (40, 40, "match"),
        (38, 40, "read_failure"),
        (38, 38, "genuine_short"),
        (40, 38, "cv_count_failure"),
        (40, 42, "cv_count_failure"),
        (42, 42, "overship"),
        (42, 40, "cross_read"),
        (0, 0, "not_arrived_yet"),
        (38, 37, "channels_disagree"),
        (38, 42, "channels_disagree"),
        (42, 38, "channels_disagree"),
        (42, 43, "channels_disagree"),
    ],
)
def test_each_row_of_the_matrix_gets_its_class(rfid, cv, expected_class):
    variance, confidence = classify_receipt_line(40, rfid, cv, reliability=BOTH)

    assert variance == expected_class
    assert 0.0 < confidence < 1.0


def test_a_line_the_notice_lacks_is_an_unexpected_receipt():
    assert classify_receipt_line(None, 6, 6, reliability=BOTH)[0] == "unexpected_receipt"
    assert classify_receipt_line(None, 6, 0, reliability=BOTH)[0] == "unexpected_receipt"
    assert classify_receipt_line(None, 0, 6, reliability=BOTH)[0] == "unexpected_receipt"
    assert classify_receipt_line(None, 6, None, reliability=PORTAL_ONLY)[0] == "unexpected_receipt"


def test_nothing_seen_becomes_missing_once_the_window_closes():
    assert (
        classify_receipt_line(40, 0, 0, reliability=BOTH, window_open=True)[0] == "not_arrived_yet"
    )
    assert classify_receipt_line(40, 0, 0, reliability=BOTH, window_open=False)[0] == "missing"


def test_inputs_that_are_not_a_line_are_refused():
    with pytest.raises(ErpStubError, match="not a line"):
        classify_receipt_line(None, 0, 0, reliability=BOTH)
    with pytest.raises(ErpStubError, match="at least 1"):
        classify_receipt_line(0, 0, 0, reliability=BOTH)
    with pytest.raises(ErpStubError, match="reliability"):
        classify_receipt_line(40, 40, 40, reliability=PORTAL_ONLY)


@pytest.mark.parametrize(
    ("rfid_reliability", "rfid", "expected_class", "confidence"),
    [
        (0.9, 40, "match", 0.9),
        (0.9, 38, "genuine_short", 0.9),
        (0.4, 38, "read_failure", 0.6),
        (0.5, 38, "read_failure", 0.5),
        (0.9, 42, "overship", 0.9),
        (0.4, 42, "cross_read", 0.6),
        (0.9, 0, "not_arrived_yet", 0.9),
    ],
)
def test_with_no_vision_count_the_portal_reliability_decides(
    rfid_reliability, rfid, expected_class, confidence
):
    variance, got = classify_receipt_line(
        40, rfid, None, reliability=ChannelReliability(rfid=rfid_reliability)
    )

    assert variance == expected_class
    assert got == pytest.approx(confidence)


def test_confidence_matches_the_weights_worked_by_hand():
    """Portal 0.9 and vision 0.95, then the same line behind a degraded portal at 0.6."""
    healthy = ChannelReliability(rfid=0.9, cv=0.95)
    degraded = ChannelReliability(rfid=0.6, cv=0.95)

    # read_failure: vision right, portal wrong, against the mirror image.
    assert classify_receipt_line(40, 38, 40, reliability=healthy)[1] == pytest.approx(0.095 / 0.140)
    assert classify_receipt_line(40, 38, 40, reliability=degraded)[1] == pytest.approx(0.38 / 0.41)
    # genuine_short: both right, against both wrong in the same way.
    assert classify_receipt_line(40, 38, 38, reliability=healthy)[1] == pytest.approx(0.855 / 0.860)
    assert classify_receipt_line(40, 38, 38, reliability=degraded)[1] == pytest.approx(0.57 / 0.59)
    # channels_disagree: both wrong, given that at least one is.
    assert classify_receipt_line(40, 38, 37, reliability=healthy)[1] == pytest.approx(0.005 / 0.145)


def test_a_degraded_portal_moves_confidence_toward_the_read_failure():
    healthy = ChannelReliability(rfid=0.9, cv=0.95)
    degraded = ChannelReliability(rfid=0.6, cv=0.95)

    assert (
        classify_receipt_line(40, 38, 40, reliability=degraded)[1]
        > classify_receipt_line(40, 38, 40, reliability=healthy)[1]
    )
    assert (
        classify_receipt_line(40, 38, 38, reliability=degraded)[1]
        < classify_receipt_line(40, 38, 38, reliability=healthy)[1]
    )


@given(
    expected=st.one_of(st.none(), st.integers(1, 60)),
    rfid=st.integers(0, 80),
    cv=st.one_of(st.none(), st.integers(0, 80)),
    rho=st.floats(0.01, 0.99),
    acc=st.floats(0.01, 0.99),
    window_open=st.booleans(),
)
def test_reconciliation_total(expected, rfid, cv, rho, acc, window_open):
    """Every line gets exactly one of the ten classes, whatever the three counts."""
    if expected is None and rfid == 0 and not cv:
        return
    reliability = ChannelReliability(rfid=rho, cv=None if cv is None else acc)

    variance, confidence = classify_receipt_line(
        expected, rfid, cv, reliability=reliability, window_open=window_open
    )

    assert variance in VARIANCE_CLASSES
    assert 0.0 < confidence < 1.0
    assert classify_receipt_line(
        expected, rfid, cv, reliability=reliability, window_open=window_open
    ) == (
        variance,
        confidence,
    )
    if expected is None:
        assert variance == "unexpected_receipt"
    else:
        assert variance != "unexpected_receipt"
        assert (variance == "match") == (rfid == expected and cv in (None, expected))
        assert (variance in ("not_arrived_yet", "missing")) == (rfid == 0 and not cv)


def test_the_ten_classes_each_name_a_consequence():
    assert len(VARIANCE_CLASSES) == 10
    assert set(VARIANCE_CONSEQUENCES) == set(VARIANCE_CLASSES)
    assert all(VARIANCE_CONSEQUENCES[name] for name in VARIANCE_CLASSES)


def test_a_read_failure_charges_no_supplier_and_a_genuine_short_does():
    """Scenario E2E-BIZ-005: 40 declared, the portal reads 38, the camera counts 40."""
    asn = notice()
    portal_missed = simulate_receipt(
        asn,
        [
            ReceiptFault(
                kind="portal_miss",
                sscc="plt-0042",
                item_id="sku-0001",
                item_revision="b",
                lot="lot-a",
                qty=2,
            )
        ],
    )
    short_shipped = simulate_receipt(
        asn,
        [
            ReceiptFault(
                kind="supplier_short",
                sscc="plt-0042",
                item_id="sku-0001",
                item_revision="b",
                lot="lot-a",
                qty=2,
            )
        ],
    )

    first = reconcile(asn, portal_missed).lines[0]
    second = reconcile(asn, short_shipped, receipt="rcpt-2").lines[0]

    assert (first.expected_qty, first.rfid_qty, first.cv_qty) == (40, 38, 40)
    assert first.variance_class == "read_failure"
    assert first.cause_class == "portal"
    assert not first.raises_supplier_ncr
    assert "read_zone_finding" in first.consequences
    assert first.accepted_qty == 40

    assert (second.rfid_qty, second.cv_qty) == (38, 38)
    assert second.variance_class == "genuine_short"
    assert second.cause_class == "supplier"
    assert second.raises_supplier_ncr
    assert second.accepted_qty == 38
    assert second.sscc == "plt-0042"


SINGLE_FAULT_CLASS = {
    "supplier_short": "genuine_short",
    "supplier_over": "overship",
    "portal_miss": "read_failure",
    "portal_cross_read": "cross_read",
    "cv_miscount": "cv_count_failure",
    "not_arrived": "not_arrived_yet",
    "unlisted_item": "unexpected_receipt",
}


@given(
    kind=st.sampled_from(sorted(SINGLE_FAULT_CLASS)),
    qty=st.integers(1, 11),
    sign=st.sampled_from([-1, 1]),
    pallet=st.sampled_from(["plt-0042", "plt-0043"]),
)
def test_one_known_fault_is_always_given_its_own_class(kind, qty, sign, pallet):
    """The fault is injected, so the true cause is known, and each of these is decided by it.

    A short of the whole line is left out, because nothing seen of a line reads
    as not arrived whatever the cause.
    """
    asn = notice()
    line = next(line for line in asn.lines() if line.sscc == pallet)
    if kind == "unlisted_item":
        fault = ReceiptFault(
            kind=kind, sscc=pallet, item_id="sku-0999", item_revision="b", lot="lot-a", qty=qty
        )
        key = fault.key
    else:
        fault = ReceiptFault(
            kind=kind,
            sscc=pallet,
            item_id=line.item_id,
            item_revision=line.item_revision,
            lot=line.lot,
            qty=qty * sign if kind == "cv_miscount" else qty,
        )
        key = line.key

    result = reconcile(asn, simulate_receipt(asn, [fault]))

    by_key = {entry.key: entry for entry in result.lines}
    assert by_key[key].variance_class == SINGLE_FAULT_CLASS[kind]
    others = [entry for entry in result.lines if entry.key != key]
    assert all(entry.variance_class == "match" for entry in others)


def test_two_faults_on_one_line_land_in_the_residual_class():
    asn = notice()
    same = {"sscc": "plt-0042", "item_id": "sku-0001", "item_revision": "b", "lot": "lot-a"}
    observed = simulate_receipt(
        asn,
        [
            ReceiptFault(kind="supplier_short", qty=2, **same),
            ReceiptFault(kind="portal_miss", qty=1, **same),
        ],
    )

    line = reconcile(asn, observed).lines[0]

    assert (line.rfid_qty, line.cv_qty) == (37, 38)
    assert line.variance_class == "channels_disagree"
    assert (line.rfid_delta, line.cv_delta) == (-3, -2)
    assert line.accepted_qty == 0
    assert not line.raises_supplier_ncr


def test_a_receipt_with_no_fault_matches_on_every_line():
    asn = notice()

    result = reconcile(asn, simulate_receipt(asn))

    assert result.overall_variance_class == "match"
    assert result.count_by_class()["match"] == 2
    assert sum(result.count_by_class().values()) == 2


def test_the_overall_class_is_the_most_severe_line():
    asn = notice()
    observed = simulate_receipt(
        asn,
        [
            ReceiptFault(
                kind="portal_miss",
                sscc="plt-0042",
                item_id="sku-0001",
                item_revision="b",
                lot="lot-a",
                qty=2,
            ),
            ReceiptFault(
                kind="supplier_short",
                sscc="plt-0043",
                item_id="sku-0002",
                item_revision="b",
                lot="lot-a",
                qty=1,
            ),
        ],
    )

    assert reconcile(asn, observed).overall_variance_class == "genuine_short"


def test_the_wrong_lot_and_the_wrong_revision_are_flagged_beside_the_quantity_class():
    asn = notice()
    observed = [
        ObservedCount(
            sscc="plt-0042",
            item_id="sku-0001",
            item_revision="b",
            lot="lot-a",
            rfid_qty=38,
            cv_qty=38,
        ),
        ObservedCount(
            sscc="plt-0042",
            item_id="sku-0001",
            item_revision="b",
            lot="lot-z",
            rfid_qty=2,
            cv_qty=2,
        ),
        ObservedCount(
            sscc="plt-0043",
            item_id="sku-0002",
            item_revision="a",
            lot="lot-a",
            rfid_qty=12,
            cv_qty=12,
        ),
    ]

    lines = {line.key: line for line in reconcile(asn, observed).lines}

    other_lot = lines[("plt-0042", "sku-0001", "b", "lot-z")]
    assert other_lot.variance_class == "unexpected_receipt"
    assert (other_lot.wrong_lot, other_lot.wrong_revision) == (True, False)
    old_revision = lines[("plt-0043", "sku-0002", "a", "lot-a")]
    assert (old_revision.wrong_lot, old_revision.wrong_revision) == (False, True)
    assert lines[("plt-0042", "sku-0001", "b", "lot-a")].variance_class == "genuine_short"
    assert lines[("plt-0043", "sku-0002", "b", "lot-a")].variance_class == "not_arrived_yet"


def test_vision_is_present_for_the_whole_receipt_or_absent_from_it():
    asn = notice()

    with pytest.raises(ErpStubError, match="vision"):
        reconcile(asn, simulate_receipt(asn, vision=False))
    with pytest.raises(ErpStubError, match="vision"):
        reconcile(asn, simulate_receipt(asn), reliability=PORTAL_ONLY)

    result = reconcile(asn, simulate_receipt(asn, vision=False), reliability=PORTAL_ONLY)
    assert [line.cv_qty for line in result.lines] == [None, None]
    assert result.overall_variance_class == "match"


def test_a_line_counted_twice_is_refused():
    asn = notice()
    twice = [*simulate_receipt(asn), simulate_receipt(asn)[0]]

    with pytest.raises(ErpStubError, match="twice"):
        reconcile(asn, twice)


def test_a_fault_that_takes_more_than_is_there_is_refused():
    asn = notice()
    fault = ReceiptFault(
        kind="supplier_short",
        sscc="plt-0043",
        item_id="sku-0002",
        item_revision="b",
        lot="lot-a",
        qty=13,
    )

    with pytest.raises(ErpStubError, match="more than is there"):
        simulate_receipt(asn, [fault])


def test_the_book_takes_what_was_accepted_and_posts_a_late_pallet_once():
    asn = notice()
    ledger = BookLedger()
    late = simulate_receipt(asn, [ReceiptFault(kind="not_arrived", sscc="plt-0043")])

    first = ledger.post(reconcile(asn, late), location="dock-a")
    again = ledger.post(reconcile(asn, late, receipt="rcpt-2"), location="dock-a")
    second = ledger.post(reconcile(asn, simulate_receipt(asn), receipt="rcpt-3"), location="dock-a")

    assert [(a.item_id, a.delta_qty, a.reason) for a in first] == [
        ("sku-0001", 40, "receipt:match")
    ]
    assert again == ()
    assert [(a.item_id, a.delta_qty, a.source_event_id) for a in second] == [
        ("sku-0002", 12, "rcpt-3")
    ]
    assert ledger.balances() == {
        ("sku-0001", "lot-a", "dock-a"): 40,
        ("sku-0002", "lot-a", "dock-a"): 12,
    }
    assert ledger.on_hand("sku-0009", "lot-a", "dock-a") == 0


def test_a_pallet_still_out_after_the_window_is_missing():
    asn = notice()
    late = simulate_receipt(asn, [ReceiptFault(kind="not_arrived", sscc="plt-0043")])

    inside = reconcile(asn, late, after_s=WINDOW_S)
    outside = reconcile(asn, late, after_s=WINDOW_S + 1.0)

    assert inside.lines[1].variance_class == "not_arrived_yet"
    assert outside.lines[1].variance_class == "missing"
    assert outside.overall_variance_class == "missing"


def test_a_held_line_adds_nothing_to_the_book():
    asn = notice()
    ledger = BookLedger()
    extra = ReceiptFault(
        kind="unlisted_item",
        sscc="plt-0042",
        item_id="sku-0999",
        item_revision="b",
        lot="lot-a",
        qty=5,
    )

    ledger.post(reconcile(asn, simulate_receipt(asn, [extra])), location="dock-a")

    assert ledger.on_hand("sku-0999", "lot-a", "dock-a") == 0
    assert ledger.on_hand("sku-0001", "lot-a", "dock-a") == 40


def test_the_notice_for_an_arrival_trace_lists_each_pallet_of_the_line():
    arrivals = (
        PalletArrival(pallet_id="plt-0001", sku_id="sku-0001", qty_units=48, release_tick=0),
        PalletArrival(pallet_id="plt-0002", sku_id="sku-0002", qty_units=36, release_tick=90_000),
    )

    asn = asn_for_arrivals(
        arrivals,
        asn_id="asn-0002",
        po_ref="po-7782",
        supplier_id="supplier-b",
        ship_datetime=SHIP,
        eta=ETA,
        carrier_scac="ABCD",
        lot="lot-4471",
    )

    assert [(line.sscc, line.item_id, line.lot, line.expected_qty) for line in asn.lines()] == [
        ("plt-0001", "sku-0001", "lot-4471", 48),
        ("plt-0002", "sku-0002", "lot-4471", 36),
    ]
