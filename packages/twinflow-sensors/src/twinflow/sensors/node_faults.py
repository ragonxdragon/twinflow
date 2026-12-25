"""The fault modes that act on an edge node, and what each one is checked by.

WP-P3-04 and docs/design/iot-fleet.md 5.12. A sensor fault acts on one
channel of one device, and `twinflow.sensors.faults` carries those. The
modes here act on an edge node as a whole: on the order its messages are
delivered in, on how long they take, on whether it has a connection, and on
the clock it stamps them with. Each is built in the module of its fault
class, and this module is the one list of them:

    out_of_order_delivery     F-NET-REORDER     transport.ReorderPath
    uplink_latency_inflation  F-NET-LATENCY     transport.LatencyPath
    link_flap                 F-DEV-DROP        connection.down_windows
    watchdog_reset            F-DEV-CRASHLOOP   connection.down_windows
    panic_loop                F-DEV-CRASHLOOP   connection.down_windows
    heap_leak                 F-DEV-CRASHLOOP   connection.down_windows
    clock_drift_ppm           F-DEV-CLOCKDRIFT  device_clock.clock_trajectory
    clock_step                F-DEV-CLOCKDRIFT  device_clock.clock_trajectory
    sntp_unreachable          F-DEV-CLOCKDRIFT  device_clock.clock_trajectory

`twinflow.sensors.fault_schedule` reads the list to hold the node faults of
a schedule file: a mode that is not here is not built, and `check` is the
check the module of the mode makes of an instance before it runs one.

`acts_on` names the part of a node a mode acts on. The module of each part
runs one instance at a time, so two instances that act on one part of one
node are not active at one instant. The two connection classes share a
part: `DroppingEdgeNode` refuses two down windows that overlap, whichever
instance each came from.

docs/design/iot-fleet.md 5.13 has the time to detect paired by "a mode
compatibility rule" and gives none. `node_mode_compatibility` is one, and
an ASSUMPTION of this module: a detector that guesses one mode of a fault
class has found any mode of that class. A monitor reads what a listener
has, and the modes of a class look alike from there: a crash loop is births
with no death before them, whichever of three defects restarts the node.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from twinflow.sensors.connection import (
    CRASHLOOP_FAULT_ID,
    DROP_FAULT_ID,
    HEAP_LEAK_MODE_ID,
    LINK_FLAP_MODE_ID,
    PANIC_LOOP_MODE_ID,
    WATCHDOG_RESET_MODE_ID,
)
from twinflow.sensors.connection import _params as _connection_params
from twinflow.sensors.device_clock import (
    CLOCK_DRIFT_MODE_ID,
    CLOCK_STEP_MODE_ID,
    CLOCKDRIFT_FAULT_ID,
    SNTP_UNREACHABLE_MODE_ID,
)
from twinflow.sensors.device_clock import _params as _clock_params
from twinflow.sensors.faults import FaultInstance
from twinflow.sensors.transport import (
    LATENCY_FAULT_ID,
    LATENCY_MODE_ID,
    REORDER_FAULT_ID,
    REORDER_MODE_ID,
    _inflation,
    _reorder,
)

__all__ = [
    "NODE_FAULT_MODES",
    "NodeFaultMode",
    "node_fault_mode",
    "node_mode_compatibility",
]


@dataclass(frozen=True, slots=True)
class NodeFaultMode:
    """One fault mode that acts on an edge node."""

    #: The mode, as docs/design/iot-fleet.md 5.12 names it.
    mode_id: str
    #: The fault class of docs/design/variability-and-faults.md C.4.
    fault_id: str
    #: The part of a node the mode acts on: `order`, `latency`,
    #: `connection`, or `clock`.
    acts_on: str
    #: Raises a `ValueError` for an instance the module of the mode refuses.
    check: Callable[[FaultInstance], None]


def _check_reorder(fault: FaultInstance) -> None:
    _reorder(fault)


def _check_latency(fault: FaultInstance) -> None:
    _inflation(fault)


def _check_connection(fault: FaultInstance) -> None:
    _connection_params(fault)


def _check_clock(fault: FaultInstance) -> None:
    _clock_params(fault)


#: Every node fault mode that is built, in the order of the table above.
NODE_FAULT_MODES: tuple[NodeFaultMode, ...] = (
    NodeFaultMode(REORDER_MODE_ID, REORDER_FAULT_ID, "order", _check_reorder),
    NodeFaultMode(LATENCY_MODE_ID, LATENCY_FAULT_ID, "latency", _check_latency),
    NodeFaultMode(LINK_FLAP_MODE_ID, DROP_FAULT_ID, "connection", _check_connection),
    NodeFaultMode(WATCHDOG_RESET_MODE_ID, CRASHLOOP_FAULT_ID, "connection", _check_connection),
    NodeFaultMode(PANIC_LOOP_MODE_ID, CRASHLOOP_FAULT_ID, "connection", _check_connection),
    NodeFaultMode(HEAP_LEAK_MODE_ID, CRASHLOOP_FAULT_ID, "connection", _check_connection),
    NodeFaultMode(CLOCK_DRIFT_MODE_ID, CLOCKDRIFT_FAULT_ID, "clock", _check_clock),
    NodeFaultMode(CLOCK_STEP_MODE_ID, CLOCKDRIFT_FAULT_ID, "clock", _check_clock),
    NodeFaultMode(SNTP_UNREACHABLE_MODE_ID, CLOCKDRIFT_FAULT_ID, "clock", _check_clock),
)


def node_fault_mode(mode_id: str) -> NodeFaultMode | None:
    """The mode of that id, or None for a mode that is not a built node fault mode."""
    for mode in NODE_FAULT_MODES:
        if mode.mode_id == mode_id:
            return mode
    return None


def node_mode_compatibility(
    guess_classes: Mapping[str, str] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Each mode a detector may guess, and the modes it stands for beyond itself.

    A guess stands for every node fault mode of its fault class. The result
    is what the `MttdAccountant` of `twinflow.fleet` takes as
    `compatible_modes`. A mode that is the one mode of its class has no
    entry, since a guess stands for itself with no rule.

    `guess_classes` gives the fault class of a guess that is not a mode of
    `NODE_FAULT_MODES`, such as a rule that names a crash loop and no defect
    behind it. A class with no built mode, or a guess that is a built mode
    already, raises a `ValueError`.
    """
    classes: dict[str, list[str]] = {}
    for mode in NODE_FAULT_MODES:
        classes.setdefault(mode.fault_id, []).append(mode.mode_id)
    guesses = {mode.mode_id: mode.fault_id for mode in NODE_FAULT_MODES}
    for guess, fault_id in (guess_classes or {}).items():
        if guess in guesses:
            raise ValueError(f"{guess!r} is a node fault mode, of the class {guesses[guess]}")
        if fault_id not in classes:
            raise ValueError(f"no node fault mode of the class {fault_id!r} is built")
        guesses[guess] = fault_id
    stands_for = {
        guess: tuple(sorted(mode for mode in classes[fault_id] if mode != guess))
        for guess, fault_id in guesses.items()
    }
    return {guess: modes for guess, modes in sorted(stands_for.items()) if modes}
