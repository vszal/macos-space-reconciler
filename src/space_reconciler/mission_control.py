"""Closed-loop Mission Control UI actuator using Dock AX inspection and CGEvent drags."""

from __future__ import annotations

import math
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from .config import is_disabled
from .macos_api import (
    ax_dump_tree,
    get_cursor_location,
    is_key_down,
    kCGEventLeftMouseDown,
    kCGEventLeftMouseDragged,
    kCGEventLeftMouseUp,
    kCGEventMouseMoved,
    post_key_event,
    post_mouse_event,
)
from .state import DisplayState, Rect, capture_snapshot, compute_seam_waypoint

KEY_ESCAPE = 53


class UserAbortError(RuntimeError):
    """Raised when user input (Esc or cursor motion) or DISABLED sentinel interrupts actuation."""


@dataclass(frozen=True)
class SpacesBarLayout:
    """Extracted AX geometry for one display inside Mission Control."""

    spaces_bar: Rect | None
    thumbnails: list[Rect]


def pgrep_pids(name: str) -> list[int]:
    """Return running process IDs matching exact process name."""
    proc = subprocess.run(
        ["/usr/bin/pgrep", "-x", name],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()]


def is_mission_control_open() -> bool:
    """Return True if Dock currently exposes the Mission Control ('mc') AX group."""
    for pid in pgrep_pids("Dock"):
        for root in ax_dump_tree(pid, max_depth=3):
            for child in root.get("children") or []:
                if isinstance(child, dict) and child.get("identifier") == "mc":
                    return True
    return False


