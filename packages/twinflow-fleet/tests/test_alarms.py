"""The alarm manager: dedupe, chatter, the rate per role, the flood, and the shelf.

docs/design/dashboard-replay.md 2.3 and 5.6.2. The four `T-ALARM` tests and
the two properties named here are the rows of that document's test tables.
"""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from twinflow.fleet import (
    ALARM_FINDING_KINDS,
    ALARM_SEVERITY_RANK,
    RATE_WINDOW_SECONDS,
    AlarmConfig,
    AlarmError,
    AlarmFinding,
    AlarmKey,
    AlarmManager,
    AlarmRow,
    AlarmState,
    AlarmTotals,
    RoleRate,
)

KEY = AlarmKey("nelson_2", "station", "ST-1")


def finding(
    number: int,
    *,
    rule: str = "nelson_2",
    entity: str = "ST-1",
    kind: str = "spc_violation",
    severity: str = "medium",
) -> AlarmFinding:
    return AlarmFinding.model_validate(
        {
            "finding_id": f"f-{number:03d}",
            "kind": kind,
            "severity": severity,
            "rule_id": rule,
            "entity_kind": "station",
            "entity_id": entity,
        }
    )


def row_of(state: AlarmState, finding_id: str) -> AlarmRow:
    return next(row for row in state.rows if row.finding_id == finding_id)


def test_t_alarm_1_two_findings_inside_the_window_are_one_row() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=100.0)
    state = manager.ingest(finding(2), sim_time=110.0)

    assert len(state.rows) == 1
    row = state.rows[0]
    assert (row.finding_id, row.count) == ("f-001", 2)
    assert (row.first_sim_time, row.last_sim_time) == (100.0, 110.0)
    assert row.last_finding_id == "f-002"
    assert state.totals.ingested == 2


def test_the_dedupe_window_runs_from_the_last_repeat_and_includes_its_edge() -> None:
    manager = AlarmManager()
    for number, at in enumerate((0.0, 25.0, 50.0, 80.0), start=1):
        state = manager.ingest(finding(number), sim_time=at)
    assert [row.count for row in state.rows] == [4]

    state = manager.ingest(finding(5), sim_time=110.5)
    assert sorted((row.finding_id, row.count) for row in state.rows) == [("f-001", 4), ("f-005", 1)]
    assert state.totals.ingested == 5


def test_a_window_of_zero_folds_only_a_repeat_at_the_same_instant() -> None:
    manager = AlarmManager(AlarmConfig(dedupe_window_seconds=0))
    manager.ingest(finding(1), sim_time=7.0)
    manager.ingest(finding(2), sim_time=7.0)
    state = manager.ingest(finding(3), sim_time=7.5)
    assert sorted(row.count for row in state.rows) == [1, 2]


def test_a_folded_row_keeps_the_most_severe_severity() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1, severity="low"), sim_time=0.0)
    manager.ingest(finding(2, severity="critical"), sim_time=1.0)
    state = manager.ingest(finding(3, severity="medium"), sim_time=2.0)
    assert state.rows[0].severity == "critical"


def test_the_same_key_under_another_kind_is_another_row() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1, kind="spc_violation"), sim_time=0.0)
    state = manager.ingest(finding(2, kind="safety"), sim_time=1.0)
    assert sorted((row.kind, row.role) for row in state.rows) == [
        ("safety", "supervisor"),
        ("spc_violation", "controls"),
    ]


def test_a_finding_id_is_taken_once() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    with pytest.raises(AlarmError, match="already ingested"):
        manager.ingest(finding(1), sim_time=1.0)
    assert manager.state().totals.ingested == 1


def test_t_alarm_2_four_transitions_in_sixty_seconds_set_chattering() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    manager.clear(KEY, sim_time=10.0)
    manager.ingest(finding(2), sim_time=20.0)
    state = manager.clear(KEY, sim_time=30.0)
    assert (state.rows[0].transitions, state.rows[0].chattering) == (3, False)

    state = manager.ingest(finding(3), sim_time=40.0)
    assert (state.rows[0].transitions, state.rows[0].chattering) == (4, True)
    assert state.rows[0].active


