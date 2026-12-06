"""Unit and benchmark tests for SpaceWatcher, hotkeys, plist rendering, and fast topology."""

from __future__ import annotations

import contextlib
import io
import os
import plistlib
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.cli import PROJECT_ROOT, main as cli_main, render_launchd_plist
from space_reconciler.config import LayoutConfig, ReconcilerOptions, SpaceEntry
from space_reconciler.lifecycle import LifecycleState
from space_reconciler.macos_api import (
    kCGEventFlagMaskAlternate,
    kCGEventFlagMaskCommand,
    kCGEventFlagMaskControl,
    kCGEventFlagMaskShift,
    parse_hotkey_spec,
    run_loop_tick,
)
from space_reconciler.reconciler import ReconcileResult
from space_reconciler.state import DisplayState, Rect, SpaceState, SystemSnapshot, capture_topology_fast
from space_reconciler.watcher import SpaceWatcher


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


def _make_snap(builtin_uuids: list[str], external_uuids: list[str], ts: float = 1700000000.0) -> SystemSnapshot:
    return SystemSnapshot(
        displays=[
            DisplayState(
                1,
                "BUILTIN",
                "builtin",
                True,
                True,
                Rect(0.0, 0.0, 1728.0, 1117.0),
                [SpaceState(i + 1, u, 0, i == 0, 1) for i, u in enumerate(builtin_uuids)],
                1,
            ),
            DisplayState(
                2,
                "EXT",
                "external",
                False,
                False,
                Rect(-431.0, -1440.0, 2560.0, 1440.0),
                [SpaceState(10 + i, u, 0, i == 0, 1) for i, u in enumerate(external_uuids)],
                10,
            ),
        ],
        timestamp=ts,
    )


class WatcherTest(unittest.TestCase):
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

    def test_steady_state_auto_persist_and_disabled_bypass(self) -> None:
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
            return Path("/tmp/layout.json")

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
        clock.advance(10.0)  # Inside 15s cooldown
        self.assertEqual(watcher.step(), "post_event_cooldown")
        self.assertEqual(len(saved), 0)

        clock.advance(6.0)  # Past 15s cooldown -> starts 5s debounce
        self.assertEqual(watcher.step(), "debounce_started")
        clock.advance(5.0)
        self.assertEqual(watcher.step(), "auto_persisted")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].source, "auto")
        self.assertEqual([e.uuid for e in saved[0].external], ["E2", "E1"])

        # DISABLED sentinel stops pending reconciles and blocks auto-persist.
        disabled = True
        watcher.handle_display_reconfig()
        clock.advance(5.0)
        self.assertEqual(watcher.step(), "disabled")
        self.assertEqual(reconcile_calls, 1)

    def test_plist_template_rendering_and_install_no_load(self) -> None:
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
        self.assertEqual(parsed["ProgramArguments"][0], "/usr/bin/python3")
        self.assertEqual(parsed["ProgramArguments"][1], str(PROJECT_ROOT / "bin" / "spaces-sync"))
        self.assertEqual(parsed["ProgramArguments"][2], "watch")
        self.assertEqual(
            parsed["StandardOutPath"], "/Users/testuser/Library/Logs/space-reconciler.stdout.log"
        )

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

    def test_capture_topology_fast_and_run_loop_tick(self) -> None:
        t0 = time.perf_counter()
        displays_sig, topo = capture_topology_fast()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertGreaterEqual(len(displays_sig), 1)
        if len(displays_sig) == 2:
            self.assertIsNotNone(topo)
            assert topo is not None
            self.assertGreaterEqual(len(topo[0]), 1)
            self.assertGreaterEqual(len(topo[1]), 1)
        self.assertLess(elapsed_ms, 20.0)
        rc = run_loop_tick(0.01)
        self.assertIsInstance(rc, int)


if __name__ == "__main__":
    unittest.main()
