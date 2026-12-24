"""The host application rows of the Sparkplug B table, and evidence each check can fail.

`test_conformance.py` holds this evidence for the edge-node profile. This file
holds it for the host application profile. `MUTATIONS` breaks the host session
in one documented way at a time, each with the assertion it is aimed at, and
`test_every_passing_host_assertion_has_a_killing_mutation` fails if a passing
check survives the whole library.

Gate VAL-GATE-SPARK-002 remains owned by the Eclipse Sparkplug Technology
Compatibility Kit, host application profile, and that kit has not been run.
Nothing here is a conformance claim: the table records 87 host application
assertions and this repository answers 80 of them, against a session model
that holds no MQTT client.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import pytest

from twinflow.sensors import conformance as conf
from twinflow.sensors import host as host_module
from twinflow.sensors.host import HostAppSession, HostConnect, StateMessage
from twinflow.sensors.sparkplug import NAMESPACE, Message, MessageType, Metric

Host = HostAppSession
Mutation = Callable[[pytest.MonkeyPatch], None]

_ACTION = "tck-id-operational-behavior-edge-node-termination-host-action"
_APP = "tck-id-operational-behavior-host-application"
_COMMANDS = "tck-id-operational-behavior-data-commands"
_REORDER = "tck-id-operational-behavior-host-reordering"


# ------------------------------------------------------------------ the table


def test_seven_host_rows_stay_out_of_scope_each_with_its_reason() -> None:
    """What the session cannot answer is written down by reason, not dropped."""
    excluded = conf.exclusions_by_reason(conf.Profile.HOST_APPLICATION)
    assert {reason: len(ids) for reason, ids in excluded.items()} == {
        conf.Exclusion.TRANSPORT: 3,
        conf.Exclusion.PRIMARY_HOST: 3,
        conf.Exclusion.DEPLOYMENT: 1,
    }
    cover = conf.host_application_coverage()
    assert (cover.host_total, cover.host_in_scope, cover.host_out_of_scope) == (87, 80, 7)


# ------------------------------------------------------------------- the run


@pytest.fixture(scope="module")
def report() -> conf.ConformanceReport:
    """One run of the host harness against the real sessions."""
    return conf.run_host_application_conformance()


def test_every_in_scope_host_assertion_is_ruled_on(report: conf.ConformanceReport) -> None:
    """The run rules on each in-scope host assertion exactly once."""
    ruled = [result.assertion_id for result in report.results]
    assert sorted(ruled) == sorted(
        a.assertion_id for a in conf.assertions_for(conf.Profile.HOST_APPLICATION) if a.in_scope
    )
    assert len(ruled) == len(set(ruled))
    assert report.profile is conf.Profile.HOST_APPLICATION


#: The host assertions the session does not satisfy today, each with the
#: reason. Empty, and kept as the place a failure is written down.
KNOWN_FAILURES: Mapping[str, str] = {}


def test_the_host_run_fails_exactly_the_recorded_assertions(
    report: conf.ConformanceReport,
) -> None:
    """The failures are the ones written down, and no others."""
    failed = {result.assertion_id: result.observation for result in report.failures}
    assert sorted(failed) == sorted(KNOWN_FAILURES), failed


def test_a_clean_host_run_is_still_not_a_conformance_claim(
    report: conf.ConformanceReport,
) -> None:
    """`conformant` means the in-scope subset held, which is a smaller claim.

    Seven host assertions sit outside the scope of the session and the
    compatibility kit has not been run, so a report with no failures is
    evidence about the subset measured here and nothing wider.
    """
    assert report.coverage.failed == len(KNOWN_FAILURES)
    assert report.coverage.host_out_of_scope > 0
    assert report.coverage.passed + report.coverage.failed == report.coverage.host_in_scope


def test_every_observation_says_what_was_seen(report: conf.ConformanceReport) -> None:
    """A pass carries the observation behind it, so the report can be read."""
    assert all(result.observation for result in report.results)


def test_the_report_names_the_profile_it_ruled_on(report: conf.ConformanceReport) -> None:
    text = conf.format_report(report)
    assert text.splitlines()[0] == "Sparkplug B v3.0.0 host-application conformance"
    assert "  checks run (host-application)       80" in text.splitlines()
    assert "  host-application out of scope here  7" in text.splitlines()


def test_the_command_line_prints_both_reports(capsys: pytest.CaptureFixture[str]) -> None:
    assert conf._main() == 0
    printed = capsys.readouterr().out
    assert "Sparkplug B v3.0.0 edge-node conformance" in printed
    assert "Sparkplug B v3.0.0 host-application conformance" in printed


# ------------------------------------------------------------- the mutations


def _wrap_state(patch: pytest.MonkeyPatch, **changes: Any) -> None:
    original = Host._state

    def changed(self: Host, online: bool, timestamp: int) -> StateMessage:
        return replace(original(self, online, timestamp), **changes)

    patch.setattr(Host, "_state", changed)


def _mutate_state_topic(patch: pytest.MonkeyPatch) -> None:
    """Publish every STATE message under another host's id."""
    _wrap_state(patch, topic=f"{NAMESPACE}/STATE/somebody-else")


