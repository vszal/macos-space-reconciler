"""Unit tests for Mission Control AX actuation and probe diagnostics."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler import mission_control as mc
from space_reconciler import probe
from space_reconciler.macos_api import (
    KEY_ESCAPE,
    kCGEventLeftMouseDown,
    kCGEventLeftMouseUp,
)
from space_reconciler.state import DisplayState, Rect, SpaceState, SystemSnapshot


def _disp(role: str = "external", spaces: list[SpaceState] | None = None) -> DisplayState:
    sp_list = spaces or [
        SpaceState(1, "S1", 0, True, 0),
        SpaceState(2, "S2", 0, False, 0),
    ]
    return DisplayState(
        display_id=2 if role == "external" else 1,
        uuid="EXT" if role == "external" else "BUILTIN",
        role=role,
        is_builtin=(role == "builtin"),
        is_main=(role == "builtin"),
        bounds=Rect(0.0, 0.0, 1600.0, 900.0),
        spaces=sp_list,
        current_space_id=sp_list[0].space_id,
    )


def _ax_tree_for_display(bounds: Rect, num_thumbs: int, *, include_close: bool = False) -> list[dict[str, Any]]:
    thumbs: list[dict[str, Any]] = []
    for i in range(num_thumbs):
        tx = 200.0 + i * 200.0
        ty = 40.0
        children: list[dict[str, Any]] = []
        if include_close:
            children.append(
                {
                    "role": "AXButton",
                    "identifier": "close",
                    "description": "close desktop",
                    "position": {"x": tx + 2.0, "y": ty + 2.0},
                    "size": {"width": 18.0, "height": 18.0},
                }
            )
        thumbs.append(
            {
                "role": "AXGroup",
                "position": {"x": tx, "y": ty},
                "size": {"width": 160.0, "height": 90.0},
                "children": children,
            }
        )
    return [
        {
            "role": "AXApplication",
            "children": [
                {
                    "identifier": "mc",
                    "children": [
                        {
                            "identifier": "mc.display",
                            "position": {"x": bounds.x, "y": bounds.y},
                            "size": {"width": bounds.width, "height": bounds.height},
                            "children": [
                                {
                                    "identifier": "mc.spaces",
                                    "position": {"x": bounds.x, "y": bounds.y},
                                    "size": {"width": bounds.width, "height": 140.0},
                                    "children": [
                                        {
                                            "identifier": "mc.spaces.list",
                                            "children": thumbs,
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    ]


class MissionControlTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cfg = os.environ.get("SPACE_RECONCILER_CONFIG_DIR")
        os.environ["SPACE_RECONCILER_CONFIG_DIR"] = str(Path(self._tmp.name) / "config")

    def tearDown(self) -> None:
        if self._old_cfg is None:
            os.environ.pop("SPACE_RECONCILER_CONFIG_DIR", None)
        else:
            os.environ["SPACE_RECONCILER_CONFIG_DIR"] = self._old_cfg
        self._tmp.cleanup()

    def test_pgrep_pids_filters_uid_and_handles_timeout(self) -> None:
        with mock.patch("space_reconciler.mission_control.subprocess.run") as run_mock:
            run_mock.return_value = mock.MagicMock(returncode=0, stdout="123\n456\n")
            self.assertEqual(mc.pgrep_pids("Dock"), [123, 456])
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd, ["/usr/bin/pgrep", "-u", str(os.getuid()), "-x", "Dock"])
        self.assertEqual(run_mock.call_args.kwargs["timeout"], 2.0)

        with mock.patch(
            "space_reconciler.mission_control.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="pgrep", timeout=2.0),
        ):
            self.assertEqual(mc.pgrep_pids("Dock"), [])

    def test_find_close_button_via_ax_rejects_non_close_bottom_button(self) -> None:
        thumb = Rect(200.0, 40.0, 160.0, 90.0)
        bad_tree = [
            {
                "role": "AXGroup",
                "children": [
                    {
                        "role": "AXButton",
                        "identifier": "other",
                        "description": "switch",
                        "position": {"x": 205.0, "y": 100.0},
                        "size": {"width": 20.0, "height": 20.0},
                    }
                ],
            }
        ]
        with mock.patch("space_reconciler.mission_control._dock_ax_trees", return_value=bad_tree):
            self.assertIsNone(mc._find_close_button_via_ax(thumb))

        good_tree = _ax_tree_for_display(Rect(0.0, 0.0, 1600.0, 900.0), 1, include_close=True)
        with mock.patch("space_reconciler.mission_control._dock_ax_trees", return_value=good_tree):
            pt = mc._find_close_button_via_ax(thumb)
        self.assertEqual(pt, (211.0, 51.0))

    def test_session_enter_checks_before_launch_and_closes_on_partial_failure(self) -> None:
        d = _disp()
        sess_untrusted = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: False,
        )
        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.subprocess.run") as run_mock,
        ):
            with self.assertRaises(RuntimeError):
                sess_untrusted.__enter__()
        run_mock.assert_not_called()

        # If setup fails after opening Mission Control, __exit__ must close it cleanly.
        sess = mc.MissionControlSession(
            [d],
            open_delay=0.0,
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", side_effect=[False, True, True]),
            mock.patch("space_reconciler.mission_control.subprocess.run") as run_mock,
            mock.patch("space_reconciler.mission_control.wait_for_mission_control", side_effect=[False, True]),
            mock.patch("space_reconciler.mission_control.post_key_event") as key_mock,
            mock.patch("space_reconciler.mission_control.time.sleep"),
        ):
            with self.assertRaises(RuntimeError):
                sess.__enter__()
        self.assertEqual(run_mock.call_args.args[0], ["/usr/bin/open", mc.MISSION_CONTROL_APP_PATH])
        self.assertEqual(
            [c.args for c in key_mock.call_args_list],
            [(KEY_ESCAPE, True), (KEY_ESCAPE, False)],
        )

    def test_drag_segments_aborts_on_step_1_and_releases_mouse_at_last_pt(self) -> None:
        d = _disp()
        abort_ev = threading.Event()
        sess = mc.MissionControlSession(
            [d],
            abort_event=abort_ev,
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        posted: list[tuple[int, float, float]] = []

        def record_mouse(etype: int, x: float, y: float, **_kw: object) -> None:
            posted.append((etype, x, y))
            if etype == kCGEventLeftMouseDown:
                abort_ev.set()

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.get_cursor_location", return_value=(100.0, 100.0)),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=record_mouse),
            mock.patch("space_reconciler.mission_control.time.sleep"),
        ):
            with self.assertRaises(mc.UserAbortError):
                sess._drag_segments(
                    [((100.0, 100.0), 0, 0.0), ((500.0, 500.0), 10, 0.0)],
                    down_hold=0.0,
                )

        mouse_ups = [p for p in posted if p[0] == kCGEventLeftMouseUp]
        self.assertEqual(mouse_ups, [(kCGEventLeftMouseUp, 100.0, 100.0)])

    def test_actuation_methods_fail_closed_when_ax_thumbnails_missing(self) -> None:
        d = _disp()
        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.get_cursor_location", return_value=(d.bounds.center_x, d.bounds.y + 4.0)),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control._dock_ax_trees", return_value=[]),
            mock.patch("space_reconciler.mission_control.post_mouse_event"),
            mock.patch("space_reconciler.mission_control.time.sleep"),
        ):
            with self.assertRaises(RuntimeError):
                sess.activate_space(d, 0)
            with self.assertRaises(RuntimeError):
                sess.reorder_space_on_display(d, 0, 1)
            with self.assertRaises(RuntimeError):
                sess.move_space_to_display(d, 0, _disp("builtin"))

    def test_delete_empty_space_fail_closed_and_requires_ax_close_button(self) -> None:
        d = _disp(
            "external",
            [
                SpaceState(1, "E1", 0, True, 0),
                SpaceState(2, "BLANK", 0, False, 0),
            ],
        )
        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )

        # Refuse when user_window_count is None.
        snap_unknown = SystemSnapshot(
            displays=[
                _disp(
                    "external",
                    [SpaceState(1, "E1", 0, True, 0), SpaceState(2, "BLANK", 0, False, None)],
                )
            ],
            timestamp=1.0,
        )
        with mock.patch("space_reconciler.mission_control.capture_snapshot", return_value=snap_unknown):
            with self.assertRaises(RuntimeError):
                sess.delete_empty_space(d, 1, expected_uuid="BLANK")

        # Refuse when expected_uuid mismatches.
        snap_mismatch = SystemSnapshot(displays=[d], timestamp=1.0)
        with mock.patch("space_reconciler.mission_control.capture_snapshot", return_value=snap_mismatch):
            with self.assertRaises(RuntimeError):
                sess.delete_empty_space(d, 1, expected_uuid="OTHER")

        # Refuse when only 1 Desktop Space + 1 Fullscreen Space remain.
        snap_sole = SystemSnapshot(
            displays=[
                _disp(
                    "external",
                    [SpaceState(1, "BLANK", 0, True, 0), SpaceState(2, "FS", 4, False, 1)],
                )
            ],
            timestamp=1.0,
        )
        with mock.patch("space_reconciler.mission_control.capture_snapshot", return_value=snap_sole):
            with self.assertRaises(RuntimeError):
                sess.delete_empty_space(d, 0, expected_uuid="BLANK")

        # Refuse when AX close button is missing (no blind x+2, y+2 click).
        tree_no_close = _ax_tree_for_display(d.bounds, 2, include_close=False)
        with (
            mock.patch("space_reconciler.mission_control.capture_snapshot", return_value=snap_mismatch),
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=lambda: (480.0, 85.0)),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control._dock_ax_trees", return_value=tree_no_close),
            mock.patch("space_reconciler.mission_control.post_mouse_event") as mouse_mock,
            mock.patch("space_reconciler.mission_control.time.sleep"),
        ):
            with self.assertRaises(RuntimeError):
                sess.delete_empty_space(d, 1, expected_uuid="BLANK")
        self.assertFalse(any(c.args[0] == kCGEventLeftMouseDown for c in mouse_mock.call_args_list))

        # Succeed cleanly when AX close button is present.
        tree_with_close = _ax_tree_for_display(d.bounds, 2, include_close=True)
        posted: list[tuple[int, float, float]] = []
        cursor_pos = [480.0, 85.0]

        def track_mouse(t: int, x: float, y: float, **_k: object) -> None:
            posted.append((t, x, y))
            cursor_pos[0] = x
            cursor_pos[1] = y

        with (
            mock.patch("space_reconciler.mission_control.capture_snapshot", return_value=snap_mismatch),
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=lambda: (cursor_pos[0], cursor_pos[1])),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control._dock_ax_trees", return_value=tree_with_close),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=track_mouse),
            mock.patch("space_reconciler.mission_control.time.sleep"),
        ):
            sess.delete_empty_space(d, 1, expected_uuid="BLANK")
        self.assertIn((kCGEventLeftMouseDown, 411.0, 51.0), posted)
        self.assertIn((kCGEventLeftMouseUp, 411.0, 51.0), posted)

    def test_execute_seam_drag_aborts_on_step_1_and_probe_disabled_locked_guards(self) -> None:
        posted: list[tuple[int, float, float]] = []

        def fake_mouse(etype: int, x: float, y: float, **_k: object) -> None:
            posted.append((etype, x, y))

        with (
            mock.patch("space_reconciler.probe.is_disabled", side_effect=[False, True]),
            mock.patch("space_reconciler.probe.is_key_down", return_value=False),
            mock.patch("space_reconciler.probe.get_cursor_location", return_value=(100.0, 100.0)),
            mock.patch("space_reconciler.probe.post_mouse_event", side_effect=fake_mouse),
            mock.patch("space_reconciler.probe.time.sleep"),
        ):
            ok = probe._execute_seam_drag(
                (100.0, 100.0),
                (500.0, 100.0),
                (800.0, 100.0),
                Rect(0.0, 0.0, 500.0, 500.0),
                Rect(500.0, 0.0, 500.0, 500.0),
            )
        self.assertFalse(ok)
        self.assertEqual([p for p in posted if p[0] == kCGEventLeftMouseUp], [(kCGEventLeftMouseUp, 100.0, 100.0)])

        with (
            mock.patch("space_reconciler.probe.is_disabled", return_value=True),
            mock.patch("sys.stderr", new=io.StringIO()),
        ):
            self.assertEqual(probe._cmd_probe_mc(argparse.Namespace(delay=0.0, depth=2, hover=False, out=None)), 2)

        snap_sole = SystemSnapshot(
            displays=[
                _disp("builtin", [SpaceState(1, "B1", 0, True, 1), SpaceState(2, "FS", 4, False, 1)]),
                _disp("external", [SpaceState(3, "E1", 0, True, 0)]),
            ],
            timestamp=1.0,
        )
        drag_args = argparse.Namespace(
            space_uuid="B1",
            target_role="external",
            dry_run=True,
            revert=False,
            delay=0.0,
            src_x=None,
            src_y=None,
            dst_x=None,
            dst_y=None,
            out=None,
        )
        with (
            mock.patch("space_reconciler.probe.is_disabled", return_value=False),
            mock.patch("space_reconciler.probe.capture_snapshot", return_value=snap_sole),
            mock.patch("sys.stderr", new=io.StringIO()),
        ):
            self.assertEqual(probe._cmd_probe_drag(drag_args), 2)

    def test_sleep_checked_throttles_lock_checks_and_probe_mc_checks_ax_before_open(self) -> None:
        d = _disp()
        lock_calls = 0

        def fake_locked() -> bool:
            nonlocal lock_calls
            lock_calls += 1
            return False

        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=fake_locked,
            is_trusted_fn=lambda: True,
        )
        fake_now = [100.0]

        def fake_monotonic() -> float:
            return fake_now[0]

        def fake_sleep(dt: float) -> None:
            fake_now[0] += dt

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.time.monotonic", side_effect=fake_monotonic),
            mock.patch("space_reconciler.mission_control.time.sleep", side_effect=fake_sleep),
        ):
            sess._sleep_checked(0.30)
        # First check at t=100.0 + second check at t>=100.25 -> 2 calls across 15+ 0.02s slices.
        self.assertEqual(lock_calls, 2)

        with (
            mock.patch("space_reconciler.probe.is_disabled", return_value=False),
            mock.patch("space_reconciler.probe.is_screen_locked", return_value=False),
            mock.patch("space_reconciler.probe.is_accessibility_trusted", return_value=False),
            mock.patch("space_reconciler.probe._open_mission_control") as open_mock,
            mock.patch("sys.stderr", new=io.StringIO()),
        ):
            rc = probe._cmd_probe_mc(argparse.Namespace(delay=0.0, depth=2, hover=False, out=None))
        self.assertEqual(rc, 2)
        open_mock.assert_not_called()

    def test_probe_mc_redaction_and_probe_drag_dry_run_safety(self) -> None:
        snap = SystemSnapshot(
            displays=[
                _disp("builtin", [SpaceState(1, "B1", 0, True, 1), SpaceState(2, "B2", 0, False, 0)]),
                _disp("external", [SpaceState(3, "E1", 0, True, 0)]),
            ],
            timestamp=1.0,
        )
        sample_tree = [
            {
                "role": "AXWindow",
                "title": "Secret Corporate Doc",
                "description": "Private Email",
                "children": [{"role": "AXButton", "title": "Close Secret"}],
            }
        ]

        args_redacted = argparse.Namespace(delay=0.0, depth=4, hover=False, out=None, include_titles=False)
        buf = io.StringIO()
        with (
            mock.patch("space_reconciler.probe.is_screen_locked", return_value=False),
            mock.patch("space_reconciler.probe.capture_snapshot", return_value=snap),
            mock.patch("space_reconciler.probe._pgrep_pids", return_value=[101]),
            mock.patch("space_reconciler.probe._open_mission_control"),
            mock.patch("space_reconciler.probe._close_mission_control"),
            mock.patch("space_reconciler.probe.ax_dump_tree", return_value=sample_tree),
            mock.patch("space_reconciler.probe.is_accessibility_trusted", return_value=True),
            redirect_stdout(buf),
        ):
            rc = probe._cmd_probe_mc(args_redacted)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["titles_redacted"])
        self.assertNotIn("Secret Corporate Doc", buf.getvalue())
        self.assertNotIn("Private Email", buf.getvalue())
        self.assertEqual(payload["Dock"][0]["tree"][0]["title"], "[redacted]")
        self.assertEqual(payload["Dock"][0]["tree"][0]["children"][0]["title"], "[redacted]")

        # --include-titles retains raw titles.
        args_raw = argparse.Namespace(delay=0.0, depth=4, hover=False, out=None, include_titles=True)
        buf_raw = io.StringIO()
        with (
            mock.patch("space_reconciler.probe.is_screen_locked", return_value=False),
            mock.patch("space_reconciler.probe.capture_snapshot", return_value=snap),
            mock.patch("space_reconciler.probe._pgrep_pids", return_value=[101]),
            mock.patch("space_reconciler.probe._open_mission_control"),
            mock.patch("space_reconciler.probe._close_mission_control"),
            mock.patch("space_reconciler.probe.ax_dump_tree", return_value=sample_tree),
            mock.patch("space_reconciler.probe.is_accessibility_trusted", return_value=True),
            redirect_stdout(buf_raw),
        ):
            self.assertEqual(probe._cmd_probe_mc(args_raw), 0)
        self.assertIn("Secret Corporate Doc", buf_raw.getvalue())

        # probe-drag --dry-run must never open Mission Control or post mouse events.
        drag_args = argparse.Namespace(
            space_uuid="B1",
            target_role="external",
            dry_run=True,
            revert=False,
            delay=0.0,
            src_x=None,
            src_y=None,
            dst_x=None,
            dst_y=None,
            out=None,
        )
        drag_buf = io.StringIO()
        with (
            mock.patch("space_reconciler.probe.capture_snapshot", return_value=snap),
            mock.patch("space_reconciler.probe._open_mission_control") as open_mock,
            mock.patch("space_reconciler.probe.post_mouse_event") as mouse_mock,
            redirect_stdout(drag_buf),
        ):
            self.assertEqual(probe._cmd_probe_drag(drag_args), 0)
        open_mock.assert_not_called()
        mouse_mock.assert_not_called()
        self.assertTrue(json.loads(drag_buf.getvalue())["plan"]["dry_run"])

    def test_move_cursor_checked_tolerates_async_windowserver_lag_and_aborts_on_real_motion(self) -> None:
        d = _disp()
        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        fake_now = [100.0]
        cursor = [(100.0, 500.0)]
        pending_target: list[tuple[float, float, float] | None] = [None]

        def fake_monotonic() -> float:
            return fake_now[0]

        def fake_post(_etype: int, x: float, y: float, **_kw: object) -> None:
            # Simulate WindowServer taking 25 ms to deliver the async cursor warp.
            pending_target[0] = (fake_now[0] + 0.025, x, y)

        def fake_cursor() -> tuple[float, float]:
            pend = pending_target[0]
            if pend is not None and fake_now[0] >= pend[0]:
                cursor[0] = (pend[1], pend[2])
                pending_target[0] = None
            return cursor[0]

        def fake_sleep(dt: float) -> None:
            fake_now[0] += dt

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.time.monotonic", side_effect=fake_monotonic),
            mock.patch("space_reconciler.mission_control.time.sleep", side_effect=fake_sleep),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=fake_post),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=fake_cursor),
        ):
            # Must NOT false-abort while WindowServer delivers the 1900 px jump over 25 ms.
            sess._move_cursor_checked((849.0, -1436.0), 0.25)
            self.assertEqual(cursor[0], (849.0, -1436.0))

        # After arrival, real user motion >45 px away must still abort immediately.
        fake_now[0] = 200.0
        cursor[0] = (100.0, 500.0)
        pending_target[0] = None

        def fake_sleep_with_user_jerk(dt: float) -> None:
            fake_now[0] += dt
            if fake_now[0] >= 200.10:
                cursor[0] = (960.0, -1436.0)
                pending_target[0] = None

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.time.monotonic", side_effect=fake_monotonic),
            mock.patch("space_reconciler.mission_control.time.sleep", side_effect=fake_sleep_with_user_jerk),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=fake_post),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=fake_cursor),
        ):
            with self.assertRaises(mc.UserAbortError):
                sess._move_cursor_checked((849.0, -1436.0), 0.25)

    def test_drag_segments_tolerates_frame_lag_and_aborts_off_path(self) -> None:
        d = _disp()
        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        fake_now = [10.0]
        queue: list[tuple[float, float, float]] = []
        cursor = [(1137.0, -1367.0)]

        def fake_monotonic() -> float:
            return fake_now[0]

        def fake_post(_etype: int, x: float, y: float, **_kw: object) -> None:
            # 22 ms lag on 15 ms steps -> cursor trails 1-2 steps behind (>45 px on 76 px steps).
            queue.append((fake_now[0] + 0.022, x, y))

        def fake_cursor() -> tuple[float, float]:
            while queue and fake_now[0] >= queue[0][0]:
                _, cx, cy = queue.pop(0)
                cursor[0] = (cx, cy)
            return cursor[0]

        def fake_sleep(dt: float) -> None:
            fake_now[0] += dt

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control.time.monotonic", side_effect=fake_monotonic),
            mock.patch("space_reconciler.mission_control.time.sleep", side_effect=fake_sleep),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=fake_post),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=fake_cursor),
        ):
            sess._drag_segments(
                [
                    ((1137.0, -1367.0), 0, 0.0),
                    ((864.0, 0.0), 18, 0.0),
                    ((864.0, 91.0), 6, 0.12),
                ]
            )

        # Perpendicular physical mouse pull >45 px off the drag line must still abort and release mouseUp.
        posted: list[tuple[int, float, float]] = []
        drag_count = 0

        def post_and_track(etype: int, x: float, y: float, **_kw: object) -> None:
            nonlocal drag_count
            posted.append((etype, x, y))
            if etype == mc.kCGEventLeftMouseDragged:
                drag_count += 1

        def cursor_pulls_off_path() -> tuple[float, float]:
            if drag_count >= 3:
                return (500.0, -500.0)
            return (1137.0, -1367.0)

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control.time.sleep"),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=post_and_track),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=cursor_pulls_off_path),
        ):
            with self.assertRaises(mc.UserAbortError):
                sess._drag_segments([((1137.0, -1367.0), 0, 0.0), ((864.0, 0.0), 18, 0.0)])
        self.assertTrue(any(p[0] == kCGEventLeftMouseUp for p in posted))

    def test_point_to_segment_distance(self) -> None:
        self.assertAlmostEqual(mc._point_to_segment_distance((5.0, 0.0), (0.0, 0.0), (10.0, 0.0)), 0.0)
        self.assertAlmostEqual(mc._point_to_segment_distance((5.0, 4.0), (0.0, 0.0), (10.0, 0.0)), 4.0)
        self.assertAlmostEqual(mc._point_to_segment_distance((-3.0, 4.0), (0.0, 0.0), (10.0, 0.0)), 5.0)
        self.assertAlmostEqual(mc._point_to_segment_distance((13.0, 4.0), (0.0, 0.0), (10.0, 0.0)), 5.0)
        self.assertAlmostEqual(mc._point_to_segment_distance((3.0, 4.0), (0.0, 0.0), (0.0, 0.0)), 5.0)
        # Diagonal negative-Y segment matching external-above-builtin drag geometry.
        self.assertAlmostEqual(
            mc._point_to_segment_distance((1000.5, -683.5), (1137.0, -1367.0), (864.0, 0.0)),
            0.0,
            places=5,
        )

    def test_move_cursor_checked_aborts_on_stall_timeout_and_pre_arrival_motion(self) -> None:
        d = _disp()
        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        # Stall timeout even when time.sleep is mocked without mocking time.monotonic (skipped_sleep path).
        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.time.sleep"),
            mock.patch("space_reconciler.mission_control.post_mouse_event"),
            mock.patch("space_reconciler.mission_control.get_cursor_location", return_value=(100.0, 500.0)),
        ):
            with self.assertRaises(mc.UserAbortError) as ctx:
                sess._move_cursor_checked((849.0, -1436.0), 0.25)
        self.assertIn("mode=point", str(ctx.exception))
        self.assertIn("dist=", str(ctx.exception))
        self.assertIn("cur=(100.0,500.0)", str(ctx.exception))
        self.assertIn("expected=(849.0,-1436.0)", str(ctx.exception))

        # Pre-arrival physical mouse jerk away from both origin and target aborts immediately.
        fake_now = [300.0]
        cursor = [(100.0, 500.0)]

        def post_noop(_t: int, _x: float, _y: float, **_k: object) -> None:
            cursor[0] = (300.0, 500.0)  # User pulled away from origin before warp arrived

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.time.monotonic", side_effect=lambda: fake_now[0]),
            mock.patch("space_reconciler.mission_control.time.sleep", side_effect=lambda dt: fake_now.__setitem__(0, fake_now[0] + dt)),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=post_noop),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=lambda: cursor[0]),
        ):
            with self.assertRaises(mc.UserAbortError) as ctx_pre:
                sess._move_cursor_checked((849.0, -1436.0), 0.25)
        self.assertIn("mode=origin", str(ctx_pre.exception))
        self.assertIn("origin=(100.0,500.0)", str(ctx_pre.exception))

    def test_delete_empty_space_aborts_if_close_warp_stalls(self) -> None:
        d = _disp(
            "external",
            [SpaceState(1, "E1", 0, True, 0), SpaceState(2, "BLANK", 0, False, 0)],
        )
        snap = SystemSnapshot(displays=[d], timestamp=1.0)
        tree_with_close = _ax_tree_for_display(d.bounds, 2, include_close=True)
        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        posted: list[tuple[int, float, float]] = []

        def record(etype: int, x: float, y: float, **_k: object) -> None:
            posted.append((etype, x, y))

        # Cursor reaches hover_pt (480, 85), then stalls there and refuses to reach close_pt (411, 51).
        with (
            mock.patch("space_reconciler.mission_control.capture_snapshot", return_value=snap),
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.get_cursor_location", return_value=(480.0, 85.0)),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control._dock_ax_trees", return_value=tree_with_close),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=record),
            mock.patch("space_reconciler.mission_control.time.sleep"),
        ):
            with self.assertRaises(mc.UserAbortError):
                sess.delete_empty_space(d, 1, expected_uuid="BLANK")
        self.assertFalse(any(p[0] == kCGEventLeftMouseDown for p in posted))

    def test_drag_segments_aborts_on_backward_pull_and_stall(self) -> None:
        d = _disp()
        sess = mc.MissionControlSession(
            [d],
            is_locked_fn=lambda: False,
            is_trusted_fn=lambda: True,
        )
        # Repro A: user pulls backward 120 px along a horizontal reorder drag.
        fake_now = [10.0]
        cursor = [(480.0, -1367.0)]
        step_seen = [0]
        posted: list[tuple[int, float, float]] = []

        def post_with_backtrack(etype: int, x: float, y: float, **_k: object) -> None:
            posted.append((etype, x, y))
            if etype == mc.kCGEventLeftMouseDragged:
                step_seen[0] += 1
                if step_seen[0] < 12:
                    cursor[0] = (x, y)
                else:
                    # User pulls backward along the exact drag axis.
                    cursor[0] = (x - 120.0, y)
            elif etype == mc.kCGEventMouseMoved:
                cursor[0] = (x, y)

        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control.time.monotonic", side_effect=lambda: fake_now[0]),
            mock.patch("space_reconciler.mission_control.time.sleep", side_effect=lambda dt: fake_now.__setitem__(0, fake_now[0] + dt)),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=post_with_backtrack),
            mock.patch("space_reconciler.mission_control.get_cursor_location", side_effect=lambda: cursor[0]),
        ):
            with self.assertRaises(mc.UserAbortError) as ctx_bt:
                sess._drag_segments([((480.0, -1367.0), 0, 0.0), ((1260.0, -1367.0), 24, 0.35)])
        self.assertIn("mode=backtrack", str(ctx_bt.exception))
        self.assertTrue(any(p[0] == kCGEventLeftMouseUp for p in posted))

        # Repro B: cursor completely stalls at p0 across a segment -> aborts once 120 ms trail advances >45 px.
        fake_now[0] = 50.0
        posted.clear()
        with (
            mock.patch("space_reconciler.mission_control.is_key_down", return_value=False),
            mock.patch("space_reconciler.mission_control.is_mission_control_open", return_value=True),
            mock.patch("space_reconciler.mission_control.time.monotonic", side_effect=lambda: fake_now[0]),
            mock.patch("space_reconciler.mission_control.time.sleep", side_effect=lambda dt: fake_now.__setitem__(0, fake_now[0] + dt)),
            mock.patch("space_reconciler.mission_control.post_mouse_event", side_effect=lambda t, x, y, **_k: posted.append((t, x, y))),
            mock.patch("space_reconciler.mission_control.get_cursor_location", return_value=(480.0, -1367.0)),
        ):
            with self.assertRaises(mc.UserAbortError) as ctx_stall:
                sess._drag_segments([((480.0, -1367.0), 0, 0.0), ((1260.0, -1367.0), 24, 0.0)])
        self.assertIn("mode=trail", str(ctx_stall.exception))
        self.assertTrue(any(p[0] == kCGEventLeftMouseUp for p in posted))

    def test_probe_execute_seam_drag_survives_22ms_corner_lag_and_aborts_on_lock(self) -> None:
        fake_now = [100.0]
        queue: list[tuple[float, float, float]] = []
        cursor = [(1137.0, -1367.0)]
        posted: list[tuple[int, float, float]] = []

        def fake_post(etype: int, x: float, y: float, **_k: object) -> None:
            posted.append((etype, x, y))
            if etype in (mc.kCGEventMouseMoved, mc.kCGEventLeftMouseDragged):
                queue.append((fake_now[0] + 0.022, x, y))

        def fake_cursor() -> tuple[float, float]:
            while queue and fake_now[0] >= queue[0][0]:
                _, cx, cy = queue.pop(0)
                cursor[0] = (cx, cy)
            return cursor[0]

        with (
            mock.patch("space_reconciler.probe.is_disabled", return_value=False),
            mock.patch("space_reconciler.probe.is_key_down", return_value=False),
            mock.patch("space_reconciler.probe.is_screen_locked", return_value=False),
            mock.patch("space_reconciler.probe.time.monotonic", side_effect=lambda: fake_now[0]),
            mock.patch("space_reconciler.probe.time.sleep", side_effect=lambda dt: fake_now.__setitem__(0, fake_now[0] + dt)),
            mock.patch("space_reconciler.probe.post_mouse_event", side_effect=fake_post),
            mock.patch("space_reconciler.probe.get_cursor_location", side_effect=fake_cursor),
        ):
            ok = probe._execute_seam_drag(
                (1137.0, -1367.0),
                (864.0, 0.0),
                (1059.0, 91.0),
                Rect(-431.0, -1440.0, 2560.0, 1440.0),
                Rect(0.0, 0.0, 1728.0, 1117.0),
            )
        self.assertTrue(ok)
        self.assertEqual([p for p in posted if p[0] == kCGEventLeftMouseUp], [(kCGEventLeftMouseUp, 1059.0, 91.0)])

        # Screen lock during drag must abort cleanly and release LeftMouseUp.
        posted_lock: list[tuple[int, float, float]] = []
        with (
            mock.patch("space_reconciler.probe.is_disabled", return_value=False),
            mock.patch("space_reconciler.probe.is_key_down", return_value=False),
            mock.patch("space_reconciler.probe.is_screen_locked", return_value=True),
            mock.patch("space_reconciler.probe.post_mouse_event", side_effect=lambda t, x, y, **_k: posted_lock.append((t, x, y))),
            mock.patch("space_reconciler.probe.get_cursor_location", return_value=(1137.0, -1367.0)),
            mock.patch("space_reconciler.probe.time.sleep"),
        ):
            ok_locked = probe._execute_seam_drag(
                (1137.0, -1367.0),
                (864.0, 0.0),
                (1059.0, 91.0),
                Rect(-431.0, -1440.0, 2560.0, 1440.0),
                Rect(0.0, 0.0, 1728.0, 1117.0),
            )
        self.assertFalse(ok_locked)
        self.assertFalse(any(p[0] == kCGEventLeftMouseDown for p in posted_lock))


if __name__ == "__main__":
    unittest.main()
