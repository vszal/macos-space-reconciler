"""Unit and mocked integration tests for the closed-loop reconciler."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.cli import main as cli_main
from space_reconciler.config import LayoutConfig, ReconcilerOptions, SpaceEntry, lock_file_path
from space_reconciler.macos_api import MacOSFrameworkUnavailableError
from space_reconciler.mission_control import UserAbortError, compute_reorder_drop_x
from space_reconciler.reconciler import append_json_log, get_log_path, reconcile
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
        raise_on_call: Exception | None = None,
    ) -> None:
        self.spaces: dict[str, list[SpaceState]] = {"builtin": list(builtin), "external": list(external)}
        self.session_enter_count = 0
        self.session_exit_count = 0
        self.calls = 0
        self.activated_spaces: list[tuple[str, int]] = []
        self.deleted_expected_uuids: list[str | None] = []
        self.misses_before_success = misses_before_success
        self.always_miss = always_miss
        self.abort_on_call = abort_on_call
        self.raise_on_call = raise_on_call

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

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.session_exit_count += 1

    def _should_drop_event(self) -> bool:
        self.calls += 1
        if self.abort_on_call is not None and self.calls == self.abort_on_call:
            raise UserAbortError("simulated Esc key")
        if self.raise_on_call is not None and self.calls == 1:
            raise self.raise_on_call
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

    def delete_empty_space(
        self,
        disp: DisplayState,
        idx: int,
        *,
        expected_uuid: str | None = None,
    ) -> None:
        self.deleted_expected_uuids.append(expected_uuid)
        if self._should_drop_event():
            return
        sp = self.spaces[disp.role][idx]
        if expected_uuid is not None and sp.uuid.upper() != expected_uuid.upper():
            raise RuntimeError("expected_uuid mismatch in FakeWorld")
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
            is_trusted_fn=lambda: True,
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
            is_trusted_fn=lambda: True,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "restored")
        self.assertTrue(res.aligned)
        self.assertEqual(res.steps_executed, 5)
        self.assertEqual(world.session_enter_count, 1)
        self.assertEqual(world.session_exit_count, 1)
        self.assertEqual(world.deleted_expected_uuids, ["BLANK"])
        self.assertEqual([s.uuid for s in world.spaces["external"]], ["E1", "E2", "E3", "E4"])

        log_path = get_log_path()
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)
        log_lines = log_path.read_text(encoding="utf-8").strip().splitlines()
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
            is_trusted_fn=lambda: True,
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
            is_trusted_fn=lambda: True,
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
            is_trusted_fn=lambda: True,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "aborted")
        self.assertFalse(res.aligned)
        self.assertEqual(res.steps_executed, 1)
        self.assertEqual(world.session_exit_count, 1)

    def test_untrusted_and_runtime_error_return_clean_statuses(self) -> None:
        world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1")],
            [_sp(4, "E2"), _sp(5, "E3"), _sp(6, "E4")],
        )
        r_untrusted = reconcile(
            self._cfg(),
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            is_trusted_fn=lambda: False,
        )
        self.assertEqual(r_untrusted.status, "untrusted")
        self.assertFalse(r_untrusted.aligned)
        self.assertEqual(world.session_enter_count, 0)

        err_world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1")],
            [_sp(4, "E2"), _sp(5, "E3"), _sp(6, "E4")],
            raise_on_call=MacOSFrameworkUnavailableError("missing framework"),
        )
        r_err = reconcile(
            self._cfg(),
            snapshot_fn=err_world.snapshot,
            actuator_factory=err_world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        self.assertEqual(r_err.status, "error")
        self.assertIn("missing framework", r_err.message)
        self.assertEqual(err_world.session_exit_count, 1)

        val_err_world = FakeWorld(
            [_sp(1, "B1"), _sp(2, "B2"), _sp(3, "E1")],
            [_sp(4, "E2"), _sp(5, "E3"), _sp(6, "E4")],
            raise_on_call=ValueError("invalid step index"),
        )
        r_val_err = reconcile(
            self._cfg(),
            snapshot_fn=val_err_world.snapshot,
            actuator_factory=val_err_world.factory,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        self.assertEqual(r_val_err.status, "error")
        self.assertIn("invalid step index", r_val_err.message)

    def test_disabled_locked_dry_run_and_lockfile_fail_closed(self) -> None:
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
            is_trusted_fn=lambda: True,
        )
        self.assertEqual(r_dis.status, "disabled")
        self.assertEqual(world.session_enter_count, 0)

        r_lock = reconcile(
            cfg,
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_disabled_fn=lambda: False,
            is_locked_fn=lambda: True,
            is_trusted_fn=lambda: True,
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
            is_trusted_fn=lambda: False,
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
                    is_trusted_fn=lambda: True,
                )
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(r_held.status, "locked")
        self.assertEqual(world.session_enter_count, 0)

        # Lockfile symlink / open error fails closed as locked instead of proceeding unlocked.
        lp.unlink(missing_ok=True)
        lp.symlink_to(Path(self._tmp.name) / "nonexistent_target")
        r_sym = reconcile(
            cfg,
            snapshot_fn=world.snapshot,
            actuator_factory=world.factory,
            is_disabled_fn=lambda: False,
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        self.assertEqual(r_sym.status, "locked")
        self.assertEqual(world.session_enter_count, 0)

    def test_cli_save_status_dry_run_disable_enable_undo(self) -> None:
        snap = SystemSnapshot(
            displays=[
                DisplayState(
                    1,
                    "BUILTIN",
                    "builtin",
                    True,
                    True,
                    Rect(0.0, 0.0, 1728.0, 1117.0),
                    [_sp(1, "B1", current=True), _sp(2, "B2")],
                    1,
                ),
                DisplayState(
                    2,
                    "EXT",
                    "external",
                    False,
                    False,
                    Rect(-431.0, -1440.0, 2560.0, 1440.0),
                    [_sp(3, "E1", current=True), _sp(4, "E2")],
                    3,
                ),
            ],
            timestamp=1700000000.0,
        )
        with (
            mock.patch("space_reconciler.cli.capture_snapshot", return_value=snap),
            mock.patch("space_reconciler.cli.is_accessibility_trusted", return_value=True),
            mock.patch("space_reconciler.cli.is_screen_locked", return_value=False),
            mock.patch("space_reconciler.cli.seconds_since_user_input", return_value=5.0),
            mock.patch("space_reconciler.reconciler.capture_snapshot", return_value=snap),
            mock.patch("space_reconciler.reconciler.is_accessibility_trusted", return_value=True),
            mock.patch("space_reconciler.reconciler.is_screen_locked", return_value=False),
        ):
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
                self.assertEqual(cli_main(["undo"]), 1)

        # Corrupt layout.json causes clean exit code 1 across status, save, restore, and doctor.
        cfg_file = Path(os.environ["SPACE_RECONCILER_CONFIG_DIR"]) / "layout.json"
        cfg_file.write_text("{corrupt json", encoding="utf-8")
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(cli_main(["status"]), 1)
            self.assertEqual(cli_main(["save"]), 1)
            self.assertEqual(cli_main(["restore"]), 1)
            self.assertEqual(cli_main(["doctor"]), 1)

    def test_compute_reorder_drop_x_past_edges_and_gaps(self) -> None:
        bounds = Rect(-431.0, -1440.0, 2560.0, 1440.0)
        bar = Rect(-431.0, -1440.0, 2560.0, 146.0)
        thumbs = [
            Rect(481.0, -1412.0, 160.0, 90.0),
            Rect(673.0, -1412.0, 160.0, 90.0),
            Rect(865.0, -1412.0, 160.0, 90.0),
            Rect(1057.0, -1412.0, 160.0, 90.0),
        ]
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 2, 3, bar, bounds), 1262.0)
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 1, 0, bar, bounds), 436.0)
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 0, 2, bar, bounds), 1044.2)
        self.assertAlmostEqual(compute_reorder_drop_x(thumbs, 3, 1, bar, bounds), 653.8)

    def test_reconciler_switches_away_from_active_space_and_recomputes_plan(self) -> None:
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
            is_trusted_fn=lambda: True,
            settle_fn=lambda _s: None,
        )
        self.assertEqual(res.status, "restored")
        self.assertTrue(res.aligned)
        self.assertEqual(world.activated_spaces, [("builtin", 0)])
        self.assertEqual([s.uuid for s in world.spaces["external"]], ["E1", "E2", "E3", "E4"])

    def test_append_json_log_rotates_and_enforces_0600(self) -> None:
        log_path = get_log_path()
        append_json_log({"msg": "first"}, log_path=log_path, max_bytes=40)
        append_json_log({"msg": "second-entry-long"}, log_path=log_path, max_bytes=40)
        append_json_log({"msg": "third"}, log_path=log_path, max_bytes=40)
        rotated = log_path.with_name(f"{log_path.name}.1")
        self.assertTrue(rotated.is_file())
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