def _mutate_state_delivery(patch: pytest.MonkeyPatch) -> None:
    """Publish every STATE message at QoS 0 with the retain flag clear."""
    _wrap_state(patch, qos=0, retain=False)


def _mutate_state_is_a_bare_word(patch: pytest.MonkeyPatch) -> None:
    """Carry STATE as the words ONLINE and OFFLINE, not as JSON."""
    patch.setattr(
        StateMessage, "payload", property(lambda self: b"ONLINE" if self.online else b"OFFLINE")
    )


def _wrap_connect(patch: pytest.MonkeyPatch, change: Callable[[Host, HostConnect], Any]) -> None:
    original = Host.connect

    def changed(self: Host) -> Any:
        return change(self, original(self))

    patch.setattr(Host, "connect", changed)


def _mutate_no_will(patch: pytest.MonkeyPatch) -> None:
    """Send a CONNECT that registers no will."""
    _wrap_connect(patch, lambda _self, connect: replace(connect, will=None))


def _mutate_will_says_online(patch: pytest.MonkeyPatch) -> None:
    """Register a will that says the host is online."""
    _wrap_connect(
        patch, lambda _self, connect: replace(connect, will=replace(connect.will, online=True))
    )


def _mutate_will_stamped_at_the_epoch(patch: pytest.MonkeyPatch) -> None:
    """Stamp the will with the instant sim time is counted from, not the CONNECT."""
    _wrap_connect(
        patch,
        lambda self, connect: replace(
            connect, will=replace(connect.will, timestamp=self._epoch_ms)
        ),
    )


def _wrap_birth(patch: pytest.MonkeyPatch, change: Callable[[Host, StateMessage], Any]) -> None:
    original = Host.birth

    def changed(self: Host) -> Any:
        return change(self, original(self))

    patch.setattr(Host, "birth", changed)


def _mutate_birth_stamped_when_sent(patch: pytest.MonkeyPatch) -> None:
    """Stamp the birth with the instant it is sent, not the timestamp of the will."""
    _wrap_birth(patch, lambda self, birth: replace(birth, timestamp=self._now()))


def _mutate_birth_says_offline(patch: pytest.MonkeyPatch) -> None:
    """Publish a birth that says the host is offline."""
    _wrap_birth(patch, lambda _self, birth: replace(birth, online=False))


def _mutate_birth_before_subscriptions(patch: pytest.MonkeyPatch) -> None:
    """Let the birth go out as soon as the host is connected."""

    def eager(self: Host) -> StateMessage:
        if self._phase not in ("connected", "subscribed"):
            raise RuntimeError("not connected")
        self._phase = "online"
        return self._state(True, self._connected_at)

    patch.setattr(Host, "birth", eager)


