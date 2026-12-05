"""Restore planning: subtree selection, destination baseline, conflict rules,
and the space/visibility comparison between strategies.

Selection is expressed as manifest-relative prefixes.  Restoring ``a/b`` means
"make ``a/b`` (and everything under it) match the snapshot"; ancestors needed
only to reach it are created if missing but their existing contents are left
alone.

Conflict policy (checked against a baseline captured when the restore starts):

* an existing directory is never replaced by a file, and a file/symlink is
  never replaced by a directory;
* a destination path that did not exist at baseline is created with
  no-clobber semantics, so a file that appeared after the restore began is
  never overwritten;
* a destination path that existed at baseline is only replaced if its identity
  (dev/ino/size/mtime/ctime/mode) is unchanged.  Restores replace *directory
  entries*, never mutate an inode that another path may still link to, so
  hardlinks from outside the selected subtree keep their data.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field

from .errors import RestoreError
from .model import Entry, Manifest

STRATEGY_INPLACE = "in-place"
STRATEGY_SWITCH = "switch"
STRATEGIES = (STRATEGY_INPLACE, STRATEGY_SWITCH)

ABSENT = {"exists": False}


def dest_state(path: str) -> dict:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        # NotADirectoryError means an ancestor is a non-directory; the
        # ancestor's own state is checked separately by the planner.
        return dict(ABSENT)
    except OSError as exc:
        raise RestoreError(f"cannot inspect destination {path!r}: {exc}") from exc
    return stat_state(st)


def stat_state(st: os.stat_result) -> dict:
    return {
        "exists": True,
        "dev": st.st_dev,
        "ino": st.st_ino,
        "mode": st.st_mode,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
        "nlink": st.st_nlink,
    }


def states_equal(current: dict, baseline: dict) -> bool:
    if baseline.get("exists") != current.get("exists"):
        return False
    if not current.get("exists"):
        return True
    for key in ("dev", "ino", "mode", "size", "mtime_ns", "ctime_ns"):
        if current.get(key) != baseline.get(key):
            return False
    return True


def normalize_selection(manifest: Manifest, selections: list[str]) -> list[str]:
    """Validate selections and drop those covered by a shorter one."""
    if not selections:
        selections = [""]
    cleaned: list[str] = []
    for raw in selections:
        rel = raw.strip()
        if rel in ("", ".", "/", "./"):
            cleaned.append("")
            continue
        rel = rel.strip("/")
        parts = rel.split("/")
        if any(p in ("", ".", "..") for p in parts[:1] if p in (".", "..")):
            raise RestoreError(f"selection escapes snapshot root: {raw!r}")
        if rel not in manifest.entries:
            raise RestoreError(f"selection not found in snapshot: {raw!r}")
        cleaned.append(rel)
    ordered = sorted(set(cleaned), key=os.fsencode)
    result: list[str] = []
    for sel in ordered:
        if result:
            prev = result[-1]
            if prev == "" or sel.startswith(prev + "/"):
                continue
        result.append(sel)
    return result


def is_selected(path: str, selections: list[str]) -> bool:
    for sel in selections:
        if sel == "" or path == sel or path.startswith(sel + "/"):
            return True
    return False


def ensure_manifest_dir_entry(manifest: Manifest) -> None:
    if "" not in manifest.entries:
        manifest.entries[""] = Entry(path="", kind="d", mode=0o755)


def ancestors_of(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


@dataclass
class Action:
    path: str
    entry: Entry | None
    role: str  # "ancestor" | "selection" | "member"
    need: str = "create"  # create | replace | mkdir | ok | conflict
    baseline: dict = field(default_factory=dict)
    link_owner: str | None = None
    bytes_to_write: int = 0

    @property
    def is_switch_root(self) -> bool:
        return self.role == "selection"

    @property
    def is_dir(self) -> bool:
        return self.entry is not None and self.entry.is_dir


@dataclass
class RestorePlan:
    snap_id: str
    dest_root: str
    selections: list[str]
    strategy: str
    actions: list[Action]
    conflicts: list[Action] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.conflicts:
            self.conflicts = [a for a in self.actions if a.need == "conflict"]

    def bytes_to_write(self) -> int:
        return sum(a.bytes_to_write for a in self.actions)

    def counts(self) -> dict:
        out = {"create": 0, "replace": 0, "mkdir": 0, "ok": 0, "conflict": 0}
        for a in self.actions:
            out[a.need] = out.get(a.need, 0) + 1
        return out

    def can_run(self) -> bool:
        return not self.conflicts

    def switch_roots(self) -> list[Action]:
        return [a for a in self.actions if a.is_switch_root]

    def to_dict(self) -> dict:
        return {
            "snap_id": self.snap_id,
            "dest_root": self.dest_root,
            "selections": self.selections,
            "strategy": self.strategy,
            "actions": [
                {
                    "path": a.path,
                    "role": a.role,
                    "need": a.need,
                    "baseline": a.baseline,
                    "link_owner": a.link_owner,
                    "bytes_to_write": a.bytes_to_write,
                }
                for a in self.actions
            ],
            "conflicts": [a.path for a in self.conflicts],
            "warnings": self.warnings,
        }


class Planner:
    def __init__(self, manifest: Manifest, dest_root: str, *, strategy: str):
        if strategy not in STRATEGIES:
            raise RestoreError(f"unknown strategy {strategy!r}")
        ensure_manifest_dir_entry(manifest)
        self.manifest = manifest
        self.dest_root = os.path.abspath(dest_root)
        self.strategy = strategy

    def dest_path(self, rel: str) -> str:
        if not rel:
            return self.dest_root
        return os.path.join(self.dest_root, rel.replace("/", os.sep))

    def plan(self, selections: list[str], *, baselines: dict[str, dict] | None = None) -> RestorePlan:
        selections = normalize_selection(self.manifest, selections)
        if not os.path.isdir(self.dest_root):
            raise RestoreError(f"destination is not a directory: {self.dest_root!r}")
        baselines = baselines or {}

        needed: set[str] = set()
        ancestor_paths: set[str] = set()
        for sel in selections:
            if sel == "":
                needed.update(self.manifest.entries)
                continue
            for anc in ancestors_of(sel):
                if anc not in self.manifest.entries:
                    continue  # unreachable by construction, but be defensive
                ancestor_paths.add(anc)
                needed.add(anc)
            needed.add(sel)
            if self.manifest.entries[sel].is_dir:
                needed.update(
                    p for p in self.manifest.entries
                    if p.startswith(sel + "/")
                )

        owner_entries = {
            e.path
            for e in self.manifest.entries.values()
            if e.is_file and e.link_to is None and is_selected(e.path, selections)
        }

        actions: list[Action] = []
        warnings: list[str] = []
        for rel in sorted(needed, key=os.fsencode):
            entry = self.manifest.entries[rel]
            role = "selection" if rel in selections or ("" in selections) else (
                "ancestor" if rel in ancestor_paths else "member"
            )
            if "" in selections:
                role = "selection"
            dp = self.dest_path(rel)
            baseline = baselines[rel] if rel in baselines else dest_state(dp)
            action = Action(path=rel, entry=entry, role=role, baseline=baseline)
            if entry.is_file and entry.link_to is not None:
                if entry.link_to in owner_entries:
                    action.link_owner = entry.link_to
                # else: owner outside selection; materialise content
            self._classify(action, warnings)
            if action.need != "ok" and entry.is_file:
                action.bytes_to_write = entry.size
            actions.append(action)
        return RestorePlan(
            snap_id="",
            dest_root=self.dest_root,
            selections=selections,
            strategy=self.strategy,
            actions=actions,
            warnings=warnings,
        )

    def _classify(self, action: Action, warnings: list[str]) -> None:
        entry = action.entry
        base = action.baseline
        if action.role == "ancestor":
            if not base.get("exists"):
                action.need = "create"
            elif not stat.S_ISDIR(base["mode"]):
                action.need = "conflict"
                warnings.append(
                    f"ancestor {action.path!r} exists but is not a directory"
                )
            else:
                action.need = "ok"  # leave existing ancestors alone
            return
        if entry.is_dir:
            if not base.get("exists"):
                action.need = "create"
            elif stat.S_ISDIR(base["mode"]):
                action.need = "replace" if action.is_switch_root else "mkdir"
            else:
                action.need = "conflict"
                warnings.append(
                    f"destination {action.path!r} is not a directory; refusing to replace it"
                )
            return
        if base.get("exists"):
            if stat.S_ISDIR(base["mode"]):
                action.need = "conflict"
                warnings.append(
                    f"destination {action.path!r} is a directory; refusing to replace it"
                )
                return
            # An entry that appeared after the baseline (absent then, present
            # now) has a different identity and must not be adopted as a
            # replace target on resume.
            action.need = "replace"
            if base.get("nlink", 1) > 1:
                warnings.append(
                    f"{action.path!r} has {base['nlink']} hardlinks in the destination; "
                    "only this directory entry is replaced, other links keep their data"
                )
        else:
            action.need = "create"


def compare_strategies(plan_inplace: RestorePlan, plan_switch: RestorePlan) -> dict:
    """Estimate peak extra space and visibility for the two strategies.

    Space accounting counts *unique inodes* being written, not names, since
    hardlink groups cost one inode:

    * in-place writes each inode into a temp name beside its destination and
      renames immediately, so peak extra space is the largest single inode;
    * switch keeps a complete staged copy of every selected inode until the
      swap, so peak extra space is the whole selected payload.

    Both exclude entries the plan judged already correct (``ok``).
    """
    def unique_inodes(plan: RestorePlan) -> list[tuple[str, int]]:
        """(owner path, size) for each distinct inode the plan would write."""
        seen_owners: set[str] = set()
        inodes: list[tuple[str, int]] = []
        for action in plan.actions:
            entry = action.entry
            if entry is None or not entry.is_file or action.need not in (
                "create", "replace"
            ):
                continue
            owner = entry.link_to or action.path
            if owner in seen_owners:
                continue
            seen_owners.add(owner)
            owner_action = next(
                (a for a in plan.actions if a.path == owner), None
            )
            if owner_action is not None and owner_action.need == "ok":
                continue  # owner already correct; members link to it
            size = owner_action.bytes_to_write if owner_action is not None else entry.size
            inodes.append((owner, size))
        return inodes

    def totals(plan: RestorePlan) -> tuple[int, int]:
        inodes = unique_inodes(plan)
        return sum(size for _, size in inodes), max(
            (size for _, size in inodes), default=0
        )

    inplace_total, largest = totals(plan_inplace)
    switch_total, _ = totals(plan_switch)
    return {
        "in-place": {
            "peak_extra_bytes": largest,
            "payload_bytes": inplace_total,
            "inodes_to_write": len(unique_inodes(plan_inplace)),
            "actions": len(plan_inplace.actions),
            "visibility": "progressive: each repaired path becomes visible as it is installed",
            "destination_untouched_until": "never (it changes from the first action)",
            "abort_state": "completed repairs stay; the journal resumes the remainder",
            "preserves_external_hardlinks": True,
            "staging_location": "temp names beside each destination file",
        },
        "switch": {
            "peak_extra_bytes": switch_total,
            "payload_bytes": switch_total,
            "inodes_to_write": len(unique_inodes(plan_switch)),
            "actions": len(plan_switch.actions),
            "visibility": "hidden: destination unchanged until each selection root is swapped",
            "destination_untouched_until": "the commit phase, atomically per selection root",
            "abort_state": "staging tree retained; the journal resumes build or commit",
            "preserves_external_hardlinks": True,
            "staging_location": "one local staging tree on the destination filesystem",
        },
        "delta": {
            "extra_peak_bytes_switch_minus_inplace": switch_total - largest,
            "visibility_tradeoff": (
                "in-place needs space for one inode and exposes partial state; "
                "switch needs the whole payload and exposes nothing until the swap"
            ),
        },
    }
