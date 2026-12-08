"""Closed-loop Mission Control UI actuator using Dock AX inspection and CGEvent drags."""

from __future__ import annotations

import math
import os
import subprocess
import threading
import time
from collections.abc import Callable
from collections import deque
from dataclasses import dataclass
from typing import Any

from .config import is_disabled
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
)
from .state import DisplayState, Rect, capture_snapshot, compute_seam_waypoint

MISSION_CONTROL_APP_PATH = "/System/Applications/Mission Control.app"


class UserAbortError(RuntimeError):
    """Raised when user input (Esc or cursor motion), lock, or DISABLED interrupts actuation."""


@dataclass(frozen=True)
class SpacesBarLayout:
    """Extracted AX geometry for one display inside Mission Control."""

    spaces_bar: Rect | None
    thumbnails: list[Rect]


def pgrep_pids(name: str) -> list[int]:
    """Return running process IDs owned by the current UID matching exact process name."""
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
    return [int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()]


def _launch_mission_control() -> None:
    subprocess.run(["/usr/bin/open", MISSION_CONTROL_APP_PATH], timeout=5.0, check=True)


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


_SETTLE_GRACE_SECONDS = 0.12
_ARRIVAL_SNAP_PX = 15.0
_USER_ABORT_RADIUS_PX = 45.0


def _point_to_segment_distance(
    pt: tuple[float, float],
    seg_a: tuple[float, float],
    seg_b: tuple[float, float],
) -> float:
    """Return shortest Euclidean distance from pt to the line segment [seg_a, seg_b]."""
    ax, ay = seg_a
    bx, by = seg_b
    px, py = pt
    dx = bx - ax
    dy = by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    return math.hypot(px - proj_x, py - proj_y)


class _DragTrail:
    """Time-bounded trailing polyline (120 ms window) + per-segment monotonic progress tracker."""

    def __init__(self, start_pt: tuple[float, float], start_t: float, window_seconds: float = _SETTLE_GRACE_SECONDS) -> None:
        self._window = float(window_seconds)
        self._points: deque[tuple[float, tuple[float, float]]] = deque([(start_t, start_pt)])
        self._seg_start: tuple[float, float] = start_pt
        self._seg_end: tuple[float, float] = start_pt
        self._max_seg_proj: float = 0.0

    def start_segment(self, p0: tuple[float, float], p1: tuple[float, float]) -> None:
        """Reset monotonic forward-progress tracking for a new linear drag segment."""
        self._seg_start = p0
        self._seg_end = p1
        self._max_seg_proj = 0.0

    def record(self, pt: tuple[float, float], now_t: float) -> None:
        """Append a newly posted drag point and prune points older than the lag window."""
        self._points.append((now_t, pt))
        self.prune(now_t)

    def prune(self, now_t: float) -> None:
        """Drop trail points strictly older than now_t - window while preserving the bridging anchor."""
        cutoff = now_t - self._window
        while len(self._points) >= 2 and self._points[1][0] <= cutoff:
            self._points.popleft()

    def distance_to_trail(self, cur: tuple[float, float], now_t: float) -> float:
        """Return shortest distance from cur to the active 120 ms trailing polyline."""
        self.prune(now_t)
        pts = [pt for _, pt in self._points]
        if len(pts) == 1:
            return math.hypot(cur[0] - pts[0][0], cur[1] - pts[0][1])
        best = float("inf")
        for idx in range(len(pts) - 1):
            d = _point_to_segment_distance(cur, pts[idx], pts[idx + 1])
            if d < best:
                best = d
        return best

    def backtrack_distance(self, cur: tuple[float, float]) -> float:
        """Return how far cur has pulled backward along the current segment from its furthest progress."""
        ax, ay = self._seg_start
        bx, by = self._seg_end
        dx = bx - ax
        dy = by - ay
        seg_len = math.hypot(dx, dy)
        if seg_len <= 1e-9:
            return 0.0
        proj = ((cur[0] - ax) * dx + (cur[1] - ay) * dy) / seg_len
        clamped = max(0.0, min(seg_len, proj))
        if clamped > self._max_seg_proj:
            self._max_seg_proj = clamped
            return 0.0
        return self._max_seg_proj - clamped


