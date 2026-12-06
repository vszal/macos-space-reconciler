"""Unit and mocked integration tests for the closed-loop reconciler."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.cli import main as cli_main
from space_reconciler.config import LayoutConfig, ReconcilerOptions, SpaceEntry, lock_file_path
from space_reconciler.mission_control import UserAbortError, compute_reorder_drop_x
from space_reconciler.reconciler import get_log_path, reconcile
from space_reconciler.state import DisplayState, Rect, SpaceState, SystemSnapshot


def _sp(sid: int, uuid: str, *, wins: int = 1, current: bool = False) -> SpaceState:
    return SpaceState(space_id=sid, uuid=uuid, space_type=0, is_current=current, user_window_count=wins)


class FakeWorld:
    """Mutable fake display/Space environment simulating Mission Control actuation."""

    def __init__(
        self,
        builtin: list[SpaceState],
        external: list[SpaceState],
        *,
        misses_before_success: int = 0,
        always_miss: bool = False,
        abort_on_call: int | None = None,
    ) -> None:
        self.spaces = {"builtin": list(builtin), "external": list(external)}
        self.session_enter_count = 0
        self.session_exit_count = 0
        self.calls = 0
        self.activated_spaces: list[tuple[str, int]] = []
        self.misses_before_success = misses_before_success
        self.always_miss = always_miss
        self.abort_on_call = abort_on_call

    def snapshot(self) -> SystemSnapshot:
        return SystemSnapshot(
            displays=[
                DisplayState(
                    1,
                    "BUILTIN",
                    "builtin",
                    True,
                    True,
                    Rect(0.0, 0.0, 1728.0, 1117.0),
                    list(self.spaces["builtin"]),
                    self.spaces["builtin"][0].space_id,
                ),
                DisplayState(
                    2,
                    "EXT",
                    "external",
                    False,
                    False,
                    Rect(-431.0, -1440.0, 2560.0, 1440.0),
                    list(self.spaces["external"]),
                    self.spaces["external"][0].space_id,
                ),
            ],
            timestamp=1700000000.0,
        )

    def factory(self, _displays: list[DisplayState]) -> FakeWorld:
        return self

    def __enter__(self) -> FakeWorld:
        self.session_enter_count += 1
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.session_exit_count += 1

    def _should_drop_event(self) -> bool:
        self.calls += 1
        if self.abort_on_call is not None and self.calls == self.abort_on_call:
            raise UserAbortError("simulated Esc key")
        if self.always_miss:
            return True
        if self.calls <= self.misses_before_success:
            return True
        return False

    def activate_space(self, disp: DisplayState, idx: int) -> None:
        self.activated_spaces.append((disp.role, idx))
        arr = self.spaces[disp.role]
        self.spaces[disp.role] = [
            SpaceState(
                space_id=sp.space_id,
                uuid=sp.uuid,
                space_type=sp.space_type,
                is_current=(i == idx),
                user_window_count=sp.user_window_count,
            )
            for i, sp in enumerate(arr)
        ]

    def move_space_to_display(self, src_disp: DisplayState, src_idx: int, dst_disp: DisplayState) -> None:
        if self._should_drop_event():
            return
        if self.spaces[src_disp.role][src_idx].is_current:
            raise AssertionError("Attempted to drag an active Space without switching away first")
        sp = self.spaces[src_disp.role].pop(src_idx)
        self.spaces[dst_disp.role].append(sp)

    def reorder_space_on_display(self, disp: DisplayState, src_idx: int, dst_idx: int) -> None:
        if self._should_drop_event():
            return
        arr = self.spaces[disp.role]
        sp = arr.pop(src_idx)
        arr.insert(dst_idx, sp)

    def delete_empty_space(self, disp: DisplayState, idx: int) -> None:
        if self._should_drop_event():
            return
        self.spaces[disp.role].pop(idx)


class ReconcilerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_backup = {
            k: os.environ.get(k)
            for k in ("SPACE_RECONCILER_CONFIG_DIR", "SPACE_RECONCILER_CACHE_DIR", "SPACE_RECONCILER_LOG_PATH")
        }
        os.environ["SPACE_RECONCILER_CONFIG_DIR"] = str(Path(self._tmp.name) / "config")
        os.environ["SPACE_RECONCILER_CACHE_DIR"] = str(Path(self._tmp.name) / "cache")
        os.environ["SPACE_RECONCILER_LOG_PATH"] = str(Path(self._tmp.name) / "logs" / "reconciler.log")

    def tearDown(self) -> None:
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _cfg(self) -> LayoutConfig:
        return LayoutConfig(
            builtin=[SpaceEntry("B1"), SpaceEntry("B2")],
            external=[SpaceEntry("E1"), SpaceEntry("E2"), SpaceEntry("E3"), SpaceEntry("E4")],
            options=ReconcilerOptions(delete_extra_empty_external_spaces=True),
        )

    def test_noop_under_50ms_never_opens_mission_control(self) -> None:
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2")],
            [_sp(3, "E1"), _sp(4, "E2"), _sp(5, "E3"), _sp(6, "E4")],
        )
        res = reconcile(
            self._cfg(),
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "noop")
        self.assertTrue(res.aligned)
        self.assertEqual(res.steps_executed, 0)
        self.assertLess(res.elapsed_ms, 50.0)
        self.assertEqual(world.session_enter_count, 0)

    def test_full_new_monitor_restore_converges_in_single_session(self) -> None:
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1"), _sp(4, "E2"), _sp(5, "E3"), _sp(6, "E4")],
            [_sp(99, "BLANK", wins=0)],
        )
        res = reconcile(
            self._cfg(),
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "restored")
        self.assertTrue(res.aligned)
        self.assertEqual(res.steps_executed, 5)
        self.assertEqual(world.session_enter_count, 1)
        self.assertEqual(world.session_exit_count, 1)
        self.assertEqual([s.uuid for s in world.spaces["external"]], ["E1", "E2", "E3", "E4"])

        log_lines = get_log_path().read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(json.loads(log_lines[-1])["status"], "restored")

    def test_transient_miss_retries_and_succeeds_on_retry_2(self) -> None:
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2")],
            [_sp(6, "E4"), _sp(3, "E1"), _sp(4, "E2"), _sp(5, "E3")],
            misses_before_success=2,
        )
        sleeps: list[float] = []
        res = reconcile(
            self._cfg(),
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            settle_fn=sleeps.append,
        )
        self.assertEqual(res.status, "restored")
        self.assertTrue(res.aligned)
        self.assertEqual(world.calls, 3)
        self.assertEqual(sleeps, [0.35, 0.55, 0.55])

    def test_persistent_miss_halts_cleanly_after_two_retries(self) -> None:
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2")],
            [_sp(6, "E4"), _sp(3, "E1"), _sp(4, "E2"), _sp(5, "E3")],
            always_miss=True,
        )
        res = reconcile(
            self._cfg(),
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "stalled")
        self.assertFalse(res.aligned)
        self.assertEqual(world.calls, 3)

    def test_user_abort_exits_cleanly(self) -> None:
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1"), _sp(4, "E2")],
            [_sp(5, "E3"), _sp(6, "E4")],
            abort_on_call=2,
        )
        res = reconcile(
            self._cfg(),
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "aborted")
        self.assertFalse(res.aligned)
        self.assertEqual(res.steps_executed, 1)
        self.assertEqual(world.session_exit_count, 1)

    def test_disabled_locked_dry_run_and_lockfile_exclusion(self) -> None:
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1")],
            [_sp(4, "E2"), _sp(5, "E3"), _sp(6, "E4")],
        )
        cfg = self._cfg()

        r_dis = reconcile(
            cfg,
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_disabled_fn=lambda: True,
            is_locked_fn=lambda: False,
        )
        self.assertEqual(r_dis.status, "disabled")
        self.assertEqual(world.session_enter_count, 0)

        r_lock = reconcile(
            cfg,
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_disabled_fn=lambda: False,
            is_locked_fn=lambda: True,
        )
        self.assertEqual(r_lock.status, "screen_locked")
        self.assertEqual(world.session_enter_count, 0)

        r_dry = reconcile(
            cfg,
            dry_run=True,
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_disabled_fn=lambda: False,
            is_locked_fn=lambda: False,
        )
        self.assertEqual(r_dry.status, "dry_run")
        self.assertEqual(world.session_enter_count, 0)

        lp = lock_file_path()
        lp.parent.mkdir(parents=True, exist_ok=True)
        with lp.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                r_held = reconcile(
                    cfg,
                    snapshot_fn=world.snapshot,
                    actuator_factory=world.factory,
                    is_disabled_fn=lambda: False,
                    is_locked_fn=lambda: False,
                )
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(r_held.status, "locked")
        self.assertEqual(world.session_enter_count, 0)

    def test_cli_save_status_dry_run_disable_enable_undo(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli_main(["save"]), 0)
            status_buf = io.StringIO()
            with contextlib.redirect_stdout(status_buf):
                self.assertEqual(cli_main(["status", "--json"]), 0)
            status_data = json.loads(status_buf.getvalue())
            self.assertTrue(status_data["config_present"])
            self.assertTrue(status_data["plan"]["already_aligned"])
            self.assertEqual(cli_main(["restore", "--dry-run"]), 0)
            self.assertEqual(cli_main(["disable"]), 0)
            self.assertEqual(cli_main(["restore", "--direct"]), 1)
            self.assertEqual(cli_main(["enable"]), 0)
            # No prior history from single save -> undo returns 1 cleanly.
            self.assertEqual(cli_main(["undo"]), 1)

    def test_compute_reorder_drop_x_past_edges_and_gaps(self) -> None:
        bounds = Rect(-431.0, -1440.0, 2560.0, 1440.0)
        bar = Rect(-431.0, -1440.0, 2560.0, 146.0)
        thumbs = [
            Rect(481.0, -1412.0, 160.0, 90.0),
            Rect(673.0, -1412.0, 160.0, 90.0),
            Rect(865.0, -1412.0, 160.0, 90.0),
            Rect(1057.0, -1412.0, 160.0, 90.0),
        ]
        # Far right (2 -> 3): strictly past thumbs[3].right (1217 + 45 = 1262).
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 2, 3, bar, bounds), 1262.0)
        # Far left (1 -> 0): strictly before thumbs[0].x (481 - 45 = 436).
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 1, 0, bar, bounds), 436.0)
        # Interior rightward (0 -> 2): in gap after thumbs[2].right (1025 + 32*0.6 = 1044.2).
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 0, 2, bar, bounds), 1044.2)
        # Interior leftward (3 -> 1): in gap before thumbs[1].x (673 - 32*0.6 = 653.8).
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 3, 1, bar, bounds), 653.8)

    def test_reconciler_switches_away_from_active_space_before_drag(self) -> None:
        # E1 is active on builtin and must move to external -> must switch builtin to B1 first.
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1", current=True)],
            [_sp(4, "E2", current=True), _sp(5, "E3"), _sp(6, "E4")],
        )
        res = reconcile(
            self._cfg(),
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "restored")
        self.assertTrue(res.aligned)
        self.assertEqual(world.activated_spaces, [("builtin", 0)])
        self.assertEqual([s.uuid for s in world.spaces["external"]], ["E1", "E2", "E3", "E4"])


if __name__ == "__main__":
    unittest.main()