def test_chattering_ends_when_the_transitions_leave_the_window() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    manager.clear(KEY, sim_time=10.0)
    manager.ingest(finding(2), sim_time=20.0)
    manager.clear(KEY, sim_time=30.0)
    manager.ingest(finding(3), sim_time=40.0)

    assert manager.advance(sim_time=69.0).rows[0].chattering
    state = manager.advance(sim_time=70.0)
    assert (state.rows[0].transitions, state.rows[0].chattering) == (3, False)


def test_a_first_finding_and_a_repeated_clear_are_not_transitions() -> None:
    manager = AlarmManager()
    state = manager.ingest(finding(1), sim_time=0.0)
    assert state.rows[0].transitions == 0

    manager.clear(KEY, sim_time=5.0)
    state = manager.clear(KEY, sim_time=6.0)
    assert state.rows[0].transitions == 1
    assert not state.rows[0].active
    assert state.totals.ingested == 1


def test_a_clear_of_a_key_with_no_finding_is_refused() -> None:
    with pytest.raises(AlarmError, match="has no finding"):
        AlarmManager().clear(KEY, sim_time=1.0)


def test_a_chattering_row_sorts_below_a_stable_row_of_its_severity() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1, entity="ST-1"), sim_time=0.0)
    manager.ingest(finding(2, entity="ST-2"), sim_time=1.0)
    manager.clear(KEY, sim_time=10.0)
    manager.ingest(finding(3, entity="ST-1"), sim_time=20.0)
    manager.clear(KEY, sim_time=30.0)
    state = manager.ingest(finding(4, entity="ST-1"), sim_time=40.0)

    assert [(row.entity_id, row.chattering) for row in state.rows] == [
        ("ST-2", False),
        ("ST-1", True),
    ]


def test_rows_sort_by_severity_then_newest_first_then_id() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1, entity="A", severity="low"), sim_time=0.0)
    manager.ingest(finding(2, entity="B", severity="critical"), sim_time=1.0)
    manager.ingest(finding(3, entity="C", severity="low"), sim_time=2.0)
    manager.ingest(finding(4, entity="D", severity="low"), sim_time=2.0)
    state = manager.ingest(finding(5, entity="E", severity="info"), sim_time=3.0)
    assert [row.finding_id for row in state.rows] == ["f-002", "f-003", "f-004", "f-001", "f-005"]


def test_t_alarm_3_the_rolling_rate_matches_exact_rational_arithmetic() -> None:
    manager = AlarmManager()
    step = Fraction(97, 3)
    window = Fraction(600)
    times = [step * index for index in range(41)]

    for index, at in enumerate(times):
        manager.ingest(finding(index, entity=f"ST-{index}"), sim_time=float(at))
        for query in (at, at + 16):
            expected = sum(1 for earlier in times[: index + 1] if earlier > query - window)
            rate = manager.rate_per_10min(sim_time=float(query), role="controls")
            assert math.isclose(rate, float(Fraction(expected)), rel_tol=0.0, abs_tol=1e-9)

    assert manager.rate_per_10min(sim_time=float(times[-1]), role="controls") == 19.0


def test_the_rate_window_is_open_at_its_old_end() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    assert RATE_WINDOW_SECONDS == 600.0
    assert manager.rate_per_10min(sim_time=599.999, role="controls") == 1.0
    assert manager.rate_per_10min(sim_time=600.0, role="controls") == 0.0


def test_a_rate_query_does_not_move_the_clock() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=10.0)
    manager.rate_per_10min(sim_time=5_000.0, role="controls")
    assert manager.sim_time == 10.0
    assert manager.ingest(finding(2), sim_time=11.0).totals.ingested == 2


def test_each_role_is_metered_from_the_kinds_routed_to_it() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1, kind="spc_violation", entity="A"), sim_time=0.0)
    manager.ingest(finding(2, kind="fleet_health", entity="B"), sim_time=1.0)
    state = manager.ingest(finding(3, kind="safety", entity="C"), sim_time=2.0)

    assert manager.rates_per_10min(sim_time=2.0) == {
        "controls": 2.0,
        "picker": 0.0,
        "supervisor": 1.0,
    }
    assert list(state.rates) == ["controls", "picker", "supervisor"]
    assert state.aggregate == RoleRate(rate_per_10min=3.0, flooding=False)


