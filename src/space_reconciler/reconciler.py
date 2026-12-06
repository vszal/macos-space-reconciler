"""Closed-loop reconciliation coordinator with lockfile, retries, and structured logging."""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import LayoutConfig, is_disabled, lock_file_path
from .macos_api import is_screen_locked
from .mission_control import MissionControlSession, UserAbortError
from .planner import (
    DeleteEmptySpace,
    MoveSpaceToDisplay,
    ReorderSpaceOnDisplay,
    build_plan,
)
from .state import DisplayState, SystemSnapshot, capture_snapshot


@dataclass(frozen=True)
class ReconcileResult:
    """Outcome summary of one reconcile() invocation."""

    status: str
    steps_executed: int
    elapsed_ms: float
    message: str
    aligned: bool


def get_log_path() -> Path:
    """Return structured log path."""
    raw = os.environ.get("SPACE_RECONCILER_LOG_PATH", "~/Library/Logs/space-reconciler.log")
    return Path(raw).expanduser()


def _write_log(result: ReconcileResult, dry_run: bool) -> None:
    entry = {
        "ts": round(time.time(), 3),
        "status": result.status,
        "steps_executed": result.steps_executed,
        "elapsed_ms": round(result.elapsed_ms, 2),
        "aligned": result.aligned,
        "dry_run": dry_run,
        "message": result.message,
    }
    log_path = get_log_path()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        # Sandboxed runs or read-only log mounts should not fail reconciliation.
        pass


@contextmanager
def _exclusive_reconcile_lock() -> Iterator[bool]:
    lock_path = lock_file_path()
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a+", encoding="utf-8")
    except OSError:
        yield True
        return

    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _topology_signature(snap: SystemSnapshot) -> tuple[tuple[str, tuple[tuple[str, int], ...]], ...]:
    return tuple(
        (
            d.role,
            tuple((sp.uuid.upper(), sp.space_type) for sp in d.spaces),
        )
        for d in sorted(snap.displays, key=lambda x: x.role)
    )


def _find_space(snap: SystemSnapshot, space_uuid: str) -> tuple[DisplayState, int] | None:
    target = space_uuid.upper()
    for disp in snap.displays:
        for idx, sp in enumerate(disp.spaces):
            if sp.uuid.upper() == target:
                return (disp, idx)
    return None


def _display_by_role(snap: SystemSnapshot, role: str) -> DisplayState | None:
    return next((d for d in snap.displays if d.role == role), None)


def _format_step(step: Any) -> str:
    if isinstance(step, MoveSpaceToDisplay):
        return f"move {step.space_uuid} {step.src_role}->{step.dst_role}"
    if isinstance(step, ReorderSpaceOnDisplay):
        return f"reorder {step.space_uuid} on {step.role} {step.src_index}->{step.target_index}"
    if isinstance(step, DeleteEmptySpace):
        return f"delete_empty {step.space_uuid} on {step.role}"
    return str(step)


def _pick_alternate_desktop_index(
    disp: DisplayState,
    avoid_idx: int,
    preferred_stay_uuids: set[str],
) -> int | None:
    """Choose another standard Desktop Space on disp to activate before dragging avoid_idx."""
    fallback_idx: int | None = None
    for idx, sp in enumerate(disp.spaces):
        if idx == avoid_idx or sp.space_type != 0:
            continue
        if sp.uuid.upper() in preferred_stay_uuids:
            return idx
        if fallback_idx is None:
            fallback_idx = idx
    return fallback_idx


def _ensure_inactive_before_drag(
    actuator: Any,
    snap: SystemSnapshot,
    cfg: LayoutConfig,
    step: Any,
    snapshot_fn: Callable[[], SystemSnapshot],
) -> SystemSnapshot:
    """Switch away from an active Space before dragging it, if another Desktop exists on its display."""
    if not isinstance(step, (MoveSpaceToDisplay, ReorderSpaceOnDisplay)):
        return snap
    if not hasattr(actuator, "activate_space"):
        return snap
    found = _find_space(snap, step.space_uuid)
    if found is None:
        return snap
    disp, idx = found
    if not disp.spaces[idx].is_current:
        return snap

    stay_entries = cfg.builtin if disp.role == "builtin" else cfg.external
    stay_uuids = {e.uuid.upper() for e in stay_entries}
    alt_idx = _pick_alternate_desktop_index(disp, idx, stay_uuids)
    if alt_idx is None:
        return snap
    actuator.activate_space(disp, alt_idx)
    return snapshot_fn()


