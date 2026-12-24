"""The ERP stub: the ship notice it issues, and the three-way check of what arrived.

docs/design/production-quality.md 5.16, component 6b. The stub does three
things, and each is a plain function of its inputs:

1. It issues an advance ship notice as a hierarchy of pallets, cartons, and
   items, so a shortage is reported against the pallet it was expected on.
2. It reconciles each expected line against two observed counts, one from the
   RFID portal and one from the vision channel, and gives the line exactly one
   of ten variance classes.
3. It keeps the book quantity, and posts to it only what a reconciliation
   accepted.

THE TEN CLASSES
---------------
With both channels present, a line with expected quantity E, RFID count r, and
vision count c is classified by the first row that holds:

    r == E and c == E        match
    r == 0 and c == 0        not_arrived_yet, or missing once the window closes
    r <  E and c == E        read_failure
    r <  E and c == r        genuine_short
    r == E and c != E        cv_count_failure
    r >  E and c == r        overship
    r >  E and c == E        cross_read
    anything else            channels_disagree

A line the notice does not list is `unexpected_receipt`. The last row is the
residual, and it is what makes the classifier total.

MODELING ASSUMPTIONS
--------------------
These are choices of this module, and the design states none of them.

- The vision channel is optional for a whole receipt. With no vision count, a
  short line is `read_failure` when the portal is more likely wrong than right
  and `genuine_short` otherwise, and a long line is `cross_read` or `overship`
  by the same rule. A reliability of exactly one half goes to the portal, so
  no supplier is charged on even odds.
- Confidence comes from two numbers a caller supplies: the probability that
  each channel counted a line correctly. The channels are taken to err
  independently, and the competing explanations start at even odds. The
  confidence of a class is the weight of its explanation over the sum of the
  weights of that explanation and its mirror image.
- A line classed `unexpected_receipt` or `channels_disagree` is held for a
  count by hand, and its accepted quantity is zero.
- The cause classes, the consequence names, and the order that picks the
  overall class of a receipt are defined here.
- Both channels count at the grain of pallet, item, revision, and lot.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from twinflow.twin.station import PalletArrival

_IDENTIFIER = r"^[a-z0-9][a-z0-9-]{0,63}$"

EXPECTED_RECEIPT_SUBJECT = "erp.expected_receipt.published"
RECEIPT_RECONCILED_SUBJECT = "erp.receipt.reconciled"
BOOK_ADJUSTED_SUBJECT = "erp.inventory.book_adjusted"

VarianceClass = Literal[
    "match",
    "read_failure",
    "genuine_short",
    "cv_count_failure",
    "overship",
    "cross_read",
    "not_arrived_yet",
    "missing",
    "unexpected_receipt",
    "channels_disagree",
]

#: The ten classes, in the order the design's matrix lists them.
VARIANCE_CLASSES: tuple[VarianceClass, ...] = get_args(VarianceClass)

CauseClass = Literal[
    "none",
    "portal",
    "vision",
    "portal_and_vision",
    "supplier",
    "ship_notice",
    "pending",
    "unknown",
]

_CAUSE: Mapping[VarianceClass, CauseClass] = MappingProxyType(
    {
        "match": "none",
        "read_failure": "portal",
        "genuine_short": "supplier",
        "cv_count_failure": "vision",
        "overship": "supplier",
        "cross_read": "portal",
        "not_arrived_yet": "pending",
        "missing": "unknown",
        "unexpected_receipt": "ship_notice",
        "channels_disagree": "portal_and_vision",
    }
)

#: What each class sets in motion, after the consequence column of 5.16.
VARIANCE_CONSEQUENCES: Mapping[VarianceClass, tuple[str, ...]] = MappingProxyType(
    {
        "match": ("receipt_posted",),
        "read_failure": ("read_zone_finding", "read_rate_chart"),
        "genuine_short": ("supplier_ncr", "scorecard_hit", "match_exception"),
        "cv_count_failure": ("cv_finding",),
        "overship": ("supplier_ncr_minor", "inventory_adjustment"),
        "cross_read": ("cross_read_finding",),
        "not_arrived_yet": ("partial_arrival_timer",),
        "missing": ("missing_escalation",),
        "unexpected_receipt": ("asn_exception", "procurement_notified"),
        "channels_disagree": ("portal_finding", "cv_finding"),
    }
)

#: The class of a whole receipt is the first of these that any line carries.
_SEVERITY: tuple[VarianceClass, ...] = (
    "channels_disagree",
    "missing",
    "genuine_short",
    "unexpected_receipt",
    "overship",
    "read_failure",
    "cross_read",
    "cv_count_failure",
    "not_arrived_yet",
    "match",
)

ReceiptFaultKind = Literal[
    "supplier_short",
    "supplier_over",
    "portal_miss",
    "portal_cross_read",
    "cv_miscount",
    "not_arrived",
    "unlisted_item",
]

LineKey = tuple[str, str, str, str]


class ErpStubError(ValueError):
    """A notice, a count, or a posting the stub cannot accept."""


class AsnItem(BaseModel):
    """One item line inside a carton."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    item_id: str = Field(pattern=_IDENTIFIER)
    item_revision: str = Field(pattern=_IDENTIFIER)
    lot: str = Field(pattern=_IDENTIFIER)
    qty: int = Field(ge=1)
    uom: str = Field(default="each", min_length=1)
    hs_code: str | None = None
    country_of_origin: str | None = None
    carbon_kgco2e: float | None = Field(default=None, ge=0)