def test_a_rate_for_a_role_that_is_not_configured_is_refused() -> None:
    with pytest.raises(AlarmError, match="not configured"):
        AlarmManager().rate_per_10min(sim_time=0.0, role="planner")


@pytest.mark.parametrize("bad", [-1.0, math.nan, math.inf])
def test_a_time_that_is_not_finite_and_at_or_after_zero_is_refused(bad: float) -> None:
    with pytest.raises(AlarmError, match="finite time"):
        AlarmManager().ingest(finding(1), sim_time=bad)


def test_time_does_not_run_backward() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=50.0)
    with pytest.raises(AlarmError, match="does not run backward"):
        manager.ingest(finding(2), sim_time=49.0)
    with pytest.raises(AlarmError, match="does not run backward"):
        manager.rate_per_10min(sim_time=49.0, role="controls")


def flood_of(count: int, *, spacing: float = 15.0) -> tuple[AlarmManager, list[AlarmState]]:
    manager = AlarmManager()
    states = [
        manager.ingest(
            finding(index, entity=f"ST-{index % 4}", rule=f"rule_{index}"),
            sim_time=index * spacing,
        )
        for index in range(count)
    ]
    return manager, states


def test_a_role_floods_above_the_threshold_and_not_at_it() -> None:
    manager, states = flood_of(11)

    at_threshold = states[9]
    assert at_threshold.rates["controls"] == RoleRate(rate_per_10min=10.0, flooding=False)
    assert at_threshold.flooding_roles == ()
    assert at_threshold.groups == ()
    assert at_threshold.totals.visible_rows == 10

    above = states[10]
    assert above.rates["controls"] == RoleRate(rate_per_10min=11.0, flooding=True)
    assert above.flooding_roles == ("controls",)
    assert above.aggregate.flooding
    assert (above.totals.grouped_rows, above.totals.visible_rows) == (11, 0)

    verdict = manager.flood(sim_time=150.0, role="controls")
    assert (verdict.rate_per_10min, verdict.flood_threshold_per_10min, verdict.flooding) == (
        11.0,
        10,
        True,
    )
    assert [role for role, each in manager.floods(sim_time=150.0).items() if each.flooding] == [
        "controls"
    ]


def test_forty_findings_in_ten_minutes_flood_at_the_eleventh_and_lose_nothing() -> None:
    _, states = flood_of(40)
    first_flood = next(index for index, state in enumerate(states) if state.flooding_roles)
    assert first_flood == 10
    for index, state in enumerate(states):
        assert state.totals.ingested == index + 1 == sum(row.count for row in state.rows)
    assert states[-1].rates["controls"].rate_per_10min == 40.0


def test_a_flood_groups_only_the_rows_of_the_flooding_role() -> None:
    manager, _ = flood_of(11)
    state = manager.ingest(finding(900, kind="safety", entity="DOCK-1"), sim_time=151.0)
    assert row_of(state, "f-900").display_state == "visible"
    assert state.totals.grouped_rows == 11
    assert all("f-900" not in group.finding_ids for group in state.groups)


def test_a_flood_ends_when_the_window_rolls_past_it() -> None:
    manager, _ = flood_of(11)
    still = manager.advance(sim_time=600.0)
    assert still.rates["controls"].rate_per_10min == 10.0
    assert still.flooding_roles == ()
    assert still.groups == ()
    assert still.totals.visible_rows == 11


