"""Unit and benchmark tests for SpaceWatcher, hotkeys, plist rendering, and CLI controls."""

from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.cli import (
    PROJECT_ROOT,
    _is_verified_watcher_command,
    _terminate_watchers,
    _validate_install_dir,
    main as cli_main,
    render_launchd_plist,
)
from space_reconciler.config import LayoutConfig, ReconcilerOptions, SpaceEntry, watcher_pid_file_path
from space_reconciler.lifecycle import LifecycleState
from space_reconciler.macos_api import (
    kCGEventFlagMaskAlternate,
    kCGEventFlagMaskCommand,
    kCGEventFlagMaskControl,
    kCGEventFlagMaskShift,
    parse_hotkey_spec,
    run_loop_tick,
)
from space_reconciler.reconciler import ReconcileResult, get_log_path
from space_reconciler.state import DisplayState, Rect, SpaceState, SystemSnapshot, capture_topology_fast
from space_reconciler.watcher import SpaceWatcher, send_notification


class FakeClock:
    def __init__(self, wall: float = 1700000000.0, mono: float = 100.0) -> None:
        self.wall = wall
        self.mono = mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds

    def sleep_jump(self, wall_jump_seconds: float, mono_advance: float = 0.2) -> None:
        self.wall += wall_jump_seconds
        self.mono += mono_advance


def _make_snap(
    builtin_uuids: list[str],
    external_uuids: list[str] | None,
    ts: float = 1700000000.0,
) -> SystemSnapshot:
    displays = [
        DisplayState(
            1,
            "BUILTIN",
            "builtin",
            True,
            True,
            Rect(0.0, 0.0, 1728.0, 1117.0),
            [SpaceState(i + 1, u, 0, i == 0, 1) for i, u in enumerate(builtin_uuids)],
            1,
        )
    ]
    if external_uuids is not None:
        displays.append(
            DisplayState(
                2,
                "EXT",
                "external",
                False,
                False,
                Rect(-431.0, -1440.0, 2560.0, 1440.0),
                [SpaceState(10 + i, u, 0, i == 0, 1) for i, u in enumerate(external_uuids)],
                10,
            )
        )
    return SystemSnapshot(displays=displays, timestamp=ts)


class WatcherTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_backup = {
            k: os.environ.get(k)
            for k in ("SPACE_RECONCILER_CONFIG_DIR", "SPACE_RECONCILER_CACHE_DIR", "SPACE_RECONCILER_LOG_PATH")
        }
        os.environ["SPACE_RECONCILER_CONFIG_DIR"] = str(Path(self._tmp.name) / "config")
        os.environ["SPACE_RECONCILER_CACHE_DIR"] = str(Path(self._tmp.name) / "cache")
        os.environ["SPACE_RECONCILER_LOG_PATH"] = str(Path(self._tmp.name) / "logs" / "watcher.log")

    def tearDown(self) -> None:
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_parse_hotkey_spec(self) -> None:
        mods_r, code_r = parse_hotkey_spec("ctrl+opt+cmd+r")
        self.assertEqual(
            mods_r,
            kCGEventFlagMaskControl | kCGEventFlagMaskAlternate | kCGEventFlagMaskCommand,
        )
        self.assertEqual(code_r, 15)

        mods_s, code_s = parse_hotkey_spec("Control + Alt + Command + Shift + S")
        self.assertEqual(
            mods_s,
            kCGEventFlagMaskControl
            | kCGEventFlagMaskAlternate
            | kCGEventFlagMaskCommand
            | kCGEventFlagMaskShift,
        )
        self.assertEqual(code_s, 1)

        for bad in ("", "ctrl+opt", "ctrl+r+s", "ctrl+unknown"):
            with self.assertRaises(ValueError):
                parse_hotkey_spec(bad)

    def test_send_notification_inserts_double_dash_separator(self) -> None:
        with mock.patch("space_reconciler.watcher.subprocess.run") as run_mock:
            send_notification("-e title", "-message")
        args = run_mock.call_args.args[0]
        self.assertEqual(args[:3], ["/usr/bin/osascript", "-e", args[2]])
        self.assertEqual(args[3], "--")
        self.assertEqual(args[4:], ["-e title", "-message"])

    def test_display_reconfig_debounce_and_coalescing(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1"), SpaceEntry("E2")],
            options=ReconcilerOptions(reconcile_debounce_seconds=3.0, min_idle_seconds=1.0),
        )
        reconcile_calls: list[LayoutConfig] = []

        def fake_reconcile(c: LayoutConfig) -> ReconcileResult:
            reconcile_calls.append(c)
            return ReconcileResult("restored", 2, 12.0, "aligned", True)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1", "E2"))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1", "E2"], clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher.step()
        watcher.handle_display_reconfig()
        clock.advance(1.0)
        watcher.handle_display_reconfig()
        clock.advance(2.5)
        watcher.step()
        self.assertEqual(len(reconcile_calls), 0)

        clock.advance(0.6)
        status = watcher.step()
        self.assertEqual(status, "reconciled:restored")
        self.assertEqual(len(reconcile_calls), 1)
        self.assertEqual(watcher.lifecycle.state, LifecycleState.STABLE_DUAL_DISPLAY)

    def test_screen_lock_defers_until_unlock(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1")],
            options=ReconcilerOptions(reconcile_debounce_seconds=3.0, min_idle_seconds=1.0),
        )
        locked = True
        reconcile_calls = 0

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            nonlocal reconcile_calls
            reconcile_calls += 1
            return ReconcileResult("noop", 0, 1.0, "aligned", True)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"], clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: locked,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher.step()
        watcher.handle_display_reconfig()
        clock.advance(5.0)
        self.assertEqual(watcher.step(), "deferred_locked")
        self.assertEqual(reconcile_calls, 0)

        locked = False
        watcher.step()
        self.assertEqual(reconcile_calls, 0)
        clock.advance(3.1)
        self.assertEqual(watcher.step(), "reconciled:noop")
        self.assertEqual(reconcile_calls, 1)

    def test_wake_clock_jump_and_idle_deferral(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1")],
            options=ReconcilerOptions(reconcile_debounce_seconds=3.0, min_idle_seconds=1.0),
        )
        idle_s = 0.1
        reconcile_calls = 0

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            nonlocal reconcile_calls
            reconcile_calls += 1
            return ReconcileResult("noop", 0, 1.0, "aligned", True)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"], clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: idle_s,
            notify_fn=lambda _t, _m: None,
        )
        watcher.step()
        clock.sleep_jump(wall_jump_seconds=120.0, mono_advance=0.2)
        watcher.step()
        clock.advance(3.1)
        self.assertEqual(watcher.step(), "deferred_idle")
        self.assertEqual(reconcile_calls, 0)

        idle_s = 2.0
        clock.advance(0.6)
        self.assertEqual(watcher.step(), "reconciled:noop")
        self.assertEqual(reconcile_calls, 1)

    def test_steady_state_auto_persist_disabled_and_undo_protection(self) -> None:
        clock = FakeClock()
        cfg_box: list[LayoutConfig] = [
            LayoutConfig(
                builtin=[SpaceEntry("B1", "Builtin-1")],
                external=[SpaceEntry("E1", "Ext-1"), SpaceEntry("E2", "Ext-2")],
                options=ReconcilerOptions(
                    auto_persist_layout=True,
                    post_event_cooldown_seconds=15.0,
                    auto_persist_debounce_seconds=5.0,
                    reconcile_debounce_seconds=3.0,
                ),
            )
        ]
        saved: list[LayoutConfig] = []
        current_ext = ["E1", "E2"]
        disabled = False
        reconcile_calls = 0

        def fake_save(new_cfg: LayoutConfig) -> Path:
            saved.append(new_cfg)
            cfg_box[0] = new_cfg
            return Path(self._tmp.name) / "layout.json"

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            nonlocal reconcile_calls
            reconcile_calls += 1
            return ReconcileResult("noop", 0, 1.0, "aligned", True)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), tuple(current_ext))),
            snapshot_fn=lambda: _make_snap(["B1"], current_ext, clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg_box[0],
            save_config_fn=fake_save,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: disabled,
            idle_fn=lambda: 10.0,
            notify_fn=lambda _t, _m: None,
            poll_interval_seconds=2.0,
        )
        watcher.step()
        watcher.handle_display_reconfig()
        clock.advance(3.5)
        self.assertEqual(watcher.step(), "reconciled:noop")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.STABLE_DUAL_DISPLAY)

        # User swaps external Spaces intentionally.
        current_ext = ["E2", "E1"]
        clock.advance(10.0)
        self.assertEqual(watcher.step(), "post_event_cooldown")
        self.assertEqual(len(saved), 0)

        clock.advance(6.0)
        self.assertEqual(watcher.step(), "debounce_started")
        clock.advance(5.0)
        self.assertEqual(watcher.step(), "auto_persisted")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].source, "auto")
        self.assertEqual([e.uuid for e in saved[0].external], ["E2", "E1"])

        # External undo reverts layout.json back to E1, E2 while live spaces are still E2, E1.
        cfg_box[0] = LayoutConfig(
            updated_at=500.0,
            builtin=[SpaceEntry("B1", "Builtin-1")],
            external=[SpaceEntry("E1", "Ext-1"), SpaceEntry("E2", "Ext-2")],
            options=cfg_box[0].options,
        )
        clock.advance(2.5)
        self.assertEqual(watcher.step(), "external_config_change")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.DIRTY_WAIT)
        self.assertEqual(len(saved), 1)

        # DISABLED sentinel stops pending reconciles and blocks auto-persist.
        disabled = True
        watcher.handle_display_reconfig()
        clock.advance(5.0)
        self.assertEqual(watcher.step(), "disabled")
        self.assertEqual(reconcile_calls, 1)

    def test_transient_reconcile_statuses_and_malformed_config_handling(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1")],
            options=ReconcilerOptions(reconcile_debounce_seconds=1.0),
        )
        status_seq = iter(["locked", "locked", "screen_locked", "disabled"])

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            st = next(status_seq)
            return ReconcileResult(st, 0, 1.0, st, False)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"], clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher.step()
        watcher.handle_display_reconfig()
        clock.advance(1.1)
        self.assertEqual(watcher.step(), "reconciled:locked")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.RECONCILING)
        # Rescheduled at +2.0s; still RECONCILING after second locked.
        clock.advance(2.1)
        self.assertEqual(watcher.step(), "reconciled:locked")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.RECONCILING)

        clock.advance(2.1)
        self.assertEqual(watcher.step(), "reconciled:screen_locked")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.RECONCILING)

        watcher.handle_display_reconfig()
        clock.advance(1.1)
        self.assertEqual(watcher.step(), "reconciled:disabled")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.RECONCILING)

        # Malformed config does not crash step() and deduplicates config_load_error log lines.
        def bad_load() -> LayoutConfig | None:
            raise ValueError("corrupt layout.json")

        bad_watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"], clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=bad_load,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
            poll_interval_seconds=0.5,
        )
        bad_watcher.handle_display_reconfig()
        clock.advance(4.0)
        self.assertEqual(bad_watcher.step(), "config_load_error")
        clock.advance(1.0)
        bad_watcher.handle_display_reconfig()
        clock.advance(4.0)
        self.assertEqual(bad_watcher.step(), "config_load_error")

        events = [
            json.loads(line)
            for line in get_log_path().read_text(encoding="utf-8").splitlines()
            if '"config_load_error"' in line
        ]
        self.assertEqual(len(events), 1)

    def test_lock_released_during_reconcile_and_escape_aborts(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1")],
            options=ReconcilerOptions(reconcile_debounce_seconds=0.0, min_idle_seconds=0.0),
        )
        entered = threading.Event()
        release = threading.Event()
        reconfig_during_reconcile = False

        def slow_reconcile(_c: LayoutConfig) -> ReconcileResult:
            entered.set()
            release.wait(timeout=2.0)
            return ReconcileResult("aborted", 0, 1.0, "aborted", False)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"], clock.wall),
            reconcile_fn=slow_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher.handle_display_reconfig()
        clock.advance(0.1)

        step_thread = threading.Thread(target=watcher.step)
        step_thread.start()
        self.assertTrue(entered.wait(timeout=1.0))

        # Triggering display reconfig + escape + duplicate hotkey restore while reconciling must not deadlock.
        watcher.handle_display_reconfig()
        reconfig_during_reconcile = True
        watcher._handle_escape_key()
        self.assertTrue(watcher._actuation_abort_event.is_set())
        watcher.trigger_hotkey_restore()  # dropped immediately since reconciling
        release.set()
        step_thread.join(timeout=2.0)
        self.assertTrue(reconfig_during_reconcile)
        self.assertEqual(watcher.lifecycle.state, LifecycleState.DIRTY_WAIT)

    def test_hotkey_restore_and_save_workers(self) -> None:
        clock = FakeClock()
        cfg_box: list[LayoutConfig] = [
            LayoutConfig(
                builtin=[SpaceEntry("B1")],
                external=[SpaceEntry("E1")],
                options=ReconcilerOptions(notify_on_restore=True),
            )
        ]
        done = threading.Event()
        notified: list[tuple[str, str]] = []
        saved_cfgs: list[LayoutConfig] = []

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            done.set()
            return ReconcileResult("restored", 1, 5.0, "aligned", True)

        def fake_save(c: LayoutConfig) -> Path:
            saved_cfgs.append(c)
            cfg_box[0] = c
            done.set()
            return Path(self._tmp.name) / "layout.json"

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"], clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg_box[0],
            save_config_fn=fake_save,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda t, m: notified.append((t, m)),
        )
        with mock.patch("space_reconciler.watcher.get_modifier_flags", return_value=0):
            watcher.trigger_hotkey_restore()
            workers = list(watcher._active_workers)
            self.assertTrue(done.wait(timeout=2.0))
            for t in workers:
                t.join(timeout=2.0)
        self.assertEqual(len(notified), 1)

        done.clear()
        watcher.trigger_hotkey_save()
        save_workers = list(watcher._active_workers)
        self.assertTrue(done.wait(timeout=2.0))
        for t in save_workers:
            t.join(timeout=2.0)
        self.assertEqual(len(saved_cfgs), 1)
        self.assertEqual(saved_cfgs[0].source, "hotkey")

    def test_async_reconcile_step_returns_immediately_and_escape_aborts(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1")],
            options=ReconcilerOptions(reconcile_debounce_seconds=0.0, min_idle_seconds=0.0),
        )
        started = threading.Event()
        aborted_seen = threading.Event()
        watcher_box: list[SpaceWatcher] = []

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            started.set()
            if watcher_box[0]._actuation_abort_event.wait(timeout=2.0):
                aborted_seen.set()
                return ReconcileResult("aborted", 0, 1.0, "aborted via Esc", False)
            return ReconcileResult("noop", 0, 1.0, "aligned", True)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"], clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher_box.append(watcher)
        watcher.handle_display_reconfig()
        clock.advance(0.1)

        status = watcher.step(async_reconcile=True)
        self.assertEqual(status, "reconcile_started")
        workers = list(watcher._active_workers)
        self.assertTrue(started.wait(timeout=1.0))

        # Subsequent tick while reconciling returns 'reconciling', then Escape aborts cleanly.
        self.assertEqual(watcher.step(async_reconcile=True), "reconciling")
        watcher._handle_escape_key()
        self.assertTrue(aborted_seen.wait(timeout=1.0))
        for t in workers:
            t.join(timeout=2.0)
        self.assertEqual(watcher.lifecycle.state, LifecycleState.DIRTY_WAIT)

    def test_hotkey_triggers_defer_io_off_caller_thread(self) -> None:
        sync_io_calls = 0

        def count_disabled() -> bool:
            nonlocal sync_io_calls
            if threading.current_thread().name == "MainThread":
                sync_io_calls += 1
            return True

        def count_locked() -> bool:
            nonlocal sync_io_calls
            if threading.current_thread().name == "MainThread":
                sync_io_calls += 1
            return False

        def count_load() -> LayoutConfig | None:
            nonlocal sync_io_calls
            if threading.current_thread().name == "MainThread":
                sync_io_calls += 1
            return None

        watcher = SpaceWatcher(
            fast_topology_fn=lambda: ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",))),
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"]),
            reconcile_fn=lambda _c: ReconcileResult("noop", 0, 1.0, "aligned", True),
            load_config_fn=count_load,
            is_locked_fn=count_locked,
            is_disabled_fn=count_disabled,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher.trigger_hotkey_restore()
        workers_r = list(watcher._active_workers)
        watcher.trigger_hotkey_save()
        workers_s = list(watcher._active_workers)
        self.assertEqual(sync_io_calls, 0)
        for t in workers_r + workers_s:
            t.join(timeout=2.0)

    def test_run_forever_recovers_step_errors_manages_pidfile_and_joins_workers(self) -> None:
        calls = 0
        watcher_ref: list[SpaceWatcher] = []

        def flaky_topology() -> tuple[list[tuple[str, str]], tuple[tuple[str, ...], tuple[str, ...]] | None]:
            nonlocal calls
            calls += 1
            if calls in (1, 2):
                raise RuntimeError("transient topology hiccup")
            watcher_ref[0].stop()
            return ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1",), ("E1",)))

        watcher = SpaceWatcher(
            fast_topology_fn=flaky_topology,
            snapshot_fn=lambda: _make_snap(["B1"], ["E1"]),
            reconcile_fn=lambda _c: ReconcileResult("noop", 0, 1.0, "aligned", True),
            load_config_fn=lambda: None,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
            poll_interval_seconds=0.0,
        )
        watcher_ref.append(watcher)

        with (
            mock.patch("space_reconciler.watcher.get_current_run_loop", return_value=0),
            mock.patch("space_reconciler.watcher.DisplayReconfigMonitor", side_effect=RuntimeError("no macOS")),
            mock.patch("space_reconciler.watcher.PassiveHotkeyTap", side_effect=RuntimeError("no macOS")),
            mock.patch("space_reconciler.watcher.is_accessibility_trusted", return_value=True),
            mock.patch("space_reconciler.watcher.run_loop_tick", return_value=0),
            mock.patch("space_reconciler.watcher.stop_current_run_loop"),
        ):
            with mock.patch.object(watcher._stop_event, "wait", return_value=False):
                rc = watcher.run_forever()
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(calls, 3)
        self.assertTrue(watcher_pid_file_path().exists())
        self.assertEqual(watcher_pid_file_path().read_text(encoding="utf-8"), "")
        step_err_events = [
            json.loads(line)
            for line in get_log_path().read_text(encoding="utf-8").splitlines()
            if '"step_error"' in line
        ]
        self.assertEqual(len(step_err_events), 1)

    def test_plist_template_rendering_validation_and_install_no_load(self) -> None:
        rendered = render_launchd_plist(
            PROJECT_ROOT,
            home_dir=Path("/Users/testuser"),
            python_bin="/usr/bin/python3",
        )
        self.assertNotIn("__PYTHON_BIN__", rendered)
        self.assertNotIn("__INSTALL_DIR__", rendered)
        self.assertNotIn("__HOME__", rendered)
        parsed = plistlib.loads(rendered.encode("utf-8"))
        self.assertEqual(parsed["Label"], "com.macos-space-reconciler.agent")
        self.assertEqual(parsed["LimitLoadToSessionType"], "Aqua")
        self.assertTrue(parsed["RunAtLoad"])
        self.assertEqual(parsed["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(
            parsed["ProgramArguments"],
            ["/usr/bin/python3", "-I", str(PROJECT_ROOT / "bin" / "spaces-sync"), "watch"],
        )
        self.assertEqual(
            parsed["EnvironmentVariables"],
            {
                "PYTHONNOUSERSITE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PATH": "/usr/bin:/bin",
            },
        )
        self.assertEqual(parsed["Umask"], 63)
        self.assertEqual(
            parsed["StandardOutPath"], "/Users/testuser/Library/Logs/space-reconciler.stdout.log"
        )

        with self.assertRaises(ValueError):
            render_launchd_plist(PROJECT_ROOT, home_dir=Path("/Users/bad\nuser"), python_bin="/usr/bin/python3")

        # Validate writable/symlink install directory rejection across bin/, launchd/, and src/space_reconciler/.
        def _make_valid_proj(root: Path) -> None:
            (root / "bin").mkdir(parents=True)
            (root / "launchd").mkdir(parents=True)
            (root / "src" / "space_reconciler").mkdir(parents=True)
            (root / "bin" / "spaces-sync").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            (root / "launchd" / "com.macos-space-reconciler.agent.plist.template").write_text("<plist/>\n", encoding="utf-8")
            (root / "src" / "space_reconciler" / "__init__.py").write_text("", encoding="utf-8")
            for dir_path in (root, root / "bin", root / "launchd", root / "src", root / "src" / "space_reconciler"):
                os.chmod(dir_path, 0o755)
            for file_path in (
                root / "bin" / "spaces-sync",
                root / "launchd" / "com.macos-space-reconciler.agent.plist.template",
                root / "src" / "space_reconciler" / "__init__.py",
            ):
                os.chmod(file_path, 0o644)

        bad_proj = Path(self._tmp.name) / "bad_proj"
        _make_valid_proj(bad_proj)
        _validate_install_dir(bad_proj)

        os.chmod(bad_proj / "bin", 0o775)
        with self.assertRaises(ValueError):
            _validate_install_dir(bad_proj)
        os.chmod(bad_proj / "bin", 0o755)

        os.chmod(bad_proj / "src" / "space_reconciler" / "__init__.py", 0o664)
        with self.assertRaises(ValueError):
            _validate_install_dir(bad_proj)
        os.chmod(bad_proj / "src" / "space_reconciler" / "__init__.py", 0o644)

        sym_py = bad_proj / "src" / "space_reconciler" / "evil.py"
        sym_py.symlink_to(bad_proj / "src" / "space_reconciler" / "__init__.py")
        with self.assertRaises(ValueError):
            _validate_install_dir(bad_proj)

        with tempfile.TemporaryDirectory() as tmp:
            old_dir = os.environ.get("SPACE_RECONCILER_LAUNCH_AGENTS_DIR")
            os.environ["SPACE_RECONCILER_LAUNCH_AGENTS_DIR"] = tmp
            try:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["install", "--no-load", "--project-dir", str(PROJECT_ROOT)])
                self.assertEqual(rc, 0)
                plist_file = Path(tmp) / "com.macos-space-reconciler.agent.plist"
                self.assertTrue(plist_file.is_file())
                loaded = plistlib.loads(plist_file.read_bytes())
                self.assertEqual(loaded["Label"], "com.macos-space-reconciler.agent")
            finally:
                if old_dir is None:
                    os.environ.pop("SPACE_RECONCILER_LAUNCH_AGENTS_DIR", None)
                else:
                    os.environ["SPACE_RECONCILER_LAUNCH_AGENTS_DIR"] = old_dir

    def test_verified_watcher_termination_avoids_false_positives(self) -> None:
        self.assertTrue(_is_verified_watcher_command("/Library/Frameworks/Python.framework/Python -I /app/bin/spaces-sync watch"))
        self.assertTrue(_is_verified_watcher_command("python3 -m space_reconciler.cli watch"))
        self.assertFalse(_is_verified_watcher_command("vim src/space_reconciler/watcher.py"))
        self.assertFalse(_is_verified_watcher_command("python3 -m unittest tests/test_watcher.py watch"))

        uid = os.getuid()

        def fake_run(cmd: list[str], **_kwargs: object) -> mock.MagicMock:
            if cmd[0] == "/usr/bin/pgrep":
                return mock.MagicMock(returncode=0, stdout="11111\n22222\n")
            if cmd[0] == "/bin/ps":
                pid = cmd[2]
                if pid == "11111":
                    return mock.MagicMock(returncode=0, stdout=f"{uid} vim watcher.py\n")
                if pid == "22222":
                    return mock.MagicMock(returncode=0, stdout=f"{uid} /usr/bin/python3 -I /opt/spaces-sync watch\n")
            return mock.MagicMock(returncode=1, stdout="")

        with (
            mock.patch("space_reconciler.cli.subprocess.run", side_effect=fake_run),
            mock.patch("space_reconciler.cli.os.kill") as kill_mock,
        ):
            killed = _terminate_watchers()
        self.assertEqual(killed, [22222])
        kill_mock.assert_called_once_with(22222, signal.SIGTERM)

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS")
    def test_capture_topology_fast_and_run_loop_tick(self) -> None:
        t0 = time.perf_counter()
        displays_sig, topo = capture_topology_fast()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertGreaterEqual(len(displays_sig), 1)
        if len(displays_sig) == 2:
            self.assertIsNotNone(topo)
            if topo is None:
                self.fail("Expected 2-display topology")
            self.assertGreaterEqual(len(topo[0]), 1)
            self.assertGreaterEqual(len(topo[1]), 1)
        self.assertLess(elapsed_ms, 20.0)
        rc = run_loop_tick(0.01)
        self.assertIsInstance(rc, int)

    def test_unlock_single_display_then_delayed_attach_reconciles_without_dirty_wait(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1")],
            options=ReconcilerOptions(reconcile_debounce_seconds=3.0, min_idle_seconds=1.0),
        )
        locked = True
        dual_attached = False
        reconcile_statuses: list[str] = []

        def fake_topology() -> tuple[list[tuple[str, str]], tuple[tuple[str, ...], tuple[str, ...]] | None]:
            if dual_attached:
                return ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1", "E1"), ("E2",)))
            return ([("builtin", "BUILTIN")], None)

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            if not dual_attached:
                res = ReconcileResult("requires_2_displays", 0, 1.0, "requires_2_displays", False)
            else:
                res = ReconcileResult("restored", 1, 5.0, "aligned", True)
            reconcile_statuses.append(res.status)
            return res

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=fake_topology,
            snapshot_fn=lambda: _make_snap(["B1", "E1"], ["E2"] if dual_attached else None, clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: locked,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        # Initial locked poll with 1 display.
        watcher.step()
        self.assertEqual(watcher.lifecycle.state, LifecycleState.SINGLE_DISPLAY)

        # Screen unlocks while external display is still disconnected.
        clock.advance(1.0)
        locked = False
        watcher.step()
        clock.advance(3.1)
        self.assertEqual(watcher.step(), "reconciled:requires_2_displays")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.SINGLE_DISPLAY)
        self.assertIsNone(watcher.lifecycle.external_display_uuid)

        # 1s later external monitor attaches -> poll detects attach, transitions to RECONCILING, and reconciles.
        clock.advance(1.0)
        dual_attached = True
        self.assertEqual(watcher.step(), "state:reconciling")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.RECONCILING)

        clock.advance(3.1)
        self.assertEqual(watcher.step(), "reconciled:restored")
        self.assertEqual(watcher.lifecycle.state, LifecycleState.STABLE_DUAL_DISPLAY)
        self.assertEqual(reconcile_statuses, ["requires_2_displays", "restored"])

        attach_events = [
            json.loads(line)
            for line in get_log_path().read_text(encoding="utf-8").splitlines()
            if '"display_attach_detected"' in line
        ]
        self.assertEqual(len(attach_events), 1)
        self.assertEqual(attach_events[0]["displays"], 2)

    def test_display_attach_during_unlock_debounce_refreshes_deadline(self) -> None:
        clock = FakeClock()
        cfg = LayoutConfig(
            builtin=[SpaceEntry("B1")],
            external=[SpaceEntry("E1")],
            options=ReconcilerOptions(reconcile_debounce_seconds=3.0, min_idle_seconds=1.0),
        )
        locked = True
        dual_attached = False
        reconcile_calls = 0

        def fake_topology() -> tuple[list[tuple[str, str]], tuple[tuple[str, ...], tuple[str, ...]] | None]:
            if dual_attached:
                return ([("builtin", "BUILTIN"), ("external", "EXT")], (("B1", "E1"), ("E2",)))
            return ([("builtin", "BUILTIN")], None)

        def fake_reconcile(_c: LayoutConfig) -> ReconcileResult:
            nonlocal reconcile_calls
            reconcile_calls += 1
            return ReconcileResult("restored", 1, 4.0, "aligned", True)

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=fake_topology,
            snapshot_fn=lambda: _make_snap(["B1", "E1"], ["E2"] if dual_attached else None, clock.wall),
            reconcile_fn=fake_reconcile,
            load_config_fn=lambda: cfg,
            is_locked_fn=lambda: locked,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher.step()

        # Unlock at t=101 schedules reconcile at t=104.
        clock.advance(1.0)
        locked = False
        watcher.step()

        # Display attaches at t=102 -> debounce refreshes to t=105.
        clock.advance(1.0)
        dual_attached = True
        watcher.step()

        # At t=104.1 (past original unlock deadline), reconcile has NOT fired yet.
        clock.advance(2.1)
        watcher.step()
        self.assertEqual(reconcile_calls, 0)

        # At t=105.1 (past refreshed deadline), reconcile executes.
        clock.advance(1.0)
        self.assertEqual(watcher.step(), "reconciled:restored")
        self.assertEqual(reconcile_calls, 1)

    def test_handle_display_reconfig_defers_all_io_to_step(self) -> None:
        clock = FakeClock()
        load_calls = 0

        def corrupt_load() -> LayoutConfig | None:
            nonlocal load_calls
            load_calls += 1
            raise ValueError("corrupt layout.json")

        watcher = SpaceWatcher(
            wall_clock=lambda: clock.wall,
            mono_clock=lambda: clock.mono,
            fast_topology_fn=lambda: ([("builtin", "BUILTIN")], None),
            snapshot_fn=lambda: _make_snap(["B1"], None, clock.wall),
            reconcile_fn=lambda _c: ReconcileResult("requires_2_displays", 0, 1.0, "requires_2_displays", False),
            load_config_fn=corrupt_load,
            is_locked_fn=lambda: False,
            is_disabled_fn=lambda: False,
            idle_fn=lambda: 5.0,
            notify_fn=lambda _t, _m: None,
        )
        watcher.handle_display_reconfig()
        self.assertEqual(load_calls, 0)
        self.assertFalse(get_log_path().exists())

        watcher.step()
        self.assertEqual(load_calls, 1)
        lines = [json.loads(line) for line in get_log_path().read_text(encoding="utf-8").splitlines()]
        events = [entry.get("event") for entry in lines]
        self.assertIn("display_reconfig", events)
        self.assertIn("config_load_error", events)


if __name__ == "__main__":
    unittest.main()