class AsnCarton(BaseModel):
    """One carton and the item lines packed in it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sscc_or_gtin: str = Field(pattern=_IDENTIFIER)
    items: tuple[AsnItem, ...] = Field(min_length=1)


class AsnPallet(BaseModel):
    """One pallet, named by its serial shipping container code."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sscc: str = Field(pattern=_IDENTIFIER)
    cartons: tuple[AsnCarton, ...] = Field(min_length=1)


class AsnLine(BaseModel):
    """What one pallet is expected to hold of one item, revision, and lot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sscc: str
    item_id: str
    item_revision: str
    lot: str
    expected_qty: int

    @property
    def key(self) -> LineKey:
        return (self.sscc, self.item_id, self.item_revision, self.lot)


class Asn(BaseModel):
    """An advance ship notice: one shipment as pallets, cartons, and items."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asn_id: str = Field(pattern=_IDENTIFIER)
    po_ref: str = Field(pattern=_IDENTIFIER)
    supplier_id: str = Field(pattern=_IDENTIFIER)
    ship_datetime: datetime
    eta: datetime
    carrier_scac: str = Field(min_length=1)
    hierarchy: tuple[AsnPallet, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _is_coherent(self) -> Asn:
        for name in ("ship_datetime", "eta"):
            if getattr(self, name).tzinfo is None:
                raise ValueError(f"{name} needs a time zone, so two readers agree on the instant")
        if self.eta < self.ship_datetime:
            raise ValueError(f"eta {self.eta} is before ship_datetime {self.ship_datetime}")
        pallets = [pallet.sscc for pallet in self.hierarchy]
        if len(set(pallets)) != len(pallets):
            raise ValueError("a pallet code appears twice in the hierarchy")
        cartons = [carton.sscc_or_gtin for pallet in self.hierarchy for carton in pallet.cartons]
        if len(set(cartons)) != len(cartons):
            raise ValueError("a carton code appears twice in the hierarchy")
        return self

    def lines(self) -> tuple[AsnLine, ...]:
        """The expected quantity per pallet, item, revision, and lot, in key order."""
        totals: dict[LineKey, int] = {}
        for pallet in self.hierarchy:
            for carton in pallet.cartons:
                for item in carton.items:
                    key = (pallet.sscc, item.item_id, item.item_revision, item.lot)
                    totals[key] = totals.get(key, 0) + item.qty
        return tuple(
            AsnLine(sscc=k[0], item_id=k[1], item_revision=k[2], lot=k[3], expected_qty=totals[k])
            for k in sorted(totals)
        )

    def expected_receipt(self) -> dict:
        """The payload of `erp.expected_receipt.published`."""
        return self.model_dump(mode="json", exclude_none=True)


def asn_for_arrivals(
    arrivals: Sequence[PalletArrival],
    *,
    asn_id: str,
    po_ref: str,
    supplier_id: str,
    ship_datetime: datetime,
    eta: datetime,
    carrier_scac: str,
    lot: str,
    item_revision: str = "a",
) -> Asn:
    """The notice for an arrival trace of the station line, one carton per pallet."""
    return Asn(
        asn_id=asn_id,
        po_ref=po_ref,
        supplier_id=supplier_id,
        ship_datetime=ship_datetime,
        eta=eta,
        carrier_scac=carrier_scac,
        hierarchy=tuple(
            AsnPallet(
                sscc=arrival.pallet_id,
                cartons=(
                    AsnCarton(
                        sscc_or_gtin=f"{arrival.pallet_id}-c1"[:64],
                        items=(
                            AsnItem(
                                item_id=arrival.sku_id,
                                item_revision=item_revision,
                                lot=lot,
                                qty=arrival.qty_units,
                            ),
                        ),
                    ),
                ),
            )
            for arrival in arrivals
        ),
    )


class ObservedCount(BaseModel):
    """What the two channels counted of one item, revision, and lot on one pallet."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sscc: str = Field(pattern=_IDENTIFIER)
    item_id: str = Field(pattern=_IDENTIFIER)
    item_revision: str = Field(pattern=_IDENTIFIER)
    lot: str = Field(pattern=_IDENTIFIER)
    rfid_qty: int = Field(ge=0)
    #: None when the vision channel did not observe this receipt.
    cv_qty: int | None = Field(default=None, ge=0)

    @property
    def key(self) -> LineKey:
        return (self.sscc, self.item_id, self.item_revision, self.lot)


class ChannelReliability(BaseModel):
    """The probability that each channel counted one line correctly.

    The RFID number is the caller's reading of the portal's read-rate control
    chart, and the vision number is the channel's measured accuracy. Both sit
    strictly inside (0, 1), because a channel that is never wrong, or never
    right, leaves nothing to weigh.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rfid: float = Field(gt=0, lt=1)
    cv: float | None = Field(default=None, gt=0, lt=1)


def _weigh(explanation: float, mirror: float) -> float:
    return explanation / (explanation + mirror)


def classify_receipt_line(
    expected: int | None,
    rfid: int,
    cv: int | None,
    *,
    reliability: ChannelReliability,
    window_open: bool = True,
) -> tuple[VarianceClass, float]:
    """The variance class of one line, and the confidence in it.

    `expected` is None for a line the notice does not list. `cv` is None when
    the vision channel did not observe the receipt, and then `reliability.cv`
    is not read. `window_open` says whether the partial-arrival window of the
    notice is still open, and it only matters to a line nothing was seen of.
    """
    if expected is not None and expected < 1:
        raise ErpStubError(f"an expected quantity is at least 1, and this one is {expected}")
    if rfid < 0 or (cv is not None and cv < 0):
        raise ErpStubError("a count is never negative")
    if cv is not None and reliability.cv is None:
        raise ErpStubError("a vision count needs the vision channel's reliability")

    rho = reliability.rfid
    if cv is None:
        return _classify_one_channel(expected, rfid, rho, window_open)

    # The guard above leaves `reliability.cv` set whenever a vision count is.
    acc = reliability.cv if reliability.cv is not None else 0.5
    agree = _weigh(rho * acc, (1 - rho) * (1 - acc))
    portal_wrong = _weigh(acc * (1 - rho), rho * (1 - acc))
    vision_wrong = _weigh(rho * (1 - acc), acc * (1 - rho))

    if expected is None:
        if rfid == 0 and cv == 0:
            raise ErpStubError("a line with nothing expected and nothing seen is not a line")
        if rfid > 0 and cv > 0:
            return "unexpected_receipt", 1 - (1 - rho) * (1 - acc)
        return "unexpected_receipt", vision_wrong if rfid > 0 else portal_wrong

    if rfid == expected and cv == expected:
        return "match", agree
    if rfid == 0 and cv == 0:
        return ("not_arrived_yet" if window_open else "missing"), agree
    if rfid < expected and cv == expected:
        return "read_failure", portal_wrong
    if rfid < expected and cv == rfid:
        return "genuine_short", agree
    if rfid == expected:
        return "cv_count_failure", vision_wrong
    if rfid > expected and cv == rfid:
        return "overship", agree
    if rfid > expected and cv == expected:
        return "cross_read", portal_wrong
    return "channels_disagree", (1 - rho) * (1 - acc) / (1 - rho * acc)


def _classify_one_channel(
    expected: int | None, rfid: int, rho: float, window_open: bool
) -> tuple[VarianceClass, float]:
    if expected is None:
        if rfid == 0:
            raise ErpStubError("a line with nothing expected and nothing seen is not a line")
        return "unexpected_receipt", rho
    if rfid == expected:
        return "match", rho
    if rfid == 0:
        return ("not_arrived_yet" if window_open else "missing"), rho
    portal_suspect = rho <= 0.5
    if rfid < expected:
        return ("read_failure", 1 - rho) if portal_suspect else ("genuine_short", rho)
    return ("cross_read", 1 - rho) if portal_suspect else ("overship", rho)


def _accepted(variance: VarianceClass, expected: int | None, rfid: int) -> int:
    if variance in ("match", "read_failure", "cv_count_failure", "cross_read"):
        return expected if expected is not None else 0
    if variance in ("genuine_short", "overship"):
        return rfid
    return 0


class ReconciliationLine(BaseModel):
    """One line of a reconciled receipt, with every count it was judged on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sscc: str
    item_id: str
    item_revision: str
    lot: str
    #: None when the notice does not list the line.
    expected_qty: int | None
    rfid_qty: int
    cv_qty: int | None
    accepted_qty: int
    variance_class: VarianceClass
    cause_class: CauseClass
    confidence: float
    #: The pallet expected this item and revision in another lot.
    wrong_lot: bool = False
    #: The pallet expected this item in another revision.
    wrong_revision: bool = False

    @property
    def key(self) -> LineKey:
        return (self.sscc, self.item_id, self.item_revision, self.lot)

    @property
    def rfid_delta(self) -> int:
        return self.rfid_qty - (self.expected_qty or 0)

    @property
    def cv_delta(self) -> int | None:
        return None if self.cv_qty is None else self.cv_qty - (self.expected_qty or 0)

    @property
    def consequences(self) -> tuple[str, ...]:
        return VARIANCE_CONSEQUENCES[self.variance_class]

    @property
    def raises_supplier_ncr(self) -> bool:
        return any(name.startswith("supplier_ncr") for name in self.consequences)


class ReceiptReconciliation(BaseModel):
    """One `erp.receipt.reconciled` record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: Literal["erp.receipt.reconciled"] = RECEIPT_RECONCILED_SUBJECT
    asn_id: str
    receipt_id: str = Field(pattern=_IDENTIFIER)
    lines: tuple[ReconciliationLine, ...]
    overall_variance_class: VarianceClass

    def count_by_class(self) -> dict[VarianceClass, int]:
        """How many lines carry each of the ten classes, zeros included."""
        counts: dict[VarianceClass, int] = {name: 0 for name in VARIANCE_CLASSES}
        for line in self.lines:
            counts[line.variance_class] += 1
        return counts


def reconcile_asn(
    asn: Asn,
    observed: Iterable[ObservedCount],
    *,
    receipt_id: str,
    now: datetime,
    partial_arrival_window_s: float,
    reliability: ChannelReliability,
) -> ReceiptReconciliation:
    """Classify every line of a notice, and every line seen that it does not list.

    The vision channel is present for the whole receipt or absent from it:
    when `reliability.cv` is set every observed count carries a vision count,
    and when it is None no count does. An expected line with no observed count
    was seen by neither channel. Lines come back in key order.
    """
    if partial_arrival_window_s <= 0:
        raise ErpStubError("the partial-arrival window is a positive number of seconds")
    if now.tzinfo is None:
        raise ErpStubError("now needs a time zone")
    vision = reliability.cv is not None

    seen: dict[LineKey, ObservedCount] = {}
    for count in observed:
        if count.key in seen:
            raise ErpStubError(f"line {count.key} is counted twice")
        if (count.cv_qty is not None) != vision:
            raise ErpStubError(
                f"line {count.key} disagrees with the receipt on whether vision observed it"
            )
        seen[count.key] = count

    window_open = (now - asn.eta).total_seconds() <= partial_arrival_window_s
    expected = {line.key: line.expected_qty for line in asn.lines()}

    lines: list[ReconciliationLine] = []
    for key in sorted(set(expected) | set(seen)):
        count = seen.get(key)
        rfid = count.rfid_qty if count is not None else 0
        cv = (count.cv_qty if count is not None else 0) if vision else None
        quantity = expected.get(key)
        if quantity is None and rfid == 0 and not cv:
            continue
        variance, confidence = classify_receipt_line(
            quantity, rfid, cv, reliability=reliability, window_open=window_open
        )
        sscc, item_id, revision, lot = key
        siblings = [k for k in expected if k[0] == sscc and k[1] == item_id]
        unlisted = quantity is None
        lines.append(
            ReconciliationLine(
                sscc=sscc,
                item_id=item_id,
                item_revision=revision,
                lot=lot,
                expected_qty=quantity,
                rfid_qty=rfid,
                cv_qty=cv,
                accepted_qty=_accepted(variance, quantity, rfid),
                variance_class=variance,
                cause_class=_CAUSE[variance],
                confidence=confidence,
                wrong_lot=unlisted and any(k[2] == revision and k[3] != lot for k in siblings),
                wrong_revision=unlisted
                and bool(siblings)
                and all(k[2] != revision for k in siblings),
            )
        )

    present = {line.variance_class for line in lines}
    overall = next(name for name in _SEVERITY if name in present)
    return ReceiptReconciliation(
        asn_id=asn.asn_id, receipt_id=receipt_id, lines=tuple(lines), overall_variance_class=overall
    )


class BookAdjustment(BaseModel):
    """One `erp.inventory.book_adjusted` record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: Literal["erp.inventory.book_adjusted"] = BOOK_ADJUSTED_SUBJECT
    item_id: str
    lot: str
    location: str
    delta_qty: int
    reason: str
    source_event_id: str


class BookLedger:
    """The book quantity the stub owns, by item, lot, and location.

    The ledger remembers what it accepted for each line of each notice, so a
    notice reconciled again after the rest of it arrives posts the difference
    and nothing twice.
    """

    def __init__(self) -> None:
        self._on_hand: dict[tuple[str, str, str], int] = {}
        self._accepted: dict[tuple[str, LineKey], tuple[int, str]] = {}

    def post(
        self, reconciliation: ReceiptReconciliation, *, location: str
    ) -> tuple[BookAdjustment, ...]:
        """Post what a reconciliation accepted, and return the adjustments made."""
        adjustments: list[BookAdjustment] = []
        for line in reconciliation.lines:
            mark = (reconciliation.asn_id, line.key)
            before, posted_at = self._accepted.get(mark, (0, location))
            if posted_at != location:
                raise ErpStubError(
                    f"line {line.key} of {reconciliation.asn_id} is posted at {posted_at}"
                )
            delta = line.accepted_qty - before
            if delta == 0:
                continue
            self._accepted[mark] = (line.accepted_qty, location)
            balance = (line.item_id, line.lot, location)
            self._on_hand[balance] = self._on_hand.get(balance, 0) + delta
            adjustments.append(
                BookAdjustment(
                    item_id=line.item_id,
                    lot=line.lot,
                    location=location,
                    delta_qty=delta,
                    reason=f"receipt:{line.variance_class}",
                    source_event_id=reconciliation.receipt_id,
                )
            )
        return tuple(adjustments)

    def on_hand(self, item_id: str, lot: str, location: str) -> int:
        return self._on_hand.get((item_id, lot, location), 0)

    def balances(self) -> dict[tuple[str, str, str], int]:
        """Every balance, keyed by item, lot, and location, in key order."""
        return {key: self._on_hand[key] for key in sorted(self._on_hand)}


class ReceiptFault(BaseModel):
    """One discrepancy played into a simulated receipt, so its cause is known.

    `qty` is the size of the discrepancy. For `cv_miscount` it is signed, and
    it is the amount the vision count is off by. `not_arrived` takes a whole
    pallet and reads only `sscc`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ReceiptFaultKind
    sscc: str = Field(pattern=_IDENTIFIER)
    item_id: str | None = Field(default=None, pattern=_IDENTIFIER)
    item_revision: str | None = Field(default=None, pattern=_IDENTIFIER)
    lot: str | None = Field(default=None, pattern=_IDENTIFIER)
    qty: int = 1

    @model_validator(mode="after")
    def _is_coherent(self) -> ReceiptFault:
        if self.kind == "not_arrived":
            return self
        if self.item_id is None or self.item_revision is None or self.lot is None:
            raise ValueError(f"a {self.kind} fault names an item, a revision, and a lot")
        if self.qty == 0 or (self.kind != "cv_miscount" and self.qty < 0):
            raise ValueError(f"a {self.kind} fault of size {self.qty} changes nothing it may")
        return self

    @property
    def key(self) -> LineKey:
        return (self.sscc, self.item_id or "", self.item_revision or "", self.lot or "")


def simulate_receipt(
    asn: Asn, faults: Sequence[ReceiptFault] = (), *, vision: bool = True
) -> tuple[ObservedCount, ...]:
    """What the two channels count when a shipment arrives with the given faults.

    With no fault every line is counted as the notice states it. Faults apply
    in the order given: the supplier's first, because they change what is
    physically there, then each channel's own.
    """
    physical = {line.key: line.expected_qty for line in asn.lines()}
    listed = set(physical)
    pallets = {key[0] for key in listed}

    for fault in faults:
        if fault.sscc not in pallets:
            raise ErpStubError(f"fault names pallet {fault.sscc}, which the notice does not list")
        if fault.kind == "not_arrived":
            for key in listed:
                if key[0] == fault.sscc:
                    physical[key] = 0
        elif fault.kind == "unlisted_item":
            if fault.key in listed:
                raise ErpStubError(f"line {fault.key} is listed, so it cannot arrive unlisted")
            physical[fault.key] = physical.get(fault.key, 0) + fault.qty
        elif fault.key not in listed:
            raise ErpStubError(f"fault names line {fault.key}, which the notice does not list")
        elif fault.kind == "supplier_short":
            physical[fault.key] -= fault.qty
        elif fault.kind == "supplier_over":
            physical[fault.key] += fault.qty

    rfid = dict(physical)
    cv = dict(physical)
    for fault in faults:
        if fault.kind == "portal_miss":
            rfid[fault.key] -= fault.qty
        elif fault.kind == "portal_cross_read":
            rfid[fault.key] += fault.qty
        elif fault.kind == "cv_miscount":
            cv[fault.key] += fault.qty

    counts: list[ObservedCount] = []
    for key in sorted(physical):
        if min(physical[key], rfid[key], cv[key]) < 0:
            raise ErpStubError(f"the faults on line {key} take more than is there")
        sscc, item_id, revision, lot = key
        counts.append(
            ObservedCount(
                sscc=sscc,
                item_id=item_id,
                item_revision=revision,
                lot=lot,
                rfid_qty=rfid[key],
                cv_qty=cv[key] if vision else None,
            )
        )
    return tuple(counts)
