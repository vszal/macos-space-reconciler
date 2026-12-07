"""User-facing CLI for space-reconciler (spaces-sync)."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from space_reconciler.config import (
    LayoutConfig,
    atomic_write_text,
    config_file_path,
    disabled_flag_path,
    is_disabled,
    load_config,
    save_config,
    set_disabled,
    snapshot_to_config,
    undo_config,
    watcher_pid_file_path,
)
from space_reconciler.macos_api import (
    MacOSFrameworkUnavailableError,
    is_accessibility_trusted,
    is_screen_locked,
    seconds_since_user_input,
)
from space_reconciler.mission_control import pgrep_pids
from space_reconciler.planner import (
    DeleteEmptySpace,
    MoveSpaceToDisplay,
    ReorderSpaceOnDisplay,
    build_plan,
)
from space_reconciler.probe import _cmd_probe_mc, _cmd_probe_tcc
from space_reconciler.reconciler import reconcile
from space_reconciler.state import capture_snapshot
from space_reconciler.watcher import SpaceWatcher

LAUNCH_AGENT_LABEL = "com.macos-space-reconciler.agent"
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _version_sort_key(path: Path) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in path.parent.parent.name.split("."):
        if piece.isdigit():
            parts.append(int(piece))
    return tuple(parts)


def _has_executable_python(app: Path) -> bool:
    bin_path = app / "Contents" / "MacOS" / "Python"
    return app.suffix == ".app" and app.is_dir() and bin_path.is_file() and os.access(bin_path, os.X_OK)


def detect_python_app() -> Path | None:
    """Locate a Python.app bundle suitable for macOS TCC Accessibility grants."""
    override = os.environ.get("SPACE_RECONCILER_PYTHON_APP")
    if override:
        p = Path(override).expanduser()
        if _has_executable_python(p):
            return p

    exe = Path(sys.executable).resolve()
    for parent in exe.parents:
        if _has_executable_python(parent):
            return parent

    base_app = Path(sys.base_prefix).resolve() / "Resources" / "Python.app"
    if _has_executable_python(base_app):
        return base_app

    framework_roots = (
        (1, Path("/Library/Frameworks/Python.framework/Versions")),
        (0, Path("/opt/homebrew/Frameworks/Python.framework/Versions")),
        (0, Path("/usr/local/Frameworks/Python.framework/Versions")),
    )
    candidates: list[tuple[tuple[int, int, tuple[int, ...]], Path]] = []
    for system_rank, root in framework_roots:
        if not root.is_dir():
            continue
        for app in root.glob("*/Resources/Python.app"):
            if not _has_executable_python(app):
                continue
            try:
                root_owned = 1 if app.stat().st_uid == 0 else 0
            except OSError:
                root_owned = 0
            candidates.append(((system_rank, root_owned, _version_sort_key(app)), app))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    return None


def detect_python_executable() -> str:
    """Return the Python binary inside Python.app when available, else sys.executable."""
    app = detect_python_app()
    if app is not None:
        candidate = app / "Contents" / "MacOS" / "Python"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return os.path.realpath(sys.executable)


def launch_agent_plist_path() -> Path:
    """Return path to the user LaunchAgent plist."""
    base = Path(os.environ.get("SPACE_RECONCILER_LAUNCH_AGENTS_DIR", "~/Library/LaunchAgents")).expanduser()
    return base / f"{LAUNCH_AGENT_LABEL}.plist"


def _validate_plist_path_value(value: str, name: str) -> str:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"Control character in {name}: {value!r}")
    return value


def render_launchd_plist(
    project_dir: Path,
    home_dir: Path | None = None,
    python_bin: str | None = None,
) -> str:
    """Render launchd/com.macos-space-reconciler.agent.plist.template safely via plistlib."""
    tmpl_path = project_dir / "launchd" / f"{LAUNCH_AGENT_LABEL}.plist.template"
    template_data = plistlib.loads(tmpl_path.read_bytes())

    resolved_home = _validate_plist_path_value(
        str((home_dir or Path.home()).expanduser().resolve()), "home_dir"
    )
    resolved_install = _validate_plist_path_value(
        str(project_dir.expanduser().resolve()), "project_dir"
    )
    resolved_python = _validate_plist_path_value(
        python_bin or detect_python_executable(), "python_bin"
    )

    mapping = {
        "__PYTHON_BIN__": resolved_python,
        "__INSTALL_DIR__": resolved_install,
        "__HOME__": resolved_home,
    }
    pattern = re.compile("|".join(re.escape(k) for k in mapping))

    def _subst(val: Any) -> Any:
        if isinstance(val, str):
            return pattern.sub(lambda m: mapping[m.group(0)], val)
        if isinstance(val, list):
            return [_subst(item) for item in val]
        if isinstance(val, dict):
            return {k: _subst(v) for k, v in val.items()}
        return val

    rendered = _subst(template_data)
    return plistlib.dumps(rendered, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def _validate_install_dir(project_dir: Path) -> None:
    """Verify install tree ownership and non-group/world-writable permissions without symlinks."""
    uid = os.getuid()
    allowed_uids = {uid, 0}

    def check_entry(path: Path, *, expect_dir: bool) -> None:
        try:
            st = path.lstat()
        except FileNotFoundError as exc:
            raise ValueError(f"Missing required install path: {path}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing symlink in install directory: {path}")
        if expect_dir and not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Expected directory at {path}")
        if not expect_dir and not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file at {path}")
        if st.st_uid not in allowed_uids:
            raise ValueError(
                f"Unsafe ownership on {path} (uid={st.st_uid}, expected one of {sorted(allowed_uids)})"
            )
        mode = stat.S_IMODE(st.st_mode)
        if (mode & 0o022) != 0:
            raise ValueError(
                f"Unsafe group/world-writable permissions ({oct(mode)}) on {path}; run chmod go-w"
            )

    bin_dir = project_dir / "bin"
    bin_path = bin_dir / "spaces-sync"
    launchd_dir = project_dir / "launchd"
    plist_tmpl = launchd_dir / f"{LAUNCH_AGENT_LABEL}.plist.template"
    src_dir = project_dir / "src"
    pkg_dir = src_dir / "space_reconciler"

    check_entry(project_dir, expect_dir=True)
    check_entry(bin_dir, expect_dir=True)
    check_entry(bin_path, expect_dir=False)
    check_entry(launchd_dir, expect_dir=True)
    check_entry(plist_tmpl, expect_dir=False)
    check_entry(src_dir, expect_dir=True)
    check_entry(pkg_dir, expect_dir=True)

    py_entries = [entry for entry in pkg_dir.iterdir() if entry.suffix == ".py"]
    if not py_entries:
        raise ValueError(f"No Python module files found in {pkg_dir}")
    for py_path in py_entries:
        check_entry(py_path, expect_dir=False)


def _format_step(step: Any) -> str:
    if isinstance(step, MoveSpaceToDisplay):
        return f"move {step.space_uuid} ({step.src_role} -> {step.dst_role})"
    if isinstance(step, ReorderSpaceOnDisplay):
        return f"reorder {step.space_uuid} on {step.role} ({step.src_index} -> {step.target_index})"
    if isinstance(step, DeleteEmptySpace):
        return f"delete_empty {step.space_uuid} on {step.role}"
    return str(step)


def _read_default(domain: str, key: str) -> str:
    try:
        proc = subprocess.run(
            ["/usr/bin/defaults", "read", domain, key],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unreadable ({exc})"
    if proc.returncode == 0:
        return proc.stdout.strip()
    err = (proc.stderr or proc.stdout).strip()
    return f"unreadable ({err})"


def _safe_load_config_or_error() -> tuple[LayoutConfig | None, bool]:
    try:
        return (load_config(), True)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR: failed reading {config_file_path()}: {exc}", file=sys.stderr)
        return (None, False)


def _cmd_status(args: argparse.Namespace) -> int:
    cfg, cfg_ok = _safe_load_config_or_error()
    if not cfg_ok:
        return 1
    try:
        snap = capture_snapshot()
        trusted = is_accessibility_trusted(prompt=False)
        disabled = is_disabled()
        locked = is_screen_locked()
        idle = seconds_since_user_input()
    except MacOSFrameworkUnavailableError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    plan = build_plan(snap, cfg) if cfg is not None else None

    if args.json:
        payload = {
            "ax_trusted": trusted,
            "disabled": disabled,
            "screen_locked": locked,
            "seconds_since_user_input": round(idle, 3),
            "config_path": str(config_file_path()),
            "config_present": cfg is not None,
            "snapshot": asdict(snap),
            "plan": (
                {
                    "already_aligned": plan.already_aligned,
                    "reason": plan.reason,
                    "steps": [asdict(s) for s in plan.steps],
                    "warnings": plan.warnings,
                }
                if plan is not None
                else None
            ),
        }
        print(json.dumps(payload, indent=2))
        return 0

    print(
        f"AXIsProcessTrusted={trusted} | disabled={disabled} | screen_locked={locked} | "
        f"idle={idle:.3f}s"
    )
    print(f"Config: {config_file_path()} ({'present' if cfg is not None else 'missing'})")
    print(f"Displays ({len(snap.displays)}):")
    for disp in snap.displays:
        b = disp.bounds
        print(
            f"  - role={disp.role} id={disp.display_id} main={disp.is_main} "
            f"uuid={disp.uuid} bounds=({b.x:.0f}, {b.y:.0f}, {b.width:.0f}x{b.height:.0f}) "
            f"current_space={disp.current_space_id}"
        )
        for idx, sp in enumerate(disp.spaces):
            marker = "*" if sp.is_current else " "
            print(
                f"      [{idx}] {marker} space_id={sp.space_id:<4d} uuid={sp.uuid} "
                f"type={sp.space_type} user_windows={sp.user_window_count}"
            )
    if plan is not None:
        print(f"Drift: aligned={plan.already_aligned} reason={plan.reason} steps={len(plan.steps)}")
        for idx, step in enumerate(plan.steps, start=1):
            print(f"  {idx}. {_format_step(step)}")
        for warn in plan.warnings:
            print(f"  WARN: {warn}")
    return 0


def _cmd_save(_args: argparse.Namespace) -> int:
    existing, cfg_ok = _safe_load_config_or_error()
    if not cfg_ok:
        return 1
    try:
        snap = capture_snapshot()
    except MacOSFrameworkUnavailableError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    cfg = snapshot_to_config(snap, existing=existing, source="manual")
    dest = save_config(cfg)
    print(
        f"Saved {len(cfg.builtin)} builtin and {len(cfg.external)} external Spaces to {dest}"
    )
    return 0


def _cmd_undo(_args: argparse.Namespace) -> int:
    restored = undo_config()
    if restored is None:
        print("No prior snapshots available in history/.")
        return 1
    print(
        f"Restored layout from history: {len(restored.builtin)} builtin, "
        f"{len(restored.external)} external Spaces ({config_file_path()})"
    )
    return 0


def _dispatch_restore_via_python_app(args: argparse.Namespace) -> int:
    python_app = detect_python_app()
    if python_app is None:
        print(
            "ERROR: Accessibility permission is required and no Python.app bundle was detected. "
            "Grant Accessibility permission to your terminal app or install Python from python.org, "
            "or set SPACE_RECONCILER_PYTHON_APP.",
            file=sys.stderr,
        )
        return 2
    with tempfile.NamedTemporaryFile(prefix="spaces-sync-restore-", suffix=".json", delete=False) as tf:
        tmp_out = Path(tf.name)
    try:
        cli_path = str(Path(__file__).resolve())
        cmd = [
            "/usr/bin/open",
            "-g",
            "-W",
            "-n",
            "-a",
            str(python_app),
            "--args",
            "-I",
            cli_path,
            "restore",
            "--direct",
            "--out",
            str(tmp_out),
        ]
        if args.no_delete_empty:
            cmd.append("--no-delete-empty")
        try:
            proc = subprocess.run(cmd, timeout=60.0, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"ERROR: failed launching Python.app restore: {exc}", file=sys.stderr)
            return 1
        if tmp_out.is_file() and tmp_out.stat().st_size > 0:
            try:
                raw_text = tmp_out.read_text(encoding="utf-8")
                data = json.loads(raw_text)
            except (OSError, json.JSONDecodeError) as exc:
                print(f"ERROR: failed reading restore output: {exc}", file=sys.stderr)
                return 1
            if not isinstance(data, dict):
                print("ERROR: invalid JSON object in restore output", file=sys.stderr)
                return 1
            if args.out:
                atomic_write_text(Path(args.out), raw_text)
            print(
                f"restore status={data.get('status')} aligned={data.get('aligned')} "
                f"steps={data.get('steps_executed')} elapsed={data.get('elapsed_ms', 0):.1f}ms "
                f"message={data.get('message')}"
            )
            return 0 if data.get("aligned") or data.get("status") in ("noop", "restored") else 1
        return proc.returncode or 1
    finally:
        tmp_out.unlink(missing_ok=True)


def _cmd_restore(args: argparse.Namespace) -> int:
    cfg, cfg_ok = _safe_load_config_or_error()
    if not cfg_ok:
        return 1
    if cfg is None:
        print(
            f"ERROR: {config_file_path()} not found. Run 'spaces-sync save' first.",
            file=sys.stderr,
        )
        return 1

    try:
        trusted = True if (args.dry_run or args.direct) else is_accessibility_trusted(prompt=False)
    except MacOSFrameworkUnavailableError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if not args.dry_run and not args.direct and not trusted:
        return _dispatch_restore_via_python_app(args)

    allow_del = False if args.no_delete_empty else None
    result = reconcile(cfg, dry_run=args.dry_run, allow_delete_empty=allow_del)
    if args.out:
        atomic_write_text(Path(args.out), json.dumps(asdict(result), indent=2) + "\n")

    print(
        f"restore status={result.status} aligned={result.aligned} "
        f"steps={result.steps_executed} elapsed={result.elapsed_ms:.1f}ms "
        f"message={result.message}"
    )
    if args.dry_run:
        return 0
    return 0 if result.aligned or result.status == "noop" else 1


def _cmd_disable(_args: argparse.Namespace) -> int:
    set_disabled(True)
    print(f"DISABLED flag created at {disabled_flag_path()}")
    return 0


def _cmd_enable(_args: argparse.Namespace) -> int:
    set_disabled(False)
    print(f"DISABLED flag removed ({disabled_flag_path()})")
    return 0


def _is_verified_watcher_command(cmd_line: str) -> bool:
    try:
        tokens = shlex.split(cmd_line)
    except ValueError:
        tokens = cmd_line.split()
    if not tokens or "watch" not in tokens:
        return False
    if any(tok in ("unittest", "pytest") or tok.endswith("/pytest") for tok in tokens):
        return False
    watch_idx = tokens.index("watch")
    prior = tokens[:watch_idx]
    for idx, tok in enumerate(prior):
        if tok in ("spaces-sync", "space_reconciler/cli.py") or tok.endswith("/spaces-sync") or tok.endswith(
            "/space_reconciler/cli.py"
        ):
            return True
        if tok == "-m" and idx + 1 < len(prior) and prior[idx + 1] == "space_reconciler.cli":
            return True
    return False


def _is_watcher_pid(pid: int) -> bool:
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "uid=,command="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    line = proc.stdout.strip()
    if not line:
        return False
    parts = line.split(None, 1)
    if len(parts) != 2 or not parts[0].isdigit() or int(parts[0]) != os.getuid():
        return False
    return _is_verified_watcher_command(parts[1])


def _terminate_watchers() -> list[int]:
    killed: list[int] = []
    seen_pids: set[int] = set()
    self_pid = os.getpid()

    pid_file = watcher_pid_file_path()
    if pid_file.is_file():
        try:
            raw_pid = pid_file.read_text(encoding="utf-8").strip()
            if raw_pid.isdigit():
                pid = int(raw_pid)
                seen_pids.add(pid)
                if pid != self_pid and _is_watcher_pid(pid):
                    os.kill(pid, signal.SIGTERM)
                    killed.append(pid)
        except OSError:
            pass

    try:
        proc = subprocess.run(
            [
                "/usr/bin/pgrep",
                "-u",
                str(os.getuid()),
                "-f",
                r"(spaces-sync|space_reconciler[/.]cli(\.py)?).*watch",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return killed

    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line.isdigit():
                continue
            pid = int(line)
            if pid == self_pid or pid in seen_pids:
                continue
            seen_pids.add(pid)
            if not _is_watcher_pid(pid):
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append(pid)
            except OSError:
                pass
    return killed


def _cmd_watch(_args: argparse.Namespace) -> int:
    return SpaceWatcher().run_forever()


def _run_launchctl(args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["/bin/launchctl", *args],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        return (proc.returncode, proc.stdout, proc.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        return (1, "", str(exc))


def _cmd_install(args: argparse.Namespace) -> int:
    project_dir = Path(args.project_dir).expanduser().resolve() if args.project_dir else PROJECT_ROOT
    try:
        _validate_install_dir(project_dir)
        plist_content = render_launchd_plist(project_dir)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    dest = launch_agent_plist_path()
    uid = os.getuid()
    if not args.no_load:
        service = f"gui/{uid}/{LAUNCH_AGENT_LABEL}"
        _run_launchctl(["bootout", service])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            rc_print, _, _ = _run_launchctl(["print", service])
            if rc_print != 0:
                break
            time.sleep(0.1)

    atomic_write_text(dest, plist_content)
    print(f"Wrote LaunchAgent plist to {dest}")
    if args.no_load:
        return 0

    rc, stdout, stderr = _run_launchctl(["bootstrap", f"gui/{uid}", str(dest)])
    if rc != 0:
        err = (stderr or stdout).strip()
        print(f"ERROR: launchctl bootstrap failed: {err}", file=sys.stderr)
        return rc
    print(f"Loaded LaunchAgent {LAUNCH_AGENT_LABEL} in gui/{uid}")
    return 0


def _cmd_start(_args: argparse.Namespace) -> int:
    dest = launch_agent_plist_path()
    if not dest.is_file():
        print(f"ERROR: {dest} missing. Run 'spaces-sync install' first.", file=sys.stderr)
        return 1
    uid = os.getuid()
    rc, stdout, stderr = _run_launchctl(["bootstrap", f"gui/{uid}", str(dest)])
    if rc != 0:
        err = (stderr or stdout).strip()
        print(f"ERROR: launchctl bootstrap failed: {err}", file=sys.stderr)
        return rc
    print(f"Started LaunchAgent {LAUNCH_AGENT_LABEL}")
    return 0


def _cmd_stop(_args: argparse.Namespace) -> int:
    uid = os.getuid()
    _run_launchctl(["bootout", f"gui/{uid}/{LAUNCH_AGENT_LABEL}"])
    killed = _terminate_watchers()
    print(f"Stopped LaunchAgent {LAUNCH_AGENT_LABEL}; terminated watcher PIDs={killed}")
    return 0


def _cmd_uninstall(args: argparse.Namespace) -> int:
    _cmd_stop(args)
    plist_path = launch_agent_plist_path()
    removed = False
    if plist_path.exists():
        plist_path.unlink()
        removed = True
    print(f"Uninstalled LaunchAgent plist ({plist_path}, removed={removed})")
    return 0


def _launchd_status() -> str:
    uid = os.getuid()
    rc, stdout, stderr = _run_launchctl(["print", f"gui/{uid}/{LAUNCH_AGENT_LABEL}"])
    if rc == 0:
        for line in stdout.splitlines():
            if "state =" in line or "pid =" in line:
                return f"loaded ({line.strip()})"
        return "loaded"
    err = (stderr or stdout).strip().splitlines()
    return f"not loaded ({err[0] if err else f'exit {rc}'})"


def _cmd_doctor(_args: argparse.Namespace) -> int:
    cfg, cfg_ok = _safe_load_config_or_error()
    if not cfg_ok:
        return 1
    try:
        snap = capture_snapshot()
        trusted = is_accessibility_trusted(prompt=False)
    except MacOSFrameworkUnavailableError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    dock_pids = pgrep_pids("Dock")
    mru = _read_default("com.apple.dock", "mru-spaces")
    spans = _read_default("com.apple.spaces", "spans-displays")
    disabled = is_disabled()
    plist_path = launch_agent_plist_path()

    try:
        _validate_install_dir(PROJECT_ROOT)
        install_status = "OK"
    except ValueError as exc:
        install_status = f"WARNING ({exc})"

    python_app = detect_python_app()
    print(f"Python executable: {sys.executable} ({sys.version.split()[0]})")
    print(f"Detected Python.app bundle: {python_app if python_app is not None else 'none'}")
    print(f"Install directory check ({PROJECT_ROOT}): {install_status}")
    print(f"AXIsProcessTrusted (this shell): {trusted} (note: Python.app gets TCC trust when launched with ppid=1)")
    print(f"Emergency DISABLED flag ({disabled_flag_path()}): {disabled}")
    print(f"LaunchAgent plist ({plist_path}): {'present' if plist_path.exists() else 'missing'}")
    print(f"LaunchAgent status: {_launchd_status()}")
    print(f"Dock running PIDs: {dock_pids}")
    print(f"com.apple.dock mru-spaces: {mru}")
    print(f"com.apple.spaces spans-displays: {spans}")
    print(f"Live displays: {len(snap.displays)} ({', '.join(f'{d.role}:{len(d.spaces)}spaces' for d in snap.displays)})")
    print(f"Layout config ({config_file_path()}): {'present' if cfg is not None else 'missing'}")
    if cfg is not None:
        plan = build_plan(snap, cfg)
        print(f"Plan check: aligned={plan.already_aligned} reason={plan.reason} steps={len(plan.steps)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for spaces-sync."""
    parser = argparse.ArgumentParser(prog="spaces-sync")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show live displays, Spaces, and drift vs layout.json.")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    p_save = sub.add_parser("save", help="Save current 2-display Space layout to layout.json.")
    p_save.set_defaults(func=_cmd_save)

    p_undo = sub.add_parser("undo", help="Restore previous layout.json snapshot from history/.")
    p_undo.set_defaults(func=_cmd_undo)

    p_restore = sub.add_parser("restore", help="Reconcile Spaces to layout.json.")
    p_restore.add_argument("--dry-run", action="store_true")
    p_restore.add_argument("--no-delete-empty", action="store_true")
    p_restore.add_argument("--direct", action="store_true")
    p_restore.add_argument("--out", default=None)
    p_restore.set_defaults(func=_cmd_restore)

    p_watch = sub.add_parser("watch", help="Run the event-driven background Space watcher daemon.")
    p_watch.set_defaults(func=_cmd_watch)

    p_install = sub.add_parser("install", help="Install and load the Aqua LaunchAgent plist.")
    p_install.add_argument("--project-dir", default=None, help="Install directory containing bin/spaces-sync.")
    p_install.add_argument("--no-load", action="store_true", help="Write plist without calling launchctl bootstrap.")
    p_install.set_defaults(func=_cmd_install)

    p_start = sub.add_parser("start", help="Load the installed Aqua LaunchAgent via launchctl bootstrap.")
    p_start.set_defaults(func=_cmd_start)

    p_disable = sub.add_parser("disable", help="Activate emergency DISABLED sentinel.")
    p_disable.set_defaults(func=_cmd_disable)

    p_enable = sub.add_parser("enable", help="Remove emergency DISABLED sentinel.")
    p_enable.set_defaults(func=_cmd_enable)

    p_stop = sub.add_parser("stop", help="Unload LaunchAgent and stop watcher processes.")
    p_stop.set_defaults(func=_cmd_stop)

    p_uninstall = sub.add_parser("uninstall", help="Stop watcher and delete LaunchAgent plist.")
    p_uninstall.set_defaults(func=_cmd_uninstall)

    p_doctor = sub.add_parser("doctor", help="Validate TCC, Dock prefs, LaunchAgent, displays, and config.")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_tcc = sub.add_parser("probe-tcc", help="Inspect Accessibility trust and Python.app bundle info.")
    p_tcc.add_argument("--prompt", action="store_true")
    p_tcc.add_argument("--out", default=None)
    p_tcc.set_defaults(func=_cmd_probe_tcc)

    p_mc = sub.add_parser("probe-mc", help="Dump Mission Control AX trees.")
    p_mc.add_argument("--delay", type=float, default=1.0)
    p_mc.add_argument("--depth", type=int, default=8)
    p_mc.add_argument("--hover", action="store_true")
    p_mc.add_argument("--include-titles", action="store_true", help="Include unredacted AXTitle/AXDescription strings.")
    p_mc.add_argument("--out", default=None)
    p_mc.set_defaults(func=_cmd_probe_mc)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
