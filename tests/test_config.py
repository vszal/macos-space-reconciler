"""Unit tests for config persistence, rolling history, undo, and DISABLED rip cord."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler.config import (
    LayoutConfig,
    ReconcilerOptions,
    SpaceEntry,
    atomic_write_text,
    config_file_path,
    config_from_dict,
    disabled_flag_path,
    ensure_private_dir,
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

    def test_atomic_save_load_roundtrip_and_private_permissions(self) -> None:
        self.assertIsNone(load_config())
        cfg_dir = Path(os.environ["SPACE_RECONCILER_CONFIG_DIR"])
        cfg_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        os.chmod(cfg_dir, 0o755)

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
        if loaded is None:
            self.fail("Expected saved LayoutConfig to load")
        self.assertEqual([e.uuid for e in loaded.builtin], ["B1"])
        self.assertEqual([e.uuid for e in loaded.external], ["E1", "E2"])
        self.assertFalse(loaded.options.notify_on_restore)

        self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(config_file_path().stat().st_mode), 0o600)

    def test_ensure_private_dir_refuses_symlink(self) -> None:
        target = Path(self._tmp.name) / "real_dir"
        target.mkdir()
        link = Path(self._tmp.name) / "symlink_dir"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            ensure_private_dir(link)

    def test_atomic_write_text_default_preserves_parent_mode_and_allows_symlink_parent(self) -> None:
        real_dir = Path(self._tmp.name) / "shared_dir"
        real_dir.mkdir(mode=0o755)
        os.chmod(real_dir, 0o755)
        sym_dir = Path(self._tmp.name) / "sym_dir"
        sym_dir.symlink_to(real_dir)

        out_file = sym_dir / "output.json"
        atomic_write_text(out_file, "hello\n")
        self.assertEqual(out_file.read_text(encoding="utf-8"), "hello\n")
        self.assertEqual(stat.S_IMODE(real_dir.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o600)

        # Refuses to overwrite a symlink target file itself.
        sym_target = real_dir / "link.json"
        sym_target.symlink_to(out_file)
        with self.assertRaises(OSError):
            atomic_write_text(sym_target, "overwrite\n")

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
        self.assertEqual(stat.S_IMODE(history_dir_path().stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(hist_files[0].stat().st_mode), 0o600)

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
        if restored1 is None:
            self.fail("Expected first undo to return a LayoutConfig")
        self.assertEqual([e.uuid for e in restored1.external], ["E5"])

        restored2 = undo_config()
        self.assertIsNotNone(restored2)
        if restored2 is None:
            self.fail("Expected second undo to return a LayoutConfig")
        self.assertEqual([e.uuid for e in restored2.external], ["E4"])

        # Exhaust remaining 3 history snapshots.
        for _ in range(3):
            self.assertIsNotNone(undo_config())
        self.assertIsNone(undo_config())

    def test_undo_skips_corrupt_history_entry(self) -> None:
        save_config(LayoutConfig(updated_at=1.0, builtin=[SpaceEntry("B1")], external=[SpaceEntry("E1")]))
        save_config(LayoutConfig(updated_at=2.0, builtin=[SpaceEntry("B1")], external=[SpaceEntry("E2")]))
        save_config(LayoutConfig(updated_at=3.0, builtin=[SpaceEntry("B1")], external=[SpaceEntry("E3")]))

        # Corrupt the newest history file (E2); undo should fall through to E1.
        newest_hist = sorted(history_dir_path().glob("*.json"), reverse=True)[0]
        newest_hist.write_text("{not valid json", encoding="utf-8")

        restored = undo_config()
        self.assertIsNotNone(restored)
        if restored is None:
            self.fail("Expected undo to skip corrupt entry and restore older valid backup")
        self.assertEqual([e.uuid for e in restored.external], ["E1"])

    def test_disabled_sentinel_toggle(self) -> None:
        self.assertFalse(is_disabled())
        set_disabled(True)
        self.assertTrue(is_disabled())
        flag = disabled_flag_path()
        self.assertTrue(flag.exists())
        self.assertEqual(stat.S_IMODE(flag.stat().st_mode), 0o600)
        set_disabled(False)
        self.assertFalse(is_disabled())

    def test_snapshot_to_config_ignores_fullscreen_empty_uuids_and_preserves_labels(self) -> None:
        existing = LayoutConfig(
            builtin=[SpaceEntry("B1", "Work-Left")],
            external=[SpaceEntry("E1", "Browser-Main")],
            options=ReconcilerOptions(delete_extra_empty_external_spaces=False),
        )
        snap = _make_snap(
            [
                SpaceState(1, "B1", 0, True, 2),
                SpaceState(2, "FS1", 4, False, 1),
                SpaceState(9, "   ", 0, False, 0),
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

    def test_schema_validation_rejects_overlap_bad_types_and_non_finite_numbers(self) -> None:
        base_roles: dict[str, Any] = {"builtin": [{"uuid": "B1"}], "external": [{"uuid": "E1"}]}

        for bad_ver in (2, True, "1", 1.5):
            with self.assertRaises(ValueError):
                config_from_dict({"version": bad_ver, "roles": base_roles})

        for bad_ts in (True, float("nan"), float("inf"), "abc"):
            with self.assertRaises(ValueError):
                config_from_dict({"version": 1, "updated_at": bad_ts, "roles": base_roles})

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

        bad_options_cases: list[dict[str, Any]] = [
            {"auto_persist_layout": "false"},
            {"delete_extra_empty_external_spaces": 1},
            {"notify_on_restore": None},
            {"min_idle_seconds": True},
            {"min_idle_seconds": -0.1},
            {"reconcile_debounce_seconds": float("nan")},
            {"post_event_cooldown_seconds": float("inf")},
            {"hotkey_restore": 123},
            {"hotkey_save": None},
        ]
        for bad_opts in bad_options_cases:
            with self.assertRaises(ValueError):
                config_from_dict({"version": 1, "roles": base_roles, "options": bad_opts})

        # Ensure JSON round-trip with valid values still passes.
        valid = config_from_dict(
            json.loads(
                json.dumps(
                    {
                        "version": 1,
                        "updated_at": 100.0,
                        "source": "manual",
                        "roles": base_roles,
                        "options": {"min_idle_seconds": 0, "hotkey_save": ""},
                    }
                )
            )
        )
        self.assertEqual(valid.options.min_idle_seconds, 0.0)
        self.assertEqual(valid.options.hotkey_save, "")


if __name__ == "__main__":
    unittest.main()
