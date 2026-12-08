"""Pure functional Space reconciliation planner using LIS minimal reordering."""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import LayoutConfig
from .state import SpaceState, SystemSnapshot


@dataclass(frozen=True)
class MoveSpaceToDisplay:
    """Atomic cross-display Space transfer."""

    space_uuid: str
    src_role: str
    dst_role: str


@dataclass(frozen=True)
class ReorderSpaceOnDisplay:
    """Atomic intra-display Space drag from src_index to target_index."""

    space_uuid: str
    role: str
    src_index: int
    target_index: int


@dataclass(frozen=True)
class DeleteEmptySpace:
    """Close an untracked, verified-empty external Desktop Space."""

    space_uuid: str
    role: str


PlanStep = MoveSpaceToDisplay | ReorderSpaceOnDisplay | DeleteEmptySpace


@dataclass(frozen=True)
class ReconcilePlan:
    """Deterministic reconciliation plan for a SystemSnapshot."""

    steps: list[PlanStep] = field(default_factory=list)
    already_aligned: bool = False
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


def _desktop_count(spaces: list[SpaceState]) -> int:
    """Count standard Desktop Spaces (excluding fullscreen Spaces)."""
    return sum(1 for sp in spaces if sp.space_type == 0)


def _longest_increasing_subsequence_values(
    seq: list[int],
    prefer_keep: set[int] | None = None,
) -> set[int]:
    """Return values forming an LIS of seq, breaking length ties to keep prefer_keep values."""
    if not seq:
        return set()
    preferred = prefer_keep or set()
    n = len(seq)
    # dp[i] = (lis_length_ending_at_i, preferred_count_ending_at_i)
    dp: list[tuple[int, int]] = [(1, 1 if seq[i] in preferred else 0) for i in range(n)]
    prev = [-1] * n

    for i in range(n):
        in_pref = 1 if seq[i] in preferred else 0
        for j in range(i):
            if seq[j] < seq[i]:
                cand = (dp[j][0] + 1, dp[j][1] + in_pref)
                if cand > dp[i]:
                    dp[i] = cand
                    prev[i] = j

    best_idx = max(range(n), key=lambda idx: dp[idx])
    kept: set[int] = set()
    cur = best_idx
    while cur != -1:
        kept.add(seq[cur])
        cur = prev[cur]
    return kept


def _plan_cross_display_transfers(
    sim: dict[str, list[SpaceState]],
    target_uuids: dict[str, list[str]],
    warnings: list[str],
) -> list[PlanStep]:
    """Emit cross-display moves obeying macOS >= 1 Desktop Space per display invariant."""
    steps: list[PlanStep] = []
    pending: dict[str, list[str]] = {"builtin": [], "external": []}
    for dst_role in ("external", "builtin"):
        src_role = "builtin" if dst_role == "external" else "external"
        src_by_uuid = {sp.uuid.upper(): sp for sp in sim[src_role] if sp.space_type == 0 and sp.uuid.strip()}
        inactive_moves: list[str] = []
        active_moves: list[str] = []
        for uuid in target_uuids[dst_role]:
            sp = src_by_uuid.get(uuid)
            if sp is not None:
                if sp.is_current:
                    active_moves.append(uuid)
                else:
                    inactive_moves.append(uuid)
        # Transfer inactive Spaces before active Spaces on the same display when possible.
        pending[dst_role].extend(inactive_moves + active_moves)

    while pending["builtin"] or pending["external"]:
        moved = False
        # Prefer transferring into a 1-Desktop-Space display first so its outgoing Space can move safely.
        order = (
            ("builtin", "external")
            if _desktop_count(sim["builtin"]) == 1 and pending["builtin"]
            else ("external", "builtin")
        )
        for dst_role in order:
            src_role = "builtin" if dst_role == "external" else "external"
            if not pending[dst_role]:
                continue
            if _desktop_count(sim[src_role]) <= 1:
                continue

            uuid = pending[dst_role].pop(0)
            src_idx = next(
                (i for i, sp in enumerate(sim[src_role]) if sp.space_type == 0 and sp.uuid.upper() == uuid),
                None,
            )
            if src_idx is None:
                continue
            sp = sim[src_role].pop(src_idx)
            sim[dst_role].append(sp)
            steps.append(MoveSpaceToDisplay(space_uuid=sp.uuid.upper(), src_role=src_role, dst_role=dst_role))
            moved = True
            break

        if not moved:
            remaining = pending["external"] + pending["builtin"]
            warnings.append(
                "Cannot complete cross-display transfer without dropping a display below 1 Desktop Space: "
                + ", ".join(remaining)
            )
            break

    return steps


