# macos-space-reconciler

Keep your macOS Mission Control virtual desktops (Spaces) on the right display and in your preferred left-to-right order whenever you connect an external monitor—without disabling System Integrity Protection (SIP) and with zero third-party dependencies.

## The problem

If you move a MacBook between undocked mode, a home monitor, and different office or hot-desk monitors over USB-C, macOS frequently forgets where your virtual desktops belong:

- macOS ties Space lists to each monitor's hardware display UUID. Plugging into a different monitor creates a blank desktop on the external screen while leaving all your existing desktops collapsed on the built-in display.
- USB-C hubs, adapters, and sleep/wake handshakes can drop and reshuffle Spaces even on a monitor you have used before.

## What this tool does

- **Preserves native macOS Spaces:** Keeps native Mission Control desktops, trackpad swipe gestures, multi-window browser separation (for example, multiple Chrome windows on different desktops), and multi-app window groupings intact.
- **Two-role layout (`builtin` and `external`):** Maps your Space UUIDs to display roles rather than monitor hardware IDs, so *any* connected external monitor receives your external desktops in exact order automatically.
- **Auto-persists intentional changes:** During a steady 2-display session, if you manually reorder Spaces, move a Space between monitors, or add/remove a Space, the updated layout auto-saves (with a 5-snapshot undo history) so it carries over to the next monitor you plug into.
- **Cleans up auto-created blank Spaces:** When macOS spawns a fresh empty Space on a newly seen external monitor, it is closed only after fail-closed verification that it contains `0` user windows and its exact Dock Accessibility close button is located (configurable). Spaces with open windows, unverified window counts, and fullscreen app Spaces are never deleted or modified.
- **Zero dependencies & SIP-friendly:** Uses Python 3 standard library plus `ctypes` bindings to built-in macOS frameworks. No Homebrew, no `pip install`, and SIP stays enabled.

## Requirements

