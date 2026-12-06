"""Unit tests for the pure LIS reconciliation planner."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.config import LayoutConfig, ReconcilerOptions, SpaceEntry
from space_reconciler.planner import (
    DeleteEmptySpace,
    MoveSpaceToDisplay,
    ReorderSpaceOnDisplay,
    build_plan,
)
from space_reconciler.state import DisplayState, Rect, SpaceState, SystemSnapshot


def _sp(sid: int, uuid: str, *, stype: int = 0, wins: int = 1, current: bool = False) -> SpaceState:
    return SpaceState(space_id=sid, uuid=uuid, space_type=stype, is_current=current, user_window_count=wins)


def _snap(
    builtin_spaces: list[SpaceState],
    external_spaces: list[SpaceState] | None,
    extra_displays: int = 0,
) -> SystemSnapshot:
    displays = [
        DisplayState(
            display_id=1,
            uuid="BUILTIN",
            role="builtin",
            is_builtin=True,
            is_main=True,
            bounds=Rect(0.0, 0.0, 1728.0, 1117.0),
            spaces=builtin_spaces,
            current_space_id=builtin_spaces[0].space_id if builtin_spaces else None,
        )
    ]
    if external_spaces is not None:
        displays.append(
            DisplayState(
                display_id=2,
                uuid="EXT1",
                role="external",
                is_builtin=False,
                is_main=False,
                bounds=Rect(-431.0, -1440.0, 2560.0, 1440.0),
                spaces=external_spaces,
                current_space_id=external_spaces[0].space_id if external_spaces else None,
            )
        )
    for i in range(extra_displays):
        displays.append(
            DisplayState(
                display_id=3 + i,
                uuid=f"EXT{2 + i}",
                role="external",
                is_builtin=False,
                is_main=False,
                bounds=Rect(2560.0 * (i + 1), -1440.0, 2560.0, 1440.0),
                spaces=[_sp(900 + i, f"EXTRA-{i}", wins=0)],
                current_space_id=900 + i,
            )
        )
    return SystemSnapshot(displays=displays, timestamp=1700000000.0)


def _cfg(
    builtin: list[str],
    external: list[str],
    *,
    delete_empty: bool = True,
) -> LayoutConfig:
    return LayoutConfig(
        builtin=[SpaceEntry(u, u) for u in builtin],
        external=[SpaceEntry(u, u) for u in external],
        options=ReconcilerOptions(delete_extra_empty_external_spaces=delete_empty),
    )


def _apply_plan(snap: SystemSnapshot, steps: list[object]) -> dict[str, list[str]]:
    state = {
        d.role: list(d.spaces)
        for d in snap.displays
    }
    for step in steps:
        if isinstance(step, MoveSpaceToDisplay):
            src = state[step.src_role]
            assert len(src) > 1, "violated >=1 Space invariant"
            idx = next(i for i, s in enumerate(src) if s.uuid.upper() == step.space_uuid)
            state[step.dst_role].append(src.pop(idx))
        elif isinstance(step, DeleteEmptySpace):
            arr = state[step.role]
            assert len(arr) > 1
            idx = next(i for i, s in enumerate(arr) if s.uuid.upper() == step.space_uuid)
            assert arr[idx].user_window_count == 0
            arr.pop(idx)
        elif isinstance(step, ReorderSpaceOnDisplay):
            arr = state[step.role]
            item = arr.pop(step.src_index)
            assert item.uuid.upper() == step.space_uuid
            arr.insert(step.target_index, item)
    return {role: [s.uuid.upper() for s in arr] for role, arr in state.items()}


class PlannerTest(unittest.TestCase):
    def test_already_aligned_noop(self) -> None:
        snap = _snap(
            [_sp(3, "B1"), _sp(4, "B2")],
            [_sp(5, "E1"), _sp(6, "E2"), _sp(7, "E3"), _sp(294, "E4")],
        )
        cfg = _cfg(["B1", "B2"], ["E1", "E2", "E3", "E4"])
        plan = build_plan(snap, cfg)
        self.assertTrue(plan.already_aligned)
        self.assertEqual(plan.reason, "already_aligned")
        self.assertEqual(plan.steps, [])

    def test_new_external_monitor_blank_space_scenario(self) -> None:
        # All 6 tracked Spaces collapsed on builtin; newly connected external monitor has 1 empty Space.
        snap = _snap(
            [_sp(3, "B1"), _sp(4, "B2"), _sp(5, "E1"), _sp(6, "E2"), _sp(7, "E3"), _sp(294, "E4")],
            [_sp(300, "BLANK", wins=0)],
        )
        cfg = _cfg(["B1", "B2"], ["E1", "E2", "E3", "E4"])
        plan = build_plan(snap, cfg)
        self.assertFalse(plan.already_aligned)

        moves = [s for s in plan.steps if isinstance(s, MoveSpaceToDisplay)]
        deletes = [s for s in plan.steps if isinstance(s, DeleteEmptySpace)]
        reorders = [s for s in plan.steps if isinstance(s, ReorderSpaceOnDisplay)]
        self.assertEqual(len(moves), 4)
        self.assertEqual(deletes, [DeleteEmptySpace("BLANK", "external")])
        self.assertEqual(reorders, [])

        final = _apply_plan(snap, plan.steps)
        self.assertEqual(final["builtin"], ["B1", "B2"])
        self.assertEqual(final["external"], ["E1", "E2", "E3", "E4"])

    def test_live_scramble_294_5_6_7_uses_single_lis_move(self) -> None:
        snap = _snap(
            [_sp(3, "B1"), _sp(4, "B2")],
            [_sp(294, "E294"), _sp(5, "E5"), _sp(6, "E6"), _sp(7, "E7")],
        )
        cfg = _cfg(["B1", "B2"], ["E5", "E6", "E7", "E294"])
        plan = build_plan(snap, cfg)
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(
            plan.steps[0],
            ReorderSpaceOnDisplay(space_uuid="E294", role="external", src_index=0, target_index=3),
        )
        final = _apply_plan(snap, plan.steps)
        self.assertEqual(final["external"], ["E5", "E6", "E7", "E294"])

    def test_reversed_external_spaces(self) -> None:
        snap = _snap(
            [_sp(3, "B1"), _sp(4, "B2")],
            [_sp(4, "E4"), _sp(3, "E3"), _sp(2, "E2"), _sp(1, "E1")],
        )
        cfg = _cfg(["B1", "B2"], ["E1", "E2", "E3", "E4"])
        plan = build_plan(snap, cfg)
        self.assertEqual(len(plan.steps), 3)
        final = _apply_plan(snap, plan.steps)
        self.assertEqual(final["external"], ["E1", "E2", "E3", "E4"])

    def test_occupied_untracked_space_never_deleted_and_parked_right(self) -> None:
        snap = _snap(
            [_sp(3, "B1"), _sp(4, "B2")],
            [_sp(99, "ADHOC", wins=2), _sp(5, "E1"), _sp(6, "E2")],
        )
        cfg = _cfg(["B1", "B2"], ["E1", "E2"], delete_empty=True)
        plan = build_plan(snap, cfg)
        self.assertFalse(any(isinstance(s, DeleteEmptySpace) for s in plan.steps))
        final = _apply_plan(snap, plan.steps)
        self.assertEqual(final["external"], ["E1", "E2", "ADHOC"])

    def test_allow_delete_empty_false_preserves_empty_space(self) -> None:
        snap = _snap(
            [_sp(3, "B1"), _sp(4, "B2")],
            [_sp(300, "BLANK", wins=0), _sp(5, "E1"), _sp(6, "E2")],
        )
        cfg = _cfg(["B1", "B2"], ["E1", "E2"], delete_empty=True)
        plan = build_plan(snap, cfg, allow_delete_empty=False)
        self.assertFalse(any(isinstance(s, DeleteEmptySpace) for s in plan.steps))
        final = _apply_plan(snap, plan.steps)
        self.assertEqual(final["external"], ["E1", "E2", "BLANK"])

    def test_fullscreen_spaces_untouched(self) -> None:
        snap = _snap(
            [_sp(3, "B1"), _sp(10, "FS_B", stype=4), _sp(4, "B2")],
            [_sp(6, "E2"), _sp(20, "FS_E", stype=4), _sp(5, "E1")],
        )
        cfg = _cfg(["B1", "B2"], ["E1", "E2"])
        plan = build_plan(snap, cfg)
        for step in plan.steps:
            self.assertNotIn("FS_", getattr(step, "space_uuid", ""))
        final = _apply_plan(snap, plan.steps)
        self.assertEqual([u for u in final["external"] if not u.startswith("FS_")], ["E1", "E2"])
        self.assertIn("FS_E", final["external"])

    def test_one_space_invariant_swap_patterns(self) -> None:
        # 1 vs 2 swapped: must move B1 off external first before E1 leaves builtin.
        snap_1_2 = _snap([_sp(1, "E1")], [_sp(2, "E2"), _sp(3, "B1")])
        cfg = _cfg(["B1"], ["E1", "E2"])
        plan_1_2 = build_plan(snap_1_2, cfg)
        self.assertEqual(
            plan_1_2.steps[0],
            MoveSpaceToDisplay("B1", src_role="external", dst_role="builtin"),
        )
        final = _apply_plan(snap_1_2, plan_1_2.steps)
        self.assertEqual(final["builtin"], ["B1"])
        self.assertEqual(final["external"], ["E1", "E2"])

        # 1 vs 1 deadlock: emits warning and zero invalid transfers.
        snap_1_1 = _snap([_sp(1, "E1")], [_sp(2, "B1")])
        plan_1_1 = build_plan(snap_1_1, _cfg(["B1"], ["E1"]))
        self.assertFalse(plan_1_1.already_aligned)
        self.assertEqual(plan_1_1.reason, "blocked_invariant")
        self.assertTrue(plan_1_1.warnings)
        self.assertEqual(plan_1_1.steps, [])

    def test_single_and_triple_monitor_noops(self) -> None:
        cfg = _cfg(["B1"], ["E1"])
        plan1 = build_plan(_snap([_sp(1, "B1")], None), cfg)
        self.assertEqual(plan1.reason, "requires_2_displays")
        self.assertFalse(plan1.already_aligned)
        self.assertEqual(plan1.steps, [])

        plan3 = build_plan(_snap([_sp(1, "B1")], [_sp(2, "E1")], extra_displays=1), cfg)
        self.assertEqual(plan3.reason, "requires_2_displays")
        self.assertFalse(plan3.already_aligned)
        self.assertEqual(plan3.steps, [])

    def test_missing_saved_uuids_handled_gracefully(self) -> None:
        # Partial match: E3 closed earlier, remaining spaces still reconcile cleanly.
        snap = _snap([_sp(3, "B1")], [_sp(6, "E2"), _sp(5, "E1")])
        cfg = _cfg(["B1", "B2_GONE"], ["E1", "E2", "E3_GONE"])
        plan = build_plan(snap, cfg)
        final = _apply_plan(snap, plan.steps)
        self.assertEqual(final["external"], ["E1", "E2"])

        # Zero matches: returns no_tracked_spaces_found.
        snap_none = _snap([_sp(10, "X1")], [_sp(11, "Y1")])
        plan_none = build_plan(snap_none, cfg)
        self.assertEqual(plan_none.reason, "no_tracked_spaces_found")
        self.assertEqual(plan_none.steps, [])

    def test_lis_prefers_keeping_active_space_stationary(self) -> None:
        cfg = _cfg(["B1", "B2"], ["E1", "E2", "E3", "E4"])
        # When E4 is active at [2] and E3 is inactive at [3], drag inactive E3 leftward instead of active E4.
        snap_active_left = _snap(
            [_sp(1, "B1", current=True), _sp(2, "B2")],
            [_sp(3, "E1"), _sp(4, "E2"), _sp(6, "E4", current=True), _sp(5, "E3")],
        )
        plan_a = build_plan(snap_active_left, cfg)
        self.assertEqual(plan_a.steps, [ReorderSpaceOnDisplay("E3", "external", 3, 2)])
        self.assertEqual(_apply_plan(snap_active_left, plan_a.steps)["external"], ["E1", "E2", "E3", "E4"])

        # When E3 is active at [3] and E4 is inactive at [2], drag inactive E4 rightward instead of active E3.
        snap_active_right = _snap(
            [_sp(1, "B1", current=True), _sp(2, "B2")],
            [_sp(3, "E1"), _sp(4, "E2"), _sp(6, "E4"), _sp(5, "E3", current=True)],
        )
        plan_b = build_plan(snap_active_right, cfg)
        self.assertEqual(plan_b.steps, [ReorderSpaceOnDisplay("E4", "external", 2, 3)])
        self.assertEqual(_apply_plan(snap_active_right, plan_b.steps)["external"], ["E1", "E2", "E3", "E4"])

    def test_cross_display_transfers_inactive_before_active(self) -> None:
        cfg = _cfg(["B1", "B2"], ["E1", "E2"])
        snap = _snap(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1", current=True), _sp(4, "E2")],
            [_sp(99, "BLANK", wins=0)],
        )
        plan = build_plan(snap, cfg)
        moves = [s for s in plan.steps if isinstance(s, MoveSpaceToDisplay)]
        self.assertEqual([m.space_uuid for m in moves], ["E2", "E1"])
        final = _apply_plan(snap, plan.steps)
        self.assertEqual(final["external"], ["E1", "E2"])


if __name__ == "__main__":
    unittest.main()
