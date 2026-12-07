"""Unit tests for lazy macOS framework loading, CF memory safety, and fail-closed bindings."""

from __future__ import annotations

import ctypes
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from space_reconciler import macos_api, state


class FakeCF:
    def __init__(self) -> None:
        self.released: list[int] = []
        self.retained: list[int] = []
        self.type_map: dict[int, int] = {}

    def CFRelease(self, ref: int) -> None:
        self.released.append(int(ref))

    def CFRetain(self, ref: int) -> int:
        self.retained.append(int(ref))
        return int(ref)

    def CFGetTypeID(self, ref: int) -> int:
        return self.type_map.get(int(ref), 0)

    def CFDataGetLength(self, _ref: int) -> int:
        return 8

    def CFDataGetBytePtr(self, _ref: int) -> int:
        return 0


class FakeCG:
    def __init__(self) -> None:
        self.posted_events: list[int] = []
        self.set_flags_calls: list[tuple[int, int]] = []
        self.sources_created: list[int] = []
        self.session_ptr: int = 100
        self.display_asleep: int = 0
        self.active_ids: list[int] = [1]
        self.next_ev = 500
        self.next_src = 900

    def CGSessionCopyCurrentDictionary(self) -> int:
        return self.session_ptr

    def CGGetActiveDisplayList(self, max_displays: int, out_ids: Any, out_count: Any) -> int:
        count_ptr = ctypes.cast(out_count, ctypes.POINTER(ctypes.c_uint32))
        if max_displays == 0:
            count_ptr[0] = len(self.active_ids)
            return 0
        for idx, did in enumerate(self.active_ids[:max_displays]):
            out_ids[idx] = did
        count_ptr[0] = len(self.active_ids)
        return 0

    def CGDisplayIsAsleep(self, _did: int) -> int:
        return self.display_asleep

    def CGWindowListCopyWindowInfo(self, _opts: int, _rel: int) -> int:
        return 0

    def CGEventSourceCreate(self, state_id: int) -> int:
        self.sources_created.append(state_id)
        self.next_src += 1
        return self.next_src

    def CGEventCreateMouseEvent(self, _src: Any, _etype: int, _pt: Any, _btn: int) -> int:
        self.next_ev += 1
        return self.next_ev

    def CGEventCreateKeyboardEvent(self, _src: Any, _keycode: int, _down: bool) -> int:
        self.next_ev += 1
        return self.next_ev

    def CGEventSetFlags(self, ev: int, flags: int) -> None:
        self.set_flags_calls.append((int(ev), int(flags)))

    def CGEventSetIntegerValueField(self, _ev: int, _field: int, _val: int) -> None:
        pass

    def CGEventPost(self, _tap: int, ev: int) -> None:
        self.posted_events.append(int(ev))