def _check_user_abort(
    expected_cursor: tuple[float, float] | None,
    *,
    expected_origin: tuple[float, float] | None = None,
    drag_trail: _DragTrail | None = None,
    trail_now: float | None = None,
    observed_cursor: tuple[float, float] | None = None,
    abort_event: threading.Event | None = None,
    is_locked_fn: Callable[[], bool] | None = None,
) -> None:
    if is_disabled():
        raise UserAbortError("Emergency DISABLED sentinel detected")
    if abort_event is not None and abort_event.is_set():
        raise UserAbortError("Abort event signaled during Mission Control actuation")
    if is_key_down(KEY_ESCAPE):
        raise UserAbortError("Escape key pressed during Mission Control actuation")
    if is_locked_fn is not None and is_locked_fn():
        raise UserAbortError("Screen locked during Mission Control actuation")
    if expected_cursor is not None or drag_trail is not None:
        cur = observed_cursor if observed_cursor is not None else get_cursor_location()
        if drag_trail is not None:
            now_t = time.monotonic() if trail_now is None else trail_now
            dist = drag_trail.distance_to_trail(cur, now_t)
            backtrack = drag_trail.backtrack_distance(cur)
            ref = expected_cursor if expected_cursor is not None else cur
            if dist > _USER_ABORT_RADIUS_PX:
                raise UserAbortError(
                    f"User cursor movement detected during Mission Control actuation "
                    f"(mode=trail dist={dist:.1f}px cur=({cur[0]:.1f},{cur[1]:.1f}) "
                    f"expected=({ref[0]:.1f},{ref[1]:.1f}))"
                )
            if backtrack > _USER_ABORT_RADIUS_PX:
                raise UserAbortError(
                    f"User cursor movement detected during Mission Control actuation "
                    f"(mode=backtrack dist={backtrack:.1f}px cur=({cur[0]:.1f},{cur[1]:.1f}) "
                    f"expected=({ref[0]:.1f},{ref[1]:.1f}))"
                )
        elif expected_cursor is not None and expected_origin is not None:
            d_target = math.hypot(cur[0] - expected_cursor[0], cur[1] - expected_cursor[1])
            d_origin = math.hypot(cur[0] - expected_origin[0], cur[1] - expected_origin[1])
            dist = min(d_target, d_origin)
            if dist > _USER_ABORT_RADIUS_PX:
                raise UserAbortError(
                    f"User cursor movement detected during Mission Control actuation "
                    f"(mode=origin dist={dist:.1f}px cur=({cur[0]:.1f},{cur[1]:.1f}) "
                    f"origin=({expected_origin[0]:.1f},{expected_origin[1]:.1f}) "
                    f"expected=({expected_cursor[0]:.1f},{expected_cursor[1]:.1f}))"
                )
        elif expected_cursor is not None:
            dist = math.hypot(cur[0] - expected_cursor[0], cur[1] - expected_cursor[1])
            if dist > _USER_ABORT_RADIUS_PX:
                raise UserAbortError(
                    f"User cursor movement detected during Mission Control actuation "
                    f"(mode=point dist={dist:.1f}px cur=({cur[0]:.1f},{cur[1]:.1f}) "
                    f"expected=({expected_cursor[0]:.1f},{expected_cursor[1]:.1f}))"
                )


