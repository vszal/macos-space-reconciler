"""Closed-loop reconciliation coordinator with lockfile, retries, and structured logging."""

from __future__ import annotations

import fcntl
import inspect
import json
import os
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import LayoutConfig, ensure_private_dir, is_disabled, lock_file_path
from .macos_api import MacOSFrameworkUnavailableError, is_accessibility_trusted, is_screen_locked
from .mission_control import MissionControlSession, UserAbortError
from .planner import (
    DeleteEmptySpace,
    MoveSpaceToDisplay,
    ReorderSpaceOnDisplay,
    build_plan,
)
from .state import DisplayState, SystemSnapshot, capture_snapshot

MAX_LOG_BYTES = 2 * 1024 * 1024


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


def append_json_log(
    entry: dict[str, Any],
    *,
    log_path: Path | None = None,
    max_bytes: int = MAX_LOG_BYTES,
) -> None:
    """Append a single JSON line securely (0600, O_NOFOLLOW) with bounded size rotation."""
    target = log_path or get_log_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            st = target.lstat()
            if stat.S_ISLNK(st.st_mode):
                return
            if stat.S_ISREG(st.st_mode) and st.st_size >= max_bytes:
                rotated = target.with_name(f"{target.name}.1")
                os.replace(target, rotated)
        except FileNotFoundError:
            pass

        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            payload = (json.dumps(entry) + "\n").encode("utf-8")
            os.write(fd, payload)
        finally:
            os.close(fd)
    except OSError:
        # Sandboxed runs or read-only log mounts should not fail reconciliation.
        pass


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
    append_json_log(entry)


@contextmanager
def _exclusive_reconcile_lock() -> Iterator[bool]:
    lock_path = lock_file_path()
    try:
        ensure_private_dir(lock_path.parent)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        os.fchmod(fd, 0o600)
    except OSError:
        yield False
        return

    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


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
) -> tuple[SystemSnapshot, bool]:
    """Switch away from an active Space before dragging it, if another Desktop exists on its display."""
    if not isinstance(step, (MoveSpaceToDisplay, ReorderSpaceOnDisplay)):
        return (snap, False)
    if not hasattr(actuator, "activate_space"):
        return (snap, False)
    found = _find_space(snap, step.space_uuid)
    if found is None:
        return (snap, False)
    disp, idx = found
    if not disp.spaces[idx].is_current:
        return (snap, False)

    stay_entries = cfg.builtin if disp.role == "builtin" else cfg.external
    stay_uuids = {e.uuid.upper() for e in stay_entries}
    alt_idx = _pick_alternate_desktop_index(disp, idx, stay_uuids)
    if alt_idx is None:
        return (snap, False)
    actuator.activate_space(disp, alt_idx)
    return (snapshot_fn(), True)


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
        sig = inspect.signature(actuator.delete_empty_space)
        if "expected_uuid" in sig.parameters:
            actuator.delete_empty_space(disp, idx, expected_uuid=step.space_uuid)
        else:
            actuator.delete_empty_space(disp, idx)
    else:
        raise TypeError(f"Unsupported plan step: {type(step).__name__}")


def reconcile(
    cfg: LayoutConfig,
    *,
    dry_run: bool = False,
    allow_delete_empty: bool | None = None,
    snapshot_fn: Callable[[], SystemSnapshot] | None = None,
    actuator_factory: Callable[[list[DisplayState]], Any] | None = None,
    is_locked_fn: Callable[[], bool] | None = None,
    is_disabled_fn: Callable[[], bool] | None = None,
    is_trusted_fn: Callable[[], bool] | None = None,
    abort_event: threading.Event | None = None,
    settle_fn: Callable[[float], None] | None = None,
    max_steps: int = 20,
    max_consecutive_misses: int = 2,
) -> ReconcileResult:
    """Run closed-loop Space reconciliation against cfg."""
    t0 = time.monotonic()
    snap_fn = snapshot_fn if snapshot_fn is not None else capture_snapshot
    locked_check = is_locked_fn if is_locked_fn is not None else is_screen_locked
    disabled_check = is_disabled_fn if is_disabled_fn is not None else is_disabled
    sleep_fn = settle_fn if settle_fn is not None else time.sleep
    trusted_check = (
        is_trusted_fn
        if is_trusted_fn is not None
        else (lambda: is_accessibility_trusted(prompt=False))
    )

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

        if disabled_check():
            return finish("disabled", 0, "emergency DISABLED sentinel is active", False)

        if abort_event is not None and abort_event.is_set():
            return finish("aborted", 0, "abort event is active", False)

        if locked_check():
            return finish("screen_locked", 0, "screen is locked", False)

        if not dry_run and not trusted_check():
            return finish("untrusted", 0, "Accessibility permission is not granted", False)

        try:
            snap = snap_fn()
        except (
            MacOSFrameworkUnavailableError,
            RuntimeError,
            OSError,
            subprocess.SubprocessError,
            ValueError,
        ) as exc:
            return finish("error", 0, str(exc), False)

        initial_plan = build_plan(snap, cfg, allow_delete_empty=allow_delete_empty)
        if initial_plan.already_aligned:
            return finish("noop", 0, "already aligned", True)
        if not initial_plan.steps:
            detail = "; ".join(initial_plan.warnings) or initial_plan.reason
            return finish(initial_plan.reason, 0, detail, False)

        if dry_run:
            summary = "; ".join(_format_step(s) for s in initial_plan.steps)
            return finish("dry_run", 0, summary, False)

        factory = actuator_factory or (
            lambda displays: MissionControlSession(
                displays,
                abort_event=abort_event,
                is_locked_fn=locked_check,
                is_trusted_fn=trusted_check,
            )
        )
        steps_executed = 0
        consecutive_misses = 0

        try:
            with factory(snap.displays) as actuator:
                for _ in range(max_steps):
                    if disabled_check():
                        return finish("disabled", steps_executed, "emergency DISABLED sentinel is active", False)
                    if abort_event is not None and abort_event.is_set():
                        return finish("aborted", steps_executed, "abort event signaled", False)
                    if locked_check():
                        return finish("screen_locked", steps_executed, "screen is locked", False)
                    if not trusted_check():
                        return finish("untrusted", steps_executed, "Accessibility permission revoked", False)

                    plan = build_plan(snap, cfg, allow_delete_empty=allow_delete_empty)
                    if plan.already_aligned:
                        return finish("restored", steps_executed, "aligned", True)
                    if not plan.steps:
                        detail = "; ".join(plan.warnings) or plan.reason
                        return finish(plan.reason, steps_executed, detail, False)

                    step = plan.steps[0]
                    snap, switched = _ensure_inactive_before_drag(actuator, snap, cfg, step, snap_fn)
                    if switched:
                        plan = build_plan(snap, cfg, allow_delete_empty=allow_delete_empty)
                        if plan.already_aligned:
                            return finish("restored", steps_executed, "aligned", True)
                        if not plan.steps:
                            detail = "; ".join(plan.warnings) or plan.reason
                            return finish(plan.reason, steps_executed, detail, False)
                        step = plan.steps[0]

                    before_sig = _topology_signature(snap)
                    _dispatch_step(actuator, snap, step)
                    sleep_fn(0.35 if consecutive_misses == 0 else 0.55)

                    snap = snap_fn()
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
        except (
            MacOSFrameworkUnavailableError,
            RuntimeError,
            OSError,
            subprocess.SubprocessError,
            ValueError,
        ) as exc:
            return finish("error", steps_executed, str(exc), False)