class MacOSAPITest(unittest.TestCase):
    def test_lazy_loading_and_hotkey_parsing_without_frameworks(self) -> None:
        mods, code = macos_api.parse_hotkey_spec("ctrl+cmd+r")
        self.assertGreater(mods, 0)
        self.assertEqual(code, 15)

        if sys.platform != "darwin":
            with self.assertRaises(macos_api.MacOSFrameworkUnavailableError):
                macos_api.is_screen_locked()
            with self.assertRaises(macos_api.MacOSFrameworkUnavailableError):
                macos_api.get_managed_display_spaces()

    def test_ax_element_retains_and_safely_releases_even_if_global_cleared(self) -> None:
        fake_cf = FakeCF()
        with (
            mock.patch.object(macos_api, "_ensure_frameworks"),
            mock.patch.object(macos_api, "_cf", fake_cf),
            mock.patch.object(macos_api, "_TID_AX_ELEMENT", 99),
        ):
            fake_cf.type_map[777] = 99
            elem = macos_api.cf_to_py(777)
            self.assertIsInstance(elem, macos_api.AXElement)
            self.assertEqual(fake_cf.retained, [777])

        with mock.patch.object(macos_api, "_cf", None):
            elem.release()
        self.assertEqual(fake_cf.released, [777])

    def test_cf_to_py_data_guards_null_byte_ptr(self) -> None:
        fake_cf = FakeCF()
        with (
            mock.patch.object(macos_api, "_ensure_frameworks"),
            mock.patch.object(macos_api, "_cf", fake_cf),
            mock.patch.object(macos_api, "_TID_DATA", 88),
        ):
            fake_cf.type_map[123] = 88
            self.assertEqual(macos_api.cf_to_py(123), b"")

    def test_is_screen_locked_pure_cg_fail_closed_matrix(self) -> None:
        self.assertFalse(hasattr(macos_api, "subprocess"))
        fake_cf = FakeCF()
        fake_cg = FakeCG()

        def run_locked(
            session_val: Any,
            *,
            windows_val: list[dict[str, Any]] | None = None,
            asleep: int = 0,
            active_ids: list[int] | None = None,
            check_screensaver: bool = True,
        ) -> bool:
            fake_cg.display_asleep = asleep
            fake_cg.active_ids = [1] if active_ids is None else active_ids
            with (
                mock.patch.object(macos_api, "_ensure_frameworks"),
                mock.patch.object(macos_api, "_cf", fake_cf),
                mock.patch.object(macos_api, "_cg", fake_cg),
                mock.patch.object(macos_api, "cf_to_py", return_value=session_val),
                mock.patch.object(macos_api, "copy_window_list_on_screen", return_value=windows_val),
            ):
                return macos_api.is_screen_locked(check_screensaver=check_screensaver)

        # NULL session dictionary -> locked.
        fake_cg.session_ptr = 0
        self.assertTrue(run_locked({}, windows_val=[]))
        fake_cg.session_ptr = 100

        # Non-dict session, explicit lock, off-console, login not done, display asleep, empty displays.
        self.assertTrue(run_locked("not-a-dict", windows_val=[]))
        self.assertTrue(run_locked({"CGSSessionScreenIsLocked": True}, windows_val=[]))
        self.assertTrue(run_locked({"kCGSSessionOnConsoleKey": False}, windows_val=[]))
        self.assertTrue(run_locked({"kCGSessionLoginDoneKey": False}, windows_val=[]))
        self.assertTrue(
            run_locked({"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True}, windows_val=[], asleep=1)
        )
        self.assertTrue(
            run_locked({"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True}, windows_val=[], active_ids=[])
        )

        # Fail closed when copy_window_list_on_screen() returns None, or ScreenSaverEngine is on screen.
        self.assertTrue(
            run_locked({"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True}, windows_val=None)
        )
        self.assertTrue(
            run_locked(
                {"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True},
                windows_val=[{"kCGWindowOwnerName": "ScreenSaverEngine"}],
            )
        )
        self.assertFalse(
            run_locked(
                {"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True},
                windows_val=None,
                check_screensaver=False,
            )
        )
        self.assertFalse(
            run_locked(
                {"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True},
                windows_val=[{"kCGWindowOwnerName": "Finder"}],
            )
        )

    def test_window_queries_and_skylight_fail_closed(self) -> None:
        fake_cf = FakeCF()
        fake_cg = FakeCG()
        fake_sl = mock.MagicMock()
        fake_sl.SLSMainConnectionID.return_value = 0

        with (
            mock.patch.object(macos_api, "_ensure_frameworks"),
            mock.patch.object(macos_api, "_ensure_skylight"),
            mock.patch.object(macos_api, "_cf", fake_cf),
            mock.patch.object(macos_api, "_cg", fake_cg),
            mock.patch.object(macos_api, "_sl", fake_sl),
        ):
            self.assertIsNone(macos_api.copy_window_list_all())
            self.assertIsNone(macos_api.copy_window_list_on_screen())
            self.assertIsNone(macos_api.get_spaces_for_window(42))
            with self.assertRaises(macos_api.SkyLightUnavailableError):
                macos_api.get_managed_display_spaces()

        with (
            mock.patch("space_reconciler.state.get_active_displays", return_value=[
                {
                    "display_id": 1,
                    "uuid": "BUILTIN",
                    "is_builtin": True,
                    "is_main": True,
                    "bounds": {"x": 0.0, "y": 0.0, "width": 100.0, "height": 100.0},
                }
            ]),
            mock.patch("space_reconciler.state.get_managed_display_spaces", return_value=[
                {
                    "Display Identifier": "BUILTIN",
                    "Current Space": {"ManagedSpaceID": 10},
                    "Spaces": [
                        {"ManagedSpaceID": 10, "uuid": "B1", "type": 0},
                        {"ManagedSpaceID": 11, "uuid": "   ", "type": 0},
                    ],
                }
            ]),
            mock.patch("space_reconciler.state.copy_window_list_all", return_value=None),
        ):
            snap = state.capture_snapshot()
        self.assertEqual(len(snap.displays[0].spaces), 1)
        self.assertEqual(snap.displays[0].spaces[0].uuid, "B1")
        self.assertIsNone(snap.displays[0].spaces[0].user_window_count)

    def test_post_mouse_and_key_use_private_source_and_reset_flags(self) -> None:
        fake_cf = FakeCF()
        fake_cg = FakeCG()
        with (
            mock.patch.object(macos_api, "_ensure_frameworks"),
            mock.patch.object(macos_api, "_cf", fake_cf),
            mock.patch.object(macos_api, "_cg", fake_cg),
        ):
            macos_api.post_mouse_event(macos_api.kCGEventMouseMoved, 10.0, 20.0)
            macos_api.post_key_event(macos_api.KEY_ESCAPE, True)

        self.assertEqual(
            fake_cg.sources_created,
            [macos_api.kCGEventSourceStatePrivate, macos_api.kCGEventSourceStatePrivate],
        )
        self.assertEqual(fake_cg.set_flags_calls, [(501, 0), (502, 0)])
        self.assertEqual(fake_cg.posted_events, [501, 502])
        self.assertEqual(fake_cf.released, [501, 901, 502, 902])

    def test_passive_hotkey_tap_retains_run_loop_ignores_autorepeat_and_fires_escape(self) -> None:
        fake_cf = FakeCF()
        fake_cg = mock.MagicMock()
        captured_cb: list[Any] = []

        def fake_tap_create(_tap: int, _place: int, _opt: int, _mask: int, cb: Any, _ctx: Any) -> int:
            captured_cb.append(cb)
            return 1234

        fake_cg.CGEventTapCreate.side_effect = fake_tap_create
        fake_cf.CFMachPortCreateRunLoopSource = lambda _alloc, _port, _order: 5678
        fake_cf.CFRunLoopGetCurrent = lambda: 9999
        fake_cf.CFRunLoopAddSource = mock.MagicMock()
        fake_cf.CFRunLoopRemoveSource = mock.MagicMock()
        fake_cf.CFRunLoopSourceInvalidate = mock.MagicMock()
        fake_cf.CFMachPortInvalidate = mock.MagicMock()

        escaped = 0
        triggered = 0

        def on_esc() -> None:
            nonlocal escaped
            escaped += 1

        def on_hotkey() -> None:
            nonlocal triggered
            triggered += 1

        binding_key = macos_api.parse_hotkey_spec("ctrl+cmd+r")
        with (
            mock.patch.object(macos_api, "_ensure_frameworks"),
            mock.patch.object(macos_api, "_cf", fake_cf),
            mock.patch.object(macos_api, "_cg", fake_cg),
            mock.patch.object(macos_api, "_kCFRunLoopDefaultMode", 42),
        ):
            tap = macos_api.PassiveHotkeyTap({binding_key: on_hotkey}, on_escape=on_esc)
            self.assertIn(9999, fake_cf.retained)
            cb = captured_cb[0]

            fake_cg.CGEventGetIntegerValueField.side_effect = [1]
            cb(None, macos_api.kCGEventKeyDown, 1, None)
            self.assertEqual(escaped, 0)
            self.assertEqual(triggered, 0)

            fake_cg.CGEventGetIntegerValueField.side_effect = [0, macos_api.KEY_ESCAPE]
            fake_cg.CGEventGetFlags.return_value = 0
            cb(None, macos_api.kCGEventKeyDown, 1, None)
            self.assertEqual(escaped, 1)

            fake_cg.CGEventGetIntegerValueField.side_effect = [0, binding_key[1]]
            fake_cg.CGEventGetFlags.return_value = binding_key[0]
            cb(None, macos_api.kCGEventKeyDown, 1, None)
            self.assertEqual(triggered, 1)

            tap.close()
            self.assertIsNone(tap._cb)
            self.assertEqual(fake_cf.released, [5678, 9999, 1234])


if __name__ == "__main__":
    unittest.main()
