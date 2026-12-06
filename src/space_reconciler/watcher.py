"""Event-driven CFRunLoop watcher for display attach, wake/unlock, hotkeys, and auto-persist."""

from __future__ import annotations

import json
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import LayoutConfig, is_disabled, load_config, save_config, snapshot_to_config
from .lifecycle import LifecycleState, LifecycleTracker, config_topology
from .macos_api import (
    DisplayReconfigMonitor,
    PassiveHotkeyTap,
    is_accessibility_trusted,
    is_screen_locked,
    parse_hotkey_spec,
    run_loop_tick,
    seconds_since_user_input,
    stop_current_run_loop,
)
from .reconciler import ReconcileResult, get_log_path, reconcile
from .state import DisplayState, Rect, SpaceState, SystemSnapshot, capture_snapshot, capture_topology_fast

kCFRunLoopRunFinished = 1


def send_notification(title: str, message: str) -> None:
    """Display a macOS user notification without shell interpolation."""
    script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script, title, message],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _log_watcher_event(event: str, detail: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {"ts": round(time.time(), 3), "component": "watcher", "event": event}
    if detail:
        payload.update(detail)
    log_path = get_log_path()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload) + "\n")
    except OSError:
        pass


def _snapshot_from_fast(
    displays_sig: list[tuple[str, str]],
    topology: tuple[tuple[str, ...], tuple[str, ...]] | None,
    now_wall: float,
) -> SystemSnapshot:
    displays: list[DisplayState] = []
    role_spaces = {
        "builtin": list(topology[0]) if topology is not None else [],
        "external": list(topology[1]) if topology is not None else [],
    }
    used_roles: set[str] = set()
    for idx, (role, duuid) in enumerate(displays_sig):
        uuids = role_spaces.get(role, []) if role not in used_roles else []
        used_roles.add(role)
        spaces = [
            SpaceState(
                space_id=1000 + idx * 100 + sidx,
                uuid=suuid,
                space_type=0,
                is_current=(sidx == 0),
                user_window_count=1,
            )
            for sidx, suuid in enumerate(uuids)
        ]
        displays.append(
            DisplayState(
                display_id=idx + 1,
                uuid=duuid,
                role=role,
                is_builtin=(role == "builtin"),
                is_main=(role == "builtin"),
                bounds=Rect(0.0, 0.0, 1.0, 1.0),
                spaces=spaces,
                current_space_id=spaces[0].space_id if spaces else None,
            )
        )
    return SystemSnapshot(displays=displays, timestamp=now_wall)


