"""Unit tests for the guarded auto-persist lifecycle state machine."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.config import LayoutConfig, ReconcilerOptions, SpaceEntry
from space_reconciler.lifecycle import LifecycleState, LifecycleTracker
from space_reconciler.state import DisplayState, Rect, SpaceState, SystemSnapshot


def _snap(
    builtin_uuids: list[str],
    external_uuids: list[str] | None,
    *,
    ext_disp_uuid: str = "EXT-MON-1",
) -> SystemSnapshot:
    displays = [
        DisplayState(
            display_id=1,
            uuid="BUILTIN-MON",
            role="builtin",
            is_builtin=True,
            is_main=True,
            bounds=Rect(0.0, 0.0, 1728.0, 1117.0),
            spaces=[SpaceState(i + 1, u, 0, i == 0, 1) for i, u in enumerate(builtin_uuids)],
            current_space_id=1,
        )
    ]
    if external_uuids is not None:
        displays.append(
            DisplayState(
                display_id=2,
                uuid=ext_disp_uuid,
                role="external",
                is_builtin=False,
                is_main=False,
                bounds=Rect(-431.0, -1440.0, 2560.0, 1440.0),
                spaces=[SpaceState(10 + i, u, 0, i == 0, 1) for i, u in enumerate(external_uuids)],
                current_space_id=10,
            )
        )
    return SystemSnapshot(displays=displays, timestamp=100.0)


def _cfg(builtin: list[str], external: list[str], *, auto_persist: bool = True) -> LayoutConfig:
    return LayoutConfig(
        builtin=[SpaceEntry(u, u) for u in builtin],
        external=[SpaceEntry(u, u) for u in external],
        options=ReconcilerOptions(
            auto_persist_layout=auto_persist,
            auto_persist_debounce_seconds=5.0,
            post_event_cooldown_seconds=15.0,
        ),
    )


class LifecycleTest(unittest.TestCase):
    def test_single_display_freeze_and_attach_reconciling(self) -> None:
        tracker = LifecycleTracker()
        cfg = _cfg(["B1", "B2"], ["E1", "E2"])
        single = _snap(["B1", "B2", "E1", "E2"], None)

        self.assertEqual(tracker.on_snapshot_observed(single, now=10.0), LifecycleState.SINGLE_DISPLAY)
        ok, reason = tracker.evaluate_auto_persist(
            single, cfg, disabled=False, screen_locked=False, now=100.0
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "requires_2_displays")

        dual_scrambled = _snap(["B1", "B2", "E1", "E2"], ["BLANK"])
        self.assertEqual(tracker.on_snapshot_observed(dual_scrambled, now=110.0), LifecycleState.RECONCILING)
        ok, reason = tracker.evaluate_auto_persist(
            dual_scrambled, cfg, disabled=False, screen_locked=False, now=150.0
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "state_reconciling")

    def test_failed_restore_enters_dirty_wait_and_blocks_auto_persist(self) -> None:
        tracker = LifecycleTracker()
        cfg = _cfg(["B1"], ["E1", "E2"])
        dual_scrambled = _snap(["B1", "E1"], ["E2"])

        tracker.on_snapshot_observed(dual_scrambled, now=10.0)
        tracker.on_reconcile_started(now=12.0)
        state = tracker.on_reconcile_finished(success=False, aligned=False, now=14.0)
        self.assertEqual(state, LifecycleState.DIRTY_WAIT)

        ok, reason = tracker.evaluate_auto_persist(
            dual_scrambled, cfg, disabled=False, screen_locked=False, now=100.0
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "state_dirty_wait")

        # Explicit save clears DIRTY_WAIT into STABLE_DUAL_DISPLAY.
        self.assertEqual(tracker.on_explicit_save(dual_scrambled, now=105.0), LifecycleState.STABLE_DUAL_DISPLAY)

    def test_cooldown_and_debounce_then_auto_persist(self) -> None:
        tracker = LifecycleTracker()
        cfg = _cfg(["B1"], ["E1", "E2"])
        aligned = _snap(["B1"], ["E1", "E2"])

        tracker.on_snapshot_observed(aligned, now=10.0)
        tracker.on_reconcile_finished(success=True, aligned=True, now=20.0)
        self.assertEqual(tracker.state, LifecycleState.STABLE_DUAL_DISPLAY)

        # User intentionally swaps E1 and E2.
        edited = _snap(["B1"], ["E2", "E1"])

        # Cooldown (< 15s since event at t=20.0) blocks auto-persist.
        ok, reason = tracker.evaluate_auto_persist(
            edited, cfg, disabled=False, screen_locked=False, now=34.9
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "post_event_cooldown")

        # Past cooldown (t=35.0): first observation starts 5s debounce.
        ok, reason = tracker.evaluate_auto_persist(
            edited, cfg, disabled=False, screen_locked=False, now=35.0
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "debounce_started")

        # Still waiting at +4.9s.
        ok, reason = tracker.evaluate_auto_persist(
            edited, cfg, disabled=False, screen_locked=False, now=39.9
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "debounce_waiting")

        # Ready at +5.0s!
        ok, reason = tracker.evaluate_auto_persist(
            edited, cfg, disabled=False, screen_locked=False, now=40.0
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "auto_persist_ready")

    def test_disabled_locked_wake_and_monitor_swap_guards(self) -> None:
        tracker = LifecycleTracker()
        cfg = _cfg(["B1"], ["E1", "E2"])
        aligned = _snap(["B1"], ["E1", "E2"])
        edited = _snap(["B1"], ["E2", "E1"])

        tracker.on_snapshot_observed(aligned, now=0.0)
        tracker.on_reconcile_finished(success=True, aligned=True, now=0.0)

        # Start debounce, then verify DISABLED and screen_locked reset/block it.
        tracker.evaluate_auto_persist(edited, cfg, disabled=False, screen_locked=False, now=20.0)
        ok, reason = tracker.evaluate_auto_persist(
            edited, cfg, disabled=True, screen_locked=False, now=26.0
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "disabled")

        ok, reason = tracker.evaluate_auto_persist(
            edited, cfg, disabled=False, screen_locked=True, now=26.0
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "screen_locked")

        # Because pending was reset, re-evaluating starts debounce fresh instead of firing immediately.
        ok, reason = tracker.evaluate_auto_persist(
            edited, cfg, disabled=False, screen_locked=False, now=26.0
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "debounce_started")

        # Wake/unlock forces RECONCILING.
        self.assertEqual(tracker.on_wake_or_unlock(now=30.0), LifecycleState.RECONCILING)

        # Monitor UUID swap forces RECONCILING.
        tracker.on_reconcile_finished(success=True, aligned=True, now=35.0)
        swapped = _snap(["B1"], ["E1", "E2"], ext_disp_uuid="EXT-MON-2")
        self.assertEqual(tracker.on_snapshot_observed(swapped, now=40.0), LifecycleState.RECONCILING)

    def test_on_single_display_and_attach_from_dirty_wait(self) -> None:
        tracker = LifecycleTracker()
        dual = _snap(["B1"], ["E1"], ext_disp_uuid="EXT-MON-1")
        tracker.on_snapshot_observed(dual, now=10.0)
        self.assertEqual(tracker.external_display_uuid, "EXT-MON-1")

        # on_single_display transitions to SINGLE_DISPLAY and clears external_display_uuid.
        self.assertEqual(tracker.on_single_display(now=15.0), LifecycleState.SINGLE_DISPLAY)
        self.assertIsNone(tracker.external_display_uuid)

        # Attaching an external display (None -> EXT-MON-1) from DIRTY_WAIT transitions to RECONCILING.
        tracker.on_reconcile_finished(success=False, aligned=False, now=20.0)
        self.assertEqual(tracker.state, LifecycleState.DIRTY_WAIT)
        self.assertIsNone(tracker.external_display_uuid)
        self.assertEqual(tracker.on_snapshot_observed(dual, now=25.0), LifecycleState.RECONCILING)
        self.assertEqual(tracker.external_display_uuid, "EXT-MON-1")

    def test_stable_dual_display_with_unknown_ext_uuid_binds_without_demotion(self) -> None:
        tracker = LifecycleTracker()
        dual = _snap(["B1"], ["E1"], ext_disp_uuid="EXT-MON-1")
        # Reconcile succeeds (e.g. startup or hotkey restore) before first poll records external_display_uuid.
        self.assertEqual(
            tracker.on_reconcile_finished(success=True, aligned=True, now=10.0),
            LifecycleState.STABLE_DUAL_DISPLAY,
        )
        self.assertIsNone(tracker.external_display_uuid)

        # First poll binds external_display_uuid while keeping STABLE_DUAL_DISPLAY and last_event_ts intact.
        self.assertEqual(tracker.on_snapshot_observed(dual, now=12.0), LifecycleState.STABLE_DUAL_DISPLAY)
        self.assertEqual(tracker.external_display_uuid, "EXT-MON-1")
        self.assertEqual(tracker.last_event_ts, 10.0)

        # A subsequent swap to a different external monitor still transitions to RECONCILING.
        swapped = _snap(["B1"], ["E1"], ext_disp_uuid="EXT-MON-2")
        self.assertEqual(tracker.on_snapshot_observed(swapped, now=20.0), LifecycleState.RECONCILING)
        self.assertEqual(tracker.external_display_uuid, "EXT-MON-2")


if __name__ == "__main__":
    unittest.main()