def _plan_empty_external_cleanup(
    sim: dict[str, list[SpaceState]],
    tracked_uuids: set[str],
) -> list[PlanStep]:
    """Delete untracked, verified-empty Desktop Spaces on external when >= 2 Desktop Spaces remain."""
    steps: list[PlanStep] = []
    kept: list[SpaceState] = []
    ext_spaces = sim["external"]
    remaining_desktop_count = _desktop_count(ext_spaces)

    for sp in ext_spaces:
        suuid = sp.uuid.strip().upper()
        is_untracked_empty_desktop = (
            sp.space_type == 0
            and bool(suuid)
            and suuid not in tracked_uuids
            and sp.user_window_count is not None
            and sp.user_window_count == 0
        )
        if is_untracked_empty_desktop and remaining_desktop_count > 1:
            steps.append(DeleteEmptySpace(space_uuid=suuid, role="external"))
            remaining_desktop_count -= 1
        else:
            kept.append(sp)

    sim["external"] = kept
    return steps


def _plan_intra_display_reorders(
    sim: dict[str, list[SpaceState]],
    target_uuids: dict[str, list[str]],
) -> list[PlanStep]:
    """Compute minimal LIS intra-display reorders leaving fullscreen Spaces undisturbed."""
    steps: list[PlanStep] = []

    for role in ("builtin", "external"):
        cur_list = sim[role]
        desktop_cur = [sp for sp in cur_list if sp.space_type == 0 and sp.uuid.strip()]
        if len(desktop_cur) <= 1:
            continue

        cur_by_uuid: dict[str, SpaceState] = {}
        for sp in desktop_cur:
            suuid = sp.uuid.strip().upper()
            if suuid in cur_by_uuid:
                raise ValueError(f"Duplicate Desktop Space UUID {suuid!r} on {role} display")
            cur_by_uuid[suuid] = sp

        desired_desktop: list[SpaceState] = []
        seen_uuids: set[str] = set()
        for uuid in target_uuids[role]:
            sp = cur_by_uuid.get(uuid)
            if sp is not None and uuid not in seen_uuids:
                desired_desktop.append(sp)
                seen_uuids.add(uuid)
        for sp in desktop_cur:
            suuid = sp.uuid.strip().upper()
            if suuid not in seen_uuids:
                desired_desktop.append(sp)
                seen_uuids.add(suuid)

        desired_rank = {sp.uuid.strip().upper(): idx for idx, sp in enumerate(desired_desktop)}
        current_ranks = [desired_rank[sp.uuid.strip().upper()] for sp in desktop_cur]
        active_ranks = {
            desired_rank[sp.uuid.strip().upper()] for sp in desktop_cur if sp.is_current
        }
        kept_ranks = _longest_increasing_subsequence_values(
            current_ranks, prefer_keep=active_ranks
        )
        settled_uuids = {
            sp.uuid.strip().upper()
            for sp in desktop_cur
            if desired_rank[sp.uuid.strip().upper()] in kept_ranks
        }
        to_move = [sp for sp in desired_desktop if sp.uuid.strip().upper() not in settled_uuids]

        for sp_move in to_move:
            move_uuid = sp_move.uuid.strip().upper()
            move_rank = desired_rank[move_uuid]
            src_index = next(i for i, x in enumerate(cur_list) if x.uuid.strip().upper() == move_uuid)

            without = [x for i, x in enumerate(cur_list) if i != src_index]
            prev_settled = next(
                (
                    desired_desktop[r].uuid.strip().upper()
                    for r in range(move_rank - 1, -1, -1)
                    if desired_desktop[r].uuid.strip().upper() in settled_uuids
                ),
                None,
            )
            next_settled = next(
                (
                    desired_desktop[r].uuid.strip().upper()
                    for r in range(move_rank + 1, len(desired_desktop))
                    if desired_desktop[r].uuid.strip().upper() in settled_uuids
                ),
                None,
            )

            if prev_settled is not None:
                ins = next(i for i, x in enumerate(without) if x.uuid.strip().upper() == prev_settled) + 1
            elif next_settled is not None:
                ins = next(i for i, x in enumerate(without) if x.uuid.strip().upper() == next_settled)
            else:
                ins = 0

            if ins != src_index:
                steps.append(
                    ReorderSpaceOnDisplay(
                        space_uuid=move_uuid,
                        role=role,
                        src_index=src_index,
                        target_index=ins,
                    )
                )
                cur_list = without[:ins] + [sp_move] + without[ins:]

            settled_uuids.add(move_uuid)

        sim[role] = cur_list
        final_desktop_uuids = [sp.uuid.strip().upper() for sp in cur_list if sp.space_type == 0 and sp.uuid.strip()]
        expected_desktop_uuids = [sp.uuid.strip().upper() for sp in desired_desktop]
        if final_desktop_uuids != expected_desktop_uuids:
            raise RuntimeError(
                f"Simulated reorder mismatch on {role}: {final_desktop_uuids} != {expected_desktop_uuids}"
            )

    return steps