def _dispatch_step(actuator: Any, snap: SystemSnapshot, step: Any) -> None:
    if isinstance(step, MoveSpaceToDisplay):
        found = _find_space(snap, step.space_uuid)
        dst_disp = _display_by_role(snap, step.dst_role)
        if found is None or dst_disp is None:
            raise RuntimeError(f"Cannot resolve MoveSpaceToDisplay {step}")
        src_disp, src_idx = found
        actuator.move_space_to_display(src_disp, src_idx, dst_disp)
    elif isinstance(step, ReorderSpaceOnDisplay):
        found = _find_space(snap, step.space_uuid)
        if found is None:
            raise RuntimeError(f"Cannot resolve ReorderSpaceOnDisplay {step}")
        disp, src_idx = found
        actuator.reorder_space_on_display(disp, src_idx, step.target_index)
    elif isinstance(step, DeleteEmptySpace):
        found = _find_space(snap, step.space_uuid)
        if found is None:
            raise RuntimeError(f"Cannot resolve DeleteEmptySpace {step}")
        disp, idx = found
        actuator.delete_empty_space(disp, idx)
    else:
        raise TypeError(f"Unsupported plan step: {type(step).__name__}")


def reconcile(
    cfg: LayoutConfig,
    *,
    dry_run: bool = False,
    allow_delete_empty: bool | None = None,
    snapshot_fn: Callable[[], SystemSnapshot] = capture_snapshot,
    actuator_factory: Callable[[list[DisplayState]], Any] | None = None,
    is_locked_fn: Callable[[], bool] = is_screen_locked,
    is_disabled_fn: Callable[[], bool] = is_disabled,
    settle_fn: Callable[[float], None] = time.sleep,
    max_steps: int = 20,
    max_consecutive_misses: int = 2,
) -> ReconcileResult:
    """Run closed-loop Space reconciliation against cfg."""
    t0 = time.monotonic()

    def finish(status: str, steps_executed: int, message: str, aligned: bool) -> ReconcileResult:
        res = ReconcileResult(
            status=status,
            steps_executed=steps_executed,
            elapsed_ms=(time.monotonic() - t0) * 1000.0,
            message=message,
            aligned=aligned,
        )
        _write_log(res, dry_run=dry_run)
        return res

    with _exclusive_reconcile_lock() as acquired:
        if not acquired:
            return finish("locked", 0, "reconcile lock is already held", False)

        if is_disabled_fn():
            return finish("disabled", 0, "emergency DISABLED sentinel is active", False)

        if is_locked_fn():
            return finish("screen_locked", 0, "screen is locked", False)

        snap = snapshot_fn()
        initial_plan = build_plan(snap, cfg, allow_delete_empty=allow_delete_empty)
        if initial_plan.already_aligned:
            return finish("noop", 0, "already aligned", True)
        if not initial_plan.steps:
            detail = "; ".join(initial_plan.warnings) or initial_plan.reason
            return finish(initial_plan.reason, 0, detail, False)

        if dry_run:
            summary = "; ".join(_format_step(s) for s in initial_plan.steps)
            return finish("dry_run", 0, summary, False)

        factory = actuator_factory or (lambda displays: MissionControlSession(displays))
        steps_executed = 0
        consecutive_misses = 0

        try:
            with factory(snap.displays) as actuator:
                for _ in range(max_steps):
                    plan = build_plan(snap, cfg, allow_delete_empty=allow_delete_empty)
                    if plan.already_aligned:
                        return finish("restored", steps_executed, "aligned", True)
                    if not plan.steps:
                        detail = "; ".join(plan.warnings) or plan.reason
                        return finish(plan.reason, steps_executed, detail, False)

                    step = plan.steps[0]
                    snap = _ensure_inactive_before_drag(actuator, snap, cfg, step, snapshot_fn)
                    before_sig = _topology_signature(snap)
                    _dispatch_step(actuator, snap, step)
                    settle_fn(0.35 if consecutive_misses == 0 else 0.55)

                    snap = snapshot_fn()
                    after_sig = _topology_signature(snap)
                    if after_sig != before_sig:
                        steps_executed += 1
                        consecutive_misses = 0
                    else:
                        consecutive_misses += 1
                        if consecutive_misses > max_consecutive_misses:
                            return finish(
                                "stalled",
                                steps_executed,
                                f"step produced no topology change after {max_consecutive_misses} retries: {_format_step(step)}",
                                False,
                            )

                final_plan = build_plan(snap, cfg, allow_delete_empty=allow_delete_empty)
                if final_plan.already_aligned:
                    return finish("restored", steps_executed, "aligned", True)
                return finish("max_steps", steps_executed, f"reached max_steps={max_steps}", False)
        except UserAbortError as exc:
            return finish("aborted", steps_executed, str(exc), False)