def test_group_members_sort_by_severity_then_first_time_then_id() -> None:
    config = AlarmConfig(flood_threshold_per_10min=2, group_by=("entity_ref",))
    manager = AlarmManager(config)
    manager.ingest(finding(1, rule="r1", severity="low"), sim_time=0.0)
    manager.ingest(finding(2, rule="r2", severity="critical"), sim_time=1.0)
    manager.ingest(finding(3, rule="r3", severity="low"), sim_time=1.0)
    state = manager.ingest(finding(4, rule="r4", entity="ST-2", severity="high"), sim_time=2.0)

    assert [group.entity_id for group in state.groups] == ["ST-1", "ST-2"]
    first = state.groups[0]
    assert first.finding_ids == ("f-002", "f-001", "f-003")
    assert first.member_count == 3
    assert first.severity_histogram == {"critical": 1, "high": 0, "medium": 0, "low": 2, "info": 0}
    assert list(first.severity_histogram) == sorted(
        ALARM_SEVERITY_RANK, key=ALARM_SEVERITY_RANK.__getitem__
    )
    assert (first.entity_kind, first.kind, first.rule_id) == ("station", None, None)
    assert first.roles == ("controls",)


def test_the_default_grouping_is_one_group_per_entity_kind_and_rule() -> None:
    manager, states = flood_of(11)
    state = states[-1]
    assert len(state.groups) == 11
    assert {group.member_count for group in state.groups} == {1}
    assert all(group.rule_id and group.kind == "spc_violation" for group in state.groups)
    assert manager.config.group_by == ("entity_ref", "kind", "rule_id")


def test_t_alarm_4_shelving_needs_a_reason_sets_expiry_and_returns_at_expiry() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=100.0)

    with pytest.raises(AlarmError, match="needs a reason"):
        manager.shelve(KEY, until_sim_time=400.0, reason="  ", actor="operator-1")

    state = manager.shelve(KEY, until_sim_time=400.0, reason="sensor swap", actor="operator-1")
    assert [(entry.key, entry.until_sim_time) for entry in state.shelved] == [(KEY, 400.0)]
    assert state.shelved[0].shelved_at_sim_time == 100.0
    assert state.rows[0].display_state == "shelved"
    assert (state.totals.shelved_rows, state.totals.visible_rows) == (1, 0)

    assert manager.advance(sim_time=399.9).rows[0].display_state == "shelved"

    state = manager.advance(sim_time=400.0)
    assert state.shelved == ()
    assert (state.rows[0].display_state, state.rows[0].returned_from_shelf) == ("visible", True)
    assert [(line.action, line.sim_time, line.actor) for line in manager.audit] == [
        ("shelved", 100.0, "operator-1"),
        ("expired", 400.0, None),
    ]


def test_an_expiry_noticed_late_is_recorded_at_its_own_time() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    manager.shelve(KEY, until_sim_time=60.0, reason="known noise", actor="operator-1")
    manager.ingest(finding(2, entity="ST-2"), sim_time=500.0)
    assert manager.audit[-1].action == "expired"
    assert manager.audit[-1].sim_time == 60.0


def test_a_finding_on_a_shelved_key_is_kept_and_stays_off_the_rate() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    manager.shelve(KEY, until_sim_time=300.0, reason="known noise", actor="operator-1")
    manager.ingest(finding(2), sim_time=10.0)
    state = manager.ingest(finding(3), sim_time=100.0)

    assert state.totals.ingested == 3
    assert sorted((row.count, row.display_state) for row in state.rows) == [
        (1, "shelved"),
        (2, "shelved"),
    ]
    assert state.rates["controls"].rate_per_10min == 1.0

    state = manager.advance(sim_time=300.0)
    assert all(row.returned_from_shelf and row.display_state == "visible" for row in state.rows)


def test_a_shelf_is_bounded_and_ends_after_now() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=100.0)
    with pytest.raises(AlarmError, match="more than shelve_max_seconds"):
        manager.shelve(KEY, until_sim_time=100.0 + 28_801, reason="r", actor="a")
    with pytest.raises(AlarmError, match="not after the current time"):
        manager.shelve(KEY, until_sim_time=100.0, reason="r", actor="a")
    with pytest.raises(AlarmError, match="not after the current time"):
        manager.shelve(KEY, until_sim_time=math.nan, reason="r", actor="a")
    with pytest.raises(AlarmError, match="actor is blank"):
        manager.shelve(KEY, until_sim_time=200.0, reason="r", actor=" ")
    with pytest.raises(AlarmError, match="has no finding"):
        manager.shelve(
            AlarmKey("r", "station", "nowhere"), until_sim_time=200.0, reason="r", actor="a"
        )
    assert manager.shelve(KEY, until_sim_time=100.0 + 28_800, reason="r", actor="a").shelved
    with pytest.raises(AlarmError, match="already on the shelf"):
        manager.shelve(KEY, until_sim_time=300.0, reason="r", actor="a")
    assert [line.action for line in manager.audit] == ["shelved"]