def _wrap_subscribe(
    patch: pytest.MonkeyPatch, keep: Callable[[tuple[str, ...]], tuple[str, ...]]
) -> None:
    original = Host.subscribe

    def changed(self: Host) -> tuple[str, ...]:
        return keep(original(self))

    patch.setattr(Host, "subscribe", changed)


def _mutate_no_own_state_subscription(patch: pytest.MonkeyPatch) -> None:
    """Subscribe to the namespace and not to the host's own STATE topic."""
    _wrap_subscribe(patch, lambda filters: filters[1:])


def _mutate_no_namespace_subscription(patch: pytest.MonkeyPatch) -> None:
    """Subscribe to the host's own STATE topic and to nothing of the namespace."""
    _wrap_subscribe(patch, lambda filters: filters[:1])


def _mutate_anything_before_the_birth(patch: pytest.MonkeyPatch) -> None:
    """Let the host send and receive before its birth is published."""
    patch.setattr(Host, "_require_online", lambda _self, _verb: None)


def _mutate_offline_state_unanswered(patch: pytest.MonkeyPatch) -> None:
    """Leave a STATE that says the host is offline standing."""
    patch.setattr(Host, "receive_state", lambda _self, _topic, _payload: None)


def _wrap_disconnect(
    patch: pytest.MonkeyPatch, change: Callable[[Host, StateMessage], Any]
) -> None:
    original = Host.disconnect

    def changed(self: Host) -> Any:
        return change(self, original(self))

    patch.setattr(Host, "disconnect", changed)


def _mutate_no_death(patch: pytest.MonkeyPatch) -> None:
    """Close the session without handing back a death."""
    _wrap_disconnect(patch, lambda _self, _death: None)


def _mutate_death_says_online(patch: pytest.MonkeyPatch) -> None:
    """Publish a death that says the host is online."""
    _wrap_disconnect(patch, lambda _self, death: replace(death, online=True))


def _mutate_death_stamped_at_connect(patch: pytest.MonkeyPatch) -> None:
    """Stamp the death with the instant of the CONNECT, as the will is."""
    _wrap_disconnect(patch, lambda self, death: replace(death, timestamp=self._connected_at))


def _mutate_node_death_ignored(patch: pytest.MonkeyPatch) -> None:
    """Take an NDEATH and change nothing."""
    patch.setattr(Host, "_node_death", lambda _self, _node, _message: None)


def _mutate_node_death_dated_by_payload(patch: pytest.MonkeyPatch) -> None:
    """Date the death of a node by the payload, which a broker may have sent late."""
    original = Host._node_death

    def dated(self: Host, node: Any, message: Message) -> None:
        self._now = lambda: message.payload.timestamp  # type: ignore[method-assign]
        try:
            original(self, node, message)
        finally:
            del self._now  # type: ignore[attr-defined]

    patch.setattr(Host, "_node_death", dated)


def _mutate_deaths_spare_the_devices(patch: pytest.MonkeyPatch) -> None:
    """Leave every device online whatever died."""
    patch.setattr(host_module._Device, "offline", lambda _self, _at: None)


def _mutate_deaths_leave_metrics_good(patch: pytest.MonkeyPatch) -> None:
    """Mark no metric stale whatever died."""
    patch.setattr(host_module._Metric, "stale", lambda _self, _at: None)


def _mutate_device_death_dated_by_host(patch: pytest.MonkeyPatch) -> None:
    """Date the death of a device by the host's clock, not by the payload."""
    original = Host._take

    def dated(
        self: Host, key: Any, node: Any, message: Message, device_id: str | None, seq: int
    ) -> tuple[Message, ...]:
        if message.message_type is MessageType.DDEATH:
            message = replace(message, payload=replace(message.payload, timestamp=self._now()))
        return original(self, key, node, message, device_id, seq)

    patch.setattr(Host, "_take", dated)


def _mutate_order_not_checked(patch: pytest.MonkeyPatch) -> None:
    """Take every message as it arrives, whatever its sequence number."""
    original = Host.receive

    def unordered(self: Host, message: Message) -> tuple[Message, ...]:
        parts = message.topic.split("/")
        node = self._nodes.get((parts[1], parts[3])) if len(parts) >= 4 else None
        if node is not None and node.born and message.payload.seq is not None:
            node.expected = message.payload.seq
        return original(self, message)

    patch.setattr(Host, "receive", unordered)


