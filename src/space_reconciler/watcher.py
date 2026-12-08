"""Event-driven CFRunLoop watcher for display attach, wake/unlock, hotkeys, and auto-persist."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import (
    LayoutConfig,
    ensure_private_dir,
    is_disabled,
    load_config,
    save_config,
    snapshot_to_config,
    watcher_pid_file_path,
)
from .lifecycle import LifecycleState, LifecycleTracker, Topology, config_topology
from .macos_api import (
    DisplayReconfigMonitor,
    MacOSFrameworkUnavailableError,
    PassiveHotkeyTap,
    cf_release,
    get_current_run_loop,
    get_modifier_flags,
    is_accessibility_trusted,
    is_screen_locked,
    parse_hotkey_spec,
    run_loop_tick,
    seconds_since_user_input,
    stop_current_run_loop,
    stop_run_loop,
)
from .reconciler import ReconcileResult, append_json_log, reconcile
from .state import DisplayState, Rect, SpaceState, SystemSnapshot, capture_snapshot, capture_topology_fast

kCFRunLoopRunFinished = 1
_MAX_LOCK_RETRIES = 3


def send_notification(title: str, message: str) -> None:
    """Display a macOS user notification without shell interpolation."""
    script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script, "--", title, message],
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
    append_json_log(payload)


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
        poll_interval_seconds: float = 1.0,
        max_idle_defer_seconds: float = 10.0,
    ) -> None:
        self._wall_clock = wall_clock
        self._mono_clock = mono_clock
        self._fast_topology_fn = fast_topology_fn
        self._snapshot_fn = snapshot_fn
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
        self._actuation_abort_event = threading.Event()
        self.lifecycle = LifecycleTracker()

        self._reconcile_fn = reconcile_fn or (
            lambda cfg: reconcile(cfg, abort_event=self._actuation_abort_event)
        )

        self._reconciling: bool = False
        self._saving: bool = False
        self._active_workers: set[threading.Thread] = set()
        self._run_loop_ref: int = 0

        self._last_config_error: str | None = None
        self._last_debounce_seconds: float = 3.0
        self._consecutive_lock_retries: int = 0
        self._last_known_config_topo: Topology | None = None

        self._pending_reconcile_at: float | None = None
        self._pending_reconcile_first_at: float | None = None
        self._last_poll_mono: float | None = None
        self._prev_wall: float | None = None
        self._prev_mono: float | None = None
        self._prev_locked: bool | None = None
        self._last_display_sig: list[tuple[str, str]] | None = None
        self._pending_reconfig_at: float | None = None

    def _safe_load_config(self) -> tuple[LayoutConfig | None, bool]:
        try:
            cfg = self._load_config_fn()
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            err_str = str(exc)
            if err_str != self._last_config_error:
                _log_watcher_event("config_load_error", {"error": err_str})
                self._last_config_error = err_str
            return (None, True)
        self._last_config_error = None
        if cfg is not None:
            self._last_debounce_seconds = cfg.options.reconcile_debounce_seconds
        return (cfg, False)

    def _record_known_config(self, cfg: LayoutConfig) -> None:
        self._last_known_config_topo = config_topology(cfg)

    def _handle_escape_key(self) -> None:
        if self._reconciling:
            self._actuation_abort_event.set()

    def stop(self) -> None:
        """Signal the watcher loop, abort active actuation, and stop the CFRunLoop."""
        self._stop_event.set()
        self._actuation_abort_event.set()
        with self._lock:
            try:
                if self._run_loop_ref:
                    stop_run_loop(self._run_loop_ref)
                else:
                    stop_current_run_loop()
            except MacOSFrameworkUnavailableError:
                pass

    def schedule_reconcile(self, *, delay: float | None = None, now_mono: float | None = None) -> None:
        """Schedule (or extend) a debounced reconciliation pass."""
        with self._lock:
            t_mono = self._mono_clock() if now_mono is None else now_mono
            if delay is None:
                cfg, _ = self._safe_load_config()
                delay = cfg.options.reconcile_debounce_seconds if cfg is not None else self._last_debounce_seconds
            target = t_mono + max(0.0, float(delay))
            if self._pending_reconcile_first_at is None:
                self._pending_reconcile_first_at = t_mono
            self._pending_reconcile_at = target

    def handle_display_reconfig(self, _display_id: int = 0, _flags: int = 0) -> None:
        """Callback invoked when CoreGraphics reports a display reconfiguration."""
        with self._lock:
            now_mono = self._mono_clock()
            self._consecutive_lock_retries = 0
            self._pending_reconfig_at = now_mono
            self.lifecycle.on_display_reconfig(now_mono)

    def _apply_reconcile_result_locked(
        self,
        res: ReconcileResult,
        cfg: LayoutConfig,
        end_mono: float,
    ) -> None:
        self._record_known_config(cfg)
        if res.status in ("noop", "restored"):
            self._consecutive_lock_retries = 0
            self.lifecycle.on_reconcile_finished(success=True, aligned=res.aligned, now=end_mono)
            return
        if res.status == "locked":
            if self._consecutive_lock_retries < _MAX_LOCK_RETRIES:
                self._consecutive_lock_retries += 1
                self.schedule_reconcile(delay=2.0, now_mono=end_mono)
            else:
                _log_watcher_event("reconcile_lock_backoff", {"retries": self._consecutive_lock_retries})
            return
        if res.status in ("screen_locked", "disabled"):
            self._consecutive_lock_retries = 0
            return
        if res.status == "requires_2_displays":
            self._consecutive_lock_retries = 0
            self._last_display_sig = []
            self.lifecycle.on_single_display(end_mono)
            return
        self._consecutive_lock_retries = 0
        self.lifecycle.on_reconcile_finished(success=False, aligned=False, now=end_mono)

    def _run_reconcile_reserved(
        self,
        cfg: LayoutConfig,
        worker_thread: threading.Thread | None = None,
    ) -> ReconcileResult:
        res = ReconcileResult("error", 0, 0.0, "reconcile did not finish", False)
        try:
            res = self._reconcile_fn(cfg)
        except Exception as exc:
            _log_watcher_event("reconcile_error", {"error": str(exc)})
            res = ReconcileResult("error", 0, 0.0, str(exc), False)
        finally:
            with self._lock:
                self._reconciling = False
                self._apply_reconcile_result_locked(res, cfg, self._mono_clock())
                if worker_thread is not None:
                    self._active_workers.discard(worker_thread)

        if res.status == "restored" and res.steps_executed > 0 and cfg.options.notify_on_restore:
            self._notify_fn(
                "space-reconciler",
                f"Restored layout in {res.steps_executed} step(s) ({res.elapsed_ms:.0f} ms)",
            )
        return res

    def _execute_reconcile(self, cfg: LayoutConfig, now_mono: float) -> ReconcileResult | None:
        with self._lock:
            if self._reconciling or self._stop_event.is_set():
                return None
            self._reconciling = True
            self._actuation_abort_event.clear()
            self.lifecycle.on_reconcile_started(now_mono)
        return self._run_reconcile_reserved(cfg)

    def trigger_hotkey_restore(self) -> None:
        """Schedule an immediate restore on a background worker without touching I/O on the tap thread."""
        with self._lock:
            if self._reconciling or self._stop_event.is_set():
                return
            if any(t.name == "spaces-hotkey-restore" and t.is_alive() for t in self._active_workers):
                return

            def worker() -> None:
                cur_thread = threading.current_thread()
                try:
                    if self._is_disabled_fn() or self._is_locked_fn():
                        return
                    deadline = self._mono_clock() + 0.8
                    while not self._stop_event.is_set() and self._mono_clock() < deadline:
                        try:
                            if get_modifier_flags() == 0:
                                break
                        except MacOSFrameworkUnavailableError:
                            break
                        self._stop_event.wait(0.025)

                    with self._lock:
                        if self._reconciling or self._stop_event.is_set():
                            return
                        if self._is_disabled_fn() or self._is_locked_fn():
                            return
                        latest_cfg, _ = self._safe_load_config()
                        if latest_cfg is None:
                            return
                        self._pending_reconcile_at = None
                        self._pending_reconcile_first_at = None
                        self._pending_reconfig_at = None
                        now_mono = self._mono_clock()

                    self._execute_reconcile(latest_cfg, now_mono)
                except Exception as exc:
                    _log_watcher_event("hotkey_restore_error", {"error": str(exc)})
                finally:
                    with self._lock:
                        self._active_workers.discard(cur_thread)

            t = threading.Thread(target=worker, name="spaces-hotkey-restore", daemon=True)
            self._active_workers.add(t)
        t.start()

    def trigger_hotkey_save(self) -> None:
        """Schedule a manual layout save on a background worker without touching I/O on the tap thread."""
        with self._lock:
            if self._saving or self._reconciling or self._stop_event.is_set():
                return
            self._saving = True

            def worker() -> None:
                cur_thread = threading.current_thread()
                try:
                    if self._is_disabled_fn() or self._is_locked_fn():
                        return
                    snap = self._snapshot_fn()
                    with self._lock:
                        if self._stop_event.is_set() or self._is_disabled_fn() or self._is_locked_fn():
                            return
                        existing, _ = self._safe_load_config()
                    new_cfg = snapshot_to_config(snap, existing=existing, source="hotkey")
                    self._save_config_fn(new_cfg)
                    with self._lock:
                        self.lifecycle.on_explicit_save(snap, self._mono_clock())
                        self._record_known_config(new_cfg)
                    _log_watcher_event(
                        "hotkey_save",
                        {"builtin": len(new_cfg.builtin), "external": len(new_cfg.external)},
                    )
                    if new_cfg.options.notify_on_restore:
                        self._notify_fn("space-reconciler", "Saved current Space layout")
                except Exception as exc:
                    _log_watcher_event("hotkey_save_error", {"error": str(exc)})
                finally:
                    with self._lock:
                        self._saving = False
                        self._active_workers.discard(cur_thread)

            t = threading.Thread(target=worker, name="spaces-hotkey-save", daemon=True)
            self._active_workers.add(t)
        t.start()

    def step(self, *, async_reconcile: bool = False) -> str:
        """Run one watcher evaluation tick; returns status tag for diagnostics and tests."""
        reconcile_cfg: LayoutConfig | None = None
        reconcile_now: float = 0.0
        async_worker: threading.Thread | None = None
        auto_persist_cfg: LayoutConfig | None = None
        auto_persist_now: float = 0.0

        with self._lock:
            disabled = self._is_disabled_fn()
            reconfig_mono = self._pending_reconfig_at
            if reconfig_mono is not None:
                self._pending_reconfig_at = None
                _log_watcher_event("display_reconfig")
                if not disabled:
                    self.schedule_reconcile(now_mono=reconfig_mono)
            if self._reconciling:
                if disabled:
                    self._actuation_abort_event.set()
                    return "disabled"
                return "reconciling"

            now_wall = self._wall_clock()
            now_mono = self._mono_clock()
            locked = self._is_locked_fn()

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
                self._consecutive_lock_retries = 0
                self.lifecycle.on_wake_or_unlock(now_mono)
                self.schedule_reconcile(now_mono=now_mono)

            if disabled:
                self._pending_reconcile_at = None
                self._pending_reconcile_first_at = None
                return "disabled"

            if self._pending_reconcile_at is not None and now_mono >= self._pending_reconcile_at:
                if locked:
                    return "deferred_locked"
                cfg, had_err = self._safe_load_config()
                if had_err:
                    self._pending_reconcile_at = None
                    self._pending_reconcile_first_at = None
                    return "config_load_error"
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
                if async_reconcile:
                    self._reconciling = True
                    self._actuation_abort_event.clear()
                    self.lifecycle.on_reconcile_started(now_mono)

                    def _reconcile_worker(target_cfg: LayoutConfig = cfg) -> None:
                        self._run_reconcile_reserved(target_cfg, threading.current_thread())

                    async_worker = threading.Thread(
                        target=_reconcile_worker,
                        name="spaces-scheduled-reconcile",
                        daemon=True,
                    )
                    self._active_workers.add(async_worker)
                else:
                    reconcile_cfg = cfg
                    reconcile_now = now_mono

            elif self._last_poll_mono is None or (now_mono - self._last_poll_mono) >= self._poll_interval:
                self._last_poll_mono = now_mono
                displays_sig, topo = self._fast_topology_fn()
                fast_snap = _snapshot_from_fast(displays_sig, topo, now_wall)
                prev_state = self.lifecycle.state
                new_state = self.lifecycle.on_snapshot_observed(fast_snap, now_mono)

                if (
                    self._last_display_sig is not None
                    and displays_sig != self._last_display_sig
                    and new_state == LifecycleState.RECONCILING
                ):
                    self.schedule_reconcile(now_mono=now_mono)
                    if topo is not None:
                        _log_watcher_event(
                            "display_attach_detected",
                            {"displays": len(displays_sig)},
                        )
                self._last_display_sig = displays_sig

                if (
                    not locked
                    and new_state == LifecycleState.RECONCILING
                    and self._pending_reconcile_at is None
                    and topo is not None
                ):
                    cfg_check, _ = self._safe_load_config()
                    if cfg_check is not None:
                        self._record_known_config(cfg_check)
                        if topo == config_topology(cfg_check):
                            new_state = self.lifecycle.on_reconcile_finished(
                                success=True, aligned=True, now=now_mono
                            )

                if not locked and new_state == LifecycleState.STABLE_DUAL_DISPLAY:
                    cfg, had_err = self._safe_load_config()
                    if had_err:
                        return "config_load_error"
                    if cfg is not None:
                        cfg_topo = config_topology(cfg)
                        if (
                            self._last_known_config_topo is not None
                            and cfg_topo != self._last_known_config_topo
                        ):
                            self._record_known_config(cfg)
                            if topo != cfg_topo:
                                self.lifecycle.on_reconcile_finished(
                                    success=False, aligned=False, now=now_mono
                                )
                                _log_watcher_event(
                                    "external_config_change",
                                    {"updated_at": cfg.updated_at},
                                )
                                return "external_config_change"
                        elif self._last_known_config_topo is None:
                            self._record_known_config(cfg)

                        ready, reason = self.lifecycle.evaluate_auto_persist(
                            fast_snap,
                            cfg,
                            disabled=disabled,
                            screen_locked=locked,
                            now=now_mono,
                        )
                        if ready:
                            auto_persist_cfg = cfg
                            auto_persist_now = now_mono
                        else:
                            return reason
                elif prev_state != new_state:
                    return f"state:{new_state.value.lower()}"

        if async_worker is not None:
            async_worker.start()
            return "reconcile_started"

        if reconcile_cfg is not None:
            res = self._execute_reconcile(reconcile_cfg, reconcile_now)
            return "reconciling" if res is None else f"reconciled:{res.status}"

        if auto_persist_cfg is not None:
            full_snap = self._snapshot_fn()
            try:
                updated_cfg = snapshot_to_config(
                    full_snap, existing=auto_persist_cfg, source="auto"
                )
            except ValueError:
                return "auto_persist_skipped_display_change"
            try:
                self._save_config_fn(updated_cfg)
            except OSError as exc:
                _log_watcher_event("auto_persist_error", {"error": str(exc)})
                return "auto_persist_error"
            with self._lock:
                self.lifecycle.on_explicit_save(full_snap, auto_persist_now)
                self._record_known_config(updated_cfg)
            _log_watcher_event(
                "auto_persisted",
                {
                    "builtin": len(updated_cfg.builtin),
                    "external": len(updated_cfg.external),
                },
            )
            return "auto_persisted"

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
        pid_path = watcher_pid_file_path()
        ensure_private_dir(pid_path.parent)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        pid_fd = os.open(pid_path, flags, 0o600)
        try:
            os.fchmod(pid_fd, 0o600)
            fcntl.flock(pid_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(pid_fd)
            _log_watcher_event("watcher_already_running", {"pid_file": str(pid_path)})
            return 1

        def _handle_sig(_signum: int, _frame: Any) -> None:
            self.stop()

        old_int = signal.signal(signal.SIGINT, _handle_sig)
        old_term = signal.signal(signal.SIGTERM, _handle_sig)

        reconfig_mon: DisplayReconfigMonitor | None = None
        hotkey_tap: PassiveHotkeyTap | None = None

        try:
            os.ftruncate(pid_fd, 0)
            os.lseek(pid_fd, 0, os.SEEK_SET)
            os.write(pid_fd, f"{os.getpid()}\n".encode("ascii"))

            try:
                rl_ref = get_current_run_loop()
            except MacOSFrameworkUnavailableError:
                rl_ref = 0
            with self._lock:
                self._run_loop_ref = rl_ref

            try:
                reconfig_mon = DisplayReconfigMonitor(self.handle_display_reconfig)
            except Exception as exc:
                _log_watcher_event("display_monitor_failed", {"error": str(exc)})

            cfg, _ = self._safe_load_config()
            bindings = self._build_hotkey_bindings(cfg)
            try:
                hotkey_tap = PassiveHotkeyTap(bindings, on_escape=self._handle_escape_key)
            except Exception as exc:
                _log_watcher_event("hotkey_tap_unavailable", {"error": str(exc)})

            try:
                ax_trusted: bool | None = is_accessibility_trusted(prompt=False)
            except MacOSFrameworkUnavailableError:
                ax_trusted = None

            _log_watcher_event(
                "watcher_started",
                {
                    "ax_trusted": ax_trusted,
                    "display_monitor": reconfig_mon is not None,
                    "hotkey_tap": hotkey_tap is not None,
                },
            )

            if cfg is not None:
                with self._lock:
                    self._record_known_config(cfg)
                self.schedule_reconcile(delay=0.5)

            last_step_error: str | None = None
            step_backoff = 1.0
            while not self._stop_event.is_set():
                try:
                    self.step(async_reconcile=True)
                    last_step_error = None
                    step_backoff = 1.0
                except Exception as exc:
                    err_str = str(exc)
                    if err_str != last_step_error:
                        _log_watcher_event("step_error", {"error": err_str})
                        last_step_error = err_str
                    self._stop_event.wait(step_backoff)
                    step_backoff = min(30.0, step_backoff * 2.0)
                    continue
                if self._stop_event.is_set():
                    break
                try:
                    rc = run_loop_tick(1.0)
                except MacOSFrameworkUnavailableError:
                    self._stop_event.wait(1.0)
                    continue
                if rc == kCFRunLoopRunFinished and not self._stop_event.is_set():
                    self._stop_event.wait(0.25)
        finally:
            self._stop_event.set()
            self._actuation_abort_event.set()
            if hotkey_tap is not None:
                hotkey_tap.close()
            if reconfig_mon is not None:
                reconfig_mon.close()
            with self._lock:
                workers = list(self._active_workers)
            for t in workers:
                t.join(timeout=5.0)
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
            with self._lock:
                rl_to_release = self._run_loop_ref
                self._run_loop_ref = 0
            if rl_to_release:
                cf_release(rl_to_release)
            try:
                try:
                    os.ftruncate(pid_fd, 0)
                finally:
                    fcntl.flock(pid_fd, fcntl.LOCK_UN)
            finally:
                os.close(pid_fd)
            _log_watcher_event("watcher_stopped")

        return 0