def _find_close_button_via_ax(thumb_rect: Rect) -> tuple[float, float] | None:
    """Inspect Dock AX tree around thumb_rect for an explicit close button sub-element."""
    trees = _dock_ax_trees(max_depth=9)

    def scan(node: dict[str, Any]) -> tuple[float, float] | None:
        role = node.get("role", "")
        ident = str(node.get("identifier") or "").lower()
        desc = str(node.get("description") or node.get("title") or "").lower()
        rect = _node_to_rect(node)
        is_close_label = (
            "close" in ident
            or "delete" in ident
            or "remove" in desc
            or "close" in desc
        )
        is_upper_left_badge = (
            rect is not None
            and rect.x <= thumb_rect.x + 30.0
            and rect.y <= thumb_rect.y + 30.0
        )
        if (
            role == "AXButton"
            and rect is not None
            and rect.width <= 40.0
            and rect.height <= 40.0
            and thumb_rect.x - 16.0 <= rect.center_x <= thumb_rect.right + 16.0
            and thumb_rect.y - 16.0 <= rect.center_y <= thumb_rect.bottom + 16.0
            and (is_close_label or is_upper_left_badge)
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

    def __init__(
        self,
        displays: list[DisplayState],
        *,
        open_delay: float = 0.30,
        abort_event: threading.Event | None = None,
        is_locked_fn: Callable[[], bool] | None = None,
        is_trusted_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._displays = list(displays)
        self._open_delay = open_delay
        self._abort_event = abort_event
        self._is_locked_fn = is_locked_fn if is_locked_fn is not None else is_screen_locked
        self._is_trusted_fn = (
            is_trusted_fn
            if is_trusted_fn is not None
            else (lambda: is_accessibility_trusted(prompt=False))
        )
        self._last_lock_check_mono: float = 0.0

    def _sleep_checked(
        self,
        seconds: float,
        expected_cursor: tuple[float, float] | None = None,
        *,
        settle_from: tuple[float, float] | None = None,
        settle_grace: float = 0.0,
        drag_trail: _DragTrail | None = None,
        trail_clock: list[float] | None = None,
    ) -> None:
        start_mono = time.monotonic()
        deadline = start_mono + max(0.0, float(seconds))
        skipped_sleep = 0.0
        settled = settle_from is None and drag_trail is None
        while True:
            now = time.monotonic()
            elapsed_virtual = (now - start_mono) + skipped_sleep
            check_lock = (now - self._last_lock_check_mono) >= 0.25
            if check_lock:
                self._last_lock_check_mono = now
            cur: tuple[float, float] | None = None
            if expected_cursor is not None or drag_trail is not None:
                cur = get_cursor_location()
            if not settled and expected_cursor is not None and cur is not None:
                if math.hypot(cur[0] - expected_cursor[0], cur[1] - expected_cursor[1]) <= _ARRIVAL_SNAP_PX:
                    settled = True
                elif settle_grace > 0.0 and elapsed_virtual >= settle_grace:
                    settled = True

            active_trail = None if settled else drag_trail
            trail_now = (
                (trail_clock[0] + skipped_sleep)
                if trail_clock is not None
                else (now + skipped_sleep)
            )
            _check_user_abort(
                expected_cursor,
                expected_origin=None if settled else settle_from,
                drag_trail=active_trail,
                trail_now=trail_now if active_trail is not None else None,
                observed_cursor=cur,
                abort_event=self._abort_event,
                is_locked_fn=self._is_locked_fn if check_lock else None,
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            chunk = min(0.02, remaining)
            before_sleep = time.monotonic()
            time.sleep(chunk)
            actual_slept = time.monotonic() - before_sleep
            if actual_slept < chunk * 0.25:
                deadline -= chunk
                skipped_sleep += chunk
                if trail_clock is not None:
                    trail_clock[0] += chunk
            elif trail_clock is not None:
                trail_clock[0] += actual_slept

    def _move_cursor_checked(self, target_pt: tuple[float, float], wait_seconds: float) -> None:
        """Post a cursor warp, tolerate async WindowServer delivery, and enforce arrival at target_pt."""
        origin_pt = get_cursor_location()
        post_mouse_event(kCGEventMouseMoved, target_pt[0], target_pt[1])
        effective_grace = min(_SETTLE_GRACE_SECONDS, max(0.0, wait_seconds - 0.02))
        self._sleep_checked(
            wait_seconds,
            target_pt,
            settle_from=origin_pt,
            settle_grace=effective_grace,
        )
        # Strict arrival postcondition: cursor must have settled near target_pt before continuing.
        _check_user_abort(
            target_pt,
            abort_event=self._abort_event,
            is_locked_fn=self._is_locked_fn,
        )

    def _assert_actuation_ready(self, *, require_mc_open: bool = True) -> None:
        self._last_lock_check_mono = time.monotonic()
        _check_user_abort(
            None,
            abort_event=self._abort_event,
            is_locked_fn=self._is_locked_fn,
        )
        if not self._is_trusted_fn():
            raise RuntimeError("Accessibility permission is not granted")
        if require_mc_open and not is_mission_control_open():
            raise UserAbortError("Mission Control closed during actuation")

    def _hover_top(self, bounds: Rect) -> None:
        pt = (bounds.center_x, bounds.y + 4.0)
        self._move_cursor_checked(pt, 0.22)

    def _require_display_layout(self, disp: DisplayState) -> SpacesBarLayout:
        self._assert_actuation_ready(require_mc_open=True)
        trees = _dock_ax_trees()
        layout = find_spaces_bar_and_thumbnails(trees, disp.bounds)
        if len(layout.thumbnails) != len(disp.spaces):
            self._hover_top(disp.bounds)
            self._assert_actuation_ready(require_mc_open=True)
            trees = _dock_ax_trees()
            layout = find_spaces_bar_and_thumbnails(trees, disp.bounds)
        if not layout.thumbnails or len(layout.thumbnails) != len(disp.spaces):
            raise RuntimeError(
                f"Mission Control AX thumbnails unavailable or count mismatch for {disp.role} "
                f"(expected {len(disp.spaces)}, found {len(layout.thumbnails)})"
            )
        return layout

    def __enter__(self) -> MissionControlSession:
        self._assert_actuation_ready(require_mc_open=False)
        if not is_mission_control_open():
            _launch_mission_control()
        try:
            if not wait_for_mission_control(True, timeout=2.5):
                raise RuntimeError("Mission Control failed to open within timeout")
            self._sleep_checked(self._open_delay)
            for disp in self._displays:
                self._assert_actuation_ready(require_mc_open=True)
                pt = (disp.bounds.center_x, disp.bounds.y + 4.0)
                self._move_cursor_checked(pt, 0.25)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._is_trusted_fn() and is_mission_control_open():
            key_down_sent = False
            try:
                post_key_event(KEY_ESCAPE, True)
                key_down_sent = True
                time.sleep(0.03)
            finally:
                if key_down_sent:
                    post_key_event(KEY_ESCAPE, False)
            wait_for_mission_control(False, timeout=2.0)

    def _drag_segments(
        self,
        segments: list[tuple[tuple[float, float], int, float]],
        *,
        down_hold: float = 0.14,
        step_sleep: float = 0.015,
    ) -> None:
        """Execute mouseDown at first point and interpolate through subsequent waypoints."""
        start_pt = segments[0][0]
        self._move_cursor_checked(start_pt, 0.14)
        self._assert_actuation_ready(require_mc_open=True)
        _check_user_abort(
            start_pt,
            abort_event=self._abort_event,
            is_locked_fn=self._is_locked_fn,
        )

        last_pt = start_pt
        mouse_down = False
        try:
            post_mouse_event(kCGEventLeftMouseDown, start_pt[0], start_pt[1], click_state=1)
            mouse_down = True
            self._sleep_checked(down_hold, start_pt)

            trail_clock = [time.monotonic()]
            trail = _DragTrail(start_pt, trail_clock[0], window_seconds=_SETTLE_GRACE_SECONDS)
            for target_pt, steps, post_pause in segments[1:]:
                p0 = last_pt
                prev_x, prev_y = p0
                trail.start_segment(p0, target_pt)
                for step in range(1, steps + 1):
                    _check_user_abort(
                        (prev_x, prev_y),
                        drag_trail=trail,
                        trail_now=trail_clock[0],
                        abort_event=self._abort_event,
                    )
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
                    trail.record(last_pt, trail_clock[0])
                    self._sleep_checked(
                        step_sleep,
                        last_pt,
                        drag_trail=trail,
                        trail_clock=trail_clock,
                        settle_grace=0.0,
                    )
                if post_pause > 0.0:
                    self._sleep_checked(
                        post_pause,
                        last_pt,
                        drag_trail=trail,
                        trail_clock=trail_clock,
                        settle_grace=min(_SETTLE_GRACE_SECONDS, max(0.0, post_pause - 0.02)),
                    )
                    _check_user_abort(
                        last_pt,
                        abort_event=self._abort_event,
                        is_locked_fn=self._is_locked_fn,
                    )
        finally:
            if mouse_down:
                post_mouse_event(kCGEventLeftMouseUp, last_pt[0], last_pt[1], click_state=1)

    def activate_space(self, disp: DisplayState, idx: int) -> None:
        """Switch disp to Space idx natively via Dock thumbnail click, then reopen Mission Control."""
        if idx < 0 or idx >= len(disp.spaces):
            raise ValueError(f"Invalid space index {idx} for {disp.role} ({len(disp.spaces)} spaces)")
        layout = self._require_display_layout(disp)
        target_rect = layout.thumbnails[idx]
        click_pt = (target_rect.center_x, target_rect.center_y)
        self._move_cursor_checked(click_pt, 0.14)
        self._assert_actuation_ready(require_mc_open=True)
        _check_user_abort(
            click_pt,
            abort_event=self._abort_event,
            is_locked_fn=self._is_locked_fn,
        )

        mouse_down = False
        try:
            post_mouse_event(kCGEventLeftMouseDown, click_pt[0], click_pt[1], click_state=1)
            mouse_down = True
            time.sleep(0.05)
        finally:
            if mouse_down:
                post_mouse_event(kCGEventLeftMouseUp, click_pt[0], click_pt[1], click_state=1)

        wait_for_mission_control(False, timeout=2.5)
        self._sleep_checked(0.25)

        self._assert_actuation_ready(require_mc_open=False)
        if not is_mission_control_open():
            _launch_mission_control()
        if not wait_for_mission_control(True, timeout=2.5):
            raise RuntimeError("Mission Control failed to reopen after activating alternate Space")
        self._sleep_checked(self._open_delay)
        for d in self._displays:
            self._assert_actuation_ready(require_mc_open=True)
            self._hover_top(d.bounds)

    def move_space_to_display(self, src_disp: DisplayState, src_idx: int, dst_disp: DisplayState) -> None:
        """Drag Space thumbnail src_idx from src_disp across the shared seam onto dst_disp."""
        if src_idx < 0 or src_idx >= len(src_disp.spaces):
            raise ValueError(
                f"Invalid source space index {src_idx} for {src_disp.role} ({len(src_disp.spaces)} spaces)"
            )
        self._assert_actuation_ready(require_mc_open=True)

        trees = _dock_ax_trees()
        src_layout = find_spaces_bar_and_thumbnails(trees, src_disp.bounds)
        dst_layout = find_spaces_bar_and_thumbnails(trees, dst_disp.bounds)

        hovered = False
        if len(src_layout.thumbnails) != len(src_disp.spaces):
            self._hover_top(src_disp.bounds)
            hovered = True
        if len(dst_layout.thumbnails) != len(dst_disp.spaces):
            self._hover_top(dst_disp.bounds)
            hovered = True
        if hovered:
            self._assert_actuation_ready(require_mc_open=True)
            trees = _dock_ax_trees()
            src_layout = find_spaces_bar_and_thumbnails(trees, src_disp.bounds)
            dst_layout = find_spaces_bar_and_thumbnails(trees, dst_disp.bounds)

        if not src_layout.thumbnails or len(src_layout.thumbnails) != len(src_disp.spaces):
            raise RuntimeError(
                f"Mission Control AX thumbnails unavailable or mismatch for {src_disp.role} "
                f"(expected {len(src_disp.spaces)}, found {len(src_layout.thumbnails)})"
            )
        if not dst_layout.thumbnails or len(dst_layout.thumbnails) != len(dst_disp.spaces):
            raise RuntimeError(
                f"Mission Control AX thumbnails unavailable or mismatch for {dst_disp.role} "
                f"(expected {len(dst_disp.spaces)}, found {len(dst_layout.thumbnails)})"
            )

        src_rect = src_layout.thumbnails[src_idx]
        src_pt = (src_rect.center_x, src_rect.center_y)

        last = dst_layout.thumbnails[-1]
        dst_x = _clamp_x(last.right + 40.0, dst_layout.spaces_bar, dst_disp.bounds)
        dst_y = last.center_y
        dst_pt = (dst_x, dst_y)

        waypoint = compute_seam_waypoint(src_disp.bounds, dst_disp.bounds)
        top_hover = (dst_disp.bounds.center_x, dst_disp.bounds.y + 8.0)
        self._drag_segments(
            [
                (src_pt, 0, 0.0),
                (waypoint, 18, 0.0),
                (top_hover, 12, 0.25),
                (dst_pt, 14, 0.14),
            ]
        )

    def reorder_space_on_display(self, disp: DisplayState, src_idx: int, dst_idx: int) -> None:
        """Drag Space thumbnail from src_idx to dst_idx within the same display."""
        if src_idx < 0 or dst_idx < 0 or src_idx >= len(disp.spaces) or dst_idx >= len(disp.spaces):
            raise ValueError(
                f"Invalid reorder indices ({src_idx}->{dst_idx}) for {disp.role} ({len(disp.spaces)} spaces)"
            )
        if src_idx == dst_idx:
            return
        layout = self._require_display_layout(disp)
        thumbs = layout.thumbnails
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

    def delete_empty_space(
        self,
        disp: DisplayState,
        idx: int,
        *,
        expected_uuid: str | None = None,
    ) -> None:
        """Re-verify Space at idx is empty and >1 Desktop Spaces remain, then click its AX close badge."""
        live_snap = capture_snapshot()
        live_disp = next(
            (d for d in live_snap.displays if d.display_id == disp.display_id or d.role == disp.role),
            None,
        )
        if live_disp is None or idx < 0 or idx >= len(live_disp.spaces):
            raise RuntimeError("Refusing delete_empty_space: invalid display or Space index")
        desktop_count = sum(1 for s in live_disp.spaces if s.space_type == 0)
        if desktop_count <= 1:
            raise RuntimeError("Refusing delete_empty_space: <=1 Desktop Space remaining")
        target_sp = live_disp.spaces[idx]
        if expected_uuid is not None and target_sp.uuid.upper() != expected_uuid.upper():
            raise RuntimeError(
                f"Refusing delete_empty_space: Space index {idx} UUID {target_sp.uuid} != expected {expected_uuid}"
            )
        if target_sp.space_type != 0 or target_sp.user_window_count is None or target_sp.user_window_count != 0:
            raise RuntimeError(
                f"Refusing delete_empty_space on {target_sp.uuid}: "
                f"type={target_sp.space_type}, user_window_count={target_sp.user_window_count}"
            )

        layout = self._require_display_layout(live_disp)
        thumb_rect = layout.thumbnails[idx]

        # Hover thumbnail center to reveal the close badge.
        hover_pt = (thumb_rect.center_x, thumb_rect.center_y)
        self._move_cursor_checked(hover_pt, 0.25)
        self._assert_actuation_ready(require_mc_open=True)

        close_pt = _find_close_button_via_ax(thumb_rect)
        if close_pt is None:
            raise RuntimeError(f"Refusing delete_empty_space: AX close button not found for {target_sp.uuid}")

        self._move_cursor_checked(close_pt, 0.14)
        self._assert_actuation_ready(require_mc_open=True)
        _check_user_abort(
            close_pt,
            abort_event=self._abort_event,
            is_locked_fn=self._is_locked_fn,
        )

        mouse_down = False
        try:
            post_mouse_event(kCGEventLeftMouseDown, close_pt[0], close_pt[1], click_state=1)
            mouse_down = True
            time.sleep(0.05)
        finally:
            if mouse_down:
                post_mouse_event(kCGEventLeftMouseUp, close_pt[0], close_pt[1], click_state=1)
