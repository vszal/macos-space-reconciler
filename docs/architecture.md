# Architecture

## Why macOS forgets Spaces across monitors

macOS stores Mission Control Space lists keyed by each display's hardware `Display Identifier` UUID. Two common real-world workflows break this model:

1. **Switching between multiple external monitors** (for example, a home display and shared office hot-desks): each monitor exposes a distinct hardware UUID, so macOS initializes a new blank Space on the unseen external monitor and leaves existing Spaces collapsed on the built-in display.
2. **USB-C docks, adapters, and wake timing races:** DisplayPort Alt Mode and power-delivery renegotiation can temporarily drop the external display, collapsing Spaces to the built-in display and failing to re-split them in their prior order on reconnect.

With System Integrity Protection (SIP) enabled, macOS provides no public API to move or reorder native Spaces, and `WindowServer` overwrites direct edits to `~/Library/Preferences/com.apple.spaces.plist`.

## System overview

```text
+-------------------------------------------------------------------------+
| Triggers (watcher.py, cli.py)                                           |
|  - Aqua LaunchAgent: CGDisplayRegisterReconfigurationCallback           |
|    (event-driven CFRunLoop, 3 s debounce, sleep/wake & lock guards)     |
|  - Passive listen-only CGEventTap hotkeys (Ctrl+Opt+Cmd+R / S)          |
|  - CLI: bin/spaces-sync                                                 |
+------------------------------------+------------------------------------+
                                     |
                                     v
+-------------------------------------------------------------------------+
| State introspection (macos_api.py, state.py)                            |
|  - SkyLight (read-only): SLSCopyManagedDisplaySpaces,                   |
|    SLSCopySpacesForWindows                                              |
|  - CoreGraphics / ColorSync: CGDisplayBounds, CGDisplayIsBuiltin, UUID  |
|  - Session / HID: CGSessionCopyCurrentDictionary, HID idle timer        |
+------------------------------------+------------------------------------+
                                     |
                                     v
+-------------------------------------------------------------------------+
| Pure diff planner (planner.py)                                          |
|  - Fast-path no-op when live Space UUIDs match roles and order          |
|  - Phase A: cross-display transfers obeying >=1 Space per display       |
|             (inactive Spaces moved before active Spaces)                |
|  - Phase B: optional verified-empty untracked external Space cleanup    |
|  - Phase C: minimal intra-display reorder via Longest Increasing        |
|             Subsequence (LIS), breaking ties to keep active Space still |
+------------------------------------+------------------------------------+
                                     |
                                     v
+-------------------------------------------------------------------------+
| Closed-loop Mission Control actuator (mission_control.py, reconciler.py)|
|  - Opens pinned /System/Applications/Mission Control.app; polls `mc` AX |
|  - Requires exact AX thumbnail counts from `mc.display -> mc.spaces.list` |
|  - Switches away from an active Space natively via Dock if it must move |
|  - Routes cross-display drags across the shared display overlap seam    |
|  - Targets past far thumbnail edges or adjacent gaps for reorders       |
|  - Re-queries SLSCopyManagedDisplaySpaces() after every step            |
|  - Fails closed on untrusted AX, screen lock, missing AX, or Esc/motion |
+-------------------------------------------------------------------------+
```

## Key design choices

### Stable Space UUIDs and display roles

When macOS collapses external Spaces onto the built-in display during disconnect, each native Desktop Space retains its `uuid` even if its integer `ManagedSpaceID` changes. Storing Space UUIDs under two abstract roles (`builtin` and `external`) in `~/.config/space-reconciler/layout.json` moves entire Space containers intact—preserving multi-window browser separation, multi-app groupings, and window coordinates across any external monitor.

### Guarded auto-persist lifecycle (`lifecycle.py`)

To distinguish intentional user layout edits from accidental macOS monitor scrambles, the background watcher runs a four-state machine:

```text
  [Unplug / 1 display]             [Attach external / wake / unlock]
  SINGLE_DISPLAY  ------------------------------------------------->  RECONCILING
  (layout.json frozen;                                                (restore from layout.json;
   auto-persist OFF)                                                   auto-persist OFF)
        ^                                                                    |
        | [Unplug / 1 display]                   [Verified aligned OR        | [Failed / aborted]
        |                                         explicit save]             v
        +-----------------------------  STABLE_DUAL_DISPLAY  <----  DIRTY_WAIT
                                        (same 2 displays,            (auto-persist OFF until
                                         >15 s past event/wake;       restored or saved)
                                         intentional edits auto-save
                                         after 5 s debounce + backup)
```

- Auto-persist never writes while undocked (`1` display), while the screen is locked, within `15 s` of display/wake/unlock events, or while in `DIRTY_WAIT`.
- Every role change archives the prior `layout.json` into `~/.config/space-reconciler/history/` (5-snapshot rolling history, reversible via `spaces-sync undo`).

### Seam-aware drag routing and drop geometry

External displays can be arranged above, below, left, or right of the built-in display with arbitrary horizontal or vertical offsets. `compute_seam_waypoint()` computes the midpoint along the shared overlapping edge of the two `CGDisplayBounds` rectangles so `CGEvent` drags cross cleanly between displays without edge clamping.

For intra-display reorders, `compute_reorder_drop_x()` drops strictly past the far outer edge when moving to the leftmost or rightmost slot (`first.x - 45 px`, `last.right + 45 px`) or `60%` into the adjacent inter-thumbnail gap for interior moves.

### Active Space protection

macOS Mission Control resists dragging a display's currently active Space. The tool prevents this at two layers:

1. **Planner tie-breaking (`planner.py`):** Among equally short LIS reorderings, the planner keeps the display's active Space stationary and drags inactive neighbors around it.
2. **Native Dock pre-switch (`mission_control.py`, `reconciler.py`):** If an active Space must move (for example, transferring across displays), the actuator switches that display to an alternate staying Desktop via a native Dock thumbnail click before dragging, avoiding private window-server Space-switch APIs that can orphan windows under SIP.

### TCC Accessibility trust, LaunchAgent isolation, and passive hotkeys

macOS binds Accessibility (`TCC`) grants to signed `.app` bundle identities rather than raw interpreter symlinks. `cli.py` locates the host's `Python.app` bundle dynamically (`detect_python_app()`, ranking `/Library/Frameworks` above Homebrew/local) and validates install directory ownership and permissions before writing the `Aqua` LaunchAgent plist (`python -I`, `PYTHONNOUSERSITE=1`, `PATH=/usr/bin:/bin`, `Umask=63`). Both the LaunchAgent and interactive CLI restores (`open -g -W -n -a Python.app --args -I ...`) execute with stable bundle attribution.

`macos_api.py` loads CoreFoundation, CoreGraphics, ColorSync, ApplicationServices, and private SkyLight frameworks lazily on demand, uses an isolated `kCGEventSourceStatePrivate` source with explicit modifier flag resets for synthetic mouse/key events, and fails closed across screen-lock and window-counting checks. Global hotkeys use `kCGEventTapOptionListenOnly` (passive listen-only), so keyboard input can never be stalled or dropped by the daemon, while `Esc` triggers an immediate lock-free abort event during active Mission Control runs.
