"""Configuration persistence, rolling undo history, and emergency rip cord flag."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .state import SystemSnapshot

_SAVE_SEQ = 0


def get_config_dir() -> Path:
    """Return the active configuration directory."""
    raw = os.environ.get("SPACE_RECONCILER_CONFIG_DIR", "~/.config/space-reconciler")
    return Path(raw).expanduser()


def get_cache_dir() -> Path:
    """Return the active cache/lock directory."""
    raw = os.environ.get("SPACE_RECONCILER_CACHE_DIR", "~/.cache/space-reconciler")
    return Path(raw).expanduser()


def config_file_path() -> Path:
    """Return path to layout.json."""
    return get_config_dir() / "layout.json"


def history_dir_path() -> Path:
    """Return path to the rolling layout history directory."""
    return get_config_dir() / "history"


def disabled_flag_path() -> Path:
    """Return path to the emergency DISABLED sentinel file."""
    return get_config_dir() / "DISABLED"


def lock_file_path() -> Path:
    """Return path to the reconciler exclusive lockfile."""
    return get_cache_dir() / "reconcile.lock"


def is_disabled() -> bool:
    """Return True if the emergency DISABLED sentinel exists."""
    return disabled_flag_path().exists()


def set_disabled(disabled: bool) -> None:
    """Create or remove the emergency DISABLED sentinel."""
    flag = disabled_flag_path()
    if disabled:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(f"disabled_at={time.time():.3f}\n", encoding="utf-8")
    else:
        flag.unlink(missing_ok=True)


@dataclass(frozen=True)
class SpaceEntry:
    """Tracked Space entry inside layout.json."""

    uuid: str
    label: str = ""


@dataclass(frozen=True)
class ReconcilerOptions:
    """User-configurable reconciler and lifecycle thresholds."""

    auto_persist_layout: bool = True
    auto_persist_debounce_seconds: float = 5.0
    post_event_cooldown_seconds: float = 15.0
    delete_extra_empty_external_spaces: bool = True
    reconcile_debounce_seconds: float = 3.0
    min_idle_seconds: float = 1.0
    hotkey_restore: str = "ctrl+opt+cmd+r"
    hotkey_save: str = "ctrl+opt+cmd+s"
    notify_on_restore: bool = True


@dataclass(frozen=True)
class LayoutConfig:
    """Serialized role-based Space manifest and options."""

    version: int = 1
    updated_at: float = 0.0
    source: str = "manual"
    builtin: list[SpaceEntry] = field(default_factory=list)
    external: list[SpaceEntry] = field(default_factory=list)
    options: ReconcilerOptions = field(default_factory=ReconcilerOptions)


def _parse_entries(raw_items: Any, role_name: str) -> list[SpaceEntry]:
    if not isinstance(raw_items, list):
        raise ValueError(f"roles.{role_name} must be a list")
    entries: list[SpaceEntry] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError(f"roles.{role_name} entries must be objects")
        uuid = str(item.get("uuid") or "").strip().upper()
        if not uuid:
            raise ValueError(f"roles.{role_name} entry missing uuid")
        if uuid in seen:
            continue
        seen.add(uuid)
        entries.append(SpaceEntry(uuid=uuid, label=str(item.get("label") or "")))
    return entries


def _parse_options(raw_opts: Any) -> ReconcilerOptions:
    defaults = ReconcilerOptions()
    if raw_opts is None:
        return defaults
    if not isinstance(raw_opts, dict):
        raise ValueError("options must be an object")

    def num_nonneg(key: str, default: float) -> float:
        val = float(raw_opts.get(key, default))
        if val < 0.0:
            raise ValueError(f"options.{key} must be >= 0")
        return val

    return ReconcilerOptions(
        auto_persist_layout=bool(raw_opts.get("auto_persist_layout", defaults.auto_persist_layout)),
        auto_persist_debounce_seconds=num_nonneg(
            "auto_persist_debounce_seconds", defaults.auto_persist_debounce_seconds
        ),
        post_event_cooldown_seconds=num_nonneg(
            "post_event_cooldown_seconds", defaults.post_event_cooldown_seconds
        ),
        delete_extra_empty_external_spaces=bool(
            raw_opts.get(
                "delete_extra_empty_external_spaces",
                defaults.delete_extra_empty_external_spaces,
            )
        ),
        reconcile_debounce_seconds=num_nonneg(
            "reconcile_debounce_seconds", defaults.reconcile_debounce_seconds
        ),
        min_idle_seconds=num_nonneg("min_idle_seconds", defaults.min_idle_seconds),
        hotkey_restore=str(raw_opts.get("hotkey_restore", defaults.hotkey_restore)),
        hotkey_save=str(raw_opts.get("hotkey_save", defaults.hotkey_save)),
        notify_on_restore=bool(raw_opts.get("notify_on_restore", defaults.notify_on_restore)),
    )


def config_from_dict(data: dict[str, Any]) -> LayoutConfig:
    """Validate and construct a LayoutConfig from parsed JSON."""
    if not isinstance(data, dict):
        raise ValueError("layout.json root must be an object")
    version = int(data.get("version", 1))
    if version != 1:
        raise ValueError(f"Unsupported layout version: {version}")
    roles = data.get("roles")
    if not isinstance(roles, dict):
        raise ValueError("layout.json missing roles object")

    builtin = _parse_entries(roles.get("builtin", []), "builtin")
    external = _parse_entries(roles.get("external", []), "external")
    overlap = {e.uuid for e in builtin} & {e.uuid for e in external}
    if overlap:
        raise ValueError(f"Space UUID cannot appear in both builtin and external: {sorted(overlap)}")

    return LayoutConfig(
        version=version,
        updated_at=float(data.get("updated_at", 0.0)),
        source=str(data.get("source", "manual")),
        builtin=builtin,
        external=external,
        options=_parse_options(data.get("options")),
    )


def config_to_dict(cfg: LayoutConfig) -> dict[str, Any]:
    """Serialize LayoutConfig to a JSON-compatible dict."""
    return {
        "version": cfg.version,
        "updated_at": cfg.updated_at,
        "source": cfg.source,
        "roles": {
            "builtin": [{"uuid": e.uuid.upper(), "label": e.label} for e in cfg.builtin],
            "external": [{"uuid": e.uuid.upper(), "label": e.label} for e in cfg.external],
        },
        "options": asdict(cfg.options),
    }


def _atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _roles_signature(cfg: LayoutConfig) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return (
        tuple(e.uuid.upper() for e in cfg.builtin),
        tuple(e.uuid.upper() for e in cfg.external),
    )


def _prune_history(history_dir: Path, max_history: int) -> None:
    if max_history <= 0 or not history_dir.is_dir():
        return
    files = sorted(p for p in history_dir.iterdir() if p.is_file() and p.suffix == ".json")
    excess = len(files) - max_history
    for old_path in files[: max(0, excess)]:
        old_path.unlink(missing_ok=True)


def load_config(path: Path | None = None) -> LayoutConfig | None:
    """Load and validate layout.json, returning None if absent."""
    target = path or config_file_path()
    if not target.is_file():
        return None
    raw = json.loads(target.read_text(encoding="utf-8"))
    return config_from_dict(raw)


def save_config(
    cfg: LayoutConfig,
    *,
    path: Path | None = None,
    max_history: int = 5,
) -> Path:
    """Atomically save LayoutConfig, archiving previous snapshot if roles changed."""
    global _SAVE_SEQ
    target = path or config_file_path()
    history_dir = target.parent / "history"

    if target.is_file() and max_history > 0:
        should_archive = True
        try:
            prev_cfg = load_config(target)
            if prev_cfg is not None and _roles_signature(prev_cfg) == _roles_signature(cfg):
                should_archive = False
        except Exception:
            should_archive = True

        if should_archive:
            history_dir.mkdir(parents=True, exist_ok=True)
            _SAVE_SEQ += 1
            stamp = f"{int(time.time() * 1_000_000):016d}-{_SAVE_SEQ:04d}"
            hist_file = history_dir / f"layout-{stamp}.json"
            _atomic_write_text(hist_file, target.read_text(encoding="utf-8"))
            _prune_history(history_dir, max_history)

    payload = json.dumps(config_to_dict(cfg), indent=2) + "\n"
    _atomic_write_text(target, payload)
    return target


def undo_config(path: Path | None = None) -> LayoutConfig | None:
    """Restore the newest layout snapshot from history/, returning None if empty."""
    target = path or config_file_path()
    history_dir = target.parent / "history"
    if not history_dir.is_dir():
        return None
    files = sorted(
        (p for p in history_dir.iterdir() if p.is_file() and p.suffix == ".json"),
        reverse=True,
    )
    for hist_file in files:
        raw_text = hist_file.read_text(encoding="utf-8")
        restored = config_from_dict(json.loads(raw_text))
        _atomic_write_text(target, json.dumps(config_to_dict(restored), indent=2) + "\n")
        hist_file.unlink(missing_ok=True)
        return restored
    return None


def snapshot_to_config(
    snap: SystemSnapshot,
    *,
    existing: LayoutConfig | None = None,
    source: str = "manual",
) -> LayoutConfig:
    """Build a LayoutConfig from a 2-display snapshot (Desktop Spaces only)."""
    builtin_displays = [d for d in snap.displays if d.role == "builtin"]
    external_displays = [d for d in snap.displays if d.role == "external"]
    if len(snap.displays) != 2 or len(builtin_displays) != 1 or len(external_displays) != 1:
        raise ValueError(
            f"Saving layout requires 1 builtin and 1 external display (found {len(snap.displays)})"
        )

    existing_labels: dict[str, str] = {}
    if existing is not None:
        for entry in existing.builtin + existing.external:
            if entry.label:
                existing_labels[entry.uuid.upper()] = entry.label

    def build_entries(spaces: list[Any], prefix: str) -> list[SpaceEntry]:
        out: list[SpaceEntry] = []
        desktop_idx = 0
        for sp in spaces:
            if sp.space_type != 0:
                continue
            desktop_idx += 1
            suuid = sp.uuid.upper()
            label = existing_labels.get(suuid, f"{prefix}-{desktop_idx}")
            out.append(SpaceEntry(uuid=suuid, label=label))
        return out

    return LayoutConfig(
        version=1,
        updated_at=snap.timestamp or time.time(),
        source=source,
        builtin=build_entries(builtin_displays[0].spaces, "Builtin"),
        external=build_entries(external_displays[0].spaces, "Ext"),
        options=existing.options if existing is not None else ReconcilerOptions(),
    )