def _mutate_timer_never_answered(patch: pytest.MonkeyPatch) -> None:
    """Let a reorder timer run out and ask for nothing."""
    patch.setattr(Host, "poll", lambda _self: ())


def _mutate_timer_not_stopped(patch: pytest.MonkeyPatch) -> None:
    """Keep the reorder timer running after the missing message arrives."""
    original = Host.receive

    def sticky(self: Host, message: Message) -> tuple[Message, ...]:
        before = {key: node.deadline for key, node in self._nodes.items()}
        commands = original(self, message)
        for key, node in self._nodes.items():
            if node.deadline is None and before.get(key) is not None and not node.requested:
                node.deadline = before[key]
        return commands

    patch.setattr(Host, "receive", sticky)


def _mutate_fixed_reorder_timeout(patch: pytest.MonkeyPatch) -> None:
    """Wait two seconds whatever timeout the session was given."""
    original = Host.__init__

    def fixed(self: Host, **options: Any) -> None:
        original(self, **options)
        self._reorder_timeout_ms = 2_000

    patch.setattr(Host, "__init__", fixed)


def _wrap_command(patch: pytest.MonkeyPatch, change: Callable[[Message], Message]) -> None:
    original = Host._command

    def changed(
        self: Host,
        group_id: str,
        edge_node_id: str,
        device_id: str | None,
        metrics: tuple[Metric, ...],
    ) -> Message:
        return change(original(self, group_id, edge_node_id, device_id, metrics))

    patch.setattr(Host, "_command", changed)


def _mutate_commands_sequenced(patch: pytest.MonkeyPatch) -> None:
    """Give every command a sequence number."""
    _wrap_command(patch, lambda m: replace(m, payload=replace(m.payload, seq=0)))


def _mutate_commands_undated(patch: pytest.MonkeyPatch) -> None:
    """Stamp every command payload with zero."""
    _wrap_command(patch, lambda m: replace(m, payload=replace(m.payload, timestamp=0)))


def _mutate_command_delivery(patch: pytest.MonkeyPatch) -> None:
    """Publish every command at QoS 1, retained."""
    _wrap_command(patch, lambda m: replace(m, qos=1, retain=True))


def _mutate_commands_empty(patch: pytest.MonkeyPatch) -> None:
    """Send every command with no metric in it."""
    _wrap_command(patch, lambda m: replace(m, payload=replace(m.payload, metrics=())))


def _mutate_commands_travel_as_data(patch: pytest.MonkeyPatch) -> None:
    """Send every command under a data verb."""

    def as_data(message: Message) -> Message:
        kind = MessageType.NDATA if message.message_type is MessageType.NCMD else MessageType.DDATA
        topic = message.topic.replace("/NCMD/", "/NDATA/").replace("/DCMD/", "/DDATA/")
        return replace(message, message_type=kind, topic=topic)

    _wrap_command(patch, as_data)


def _mutate_command_metrics_undated(patch: pytest.MonkeyPatch) -> None:
    """Send every command metric without a timestamp."""

    def undated(message: Message) -> Message:
        metrics = tuple(replace(metric, timestamp=None) for metric in message.payload.metrics)
        return replace(message, payload=replace(message.payload, metrics=metrics))

    _wrap_command(patch, undated)


def _wrap_rebirth(patch: pytest.MonkeyPatch, **changes: Any) -> None:
    original = Host.rebirth_request

    def changed(self: Host, group_id: str, edge_node_id: str) -> Message:
        message = original(self, group_id, edge_node_id)
        metrics = tuple(replace(metric, **changes) for metric in message.payload.metrics)
        return replace(message, payload=replace(message.payload, metrics=metrics))

    patch.setattr(Host, "rebirth_request", changed)