class SpaceWatcher:
    """Event-driven Space reconciler daemon with injectable clocks and OS hooks."""

    def __init__(
        self,
        *,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        fast_topology_fn: Callable[
            [], tuple[list[tuple[str, str]], tuple[tuple[str, ...], tuple[str, ...]] | None]
        ] = capture_topology_fast,
        snapshot_fn: Callable[[], SystemSnapshot] = capture_snapshot,
        reconcile_fn: Callable[[LayoutConfig], ReconcileResult] | None = None,
        load_config_fn: Callable[[], LayoutConfig | None] = load_config,
        save_config_fn: Callable[..., Path] = save_config,
        is_locked_fn: Callable[[], bool] = is_screen_locked,
        is_disabled_fn: Callable[[], bool] = is_disabled,
        idle_fn: Callable[[], float] = seconds_since_user_input,
        notify_fn: Callable[[str, str], None] = send_notification,
        poll_interval_seconds: float = 2.0,
        max_idle_defer_seconds: float = 10.0,
    ) -> None:
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._fast_topology_fn = fast_topology_fn
        self._snapshot_fn = snapshot_fn
        self._reconcile_fn = reconcile_fn or (lambda cfg: reconcile(cfg))
        self._load_config_fn = load_config_fn
        self._save_config_fn = save_config_fn
        self._is_locked_fn = is_locked_fn
        self._is_disabled_fn = is_disabled_fn
        self._idle_fn = idle_fn
        self._notify_fn = notify_fn
        self._poll_interval = float(poll_interval_seconds)
        self._max_idle_defer = float(max_idle_defer_seconds)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self.lifecycle = LifecycleTracker()

        self._pending_reconcile_at: float | None = None
        self._pending_reconcile_first_at: float | None = None
        self._last_poll_mono: float | None = None
        self._prev_wall: float | None = None
        self._prev_mono: float | None = None
        self._prev_locked: bool | None = None
        self._last_display_sig: list[tuple[str, str]] | None = None

    def stop(self) -> None:
        """Signal the watcher loop and stop the current CFRunLoop."""
        self._stop_event.set()
        stop_current_run_loop()

    def schedule_reconcile(self, *, delay: float | None = None, now_mono: float | None = None) -> None:
        """Schedule (or extend) a debounced reconciliation pass."""
        with self._lock:
            t_mono = self._mono_clock() if now_mono is None else now_mono
            if delay is None:
                cfg = self._load_config_fn()
                delay = cfg.options.reconcile_debounce_seconds if cfg is not None else 3.0
            target = t_mono + max(0.0, float(delay))
            if self._pending_reconcile_first_at is None:
                self._pending_reconcile_first_at = t_mono
            self._pending_reconcile_at = target

    def handle_display_reconfig(self, _display_id: int = 0, _flags: int = 0) -> None:
        """Callback invoked when CoreGraphics reports a display reconfiguration."""
        with self._lock:
            now_mono = self._mono_clock()
            self.lifecycle.on_display_reconfig(now_mono)
            self.schedule_reconcile(now_mono=now_mono)

    def _run_reconcile_locked(self, cfg: LayoutConfig, now_mono: float) -> ReconcileResult:
        self.lifecycle.on_reconcile_started(now_mono)
        res = self._reconcile_fn(cfg)
        end_mono = self._mono_clock()
        success = res.status in ("noop", "restored")
        self.lifecycle.on_reconcile_finished(success=success, aligned=res.aligned, now=end_mono)
        if res.status == "restored" and res.steps_executed > 0 and cfg.options.notify_on_restore:
            self._notify_fn(
                "space-reconciler",
                f"Restored layout in {res.steps_executed} step(s) ({res.elapsed_ms:.0f} ms)",
            )
        return res

    def trigger_hotkey_restore(self) -> None:
        """Execute an immediate restore on a background worker thread."""

        def worker() -> None:
            with self._lock:
                if self._is_disabled_fn() or self._is_locked_fn():
                    return
                cfg = self._load_config_fn()
                if cfg is None:
                    return
                self._pending_reconcile_at = None
                self._pending_reconcile_first_at = None
                self._run_reconcile_locked(cfg, self._mono_clock())

        threading.Thread(target=worker, name="spaces-hotkey-restore", daemon=True).start()

    def trigger_hotkey_save(self) -> None:
        """Persist current 2-display layout on a background worker thread."""

        def worker() -> None:
            with self._lock:
                if self._is_disabled_fn() or self._is_locked_fn():
                    return
                try:
                    snap = self._snapshot_fn()
                    existing = self._load_config_fn()
                    new_cfg = snapshot_to_config(snap, existing=existing, source="hotkey")
                    self._save_config_fn(new_cfg)
                    self.lifecycle.on_explicit_save(snap, self._mono_clock())
                    _log_watcher_event("hotkey_save", {"builtin": len(new_cfg.builtin), "external": len(new_cfg.external)})
                    if new_cfg.options.notify_on_restore:
                        self._notify_fn("space-reconciler", "Saved current Space layout")
                except Exception as exc:
                    _log_watcher_event("hotkey_save_error", {"error": str(exc)})

        threading.Thread(target=worker, name="spaces-hotkey-save", daemon=True).start()

    def step(self) -> str:
        """Run one watcher evaluation tick; returns status tag for diagnostics and tests."""
        with self._lock:
            now_wall = self._wall_clock()
            now_mono = self._mono_clock()
            locked = self._is_locked_fn()
            disabled = self._is_disabled_fn()

            wake_or_unlock = False
            if self._prev_wall is not None and self._prev_mono is not None:
                sleep_jump = (now_wall - self._prev_wall) - (now_mono - self._prev_mono)
                if sleep_jump > 5.0:
                    wake_or_unlock = True
                    _log_watcher_event("wake_detected", {"jump_s": round(sleep_jump, 2)})

            if self._prev_locked is True and not locked:
                wake_or_unlock = True
                _log_watcher_event("screen_unlocked")

            self._prev_wall = now_wall
            self._prev_mono = now_mono
            self._prev_locked = locked

            if wake_or_unlock:
                self.lifecycle.on_wake_or_unlock(now_mono)
                self.schedule_reconcile(now_mono=now_mono)

            if disabled:
                self._pending_reconcile_at = None
                self._pending_reconcile_first_at = None
                return "disabled"

            if self._pending_reconcile_at is not None and now_mono >= self._pending_reconcile_at:
                if locked:
                    return "deferred_locked"
                cfg = self._load_config_fn()
                if cfg is None:
                    self._pending_reconcile_at = None
                    self._pending_reconcile_first_at = None
                    return "no_config"

                idle = self._idle_fn()
                first_at = (
                    self._pending_reconcile_first_at
                    if self._pending_reconcile_first_at is not None
                    else now_mono
                )
                if idle < cfg.options.min_idle_seconds and (now_mono - first_at) < self._max_idle_defer:
                    self._pending_reconcile_at = now_mono + min(0.5, max(0.1, cfg.options.min_idle_seconds))
                    return "deferred_idle"

                self._pending_reconcile_at = None
                self._pending_reconcile_first_at = None
                res = self._run_reconcile_locked(cfg, now_mono)
                return f"reconciled:{res.status}"

            if self._last_poll_mono is None or (now_mono - self._last_poll_mono) >= self._poll_interval:
                self._last_poll_mono = now_mono
                displays_sig, topo = self._fast_topology_fn()
                fast_snap = _snapshot_from_fast(displays_sig, topo, now_wall)
                prev_state = self.lifecycle.state
                new_state = self.lifecycle.on_snapshot_observed(fast_snap, now_mono)

                if (
                    self._last_display_sig is not None
                    and displays_sig != self._last_display_sig
                    and new_state == LifecycleState.RECONCILING
                    and self._pending_reconcile_at is None
                ):
                    self.schedule_reconcile(now_mono=now_mono)
                self._last_display_sig = displays_sig

                if (
                    not locked
                    and new_state == LifecycleState.RECONCILING
                    and self._pending_reconcile_at is None
                    and topo is not None
                ):
                    cfg_check = self._load_config_fn()
                    if cfg_check is not None and topo == config_topology(cfg_check):
                        new_state = self.lifecycle.on_reconcile_finished(
                            success=True, aligned=True, now=now_mono
                        )

                if not locked and new_state == LifecycleState.STABLE_DUAL_DISPLAY:
                    cfg = self._load_config_fn()
                    if cfg is not None:
                        ready, reason = self.lifecycle.evaluate_auto_persist(
                            fast_snap,
                            cfg,
                            disabled=disabled,
                            screen_locked=locked,
                            now=now_mono,
                        )
                        if ready:
                            full_snap = self._snapshot_fn()
                            try:
                                updated_cfg = snapshot_to_config(
                                    full_snap, existing=cfg, source="auto"
                                )
                            except ValueError:
                                return "auto_persist_skipped_display_change"
                            self._save_config_fn(updated_cfg)
                            self.lifecycle.on_explicit_save(full_snap, now_mono)
                            _log_watcher_event(
                                "auto_persisted",
                                {
                                    "builtin": len(updated_cfg.builtin),
                                    "external": len(updated_cfg.external),
                                },
                            )
                            return "auto_persisted"
                        return reason
                if prev_state != new_state:
                    return f"state:{new_state.value.lower()}"

            return "idle"

    def _build_hotkey_bindings(self, cfg: LayoutConfig | None) -> dict[tuple[int, int], Callable[[], None]]:
        opts = cfg.options if cfg is not None else None
        restore_spec = opts.hotkey_restore if opts is not None else "ctrl+opt+cmd+r"
        save_spec = opts.hotkey_save if opts is not None else "ctrl+opt+cmd+s"
        bindings: dict[tuple[int, int], Callable[[], None]] = {}
        for spec, handler in (
            (restore_spec, self.trigger_hotkey_restore),
            (save_spec, self.trigger_hotkey_save),
        ):
            if not spec:
                continue
            try:
                bindings[parse_hotkey_spec(spec)] = handler
            except ValueError as exc:
                _log_watcher_event("invalid_hotkey_spec", {"spec": spec, "error": str(exc)})
        return bindings

    def run_forever(self) -> int:
        """Start the CFRunLoop watcher until SIGINT/SIGTERM or stop()."""
        def _handle_sig(_signum: int, _frame: Any) -> None:
            self.stop()

        old_int = signal.signal(signal.SIGINT, _handle_sig)
        old_term = signal.signal(signal.SIGTERM, _handle_sig)

        reconfig_mon: DisplayReconfigMonitor | None = None
        hotkey_tap: PassiveHotkeyTap | None = None

        try:
            reconfig_mon = DisplayReconfigMonitor(self.handle_display_reconfig)
        except Exception as exc:
            _log_watcher_event("display_monitor_failed", {"error": str(exc)})

        cfg = self._load_config_fn()
        bindings = self._build_hotkey_bindings(cfg)
        if bindings:
            try:
                hotkey_tap = PassiveHotkeyTap(bindings)
            except Exception as exc:
                _log_watcher_event("hotkey_tap_unavailable", {"error": str(exc)})

        _log_watcher_event(
            "watcher_started",
            {
                "ax_trusted": is_accessibility_trusted(prompt=False),
                "display_monitor": reconfig_mon is not None,
                "hotkey_tap": hotkey_tap is not None,
            },
        )

        if cfg is not None:
            self.schedule_reconcile(delay=0.5)

        try:
            while not self._stop_event.is_set():
                self.step()
                if self._stop_event.is_set():
                    break
                rc = run_loop_tick(1.0)
                if rc == kCFRunLoopRunFinished and not self._stop_event.is_set():
                    self._stop_event.wait(0.25)
        finally:
            if hotkey_tap is not None:
                hotkey_tap.close()
            if reconfig_mon is not None:
                reconfig_mon.close()
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
            _log_watcher_event("watcher_stopped")

        return 0
