"""Diagnostic CLI for live macOS Space introspection and AX probing."""

from __future__ import annotations

import argparse
import json
import math
import os
import plistlib
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .config import atomic_write_text, is_disabled
from .macos_api import (
    KEY_ESCAPE,
    ax_dump_tree,
    get_cursor_location,
    is_accessibility_trusted,
    is_key_down,
    is_screen_locked,
    kCGEventLeftMouseDown,
    kCGEventLeftMouseDragged,
    kCGEventLeftMouseUp,
    kCGEventMouseMoved,
    post_key_event,
    post_mouse_event,
    seconds_since_user_input,
)
from .mission_control import _DragTrail, _SETTLE_GRACE_SECONDS, _USER_ABORT_RADIUS_PX
from .state import DisplayState, Rect, SystemSnapshot, capture_snapshot, compute_seam_waypoint

MISSION_CONTROL_APP_PATH = "/System/Applications/Mission Control.app"


def _pgrep_pids(name: str) -> list[int]:
    try:
        proc = subprocess.run(
            ["/usr/bin/pgrep", "-u", str(os.getuid()), "-x", name],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    pids: list[int] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def _bundle_info_for_executable(exe_path: str) -> dict[str, Any]:
    path = Path(exe_path).resolve()
    for parent in path.parents:
        if parent.suffix == ".app":
            plist_path = parent / "Contents" / "Info.plist"
            if plist_path.is_file():
                try:
                    with plist_path.open("rb") as fh:
                        plist = plistlib.load(fh)
                    return {
                        "app_bundle": str(parent),
                        "bundle_id": plist.get("CFBundleIdentifier"),
                        "bundle_name": plist.get("CFBundleName"),
                        "bundle_version": plist.get("CFBundleShortVersionString"),
                    }
                except Exception as exc:
                    return {"app_bundle": str(parent), "error": str(exc)}
            return {"app_bundle": str(parent)}
    return {}


def _cmd_status(args: argparse.Namespace) -> int:
    snap = capture_snapshot()
    trusted = is_accessibility_trusted(prompt=False)
    locked = is_screen_locked()
    idle = seconds_since_user_input()

    if args.json:
        payload = {
            "ax_trusted": trusted,
            "screen_locked": locked,
            "seconds_since_user_input": round(idle, 3),
            "snapshot": asdict(snap),
        }
        print(json.dumps(payload, indent=2))
        return 0

    print(
        f"AXIsProcessTrusted={trusted} | screen_locked={locked} | "
        f"seconds_since_user_input={idle:.3f}s"
    )
    print(f"Displays ({len(snap.displays)}):")
    for disp in snap.displays:
        b = disp.bounds
        print(
            f"  - role={disp.role} id={disp.display_id} main={disp.is_main} "
            f"uuid={disp.uuid} bounds=({b.x:.0f}, {b.y:.0f}, {b.width:.0f}x{b.height:.0f}) "
            f"current_space={disp.current_space_id}"
        )
        for idx, sp in enumerate(disp.spaces):
            marker = "*" if sp.is_current else " "
            print(
                f"      [{idx}] {marker} space_id={sp.space_id:<4d} uuid={sp.uuid} "
                f"type={sp.space_type} user_windows={sp.user_window_count}"
            )
    return 0


def _emit_output(text: str, out_path: str | None) -> None:
    if out_path:
        atomic_write_text(Path(out_path), text + "\n")
    else:
        print(text)


def _redact_ax_tree(node: Any) -> Any:
    """Recursively redact sensitive window/Space title and description strings."""
    if isinstance(node, list):
        return [_redact_ax_tree(item) for item in node]
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in ("title", "description") and isinstance(v, str):
                out[k] = "[redacted]"
            else:
                out[k] = _redact_ax_tree(v)
        return out
    return node


def _cmd_probe_tcc(args: argparse.Namespace) -> int:
    exe = sys.executable
    real_exe = os.path.realpath(exe)
    trusted = is_accessibility_trusted(prompt=args.prompt)
    info = {
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "executable": exe,
        "realpath": real_exe,
        "ax_trusted": trusted,
        "bundle": _bundle_info_for_executable(real_exe),
    }
    _emit_output(json.dumps(info, indent=2), args.out)
    return 0


def _is_mission_control_open() -> bool:
    for pid in _pgrep_pids("Dock"):
        for root in ax_dump_tree(pid, max_depth=3):
            for child in root.get("children") or []:
                if isinstance(child, dict) and child.get("identifier") == "mc":
                    return True
    return False


def _wait_for_mission_control(expected_open: bool, timeout: float = 2.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_mission_control_open() == expected_open:
            return True
        time.sleep(0.1)
    return _is_mission_control_open() == expected_open


def _open_mission_control(delay: float, hover_displays: list[DisplayState] | None = None) -> None:
    if is_disabled() or is_screen_locked():
        raise RuntimeError("Aborting Mission Control open: disabled or screen locked")
    if not _is_mission_control_open():
        subprocess.run(["/usr/bin/open", MISSION_CONTROL_APP_PATH], timeout=5.0, check=True)
    if not _wait_for_mission_control(True, timeout=max(2.5, delay)):
        raise RuntimeError("Mission Control failed to open within timeout")
    time.sleep(0.35)
    if hover_displays:
        for disp in hover_displays:
            if is_disabled() or is_key_down(KEY_ESCAPE) or is_screen_locked():
                raise RuntimeError("Mission Control hover aborted by user or lock")
            post_mouse_event(
                kCGEventMouseMoved,
                disp.bounds.center_x,
                disp.bounds.y + 4.0,
            )
            time.sleep(0.35)


def _close_mission_control() -> None:
    if _is_mission_control_open():
        key_down_sent = False
        try:
            post_key_event(KEY_ESCAPE, True)
            key_down_sent = True
            time.sleep(0.03)
        finally:
            if key_down_sent:
                post_key_event(KEY_ESCAPE, False)
        _wait_for_mission_control(False, timeout=2.0)


def _cmd_probe_mc(args: argparse.Namespace) -> int:
    if is_disabled():
        print("ERROR: Emergency DISABLED sentinel is active; aborting.", file=sys.stderr)
        return 2
    if is_screen_locked():
        print("ERROR: Screen is locked; aborting.", file=sys.stderr)
        return 2
    if not is_accessibility_trusted(prompt=False):
        print("ERROR: Accessibility (AXIsProcessTrusted) is False; grant permission first.", file=sys.stderr)
        return 2

    snap = capture_snapshot()
    wm_pids = _pgrep_pids("WindowManager")
    dock_pids = _pgrep_pids("Dock")
    hover_targets = snap.displays if args.hover else None
    include_titles = bool(getattr(args, "include_titles", False))

    try:
        _open_mission_control(args.delay, hover_displays=hover_targets)
        wm_entries = [
            {"pid": pid, "tree": ax_dump_tree(pid, max_depth=args.depth)} for pid in wm_pids
        ]
        dock_entries = [
            {"pid": pid, "tree": ax_dump_tree(pid, max_depth=args.depth)} for pid in dock_pids
        ]
        if not include_titles:
            wm_entries = _redact_ax_tree(wm_entries)
            dock_entries = _redact_ax_tree(dock_entries)

        output = {
            "ax_trusted": True,
            "titles_redacted": not include_titles,
            "WindowManager": wm_entries,
            "Dock": dock_entries,
        }
        _emit_output(json.dumps(output, indent=2), args.out)
    finally:
        _close_mission_control()
    return 0


def _find_spaces_list_rects_for_display(
    trees: list[dict[str, Any]], bounds: Rect
) -> list[dict[str, Any]]:
    """Extract exact Space thumbnail rects from mc -> mc.display -> mc.spaces -> mc.spaces.list."""
    displays: list[dict[str, Any]] = []

    def find_by_id(node: dict[str, Any], target_id: str, out: list[dict[str, Any]]) -> None:
        if node.get("identifier") == target_id:
            out.append(node)
        for child in node.get("children") or []:
            if isinstance(child, dict):
                find_by_id(child, target_id, out)

    for root in trees:
        find_by_id(root, "mc.display", displays)

    best_display: dict[str, Any] | None = None
    best_dist = float("inf")
    for disp_node in displays:
        pos = disp_node.get("position")
        sz = disp_node.get("size")
        if not (isinstance(pos, dict) and isinstance(sz, dict)):
            continue
        dist = (
            abs(float(pos["x"]) - bounds.x)
            + abs(float(pos["y"]) - bounds.y)
            + abs(float(sz["width"]) - bounds.width)
            + abs(float(sz["height"]) - bounds.height)
        )
        if dist < best_dist:
            best_dist = dist
            best_display = disp_node

    if best_display is None or best_dist > 20.0:
        return []

    lists: list[dict[str, Any]] = []
    find_by_id(best_display, "mc.spaces.list", lists)
    if not lists:
        return []

    rects: list[dict[str, Any]] = []
    for child in lists[0].get("children") or []:
        if not isinstance(child, dict):
            continue
        pos = child.get("position")
        sz = child.get("size")
        if isinstance(pos, dict) and isinstance(sz, dict):
            rects.append(
                {
                    "x": float(pos["x"]),
                    "y": float(pos["y"]),
                    "width": float(sz["width"]),
                    "height": float(sz["height"]),
                    "title": child.get("title", ""),
                    "description": child.get("description", ""),
                    "role": child.get("role", ""),
                }
            )
    return sorted(rects, key=lambda r: r["x"])


def _resolve_space(snap: SystemSnapshot, space_uuid: str) -> tuple[DisplayState, int] | None:
    target = space_uuid.strip().upper()
    for disp in snap.displays:
        for idx, sp in enumerate(disp.spaces):
            if sp.uuid.upper() == target:
                return (disp, idx)
    return None


def _resolve_drag_coords(
    src_disp: DisplayState,
    src_idx: int,
    dst_disp: DisplayState,
    args: argparse.Namespace,
    *,
    allow_ax: bool = True,
) -> tuple[tuple[float, float], tuple[float, float], str]:
    if (
        args.src_x is not None
        and args.src_y is not None
        and args.dst_x is not None
        and args.dst_y is not None
    ):
        return ((args.src_x, args.src_y), (args.dst_x, args.dst_y), "explicit_override")

    src_rects: list[dict[str, Any]] = []
    dst_rects: list[dict[str, Any]] = []
    if allow_ax:
        wm_pids = _pgrep_pids("WindowManager")
        dock_pids = _pgrep_pids("Dock")
        trees: list[dict[str, Any]] = []
        for pid in dock_pids + wm_pids:
            trees.extend(ax_dump_tree(pid, max_depth=8))
        src_rects = _find_spaces_list_rects_for_display(trees, src_disp.bounds)
        dst_rects = _find_spaces_list_rects_for_display(trees, dst_disp.bounds)

    if len(src_rects) > src_idx:
        r = src_rects[src_idx]
        src_pt = (r["x"] + r["width"] / 2.0, r["y"] + r["height"] / 2.0)
        method = "ax_tree"
    else:
        count = max(len(src_disp.spaces), 1)
        thumb_w = 160.0
        gap = 20.0
        total_w = count * thumb_w + (count - 1) * gap
        start_x = src_disp.bounds.center_x - total_w / 2.0
        src_pt = (
            start_x + src_idx * (thumb_w + gap) + thumb_w / 2.0,
            src_disp.bounds.y + 82.0,
        )
        method = "calibrated_fallback"

    if dst_rects:
        last = dst_rects[-1]
        dst_pt = (last["x"] + last["width"] + 40.0, last["y"] + last["height"] / 2.0)
    else:
        dst_pt = (dst_disp.bounds.center_x + 120.0, dst_disp.bounds.y + 82.0)
        if method == "ax_tree":
            method = "ax_src_calibrated_dst"

    return (src_pt, dst_pt, method)


def _execute_seam_drag(
    src_pt: tuple[float, float],
    waypoint: tuple[float, float],
    dst_pt: tuple[float, float],
    src_bounds: Rect,
    dst_bounds: Rect,
) -> bool:
    """Perform an interpolated drag across displays, returning False on user-input abort."""
    last_lock_check = [0.0]

    def user_interrupted(
        expected: tuple[float, float],
        *,
        trail: _DragTrail | None = None,
        trail_now: float | None = None,
        check_lock: bool = False,
    ) -> bool:
        if is_disabled():
            return True
        if is_key_down(KEY_ESCAPE):
            return True
        if check_lock:
            now_m = time.monotonic()
            if (now_m - last_lock_check[0]) >= 0.25:
                last_lock_check[0] = now_m
                if is_screen_locked():
                    return True
        cur = get_cursor_location()
        if trail is not None:
            t_now = time.monotonic() if trail_now is None else trail_now
            if trail.distance_to_trail(cur, t_now) > _USER_ABORT_RADIUS_PX:
                return True
            if trail.backtrack_distance(cur) > _USER_ABORT_RADIUS_PX:
                return True
            return False
        return math.hypot(cur[0] - expected[0], cur[1] - expected[1]) > _USER_ABORT_RADIUS_PX

    last_pt = src_pt
    trail_clock = [time.monotonic()]
    trail = _DragTrail(src_pt, trail_clock[0], window_seconds=_SETTLE_GRACE_SECONDS)

    def sleep_step(seconds: float) -> None:
        t0 = time.monotonic()
        time.sleep(seconds)
        actual = time.monotonic() - t0
        trail_clock[0] += seconds if actual < seconds * 0.25 else actual

    def sleep_monitored(seconds: float, expected: tuple[float, float], *, use_trail: bool = False) -> bool:
        remaining = max(0.0, float(seconds))
        while remaining > 0.0:
            chunk = min(0.025, remaining)
            sleep_step(chunk)
            remaining -= chunk
            if user_interrupted(
                expected,
                trail=trail if use_trail and remaining > 0.02 else None,
                trail_now=trail_clock[0],
                check_lock=True,
            ):
                return False
        return True

    def interpolate(p0: tuple[float, float], p1: tuple[float, float], steps: int) -> bool:
        nonlocal last_pt
        prev_x, prev_y = p0
        trail.start_segment(p0, p1)
        for step in range(1, steps + 1):
            if user_interrupted((prev_x, prev_y), trail=trail, trail_now=trail_clock[0], check_lock=True):
                return False
            t = step / steps
            nx = p0[0] + (p1[0] - p0[0]) * t
            ny = p0[1] + (p1[1] - p0[1]) * t
            post_mouse_event(
                kCGEventLeftMouseDragged,
                nx,
                ny,
                dx=int(round(nx - prev_x)),
                dy=int(round(ny - prev_y)),
            )
            prev_x, prev_y = nx, ny
            last_pt = (nx, ny)
            trail.record(last_pt, trail_clock[0])
            sleep_step(0.015)
        return True

    post_mouse_event(kCGEventMouseMoved, src_bounds.center_x, src_bounds.y + 4.0)
    sleep_step(0.25)
    post_mouse_event(kCGEventMouseMoved, src_pt[0], src_pt[1])
    sleep_step(0.15)
    if user_interrupted(src_pt, check_lock=True):
        return False

    mouse_down = False
    try:
        post_mouse_event(kCGEventLeftMouseDown, src_pt[0], src_pt[1], click_state=1)
        mouse_down = True
        if not sleep_monitored(0.15, src_pt):
            return False

        if not interpolate(src_pt, waypoint, steps=18):
            return False

        top_hover = (dst_bounds.center_x, dst_bounds.y + 8.0)
        if not interpolate(waypoint, top_hover, steps=12):
            return False
        if not sleep_monitored(0.25, last_pt, use_trail=True):
            return False

        if not interpolate(top_hover, dst_pt, steps=14):
            return False

        if not sleep_monitored(0.15, last_pt, use_trail=True):
            return False
        return True
    finally:
        if mouse_down:
            post_mouse_event(kCGEventLeftMouseUp, last_pt[0], last_pt[1], click_state=1)


def _cmd_probe_drag(args: argparse.Namespace) -> int:
    if is_disabled():
        print("ERROR: Emergency DISABLED sentinel is active; aborting.", file=sys.stderr)
        return 2
    if not args.dry_run:
        if not is_accessibility_trusted(prompt=False):
            print("ERROR: Accessibility (AXIsProcessTrusted) is False; grant permission first.", file=sys.stderr)
            return 2
        if is_screen_locked():
            print("ERROR: Screen is locked; aborting.", file=sys.stderr)
            return 2

    snap = capture_snapshot()
    found = _resolve_space(snap, args.space_uuid)
    if found is None:
        print(f"ERROR: Space UUID {args.space_uuid} not found in live snapshot.", file=sys.stderr)
        return 1

    src_disp, src_idx = found
    dst_candidates = [d for d in snap.displays if d.role == args.target_role]
    if not dst_candidates:
        print(f"ERROR: No active display with role={args.target_role!r}.", file=sys.stderr)
        return 1
    dst_disp = dst_candidates[0]

    src_desktop_count = sum(1 for sp in src_disp.spaces if sp.space_type == 0)
    if src_disp.display_id != dst_disp.display_id and src_desktop_count <= 1:
        print(
            f"ERROR: Refusing cross-display move; source display {src_disp.role} only has 1 Desktop Space.",
            file=sys.stderr,
        )
        return 2

    result_payload: dict[str, Any] = {}
    if args.dry_run:
        src_pt, dst_pt, method = _resolve_drag_coords(src_disp, src_idx, dst_disp, args, allow_ax=False)
        waypoint = compute_seam_waypoint(src_disp.bounds, dst_disp.bounds)
        result_payload["plan"] = {
            "space_uuid": args.space_uuid.upper(),
            "src_role": src_disp.role,
            "dst_role": dst_disp.role,
            "method": method,
            "src_pt": src_pt,
            "seam_waypoint": waypoint,
            "dst_pt": dst_pt,
            "dry_run": True,
        }
        _emit_output(json.dumps(result_payload, indent=2), args.out)
        return 0

    _open_mission_control(args.delay, hover_displays=[src_disp, dst_disp])
    try:
        src_pt, dst_pt, method = _resolve_drag_coords(src_disp, src_idx, dst_disp, args, allow_ax=True)
        waypoint = compute_seam_waypoint(src_disp.bounds, dst_disp.bounds)
        result_payload["plan"] = {
            "space_uuid": args.space_uuid.upper(),
            "src_role": src_disp.role,
            "dst_role": dst_disp.role,
            "method": method,
            "src_pt": src_pt,
            "seam_waypoint": waypoint,
            "dst_pt": dst_pt,
            "dry_run": False,
        }
        ok = _execute_seam_drag(src_pt, waypoint, dst_pt, src_disp.bounds, dst_disp.bounds)
        time.sleep(0.5)
    finally:
        _close_mission_control()

    if not ok:
        result_payload["aborted"] = True
        _emit_output(json.dumps(result_payload, indent=2), args.out)
        return 3

    after = capture_snapshot()
    moved = _resolve_space(after, args.space_uuid)
    verified = moved is not None and moved[0].role == args.target_role
    result_payload["post_drag"] = {
        "verified": verified,
        "role": moved[0].role if moved else None,
        "index": moved[1] if moved else None,
    }

    if args.revert and verified and moved is not None:
        if is_disabled() or is_screen_locked():
            result_payload["revert_aborted"] = "disabled_or_screen_locked"
            _emit_output(json.dumps(result_payload, indent=2), args.out)
            return 3
        rev_disp, rev_idx = moved
        _open_mission_control(args.delay, hover_displays=[rev_disp, src_disp])
        try:
            r_src, r_dst, r_method = _resolve_drag_coords(rev_disp, rev_idx, src_disp, args, allow_ax=True)
            r_wp = compute_seam_waypoint(rev_disp.bounds, src_disp.bounds)
            rev_drag_ok = _execute_seam_drag(r_src, r_wp, r_dst, rev_disp.bounds, src_disp.bounds)
            time.sleep(0.5)
        finally:
            _close_mission_control()
        final_snap = capture_snapshot()
        restored = _resolve_space(final_snap, args.space_uuid)
        rev_ok = rev_drag_ok and restored is not None and restored[0].role == src_disp.role
        result_payload["post_revert"] = {
            "verified": rev_ok,
            "method": r_method,
            "role": restored[0].role if restored else None,
            "index": restored[1] if restored else None,
        }
        _emit_output(json.dumps(result_payload, indent=2), args.out)
        return 0 if rev_ok else 1

    _emit_output(json.dumps(result_payload, indent=2), args.out)
    return 0 if verified else 1


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for space_reconciler.probe."""
    parser = argparse.ArgumentParser(prog="space_reconciler.probe")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect live displays, Spaces, and window counts.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON instead of text.")
    p_status.set_defaults(func=_cmd_status)

    p_tcc = sub.add_parser("probe-tcc", help="Inspect Accessibility trust and Python.app bundle info.")
    p_tcc.add_argument("--prompt", action="store_true", help="Prompt macOS Accessibility dialog if untrusted.")
    p_tcc.add_argument("--out", default=None, help="Write JSON output to file.")
    p_tcc.set_defaults(func=_cmd_probe_tcc)

    p_mc = sub.add_parser("probe-mc", help="Dump WindowManager and Dock AX trees while Mission Control is open.")
    p_mc.add_argument("--delay", type=float, default=1.0, help="Seconds to wait after opening Mission Control.")
    p_mc.add_argument("--depth", type=int, default=8, help="Max AX tree recursion depth.")
    p_mc.add_argument("--hover", action="store_true", help="Hover display top edges to expand Spaces bars.")
    p_mc.add_argument("--include-titles", action="store_true", help="Include unredacted AXTitle/AXDescription strings.")
    p_mc.add_argument("--out", default=None, help="Write JSON output to file.")
    p_mc.set_defaults(func=_cmd_probe_mc)

    p_drag = sub.add_parser("probe-drag", help="Execute a controlled single-Space drag test.")
    p_drag.add_argument("--space-uuid", required=True, help="Target Space UUID to move.")
    p_drag.add_argument("--target-role", required=True, choices=["builtin", "external"], help="Target display role.")
    p_drag.add_argument("--dry-run", action="store_true", help="Resolve coordinates without dragging.")
    p_drag.add_argument("--revert", action="store_true", help="Drag the Space back to its starting display.")
    p_drag.add_argument("--delay", type=float, default=1.0, help="Seconds to wait after opening Mission Control.")
    p_drag.add_argument("--src-x", type=float, default=None)
    p_drag.add_argument("--src-y", type=float, default=None)
    p_drag.add_argument("--dst-x", type=float, default=None)
    p_drag.add_argument("--dst-y", type=float, default=None)
    p_drag.add_argument("--out", default=None, help="Write JSON output to file.")
    p_drag.set_defaults(func=_cmd_probe_drag)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