def test_unshelving_by_hand_returns_the_rows_without_the_marker() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    manager.shelve(KEY, until_sim_time=300.0, reason="sensor swap", actor="operator-1")
    manager.advance(sim_time=40.0)

    with pytest.raises(AlarmError, match="actor is blank"):
        manager.unshelve(KEY, actor="")
    state = manager.unshelve(KEY, actor="operator-2")
    assert (state.rows[0].display_state, state.rows[0].returned_from_shelf) == ("visible", False)
    assert [(line.action, line.sim_time, line.actor, line.reason) for line in manager.audit] == [
        ("shelved", 0.0, "operator-1", "sensor swap"),
        ("unshelved", 40.0, "operator-2", "sensor swap"),
    ]
    with pytest.raises(AlarmError, match="not on the shelf"):
        manager.unshelve(KEY, actor="operator-2")
    assert manager.advance(sim_time=300.0).rows[0].returned_from_shelf is False


def test_shelving_again_resets_the_returned_marker() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    manager.shelve(KEY, until_sim_time=10.0, reason="r", actor="a")
    assert manager.advance(sim_time=10.0).rows[0].returned_from_shelf
    state = manager.shelve(KEY, until_sim_time=20.0, reason="r", actor="a")
    assert state.rows[0].returned_from_shelf is False


def test_a_reason_is_optional_when_the_config_says_so() -> None:
    manager = AlarmManager(AlarmConfig(shelve_reason_required=False))
    manager.ingest(finding(1), sim_time=0.0)
    assert manager.shelve(KEY, until_sim_time=10.0, reason="", actor="a").shelved[0].reason == ""


def test_a_shelved_row_is_shelved_and_not_grouped_during_a_flood() -> None:
    manager = AlarmManager(AlarmConfig(flood_threshold_per_10min=1))
    manager.ingest(finding(1, entity="ST-1"), sim_time=0.0)
    manager.shelve(KEY, until_sim_time=500.0, reason="r", actor="a")
    manager.ingest(finding(2, entity="ST-2"), sim_time=1.0)
    state = manager.ingest(finding(3, entity="ST-3"), sim_time=2.0)
    assert state.flooding_roles == ("controls",)
    assert (state.totals.shelved_rows, state.totals.grouped_rows) == (1, 2)


def test_a_rule_muted_by_design_makes_no_row_and_is_counted() -> None:
    config = AlarmConfig(suppressed_rules={"we_1": "sensor in commissioning", "a_rule": "noisy"})
    manager = AlarmManager(config)
    manager.ingest(finding(1, rule="we_1"), sim_time=0.0)
    manager.ingest(finding(2, rule="we_1"), sim_time=1.0)
    state = manager.ingest(finding(3, rule="nelson_2"), sim_time=2.0)

    assert [(each.rule_id, each.reason, each.held_back) for each in state.suppressed_by_design] == [
        ("a_rule", "noisy", 0),
        ("we_1", "sensor in commissioning", 2),
    ]
    assert (state.totals.ingested, state.totals.rows) == (1, 1)
    assert state.rates["controls"].rate_per_10min == 1.0


def test_the_default_config_is_the_block_of_the_design() -> None:
    config = AlarmConfig()
    assert config.roles == ("controls", "picker", "supervisor")
    assert sorted(config.routing) == sorted(ALARM_FINDING_KINDS)
    assert (config.target_rate_per_10min, config.flood_threshold_per_10min) == (1, 10)
    assert (config.dedupe_window_seconds, config.chatter_transitions) == (30, 3)
    assert (config.chatter_window_seconds, config.shelve_max_seconds) == (60, 28_800)
    assert config.shelve_reason_required


