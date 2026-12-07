"""Read-only smoke tests for live macOS introspection and seam geometry."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.macos_api import is_screen_locked, seconds_since_user_input
from space_reconciler.state import Rect, capture_snapshot, compute_seam_waypoint


@unittest.skipUnless(sys.platform == "darwin", "requires macOS")
class SmokeMacOSTest(unittest.TestCase):
    """Read-only tests against live macOS CoreGraphics/SkyLight APIs and geometry helpers."""

    def test_capture_snapshot_live(self) -> None:
        snap = capture_snapshot()
        self.assertGreaterEqual(len(snap.displays), 1)
        self.assertGreater(snap.timestamp, 0.0)
        for disp in snap.displays:
            self.assertTrue(disp.uuid)
            self.assertIn(disp.role, ("builtin", "external"))
            self.assertGreater(disp.bounds.width, 0.0)
            self.assertGreater(disp.bounds.height, 0.0)
            self.assertGreaterEqual(len(disp.spaces), 1)
            for sp in disp.spaces:
                self.assertGreater(sp.space_id, 0)
                self.assertTrue(sp.uuid)
                if sp.user_window_count is not None:
                    self.assertGreaterEqual(sp.user_window_count, 0)

    def test_session_and_idle_queries(self) -> None:
        locked = is_screen_locked()
        self.assertIsInstance(locked, bool)
        idle = seconds_since_user_input()
        self.assertIsInstance(idle, float)
        self.assertGreaterEqual(idle, 0.0)

    def test_compute_seam_waypoint_all_placements(self) -> None:
        builtin = Rect(0.0, 0.0, 1728.0, 1117.0)

        # External arranged above builtin and offset left.
        ext_above = Rect(-431.0, -1440.0, 2560.0, 1440.0)
        self.assertEqual(compute_seam_waypoint(builtin, ext_above), (864.0, 0.0))
        self.assertEqual(compute_seam_waypoint(ext_above, builtin), (864.0, 0.0))

        # External arranged below builtin, shifted right.
        ext_below = Rect(200.0, 1117.0, 2560.0, 1440.0)
        self.assertEqual(compute_seam_waypoint(builtin, ext_below), (964.0, 1117.0))
        self.assertEqual(compute_seam_waypoint(ext_below, builtin), (964.0, 1117.0))

        # External arranged to the left of builtin, vertically offset.
        ext_left = Rect(-2560.0, -200.0, 2560.0, 1440.0)
        self.assertEqual(compute_seam_waypoint(builtin, ext_left), (0.0, 558.5))
        self.assertEqual(compute_seam_waypoint(ext_left, builtin), (0.0, 558.5))

        # External arranged to the right of builtin, vertically offset.
        ext_right = Rect(1728.0, 100.0, 2560.0, 1440.0)
        self.assertEqual(compute_seam_waypoint(builtin, ext_right), (1728.0, 608.5))
        self.assertEqual(compute_seam_waypoint(ext_right, builtin), (1728.0, 608.5))


if __name__ == "__main__":
    unittest.main()
