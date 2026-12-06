"""Unit tests for config persistence, rolling history, undo, and DISABLED rip cord."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.config import (
    LayoutConfig,
    ReconcilerOptions,
    SpaceEntry,
    config_from_dict,
    disabled_flag_path,
    history_dir_path,
    is_disabled,
    load_config,
    save_config,
    set_disabled,
    snapshot_to_config,
    undo_config,
)
from space_reconciler.state import DisplayState, Rect, SpaceState, SystemSnapshot


def _make_snap(
    builtin_spaces: list[SpaceState],
    external_spaces: list[SpaceState] | None = None,
) -> SystemSnapshot:
    displays = [
        DisplayState(
            display_id=1,
            uuid="BUILTIN-DISP",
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
                uuid="EXT-DISP",
                role="external",
                is_builtin=False,
                is_main=False,
                bounds=Rect(-431.0, -1440.0, 2560.0, 1440.0),
                spaces=external_spaces,
                current_space_id=external_spaces[0].space_id if external_spaces else None,
            )
        )
    return SystemSnapshot(displays=displays, timestamp=1700000000.0)


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_cfg = os.environ.get("SPACE_RECONCILER_CONFIG_DIR")
        self._old_cache = os.environ.get("SPACE_RECONCILER_CACHE_DIR")
        os.environ["SPACE_RECONCILER_CONFIG_DIR"] = str(Path(self._tmp.name) / "config")
        os.environ["SPACE_RECONCILER_CACHE_DIR"] = str(Path(self._tmp.name) / "cache")

    def tearDown(self) -> None:
        if self._old_cfg is None:
            os.environ.pop("SPACE_RECONCILER_CONFIG_DIR", None)
        else:
            os.environ["SPACE_RECONCILER_CONFIG_DIR"] = self._old_cfg
        if self._old_cache is None:
            os.environ.pop("SPACE_RECONCILER_CACHE_DIR", None)
        else:
            os.environ["SPACE_RECONCILER_CACHE_DIR"] = self._old_cache
        self._tmp.cleanup()

    def test_atomic_save_load_roundtrip(self) -> None:
        self.assertIsNone(load_config())
        cfg = LayoutConfig(
            version=1,
            updated_at=123.5,
            source="manual",
            builtin=[SpaceEntry("b1", "Builtin-1")],
            external=[SpaceEntry("e1", "Ext-1"), SpaceEntry("e2", "Ext-2")],
            options=ReconcilerOptions(notify_on_restore=False),
        )
        save_config(cfg)
        loaded = load_config()
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual([e.uuid for e in loaded.builtin], ["B1"])
        self.assertEqual([e.uuid for e in loaded.external], ["E1", "E2"])
        self.assertFalse(loaded.options.notify_on_restore)

    def test_rolling_history_and_undo(self) -> None:
        for i in range(7):
            cfg = LayoutConfig(
                updated_at=float(i),
                builtin=[SpaceEntry("B1", "B1")],
                external=[SpaceEntry(f"E{i}", f"Ext-{i}")],
            )
            save_config(cfg)

        hist_files = sorted(history_dir_path().glob("*.json"))
        self.assertEqual(len(hist_files), 5)

        # Saving identical roles again does not create extra history.
        save_config(
            LayoutConfig(
                updated_at=999.0,
                builtin=[SpaceEntry("B1", "B1")],
                external=[SpaceEntry("E6", "Ext-6")],
            )
        )
        self.assertEqual(len(list(history_dir_path().glob("*.json"))), 5)

        # Undo walks back from E6 -> E5 -> E4.
        restored1 = undo_config()
        self.assertIsNotNone(restored1)
        assert restored1 is not None
        self.assertEqual([e.uuid for e in restored1.external], ["E5"])

        restored2 = undo_config()
        self.assertIsNotNone(restored2)
        assert restored2 is not None
        self.assertEqual([e.uuid for e in restored2.external], ["E4"])

        # Exhaust remaining 3 history snapshots.
        for _ in range(3):
            self.assertIsNotNone(undo_config())
        self.assertIsNone(undo_config())

    def test_disabled_sentinel_toggle(self) -> None:
        self.assertFalse(is_disabled())
        set_disabled(True)
        self.assertTrue(is_disabled())
        self.assertTrue(disabled_flag_path().exists())
        set_disabled(False)
        self.assertFalse(is_disabled())

    def test_snapshot_to_config_ignores_fullscreen_and_preserves_labels(self) -> None:
        existing = LayoutConfig(
            builtin=[SpaceEntry("B1", "Work-Left")],
            external=[SpaceEntry("E1", "Browser-Main")],
            options=ReconcilerOptions(delete_extra_empty_external_spaces=False),
        )
        snap = _make_snap(
            [
                SpaceState(1, "B1", 0, True, 2),
                SpaceState(2, "FS1", 4, False, 1),
            ],
            [
                SpaceState(3, "E1", 0, True, 3),
                SpaceState(4, "E2", 0, False, 1),
                SpaceState(5, "FS2", 1, False, 1),
            ],
        )
        cfg = snapshot_to_config(snap, existing=existing, source="auto")
        self.assertEqual(cfg.builtin, [SpaceEntry("B1", "Work-Left")])
        self.assertEqual(
            cfg.external,
            [SpaceEntry("E1", "Browser-Main"), SpaceEntry("E2", "Ext-2")],
        )
        self.assertFalse(cfg.options.delete_extra_empty_external_spaces)

        with self.assertRaises(ValueError):
            snapshot_to_config(_make_snap([SpaceState(1, "B1", 0, True, 1)], None))

    def test_schema_validation_rejects_overlap_and_bad_version(self) -> None:
        with self.assertRaises(ValueError):
            config_from_dict({"version": 2, "roles": {"builtin": [], "external": []}})
        with self.assertRaises(ValueError):
            config_from_dict(
                {
                    "version": 1,
                    "roles": {
                        "builtin": [{"uuid": "DUP"}],
                        "external": [{"uuid": "dup"}],
                    },
                }
            )


if __name__ == "__main__":
    unittest.main()