def wait_for_mission_control(expected_open: bool, timeout: float = 2.5) -> bool:
    """Poll Dock's AX tree until Mission Control matches expected_open or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_mission_control_open() == expected_open:
            return True
        time.sleep(0.08)
    return is_mission_control_open() == expected_open


def _find_ax_nodes_by_identifier(node: dict[str, Any], target_id: str, out: list[dict[str, Any]]) -> None:
    if node.get("identifier") == target_id:
        out.append(node)
    for child in node.get("children") or []:
        if isinstance(child, dict):
            _find_ax_nodes_by_identifier(child, target_id, out)


def _node_to_rect(node: dict[str, Any]) -> Rect | None:
    pos = node.get("position")
    sz = node.get("size")
    if not (isinstance(pos, dict) and isinstance(sz, dict)):
        return None
    return Rect(
        x=float(pos["x"]),
        y=float(pos["y"]),
        width=float(sz["width"]),
        height=float(sz["height"]),
    )


def find_spaces_bar_and_thumbnails(trees: list[dict[str, Any]], bounds: Rect) -> SpacesBarLayout:
    """Locate mc -> mc.display -> mc.spaces -> mc.spaces.list thumbnail rects for bounds."""
    display_nodes: list[dict[str, Any]] = []
    for root in trees:
        _find_ax_nodes_by_identifier(root, "mc.display", display_nodes)

    best_display: dict[str, Any] | None = None
    best_dist = float("inf")
    for node in display_nodes:
        rect = _node_to_rect(node)
        if rect is None:
            continue
        dist = (
            abs(rect.x - bounds.x)
            + abs(rect.y - bounds.y)
            + abs(rect.width - bounds.width)
            + abs(rect.height - bounds.height)
        )
        if dist < best_dist:
            best_dist = dist
            best_display = node

    if best_display is None or best_dist > 20.0:
        return SpacesBarLayout(spaces_bar=None, thumbnails=[])

    spaces_nodes: list[dict[str, Any]] = []
    _find_ax_nodes_by_identifier(best_display, "mc.spaces", spaces_nodes)
    spaces_bar = _node_to_rect(spaces_nodes[0]) if spaces_nodes else None

    list_nodes: list[dict[str, Any]] = []
    _find_ax_nodes_by_identifier(best_display, "mc.spaces.list", list_nodes)
    if not list_nodes:
        return SpacesBarLayout(spaces_bar=spaces_bar, thumbnails=[])

    thumbs: list[Rect] = []
    for child in list_nodes[0].get("children") or []:
        if isinstance(child, dict):
            rect = _node_to_rect(child)
            if rect is not None:
                thumbs.append(rect)
    thumbs.sort(key=lambda r: r.x)
    return SpacesBarLayout(spaces_bar=spaces_bar, thumbnails=thumbs)


def _dock_ax_trees(max_depth: int = 8) -> list[dict[str, Any]]:
    trees: list[dict[str, Any]] = []
    for pid in pgrep_pids("Dock"):
        trees.extend(ax_dump_tree(pid, max_depth=max_depth))
    return trees


def _fallback_thumbnail_rect(disp: DisplayState, idx: int) -> Rect:
    count = max(len(disp.spaces), 1)
    thumb_w = 160.0
    thumb_h = 90.0
    gap = 20.0
    total_w = count * thumb_w + (count - 1) * gap
    start_x = disp.bounds.center_x - total_w / 2.0
    return Rect(
        x=start_x + idx * (thumb_w + gap),
        y=disp.bounds.y + 37.0,
        width=thumb_w,
        height=thumb_h,
    )


def _clamp_x(x: float, bar: Rect | None, bounds: Rect) -> float:
    container = bar if bar is not None else bounds
    lo = container.x + 8.0
    hi = container.right - 8.0
    if lo > hi:
        return container.center_x
    return max(lo, min(hi, x))


def compute_reorder_drop_x(
    thumbnails: list[Rect],
    src_idx: int,
    dst_idx: int,
    spaces_bar: Rect | None,
    bounds: Rect,
) -> float:
    """Compute horizontal drop coordinate past the target thumbnail edge or into the adjacent gap."""
    dst_rect = thumbnails[dst_idx]
    n = len(thumbnails)
    if dst_idx > src_idx:
        if dst_idx >= n - 1:
            raw_x = dst_rect.right + 45.0
        else:
            next_rect = thumbnails[dst_idx + 1]
            gap = max(0.0, next_rect.x - dst_rect.right)
            raw_x = dst_rect.right + (gap * 0.60 if gap > 0.0 else 20.0)
    else:
        if dst_idx <= 0:
            raw_x = dst_rect.x - 45.0
        else:
            prev_rect = thumbnails[dst_idx - 1]
            gap = max(0.0, dst_rect.x - prev_rect.right)
            raw_x = dst_rect.x - (gap * 0.60 if gap > 0.0 else 20.0)
    return _clamp_x(raw_x, spaces_bar, bounds)


def _check_user_abort(expected_cursor: tuple[float, float]) -> None:
    if is_disabled():
        raise UserAbortError("Emergency DISABLED sentinel detected")
    if is_key_down(KEY_ESCAPE):
        raise UserAbortError("Escape key pressed during Mission Control actuation")
    cur_x, cur_y = get_cursor_location()
    if math.hypot(cur_x - expected_cursor[0], cur_y - expected_cursor[1]) > 45.0:
        raise UserAbortError("User cursor movement detected during Mission Control actuation")


def _find_close_button_via_ax(thumb_rect: Rect) -> tuple[float, float] | None:
    """Inspect Dock AX tree around thumb_rect for an explicit close button sub-element."""
    trees = _dock_ax_trees(max_depth=9)

    def scan(node: dict[str, Any]) -> tuple[float, float] | None:
        role = node.get("role", "")
        ident = str(node.get("identifier") or "").lower()
        desc = str(node.get("description") or node.get("title") or "").lower()
        rect = _node_to_rect(node)
        if (
            role == "AXButton"
            and rect is not None
            and rect.width <= 40.0
            and rect.height <= 40.0
            and thumb_rect.x - 16.0 <= rect.center_x <= thumb_rect.right + 16.0
            and thumb_rect.y - 16.0 <= rect.center_y <= thumb_rect.bottom + 16.0
            and ("close" in ident or "delete" in ident or "remove" in desc or "close" in desc or rect.x <= thumb_rect.x + 30.0)
        ):
            return (rect.center_x, rect.center_y)
        for child in node.get("children") or []:
            if isinstance(child, dict):
                hit = scan(child)
                if hit is not None:
                    return hit
        return None

    for root in trees:
        found = scan(root)
        if found is not None:
            return found
    return None


class MissionControlSession:
    """Context manager keeping Mission Control open across consecutive Space operations."""

    def __init__(self, displays: list[DisplayState], *, open_delay: float = 0.30) -> None:
        self._displays = list(displays)
        self._open_delay = open_delay
        self._entered = False

    def __enter__(self) -> MissionControlSession:
        if is_disabled():
            raise UserAbortError("Emergency DISABLED sentinel is active")
        if not is_mission_control_open():
            subprocess.run(["/usr/bin/open", "-a", "Mission Control"], check=True)
        if not wait_for_mission_control(True, timeout=2.5):
            raise RuntimeError("Mission Control failed to open within timeout")
        time.sleep(self._open_delay)
        for disp in self._displays:
            post_mouse_event(kCGEventMouseMoved, disp.bounds.center_x, disp.bounds.y + 4.0)
            time.sleep(0.25)
        self._entered = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if is_mission_control_open():
            post_key_event(KEY_ESCAPE, True)
            time.sleep(0.03)
            post_key_event(KEY_ESCAPE, False)
            wait_for_mission_control(False, timeout=2.0)
        self._entered = False

    def _hover_top(self, bounds: Rect) -> None:
        post_mouse_event(kCGEventMouseMoved, bounds.center_x, bounds.y + 4.0)
        time.sleep(0.22)

    def _drag_segments(
        self,
        segments: list[tuple[tuple[float, float], int, float]],
        *,
        down_hold: float = 0.14,
        step_sleep: float = 0.015,
    ) -> None:
        """Execute mouseDown at first point and interpolate through subsequent waypoints."""
        start_pt = segments[0][0]
        post_mouse_event(kCGEventMouseMoved, start_pt[0], start_pt[1])
        time.sleep(0.14)
        post_mouse_event(kCGEventLeftMouseDown, start_pt[0], start_pt[1], click_state=1)
        time.sleep(down_hold)

        last_pt = start_pt
        try:
            for target_pt, steps, post_pause in segments[1:]:
                p0 = last_pt
                prev_x, prev_y = p0
                for step in range(1, steps + 1):
                    if step > 1:
                        _check_user_abort((prev_x, prev_y))
                    t = step / steps
                    nx = p0[0] + (target_pt[0] - p0[0]) * t
                    ny = p0[1] + (target_pt[1] - p0[1]) * t
                    post_mouse_event(
                        kCGEventLeftMouseDragged,
                        nx,
                        ny,
                        dx=int(round(nx - prev_x)),
                        dy=int(round(ny - prev_y)),
                    )
                    prev_x, prev_y = nx, ny
                    last_pt = (nx, ny)
                    time.sleep(step_sleep)
                if post_pause > 0.0:
                    time.sleep(post_pause)
            post_mouse_event(kCGEventLeftMouseUp, last_pt[0], last_pt[1], click_state=1)
        except UserAbortError:
            post_mouse_event(kCGEventLeftMouseUp, last_pt[0], last_pt[1], click_state=1)
            raise

    def activate_space(self, disp: DisplayState, idx: int) -> None:
        """Switch disp to Space idx natively via Dock thumbnail click, then reopen Mission Control."""
        trees = _dock_ax_trees()
        layout = find_spaces_bar_and_thumbnails(trees, disp.bounds)
        if not layout.thumbnails:
            self._hover_top(disp.bounds)
            trees = _dock_ax_trees()
            layout = find_spaces_bar_and_thumbnails(trees, disp.bounds)
        target_rect = (
            layout.thumbnails[idx]
            if len(layout.thumbnails) > idx
            else _fallback_thumbnail_rect(disp, idx)
        )
        click_pt = (target_rect.center_x, target_rect.center_y)
        post_mouse_event(kCGEventMouseMoved, click_pt[0], click_pt[1])
        time.sleep(0.12)
        _check_user_abort(click_pt)
        post_mouse_event(kCGEventLeftMouseDown, click_pt[0], click_pt[1], click_state=1)
        time.sleep(0.05)
        post_mouse_event(kCGEventLeftMouseUp, click_pt[0], click_pt[1], click_state=1)
        wait_for_mission_control(False, timeout=2.5)
        time.sleep(0.25)

        if is_disabled():
            raise UserAbortError("Emergency DISABLED sentinel is active")
        if not is_mission_control_open():
            subprocess.run(["/usr/bin/open", "-a", "Mission Control"], check=True)
        if not wait_for_mission_control(True, timeout=2.5):
            raise RuntimeError("Mission Control failed to reopen after activating alternate Space")
        time.sleep(self._open_delay)
        for d in self._displays:
            post_mouse_event(kCGEventMouseMoved, d.bounds.center_x, d.bounds.y + 4.0)
            time.sleep(0.22)

    def move_space_to_display(self, src_disp: DisplayState, src_idx: int, dst_disp: DisplayState) -> None:
        """Drag Space thumbnail src_idx from src_disp across the shared seam onto dst_disp."""
        trees = _dock_ax_trees()
        src_layout = find_spaces_bar_and_thumbnails(trees, src_disp.bounds)
        dst_layout = find_spaces_bar_and_thumbnails(trees, dst_disp.bounds)

        hovered = False
        if not src_layout.thumbnails:
            self._hover_top(src_disp.bounds)
            hovered = True
        if not dst_layout.thumbnails:
            self._hover_top(dst_disp.bounds)
            hovered = True
        if hovered:
            trees = _dock_ax_trees()
            src_layout = find_spaces_bar_and_thumbnails(trees, src_disp.bounds)
            dst_layout = find_spaces_bar_and_thumbnails(trees, dst_disp.bounds)

        src_rect = (
            src_layout.thumbnails[src_idx]
            if len(src_layout.thumbnails) > src_idx
            else _fallback_thumbnail_rect(src_disp, src_idx)
        )
        src_pt = (src_rect.center_x, src_rect.center_y)

        if dst_layout.thumbnails:
            last = dst_layout.thumbnails[-1]
            dst_x = _clamp_x(last.right + 40.0, dst_layout.spaces_bar, dst_disp.bounds)
            dst_y = last.center_y
        else:
            dst_x = _clamp_x(dst_disp.bounds.center_x + 120.0, dst_layout.spaces_bar, dst_disp.bounds)
            dst_y = dst_disp.bounds.y + 82.0
        dst_pt = (dst_x, dst_y)

        waypoint = compute_seam_waypoint(src_disp.bounds, dst_disp.bounds)
        top_hover = (dst_disp.bounds.center_x, dst_disp.bounds.y + 8.0)
        self._drag_segments(
            [
                (src_pt, 0, 0.0),
                (waypoint, 18, 0.0),
                (top_hover, 12, 0.25),
                (dst_pt, 14, 0.12),
            ]
        )

    def reorder_space_on_display(self, disp: DisplayState, src_idx: int, dst_idx: int) -> None:
        """Drag Space thumbnail from src_idx to dst_idx within the same display."""
        if src_idx == dst_idx:
            return
        trees = _dock_ax_trees()
        layout = find_spaces_bar_and_thumbnails(trees, disp.bounds)
        if not layout.thumbnails:
            self._hover_top(disp.bounds)
            trees = _dock_ax_trees()
            layout = find_spaces_bar_and_thumbnails(trees, disp.bounds)

        if len(layout.thumbnails) > max(src_idx, dst_idx):
            thumbs = layout.thumbnails
        else:
            thumbs = [_fallback_thumbnail_rect(disp, i) for i in range(max(len(disp.spaces), max(src_idx, dst_idx) + 1))]

        src_rect = thumbs[src_idx]
        dst_rect = thumbs[dst_idx]
        target_x = compute_reorder_drop_x(thumbs, src_idx, dst_idx, layout.spaces_bar, disp.bounds)
        src_pt = (src_rect.center_x, src_rect.center_y)
        dst_pt = (target_x, dst_rect.center_y)

        self._drag_segments(
            [
                (src_pt, 0, 0.0),
                (dst_pt, 24, 0.35),
            ],
            down_hold=0.20,
            step_sleep=0.018,
        )

    def delete_empty_space(self, disp: DisplayState, idx: int) -> None:
        """Re-verify Space at idx is empty and >1 Spaces remain, then click its close badge."""
        live_snap = capture_snapshot()
        live_disp = next(
            (d for d in live_snap.displays if d.display_id == disp.display_id or d.role == disp.role),
            None,
        )
        if live_disp is None or len(live_disp.spaces) <= 1 or idx < 0 or idx >= len(live_disp.spaces):
            raise RuntimeError("Refusing delete_empty_space: invalid display/index or <=1 Space remaining")
        target_sp = live_disp.spaces[idx]
        if target_sp.space_type != 0 or target_sp.user_window_count != 0:
            raise RuntimeError(
                f"Refusing delete_empty_space on {target_sp.uuid}: "
                f"type={target_sp.space_type}, user_window_count={target_sp.user_window_count}"
            )

        self._hover_top(live_disp.bounds)
        trees = _dock_ax_trees()
        layout = find_spaces_bar_and_thumbnails(trees, live_disp.bounds)
        thumb_rect = (
            layout.thumbnails[idx]
            if len(layout.thumbnails) > idx
            else _fallback_thumbnail_rect(live_disp, idx)
        )

        # Hover thumbnail center to reveal the close badge.
        post_mouse_event(kCGEventMouseMoved, thumb_rect.center_x, thumb_rect.center_y)
        time.sleep(0.25)
        _check_user_abort((thumb_rect.center_x, thumb_rect.center_y))

        close_pt = _find_close_button_via_ax(thumb_rect) or (thumb_rect.x + 2.0, thumb_rect.y + 2.0)
        post_mouse_event(kCGEventMouseMoved, close_pt[0], close_pt[1])
        time.sleep(0.10)
        post_mouse_event(kCGEventLeftMouseDown, close_pt[0], close_pt[1], click_state=1)
        time.sleep(0.05)
        post_mouse_event(kCGEventLeftMouseUp, close_pt[0], close_pt[1], click_state=1)