def build_plan(
    snap: SystemSnapshot,
    cfg: LayoutConfig,
    *,
    allow_delete_empty: bool | None = None,
) -> ReconcilePlan:
    """Build a deterministic step plan to reconcile snap to cfg."""
    builtin_displays = [d for d in snap.displays if d.role == "builtin"]
    external_displays = [d for d in snap.displays if d.role == "external"]
    if len(snap.displays) != 2 or len(builtin_displays) != 1 or len(external_displays) != 1:
        return ReconcilePlan(steps=[], already_aligned=False, reason="requires_2_displays")

    live_desktop_uuids = {
        sp.uuid.strip().upper()
        for d in (builtin_displays[0], external_displays[0])
        for sp in d.spaces
        if sp.space_type == 0 and sp.uuid.strip()
    }
    builtin_targets: list[str] = []
    seen_builtin: set[str] = set()
    for e in cfg.builtin:
        buuid = e.uuid.strip().upper()
        if buuid and buuid in live_desktop_uuids and buuid not in seen_builtin:
            builtin_targets.append(buuid)
            seen_builtin.add(buuid)

    ext_live_cfg = {
        e.uuid.strip().upper()
        for e in cfg.external
        if e.uuid.strip().upper() in live_desktop_uuids
    }
    tracked_uuids = seen_builtin | ext_live_cfg
    if not tracked_uuids:
        return ReconcilePlan(steps=[], already_aligned=False, reason="no_tracked_spaces_found")

    untracked_ext_uuids = [
        sp.uuid.strip().upper()
        for sp in external_displays[0].spaces
        if sp.space_type == 0
        and sp.uuid.strip()
        and sp.uuid.strip().upper() not in tracked_uuids
    ]
    untracked_idx = 0
    external_targets: list[str] = []
    seen_external: set[str] = set()
    for e in cfg.external:
        euuid = e.uuid.strip().upper()
        if not euuid:
            continue
        if euuid in live_desktop_uuids:
            if euuid not in seen_external:
                external_targets.append(euuid)
                seen_external.add(euuid)
        elif untracked_idx < len(untracked_ext_uuids):
            sub_uuid = untracked_ext_uuids[untracked_idx]
            untracked_idx += 1
            if sub_uuid not in seen_external:
                external_targets.append(sub_uuid)
                seen_external.add(sub_uuid)
                tracked_uuids.add(sub_uuid)

    target_uuids = {
        "builtin": builtin_targets,
        "external": external_targets,
    }

    sim: dict[str, list[SpaceState]] = {
        "builtin": list(builtin_displays[0].spaces),
        "external": list(external_displays[0].spaces),
    }
    warnings: list[str] = []
    steps: list[PlanStep] = []

    steps.extend(_plan_cross_display_transfers(sim, target_uuids, warnings))

    delete_enabled = (
        cfg.options.delete_extra_empty_external_spaces
        if allow_delete_empty is None
        else bool(allow_delete_empty)
    )
    if delete_enabled:
        steps.extend(_plan_empty_external_cleanup(sim, tracked_uuids))

    steps.extend(_plan_intra_display_reorders(sim, target_uuids))

    if not steps and not warnings:
        return ReconcilePlan(steps=[], already_aligned=True, reason="already_aligned", warnings=[])
    if not steps and warnings:
        return ReconcilePlan(steps=[], already_aligned=False, reason="blocked_invariant", warnings=warnings)
    return ReconcilePlan(steps=steps, already_aligned=False, reason="reconcile_needed", warnings=warnings)
