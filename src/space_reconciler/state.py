"""Live macOS display and Space state snapshot plus seam geometry helpers."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from .macos_api import (
    copy_window_list_all,
    get_active_displays,
    get_managed_display_spaces,
    get_spaces_for_window,
)

EXCLUDED_SYSTEM_WINDOW_OWNERS = frozenset(
    {
        "Window Server",
        "Dock",
        "WindowManager",
        "Control Center",
        "Notification Center",
        "Wallpaper",
        "Spotlight",
    }
)

MIN_USER_WINDOW_WIDTH = 50.0
MIN_USER_WINDOW_HEIGHT = 50.0


@dataclass(frozen=True)
class Rect:
    """Rectangle in CoreGraphics top-left display coordinates."""

    x: float
    y: float
    width: float
    height: float

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2.0

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2.0


@dataclass(frozen=True)
class SpaceState:
    """State of a single Mission Control Space."""

    space_id: int
    uuid: str
    space_type: int
    is_current: bool
    user_window_count: int | None


@dataclass(frozen=True)
class DisplayState:
    """State of an active physical display and its ordered Space list."""

    display_id: int
    uuid: str
    role: str
    is_builtin: bool
    is_main: bool
    bounds: Rect
    spaces: list[SpaceState]
    current_space_id: int | None


@dataclass(frozen=True)
class SystemSnapshot:
    """Complete live display and Space snapshot."""

    displays: list[DisplayState]
    timestamp: float


def _count_user_windows_by_space() -> dict[int, int] | None:
    """Map ManagedSpaceID -> count of layer-0 user windows >= 50x50, or None on query failure."""
    windows = copy_window_list_all()
    if windows is None:
        return None
    counts: dict[int, int] = {}
    for win in windows:
        if win.get("kCGWindowLayer") != 0:
            continue
        owner = str(win.get("kCGWindowOwnerName") or "")
        if owner in EXCLUDED_SYSTEM_WINDOW_OWNERS:
            continue
        bounds = win.get("kCGWindowBounds")
        if not isinstance(bounds, dict):
            continue
        width = float(bounds.get("Width", 0.0))
        height = float(bounds.get("Height", 0.0))
        if width < MIN_USER_WINDOW_WIDTH or height < MIN_USER_WINDOW_HEIGHT:
            continue
        wid = win.get("kCGWindowNumber")
        if not isinstance(wid, int) or wid <= 0:
            continue
        sids = get_spaces_for_window(wid)
        if sids is None:
            return None
        for sid in sids:
            counts[sid] = counts.get(sid, 0) + 1
    return counts


def _extract_space_id(space_dict: dict[str, Any]) -> int:
    raw_id = space_dict.get("ManagedSpaceID")
    if raw_id is None:
        raw_id = space_dict.get("id64", 0)
    return int(raw_id)


def _join_displays_and_managed_spaces() -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    active_displays = get_active_displays()
    managed_displays = get_managed_display_spaces()

    managed_by_uuid: dict[str, dict[str, Any]] = {}
    main_fallback: dict[str, Any] | None = None
    for entry in managed_displays:
        ident = str(entry.get("Display Identifier") or "")
        if ident.lower() == "main":
            main_fallback = entry
        elif ident:
            managed_by_uuid[ident.upper()] = entry

    joined: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for disp in active_displays:
        duuid = str(disp["uuid"]).upper()
        managed = managed_by_uuid.get(duuid)
        if managed is None and disp["is_main"] and main_fallback is not None:
            managed = main_fallback
        joined.append((disp, managed))
    return joined


def capture_topology_fast() -> (
    tuple[list[tuple[str, str]], tuple[tuple[str, ...], tuple[str, ...]] | None]
):
    """Fast (<2 ms) topology snapshot using only display list + SLSCopyManagedDisplaySpaces."""
    joined = _join_displays_and_managed_spaces()
    display_roles_and_uuids: list[tuple[str, str]] = []
    desktop_by_role: dict[str, list[str]] = {"builtin": [], "external": []}

    for disp, managed in joined:
        role = "builtin" if disp["is_builtin"] else "external"
        duuid = str(disp["uuid"]).upper()
        display_roles_and_uuids.append((role, duuid))
        if managed is not None:
            for raw_space in managed.get("Spaces") or []:
                if isinstance(raw_space, dict) and int(raw_space.get("type", 0)) == 0:
                    suuid = str(raw_space.get("uuid") or "").strip().upper()
                    if suuid:
                        desktop_by_role[role].append(suuid)

    builtin_count = sum(1 for r, _ in display_roles_and_uuids if r == "builtin")
    external_count = sum(1 for r, _ in display_roles_and_uuids if r == "external")
    if len(display_roles_and_uuids) == 2 and builtin_count == 1 and external_count == 1:
        topology: tuple[tuple[str, ...], tuple[str, ...]] | None = (
            tuple(desktop_by_role["builtin"]),
            tuple(desktop_by_role["external"]),
        )
    else:
        topology = None
    return (display_roles_and_uuids, topology)


def capture_snapshot() -> SystemSnapshot:
    """Capture active displays, ordered Spaces, and user window counts."""
    timestamp = time.time()
    joined = _join_displays_and_managed_spaces()
    window_counts = _count_user_windows_by_space()

    displays: list[DisplayState] = []
    for disp, managed in joined:
        duuid = str(disp["uuid"]).upper()
        current_space_id: int | None = None
        spaces: list[SpaceState] = []
        if managed is not None:
            cur = managed.get("Current Space")
            if isinstance(cur, dict):
                current_space_id = _extract_space_id(cur)
            for raw_space in managed.get("Spaces") or []:
                if not isinstance(raw_space, dict):
                    continue
                suuid = str(raw_space.get("uuid") or "").strip().upper()
                if not suuid:
                    continue
                sid = _extract_space_id(raw_space)
                spaces.append(
                    SpaceState(
                        space_id=sid,
                        uuid=suuid,
                        space_type=int(raw_space.get("type", 0)),
                        is_current=(sid == current_space_id),
                        user_window_count=None if window_counts is None else window_counts.get(sid, 0),
                    )
                )

        b = disp["bounds"]
        is_builtin = bool(disp["is_builtin"])
        displays.append(
            DisplayState(
                display_id=int(disp["display_id"]),
                uuid=duuid,
                role="builtin" if is_builtin else "external",
                is_builtin=is_builtin,
                is_main=bool(disp["is_main"]),
                bounds=Rect(
                    x=float(b["x"]),
                    y=float(b["y"]),
                    width=float(b["width"]),
                    height=float(b["height"]),
                ),
                spaces=spaces,
                current_space_id=current_space_id,
            )
        )

    return SystemSnapshot(displays=displays, timestamp=timestamp)


def compute_seam_waypoint(src: Rect, dst: Rect) -> tuple[float, float]:
    """Return a crossing point on the shared boundary between src and dst."""
    ox1 = max(src.x, dst.x)
    ox2 = min(src.right, dst.right)
    oy1 = max(src.y, dst.y)
    oy2 = min(src.bottom, dst.bottom)

    has_x_overlap = ox2 > ox1
    has_y_overlap = oy2 > oy1

    if has_x_overlap and not has_y_overlap:
        wx = (ox1 + ox2) / 2.0
        wy = src.y if dst.center_y < src.center_y else src.bottom
        return (wx, wy)

    if has_y_overlap and not has_x_overlap:
        wy = (oy1 + oy2) / 2.0
        wx = src.x if dst.center_x < src.center_x else src.right
        return (wx, wy)

    # Diagonal or touching-corner fallback: clamp dst center to src's boundary.
    wx = max(src.x, min(src.right, dst.center_x))
    wy = max(src.y, min(src.bottom, dst.center_y))
    return (wx, wy)