- **Display setup (v1 scope):** `1` built-in MacBook display plus `1` external display (3+ displays and clamshell dual-external setups are not supported in v1; see [Known limitations](#known-limitations)).
- macOS with SIP enabled (tested on macOS 26 Tahoe on Apple Silicon; built for modern macOS with *Displays have separate Spaces* enabled).
- Python 3.10+ installed as a macOS framework bundle containing `Python.app` (for example, the official [python.org](https://www.python.org/downloads/macos/) installer or Homebrew Python framework).
- One-time **Accessibility** permission granted to `Python.app` in *System Settings > Privacy & Security > Accessibility*.

## Quick start

### 1. Clone the repository

```zsh
git clone https://github.com/vszal/macos-space-reconciler.git
cd macos-space-reconciler
```

### 2. Verify native macOS Mission Control settings

Turn off automatic recency-based reordering so macOS does not scramble Spaces during normal use:

```zsh
defaults write com.apple.dock mru-spaces -bool false
killall Dock
```

Confirm *Displays have separate Spaces* is enabled (`0` means separate Spaces are ON):

```zsh
defaults read com.apple.spaces spans-displays
# Expected: 0
```

### 3. Grant Accessibility permission to `Python.app`

Run `doctor` to see the exact `Python.app` bundle path detected on your Mac:

```zsh
./bin/spaces-sync doctor
```

Then grant Accessibility access once:

1. Open **System Settings > Privacy & Security > Accessibility**.
2. Click **`+`**, press **`Cmd+Shift+G`**, paste the `Detected Python.app bundle` path printed by `doctor`, and toggle **Python** on.

### 4. Save your layout and install the background agent

Connect your external monitor, arrange your desktops on the built-in and external displays how you want them, and run:

```zsh
# Save your current 2-display Space layout to ~/.config/space-reconciler/layout.json
./bin/spaces-sync save

# Preview planned actions without touching Mission Control
./bin/spaces-sync restore --dry-run

# Install and start the Aqua LaunchAgent (auto-restores on plug-in + auto-persists steady edits)
./bin/spaces-sync install
```

Check health and logs anytime:

```zsh
./bin/spaces-sync doctor
./bin/spaces-sync status
tail -n 20 ~/Library/Logs/space-reconciler.log
```

## Keyboard shortcuts

While the background LaunchAgent (`spaces-sync watch`) is running, the following shortcuts are active:

| Shortcut | Action | Config key | Notes |
|---|---|---|---|
| `Ctrl+Opt+Cmd+R` (`⌃⌥⌘R`) | Restore saved Space layout now | `options.hotkey_restore` | Runs immediately; `<50 ms` no-op if already aligned. Ignored while `DISABLED` or screen-locked. |
| `Ctrl+Opt+Cmd+S` (`⌃⌥⌘S`) | Save current 2-display layout now | `options.hotkey_save` | Snapshots current Spaces to `layout.json` (archiving the previous layout to `history/`). Useful after an aborted restore or whenever you want an immediate checkpoint without waiting for the `5 s` auto-persist debounce. |
| `Esc` | Abort active restore immediately | *(built-in)* | Releases any active drag, exits Mission Control, stops remaining steps, and pauses auto-persist until restored or saved. |

### Customizing or disabling hotkeys

Edit `hotkey_restore` or `hotkey_save` under `"options"` in `~/.config/space-reconciler/layout.json`, then reload the LaunchAgent (`./bin/spaces-sync stop && ./bin/spaces-sync start`):

- **Modifiers:** `ctrl` (`control`), `opt` (`option`, `alt`), `cmd` (`command`), `shift`
- **Primary keys:** Single letter `a`–`z`, combined with `+` (for example, `"ctrl+shift+cmd+r"`)
- **Disable a shortcut:** Set its value to `""` (empty string)

Global hotkeys use a passive listen-only macOS `CGEventTap`, so the watcher never blocks or intercepts normal keyboard input.

## CLI reference

| Command | Description |
|---|---|
| `./bin/spaces-sync status [--json]` | Show live displays, Spaces, user window counts, and drift against `layout.json`. |
| `./bin/spaces-sync save` | Explicitly snapshot the current 2-display desktop layout to `layout.json`. |
| `./bin/spaces-sync undo` | Revert `layout.json` to the previous snapshot from rolling `history/`. |
| `./bin/spaces-sync restore [--dry-run] [--no-delete-empty]` | Reconcile Spaces to `layout.json` (no-op in `<50 ms` if already aligned). |
| `./bin/spaces-sync install [--project-dir PATH] [--no-load]` | Render and load `~/Library/LaunchAgents/com.macos-space-reconciler.agent.plist`. |
| `./bin/spaces-sync start` / `stop` / `uninstall` | Load, stop, or remove the background LaunchAgent. |
| `./bin/spaces-sync disable` / `enable` | Toggle the `DISABLED` kill-switch sentinel without unloading `launchd`. |
| `./bin/spaces-sync doctor` | Check Python bundle detection, Accessibility trust, Mission Control prefs, and daemon state. |

## Configuration

Settings live in `~/.config/space-reconciler/layout.json` under `"options"`:

| Option | Default | Effect |
|---|---|---|
| `auto_persist_layout` | `true` | Automatically save intentional Space edits during steady 2-display sessions. |
| `auto_persist_debounce_seconds` | `5.0` | Seconds a steady-state edit must remain unchanged before saving. |
| `post_event_cooldown_seconds` | `15.0` | Cooldown after display plug-in, wake, or screen unlock before auto-persist arms. |
| `delete_extra_empty_external_spaces` | `true` | Close untracked external Spaces verified to hold `0` user windows. |
| `reconcile_debounce_seconds` | `3.0` | Wait window after USB-C display attach/reconfiguration bursts before reconciling. |
| `min_idle_seconds` | `1.0` | Minimum HID idle time before opening Mission Control automatically. |
| `hotkey_restore` | `"ctrl+opt+cmd+r"` | Passive global hotkey to trigger an immediate restore. |
| `hotkey_save` | `"ctrl+opt+cmd+s"` | Passive global hotkey to snapshot the current layout immediately. |
| `notify_on_restore` | `true` | Show a macOS notification after spaces are restored. |

## Emergency rip cord

Four independent layers let you stop automation or remove the tool immediately:

1. **Mid-action abort:** Press `Esc` or move your mouse (`>45 px`) while Mission Control is open. The actuator releases the mouse button, exits Mission Control, aborts remaining moves, and pauses auto-persist until restored or saved.
2. **Instant pause (reversible, no `launchctl` needed):**
   ```zsh
   ./bin/spaces-sync disable
   # Or without the CLI:
   mkdir -p ~/.config/space-reconciler && touch ~/.config/space-reconciler/DISABLED
   # Resume later:
   ./bin/spaces-sync enable
   ```
3. **Stop or uninstall the background LaunchAgent:**
   ```zsh
   ./bin/spaces-sync stop
   # Permanent removal:
   ./bin/spaces-sync uninstall
   # Raw fallback:
   launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.macos-space-reconciler.agent.plist 2>/dev/null
   pkill -u "$(id -u)" -f 'spaces-sync[[:space:]]+watch$'
   ```
4. **OS-level GUI kill switch (no terminal required):** Toggle **OFF** `Python` in *System Settings > Privacy & Security > Accessibility* to revoke all Accessibility and synthetic input permissions immediately.

## Optional menu-bar trigger (Shortcuts.app)

1. Open **Shortcuts.app** and create a shortcut named **Sync Spaces** with a **Run Shell Script** action pointing to `/path/to/macos-space-reconciler/bin/spaces-sync restore`.
2. Enable **Pin in Menu Bar** in shortcut details to trigger a restore from the menu bar alongside `Ctrl+Opt+Cmd+R`.

## Known limitations

- **Two-display scope (`1` built-in + `1` external only):** v1 only reconciles a built-in MacBook display paired with a single external monitor. Setups with `1` active display (undocked or clamshell with 1 external), `>=3` active displays (laptop + 2+ externals), or clamshell mode with `2+` external displays (`0` built-in) are not supported and safely no-op without touching Mission Control or modifying `layout.json`.
- **Fail-closed safety and LaunchAgent isolation:** The LaunchAgent runs Python in isolated mode (`-I`, `PYTHONNOUSERSITE=1`, restricted `PATH=/usr/bin:/bin`, `Umask=077`) with private `0700`/`0600` config and log directories. Automation fails closed if Accessibility trust is absent, the screen/display is locked or asleep, Dock AX geometry does not match live Spaces, or window enumeration fails.
- **Visual Mission Control flash:** Because macOS provides no public API to move native Spaces with SIP enabled, out-of-order restores briefly open Mission Control (~2–4 s) to drag Space thumbnails. When Spaces already match `layout.json`, reconciliation finishes in `<50 ms` without opening Mission Control.
- **Private read-only API caveat:** Space UUID discovery uses read-only calls into macOS's `SkyLight` framework (`SLSCopyManagedDisplaySpaces` and `SLSCopySpacesForWindows`). Future major macOS releases can change private frameworks or Mission Control Accessibility structures.

## Architecture and tests

See [docs/architecture.md](docs/architecture.md) for the internal state machine, LIS reordering planner, seam-aware drag routing, and Accessibility tree details.

Run the automated test suite:

```zsh
python3 -m unittest discover -s tests -v
```

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