def _mutate_rebirth_under_another_name(patch: pytest.MonkeyPatch) -> None:
    """Ask for a rebirth by a metric name the specification does not give."""
    _wrap_rebirth(patch, name="Node Control/Reboot")


def _mutate_rebirth_carries_false(patch: pytest.MonkeyPatch) -> None:
    """Ask for a rebirth with the value false."""
    _wrap_rebirth(patch, value=False)


def _mutate_undeclared_metrics_written(patch: pytest.MonkeyPatch) -> None:
    """Write any metric name, whether a birth declared it or not."""
    original = Host._writes

    def anything(
        self: Host, declared: Mapping[str, Any], writes: Mapping[str, Any], owner: str
    ) -> tuple[Metric, ...]:
        known = {name: value for name, value in writes.items() if name in declared}
        metrics = list(original(self, declared, known, owner)) if known else []
        metrics.extend(Metric(name=n, value=v) for n, v in writes.items() if n not in declared)
        return tuple(metrics)

    patch.setattr(Host, "_writes", anything)


def _mutate_any_value_written(patch: pytest.MonkeyPatch) -> None:
    """Write any value to a metric, whatever its datatype."""
    patch.setattr(host_module, "_holds", lambda _datatype, _value: True)


#: Each way of breaking the host session, with an assertion it is aimed at.
MUTATIONS: Mapping[str, tuple[Mutation, str]] = {
    "STATE goes out under another host id": (
        _mutate_state_topic,
        "tck-id-host-topic-phid-birth-topic",
    ),
    "STATE goes out at QoS 0, not retained": (
        _mutate_state_delivery,
        "tck-id-host-topic-phid-death-retain",
    ),
    "STATE is a bare word": (_mutate_state_is_a_bare_word, "tck-id-payloads-state-birth-payload"),
    "the CONNECT registers no will": (_mutate_no_will, f"{_APP}-connect-will"),
    "the will says online": (_mutate_will_says_online, "tck-id-host-topic-phid-death-payload"),
    "the will is stamped at the epoch": (
        _mutate_will_stamped_at_the_epoch,
        "tck-id-host-topic-phid-death-payload-timestamp-connect",
    ),
    "the birth is stamped when it is sent": (
        _mutate_birth_stamped_when_sent,
        "tck-id-host-topic-phid-birth-payload-timestamp",
    ),
    "the birth says offline": (_mutate_birth_says_offline, f"{_APP}-connect-birth-payload"),
    "the birth goes out before the subscriptions": (
        _mutate_birth_before_subscriptions,
        "tck-id-message-flow-phid-sparkplug-subscription",
    ),
    "the host does not subscribe to its own STATE": (
        _mutate_no_own_state_subscription,
        "tck-id-payloads-state-subscribe",
    ),
    "the host does not subscribe to the namespace": (
        _mutate_no_namespace_subscription,
        "tck-id-host-topic-phid-birth-sub-required",
    ),
    "anything goes out before the birth": (
        _mutate_anything_before_the_birth,
        "tck-id-host-topic-phid-birth-message",
    ),
    "an offline STATE is left standing": (
        _mutate_offline_state_unanswered,
        "tck-id-message-flow-hid-sparkplug-state-message-delivered",
    ),
    "no death is handed back": (_mutate_no_death, f"{_APP}-termination"),
    "the death says online": (_mutate_death_says_online, f"{_APP}-death-payload"),
    "the death is stamped at the CONNECT": (
        _mutate_death_stamped_at_connect,
        "tck-id-host-topic-phid-death-payload-timestamp-disconnect-clean",
    ),
    "a node death is ignored": (_mutate_node_death_ignored, f"{_ACTION}-ndeath-node-offline"),
    "a node death is dated by its payload": (
        _mutate_node_death_dated_by_payload,
        f"{_ACTION}-ndeath-node-offline",
    ),
    "a death spares the devices": (
        _mutate_deaths_spare_the_devices,
        f"{_ACTION}-ndeath-devices-offline",
    ),
    "a death leaves the metrics good": (
        _mutate_deaths_leave_metrics_good,
        f"{_ACTION}-ndeath-node-tags-stale",
    ),
    "a device death is dated by the host": (
        _mutate_device_death_dated_by_host,
        f"{_ACTION}-ddeath-devices-offline",
    ),
    "the order of messages is not checked": (_mutate_order_not_checked, f"{_REORDER}-start"),
    "a timer that ran out is not answered": (_mutate_timer_never_answered, f"{_REORDER}-rebirth"),
    "the timer is not stopped": (_mutate_timer_not_stopped, f"{_REORDER}-success"),
    "the reorder timeout is fixed": (_mutate_fixed_reorder_timeout, f"{_REORDER}-param"),
    "commands carry a sequence number": (_mutate_commands_sequenced, "tck-id-payloads-ncmd-seq"),
    "command payloads are stamped zero": (
        _mutate_commands_undated,
        "tck-id-payloads-dcmd-timestamp",
    ),
    "commands go out at QoS 1, retained": (_mutate_command_delivery, "tck-id-topics-ncmd-mqtt"),
    "commands carry no metric": (_mutate_commands_empty, "tck-id-topics-dcmd-payload"),
    "commands travel as data": (_mutate_commands_travel_as_data, f"{_COMMANDS}-dcmd-verb"),
    "command metrics carry no timestamp": (
        _mutate_command_metrics_undated,
        "tck-id-payloads-name-cmd-requirement",
    ),
    "a rebirth is asked for under another name": (
        _mutate_rebirth_under_another_name,
        f"{_COMMANDS}-ncmd-rebirth-name",
    ),
    "a rebirth request carries false": (
        _mutate_rebirth_carries_false,
        f"{_COMMANDS}-ncmd-rebirth-value",
    ),
    "undeclared metrics are written": (
        _mutate_undeclared_metrics_written,
        f"{_COMMANDS}-ncmd-metric-name",
    ),
    "any value is written": (_mutate_any_value_written, f"{_COMMANDS}-dcmd-metric-value"),
}