def test_roles_are_sorted_on_load_and_unique() -> None:
    routing = dict.fromkeys(ALARM_FINDING_KINDS, "b")
    assert AlarmConfig.model_validate({"roles": ["c", "a", "b"], "routing": routing}).roles == (
        "a",
        "b",
        "c",
    )
    with pytest.raises(ValidationError, match="listed twice"):
        AlarmConfig.model_validate({"roles": ["a", "b", "a"], "routing": routing})
    with pytest.raises(ValidationError, match="roles is empty"):
        AlarmConfig.model_validate({"roles": [], "routing": routing})


def test_routing_covers_every_kind_and_names_only_roles() -> None:
    routing: dict[str, Any] = dict.fromkeys(ALARM_FINDING_KINDS, "controls")
    del routing["twin_divergence"]
    with pytest.raises(ValidationError, match="no row for kind 'twin_divergence'"):
        AlarmConfig.model_validate({"routing": routing})

    routing["twin_divergence"] = "planner"
    with pytest.raises(ValidationError, match="'planner', which is not a role"):
        AlarmConfig.model_validate({"routing": routing})

    routing["twin_divergence"] = "controls"
    routing["weather"] = "controls"
    with pytest.raises(ValidationError):
        AlarmConfig.model_validate({"routing": routing})


def test_the_target_is_at_or_below_the_flood_line() -> None:
    assert AlarmConfig(target_rate_per_10min=10).target_rate_per_10min == 10
    with pytest.raises(ValidationError, match="is above"):
        AlarmConfig(target_rate_per_10min=11)


def test_a_shelf_limit_above_eight_hours_warns_and_above_a_day_is_refused() -> None:
    with pytest.warns(UserWarning, match="above 8 hours"):
        assert AlarmConfig(shelve_max_seconds=28_801).shelve_max_seconds == 28_801
    with pytest.raises(ValidationError):
        AlarmConfig(shelve_max_seconds=86_401)
    with pytest.raises(ValidationError):
        AlarmConfig(shelve_max_seconds=59)


def test_group_by_and_suppressed_rules_are_checked() -> None:
    with pytest.raises(ValidationError, match="names a field twice"):
        AlarmConfig(group_by=("kind", "kind"))
    with pytest.raises(ValidationError, match="group_by is empty"):
        AlarmConfig(group_by=())
    with pytest.raises(ValidationError, match="has no reason"):
        AlarmConfig(suppressed_rules={"we_1": " "})


def test_a_state_that_breaks_v9_cannot_be_built() -> None:
    manager = AlarmManager()
    manager.ingest(finding(1), sim_time=0.0)
    good = manager.ingest(finding(2), sim_time=1.0).model_dump()

    lost = {**good, "totals": {**good["totals"], "ingested": 3}}
    with pytest.raises(ValidationError, match="V9a"):
        AlarmState.model_validate(lost)

    misplaced = {**good, "totals": {**good["totals"], "visible_rows": 0, "shelved_rows": 1}}
    with pytest.raises(ValidationError, match="V9b"):
        AlarmState.model_validate(misplaced)

    assert AlarmState.model_validate(good).totals == AlarmTotals(
        ingested=2, rows=1, visible_rows=1, grouped_rows=0, shelved_rows=0
    )


def test_a_row_that_breaks_v8_cannot_be_built() -> None:
    manager = AlarmManager()
    row = manager.ingest(finding(1), sim_time=5.0).rows[0].model_dump()
    with pytest.raises(ValidationError, match="V8"):
        AlarmRow.model_validate({**row, "first_sim_time": 6.0})
    with pytest.raises(ValidationError):
        AlarmRow.model_validate({**row, "count": 0})


def test_the_same_calls_give_the_same_state_bytes() -> None:
    def run() -> str:
        manager, _ = flood_of(14)
        manager.clear(AlarmKey("rule_3", "station", "ST-3"), sim_time=300.0)
        manager.shelve(
            AlarmKey("rule_5", "station", "ST-1"), until_sim_time=900.0, reason="r", actor="a"
        )
        return manager.advance(sim_time=320.0).model_dump_json()

    assert run() == run()


