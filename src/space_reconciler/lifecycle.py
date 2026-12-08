"""Guarded 3-state (+ DIRTY_WAIT) lifecycle machine for auto-persist safety."""

from __future__ import annotations

from enum import Enum

from .config import LayoutConfig
from .state import SystemSnapshot

Topology = tuple[tuple[str, ...], tuple[str, ...]]


class LifecycleState(str, Enum):
    """Daemon lifecycle states controlling restore vs auto-persist."""

    SINGLE_DISPLAY = "SINGLE_DISPLAY"
    RECONCILING = "RECONCILING"
    STABLE_DUAL_DISPLAY = "STABLE_DUAL_DISPLAY"
    DIRTY_WAIT = "DIRTY_WAIT"


def snapshot_topology(snap: SystemSnapshot) -> Topology | None:
    """Return canonical (builtin_uuids, external_uuids) for desktop Spaces, or None if not dual-display."""
    builtin = [d for d in snap.displays if d.role == "builtin"]
    external = [d for d in snap.displays if d.role == "external"]
    if len(snap.displays) != 2 or len(builtin) != 1 or len(external) != 1:
        return None
    return (
        tuple(sp.uuid.upper() for sp in builtin[0].spaces if sp.space_type == 0),
        tuple(sp.uuid.upper() for sp in external[0].spaces if sp.space_type == 0),
    )


def config_topology(cfg: LayoutConfig) -> Topology:
    """Return canonical (builtin_uuids, external_uuids) from LayoutConfig."""
    return (
        tuple(e.uuid.upper() for e in cfg.builtin),
        tuple(e.uuid.upper() for e in cfg.external),
    )


class LifecycleTracker:
    """Clock-injectable state machine deciding when intentional edits auto-persist."""

    def __init__(self, initial_state: LifecycleState = LifecycleState.SINGLE_DISPLAY) -> None:
        self.state: LifecycleState = initial_state
        self.last_event_ts: float = 0.0
        self.external_display_uuid: str | None = None
        self.pending_topology: Topology | None = None
        self.pending_since_ts: float | None = None

    def _clear_pending(self) -> None:
        self.pending_topology = None
        self.pending_since_ts = None

    def on_display_reconfig(self, now: float) -> LifecycleState:
        """Record a display reconfiguration event and suspend auto-persist."""
        self.last_event_ts = now
        self._clear_pending()
        if self.state == LifecycleState.STABLE_DUAL_DISPLAY:
            self.state = LifecycleState.RECONCILING
        return self.state

    def on_wake_or_unlock(self, now: float) -> LifecycleState:
        """Record a system wake or screen unlock event and suspend auto-persist."""
        self.last_event_ts = now
        self._clear_pending()
        if self.state == LifecycleState.STABLE_DUAL_DISPLAY:
            self.state = LifecycleState.RECONCILING
        return self.state

    def on_single_display(self, now: float) -> LifecycleState:
        """Record a single-display state and clear external display tracking."""
        if self.state != LifecycleState.SINGLE_DISPLAY:
            self.last_event_ts = now
        self.state = LifecycleState.SINGLE_DISPLAY
        self.external_display_uuid = None
        self._clear_pending()
        return self.state

    def on_snapshot_observed(self, snap: SystemSnapshot, now: float) -> LifecycleState:
        """Update lifecycle state from an observed display snapshot."""
        builtin = [d for d in snap.displays if d.role == "builtin"]
        external = [d for d in snap.displays if d.role == "external"]
        if len(snap.displays) != 2 or len(builtin) != 1 or len(external) != 1:
            return self.on_single_display(now)

        ext_uuid = external[0].uuid.upper()
        monitor_swapped = (
            self.external_display_uuid is not None
            and self.external_display_uuid != ext_uuid
        )
        first_attach_while_unsettled = (
            self.external_display_uuid is None
            and self.state != LifecycleState.STABLE_DUAL_DISPLAY
        )
        if (
            self.state == LifecycleState.SINGLE_DISPLAY
            or monitor_swapped
            or first_attach_while_unsettled
        ):
            self.state = LifecycleState.RECONCILING
            self.last_event_ts = now
            self._clear_pending()
        self.external_display_uuid = ext_uuid
        return self.state

    def on_reconcile_started(self, now: float) -> LifecycleState:
        """Mark reconciliation as active."""
        self.state = LifecycleState.RECONCILING
        self.last_event_ts = now
        self._clear_pending()
        return self.state

    def on_reconcile_finished(self, *, success: bool, aligned: bool, now: float) -> LifecycleState:
        """Transition after reconciliation completes or aborts."""
        self.last_event_ts = now
        self._clear_pending()
        if success and aligned:
            self.state = LifecycleState.STABLE_DUAL_DISPLAY
        else:
            self.state = LifecycleState.DIRTY_WAIT
        return self.state

    def on_explicit_save(self, snap: SystemSnapshot, now: float) -> LifecycleState:
        """Enter steady state immediately after an explicit user save."""
        external = [d for d in snap.displays if d.role == "external"]
        builtin = [d for d in snap.displays if d.role == "builtin"]
        if len(snap.displays) == 2 and len(builtin) == 1 and len(external) == 1:
            self.state = LifecycleState.STABLE_DUAL_DISPLAY
            self.external_display_uuid = external[0].uuid.upper()
            self.last_event_ts = now
            self._clear_pending()
        return self.state

    def evaluate_auto_persist(
        self,
        snap: SystemSnapshot,
        cfg: LayoutConfig,
        *,
        disabled: bool,
        screen_locked: bool,
        now: float,
    ) -> tuple[bool, str]:
        """Return (True, 'auto_persist_ready') only when all safety guards and debounce pass."""
        if disabled:
            self._clear_pending()
            return (False, "disabled")
        if not cfg.options.auto_persist_layout:
            self._clear_pending()
            return (False, "auto_persist_disabled")
        if screen_locked:
            self._clear_pending()
            return (False, "screen_locked")
        topo = snapshot_topology(snap)
        if topo is None:
            self._clear_pending()
            return (False, "requires_2_displays")
        if self.state != LifecycleState.STABLE_DUAL_DISPLAY:
            self._clear_pending()
            return (False, f"state_{self.state.value.lower()}")
        if (now - self.last_event_ts) < cfg.options.post_event_cooldown_seconds:
            self._clear_pending()
            return (False, "post_event_cooldown")

        if topo == config_topology(cfg):
            self._clear_pending()
            return (False, "topology_matches")

        if self.pending_topology != topo:
            self.pending_topology = topo
            self.pending_since_ts = now
            if cfg.options.auto_persist_debounce_seconds <= 0.0:
                return (True, "auto_persist_ready")
            return (False, "debounce_started")

        elapsed = now - (self.pending_since_ts if self.pending_since_ts is not None else now)
        if elapsed < cfg.options.auto_persist_debounce_seconds:
            return (False, "debounce_waiting")
        return (True, "auto_persist_ready")