def _failures_under(mutation: Mutation) -> frozenset[str]:
    """The host assertions that stop holding once one mutation is planted."""
    with pytest.MonkeyPatch.context() as patch:
        mutation(patch)
        run = conf.run_host_application_conformance()
        return frozenset(result.assertion_id for result in run.failures)


@pytest.fixture(scope="module")
def killed() -> Mapping[str, frozenset[str]]:
    """Every mutation, and the host assertions it falsifies."""
    return {name: _failures_under(mutation) for name, (mutation, _aim) in MUTATIONS.items()}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_a_mutation_breaks_the_assertion_it_is_aimed_at(
    name: str, killed: Mapping[str, frozenset[str]]
) -> None:
    """Each break is seen by the check that exists to see it."""
    _mutation, aim = MUTATIONS[name]
    assert aim in conf._HOST_CHECKS
    assert aim in killed[name]


def test_every_passing_host_assertion_has_a_killing_mutation(
    killed: Mapping[str, frozenset[str]], report: conf.ConformanceReport
) -> None:
    """No host check reports a pass that nothing in the library can turn over."""
    broken_by_something = frozenset().union(*killed.values())
    survivors = sorted(
        result.assertion_id
        for result in report.results
        if result.passed and result.assertion_id not in broken_by_something
    )
    assert survivors == []


def test_no_mutation_breaks_the_whole_table(killed: Mapping[str, frozenset[str]]) -> None:
    """A break that fails every check would say nothing about any one of them."""
    total = len(conf._HOST_CHECKS)
    assert {name: len(broken) for name, broken in killed.items() if len(broken) == total} == {}


def test_the_restore_is_complete(report: conf.ConformanceReport) -> None:
    """Running the mutations leaves the session as it was."""
    for mutation, _aim in MUTATIONS.values():
        _failures_under(mutation)
    after = conf.run_host_application_conformance()
    assert [(r.assertion_id, r.passed) for r in after.results] == [
        (r.assertion_id, r.passed) for r in report.results
    ]