RULES = ("r0", "r1", "r2")
ENTITIES = ("E0", "E1")
SEVERITIES = tuple(ALARM_SEVERITY_RANK)

operations = st.lists(
    st.one_of(
        st.tuples(
            st.just("ingest"),
            st.sampled_from(RULES),
            st.sampled_from(ENTITIES),
            st.sampled_from(SEVERITIES),
            st.integers(min_value=0, max_value=40),
        ),
        st.tuples(
            st.just("clear"),
            st.sampled_from(RULES),
            st.sampled_from(ENTITIES),
            st.integers(min_value=0, max_value=40),
        ),
        st.tuples(
            st.just("shelve"),
            st.sampled_from(RULES),
            st.sampled_from(ENTITIES),
            st.integers(min_value=1, max_value=120),
        ),
        st.tuples(st.just("unshelve"), st.sampled_from(RULES), st.sampled_from(ENTITIES)),
        st.tuples(st.just("advance"), st.integers(min_value=0, max_value=90)),
    ),
    max_size=60,
)


@pytest.mark.property
@settings(max_examples=100, deadline=None)
@given(sequence=operations)
def test_p_finding_conservation_and_p_shelf_expiry(sequence: list[tuple[Any, ...]]) -> None:
    """Both parts of V9 hold after any operation, and no shelf outlives its expiry."""
    config = AlarmConfig(
        flood_threshold_per_10min=3,
        dedupe_window_seconds=5,
        chatter_transitions=2,
        chatter_window_seconds=20,
        shelve_max_seconds=120,
    )
    manager = AlarmManager(config)
    now = 0.0
    accepted = 0
    on_shelf: dict[AlarmKey, float] = {}

    for number, operation in enumerate(sequence):
        name = operation[0]
        try:
            if name == "ingest":
                _, rule, entity, severity, wait = operation
                now += wait
                manager.ingest(
                    finding(number, rule=rule, entity=entity, severity=severity), sim_time=now
                )
                accepted += 1
            elif name == "clear":
                _, rule, entity, wait = operation
                now += wait
                manager.clear(AlarmKey(rule, "station", entity), sim_time=now)
            elif name == "shelve":
                _, rule, entity, duration = operation
                key = AlarmKey(rule, "station", entity)
                manager.shelve(key, until_sim_time=now + duration, reason="r", actor="a")
                on_shelf[key] = now + duration
            elif name == "unshelve":
                _, rule, entity = operation
                key = AlarmKey(rule, "station", entity)
                manager.unshelve(key, actor="a")
                del on_shelf[key]
            else:
                now += operation[1]
                manager.advance(sim_time=now)
        except AlarmError:
            # A clear or a shelf action on a key with no row is refused, and the clock
            # still moved for a clear, so the manager is brought to the same time.
            manager.advance(sim_time=now)

        state = manager.state()
        assert state.sim_time == now
        assert state.totals.ingested == accepted == sum(row.count for row in state.rows)
        assert state.totals.rows == len(state.rows)
        assert state.totals.rows == (
            state.totals.visible_rows + state.totals.grouped_rows + state.totals.shelved_rows
        )
        assert all(row.count >= 1 and row.first_sim_time <= row.last_sim_time for row in state.rows)

        assert all(entry.until_sim_time > state.sim_time for entry in state.shelved)
        for key, until in [(key, until) for key, until in on_shelf.items() if until <= now]:
            del on_shelf[key]
            of_key = [row for row in state.rows if row.key == key]
            assert all(row.display_state != "shelved" for row in of_key)
            # A row that opens on the key at or after the expiry was never on the shelf.
            was_shelved = [row for row in of_key if row.first_sim_time < until]
            assert was_shelved
            assert all(row.returned_from_shelf for row in was_shelved)
        assert sorted(entry.key for entry in state.shelved) == sorted(on_shelf)
        shelved_keys = {entry.key for entry in state.shelved}
        assert all(
            (row.display_state == "shelved") == (row.key in shelved_keys) for row in state.rows
        )
