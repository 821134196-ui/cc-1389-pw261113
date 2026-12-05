"""Restore execution: durable journal, in-place and switch strategies, resume.

Safety model
------------
Every destination path the restore may touch gets a baseline record (dev/ino
/size/mtime/ctime/mode) when the journal is created.  Immediately before a
path is installed -- and again on resume -- the current state must equal the
baseline.  Installs use no-clobber renames for names that were absent, and
inode-replacing renames for names that existed (never writing through the
existing inode).  A file created after the baseline therefore cannot be
overwritten: the check fails and the restore aborts with the journal intact.

Hardlinks from outside the selection keep their data because only directory
entries are replaced; the old inode survives wherever else it is linked.

Hardlinks inside the selection are recreated: the inode owner is materialised
once and other names are ``link``-ed to it.

Journal lifecycle
-----------------
``planned`` -> ``staging`` -> ``applying`` -> ``done`` | ``aborted``

Per-path states: ``staged`` then ``done`` (switch), or ``done`` (in-place).
The switch ``build_complete`` flag separates "tree fully staged" from "commit
underway", so a crash during commit resumes the commit instead of rebuilding.

Switch staging lives on the destination filesystem but *outside* the
destination tree (``<store>/restores/<id>/staging`` by default) so that no
partial state is visible under the destination.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import stat
import time

from .errors import RestoreError
from .model import Entry, Manifest
from .restore import (
    Action,
    Planner,
    RestorePlan,
    STRATEGY_INPLACE,
    STRATEGY_SWITCH,
    dest_state,
    stat_state,
    states_equal,
)
from .store import (
    TMP_PREFIX,
    atomic_write_bytes,
    exchange,
    fsync_dir,
    json_bytes,
    rename_noreplace,
)


# ---------------------------------------------------------------------------
# journal
# ---------------------------------------------------------------------------

class Journal:
    def __init__(self, repo, restore_id: str, data: dict):
        self.repo = repo
        self.id = restore_id
        self.dir = repo.restore_dir(restore_id)
        self.path = os.path.join(self.dir, "journal.json")
        self.data = data

    @classmethod
    def create(cls, repo, data: dict) -> "Journal":
        rid = repo.new_restore_id()
        jdir = repo.restore_dir(rid)
        os.makedirs(jdir, exist_ok=False)
        journal = cls(repo, rid, data)
        journal.save()
        return journal

    @classmethod
    def load(cls, repo, restore_id: str) -> "Journal":
        path = os.path.join(repo.restore_dir(restore_id), "journal.json")
        try:
            with open(path, "rb") as fp:
                data = json.load(fp)
        except FileNotFoundError:
            raise RestoreError(f"no restore journal {restore_id!r}") from None
        except ValueError as exc:
            raise RestoreError(
                f"restore journal {restore_id!r} is corrupt: {exc}"
            ) from exc
        return cls(repo, restore_id, data)

    def save(self) -> None:
        self.data["updated_ns"] = time.time_ns()
        atomic_write_bytes(self.path, json_bytes(self.data), mode=0o600)

    def record(self, path: str, state: str, **extra) -> None:
        rec = self.data["actions"].setdefault(path, {})
        rec.update({"state": state, **extra})
        rec["at_ns"] = time.time_ns()
        self.save()

    def installed_of(self, path: str) -> dict | None:
        return self.data["actions"].get(path, {}).get("installed")

    def state_of(self, path: str) -> str | None:
        return self.data["actions"].get(path, {}).get("state")

    def is_done(self, path: str) -> bool:
        return self.state_of(path) == "done"

    def summary(self) -> dict:
        states: dict[str, int] = {}
        for rec in self.data["actions"].values():
            key = rec.get("state", "?")
            states[key] = states.get(key, 0) + 1
        return {
            "id": self.id,
            "snap_id": self.data.get("snap_id"),
            "dest_root": self.data.get("dest_root"),
            "strategy": self.data.get("strategy"),
            "phase": self.data.get("phase"),
            "states": states,
            "updated_ns": self.data.get("updated_ns"),
            "error": self.data.get("error"),
        }


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

class Restorer:
    def __init__(
        self,
        repo,
        manifest: Manifest,
        *,
        snap_id: str = "",
        verify_objects: bool = True,
        staging_root: str | None = None,
    ):
        self.repo = repo
        self.manifest = manifest
        self.snap_id = snap_id
        self.verify_objects = verify_objects
        self.staging_root = staging_root
        self.last_warnings: list[str] = []

    def plan(self, dest_root: str, selections: list[str], *, strategy: str) -> RestorePlan:
        plan = Planner(self.manifest, dest_root, strategy=strategy).plan(selections)
        plan.snap_id = self.snap_id
        return plan

    def run(
        self,
        dest_root: str,
        selections: list[str],
        *,
        strategy: str = STRATEGY_SWITCH,
        journal_id: str | None = None,
    ) -> Journal:
        if journal_id:
            journal = Journal.load(self.repo, journal_id)
            if journal.data.get("strategy") != strategy:
                raise RestoreError(
                    f"restore {journal_id!r} was started with "
                    f"{journal.data.get('strategy')!r}; resume with that strategy"
                )
            if journal.data.get("snap_id") and journal.data["snap_id"] != self.snap_id:
                raise RestoreError(
                    f"restore {journal_id!r} belongs to snapshot "
                    f"{journal.data['snap_id']!r}, not {self.snap_id!r}"
                )
            plan = Planner(
                self.manifest, journal.data["dest_root"], strategy=strategy
            ).plan(journal.data["selections"], baselines=journal.data["baselines"])
            plan.snap_id = journal.data.get("snap_id", self.snap_id)
        else:
            plan = self.plan(dest_root, selections, strategy=strategy)
            journal = Journal.create(
                self.repo,
                {
                    "version": 1,
                    "snap_id": self.snap_id,
                    "dest_root": plan.dest_root,
                    "selections": plan.selections,
                    "strategy": strategy,
                    "phase": "planned",
                    "created_ns": time.time_ns(),
                    "baselines": {a.path: a.baseline for a in plan.actions},
                    "staging_root": "",
                    "build_complete": False,
                    "staging_paths": {},
                    "actions": {},
                },
            )
            journal.data["staging_root"] = self._choose_staging_root(
                plan.dest_root, journal.id
            )
            journal.save()
        if plan.conflicts:
            journal.data["phase"] = "aborted"
            journal.data["error"] = "destination conflicts: " + ", ".join(
                a.path for a in plan.conflicts[:10]
            )
            journal.save()
            raise RestoreError(
                "destination conflicts; refusing to overwrite:\n  "
                + "\n  ".join(
                    f"{a.path} ({a.need})" for a in plan.conflicts[:10]
                )
            )
        executor = _Executor(
            self.repo, self.manifest, plan, journal, self.verify_objects
        )
        snapshot = executor.execute()
        self.last_warnings = executor.warnings
        return snapshot

    def _choose_staging_root(self, dest_root: str, restore_id: str) -> str:
        """Pick a staging directory that shares a filesystem with the
        destination (so the final rename is atomic and needs no copy).

        Preference: explicit --staging; a hidden directory beside the
        destination root; the store's restore area; finally the destination
        itself (only if both are on the same device).
        """
        if self.staging_root:
            path = os.path.abspath(self.staging_root)
            os.makedirs(path, exist_ok=True)
            return path
        dest_dev = os.stat(dest_root).st_dev
        candidates = [
            os.path.join(
                os.path.dirname(os.path.abspath(dest_root)),
                ".fstree-staging-" + restore_id,
            ),
            os.path.join(self.repo.restores, restore_id, "staging"),
        ]
        for path in candidates:
            parent = os.path.dirname(path)
            try:
                os.makedirs(parent, exist_ok=True)
                if os.stat(parent).st_dev == dest_dev:
                    os.makedirs(path, exist_ok=True)
                    return path
                try:
                    os.rmdir(path)
                except OSError:
                    pass
            except OSError:
                continue
        raise RestoreError(
            "no staging directory on the destination filesystem; pass an "
            "explicit staging path inside the destination volume"
        )


# ---------------------------------------------------------------------------
# switch units
# ---------------------------------------------------------------------------

def switch_units(plan: RestorePlan, manifest: Manifest) -> list[Action]:
    """Paths that the switch strategy replaces atomically.

    A whole-tree selection uses each top-level entry as a unit so the
    destination root itself is never swapped.  A directory selection is one
    unit.  A file selection is one unit.
    """
    by_path = {a.path: a for a in plan.actions}
    units: list[Action] = []
    if "" in plan.selections:
        for path, action in by_path.items():
            if path and "/" not in path and action.entry is not None:
                units.append(action)
    for sel in plan.selections:
        if sel == "":
            continue
        action = by_path.get(sel)
        if action is not None and action.entry is not None:
            units.append(action)
    return units


# ---------------------------------------------------------------------------
# executor
# ---------------------------------------------------------------------------

class _Executor:
    def __init__(
        self,
        repo,
        manifest: Manifest,
        plan: RestorePlan,
        journal: Journal,
        verify_objects: bool,
    ):
        self.repo = repo
        self.manifest = manifest
        self.plan = plan
        self.journal = journal
        self.verify_objects = verify_objects
        self.baselines: dict[str, dict] = journal.data["baselines"]
        self.warnings = list(plan.warnings)

    # -- paths -------------------------------------------------------------

    def dest(self, rel: str) -> str:
        if not rel:
            return self.plan.dest_root
        return os.path.join(self.plan.dest_root, rel.replace("/", os.sep))

    def staging_root(self) -> str:
        root = self.journal.data.get("staging_root")
        if not root:
            root = os.path.join(self.journal.dir, "staging")
            self.journal.data["staging_root"] = root
            self.journal.save()
        return root

    # -- ordering ----------------------------------------------------------

    def dirs_first(self) -> list[Action]:
        return sorted(
            (a for a in self.plan.actions if a.is_dir),
            key=lambda a: (a.path.count("/"), os.fsencode(a.path)),
        )

    def files_owner_first(self) -> list[Action]:
        return sorted(
            (
                a for a in self.plan.actions
                if a.entry is not None
                and not a.entry.is_dir
                and self._need_write(a)
            ),
            key=lambda a: (a.link_owner is not None, os.fsencode(a.path)),
        )

    def _need_write(self, a: Action) -> bool:
        return a.need in ("create", "replace")

    # -- entry point -------------------------------------------------------

    def execute(self) -> Journal:
        try:
            if self.plan.strategy == STRATEGY_INPLACE:
                self._run_inplace()
            else:
                self._run_switch()
        except BaseException as exc:
            self.journal.data["error"] = (
                str(exc) if isinstance(exc, RestoreError)
                else f"{type(exc).__name__}: {exc}"
            )
            self.journal.data["phase"] = "aborted"
            self.journal.save()
            raise
        self.journal.data["phase"] = "done"
        self.journal.data["finished_ns"] = time.time_ns()
        self.journal.save()
        self._drop_staging()
        return self.journal

    # -- in-place ----------------------------------------------------------

    def _run_inplace(self) -> None:
        self.journal.data["phase"] = "applying"
        self.journal.save()
        for action in self.dirs_first():
            if action.path == "":
                continue  # never mutate an existing destination root's metadata
            if action.need == "ok":
                continue
            if not action.entry.is_dir:
                continue
            if self.journal.is_done(action.path):
                continue
            self._verify(action)
            dp = self.dest(action.path)
            if action.need == "create":
                os.mkdir(dp, 0o700)
            self._apply_metadata(dp, action.entry)
            self.journal.record(
                action.path, "done", installed=_state(os.lstat(dp))
            )
        for action in self.files_owner_first():
            if self.journal.is_done(action.path):
                continue
            self._verify(action)
            try:
                self._install_inplace(action)
            except RestoreError:
                raise
            self.journal.record(
                action.path, "done", installed=_state(os.lstat(self.dest(action.path)))
            )

    def _install_inplace(self, action: Action) -> None:
        dp = self.dest(action.path)
        parent = os.path.dirname(dp) or "."
        if action.entry is None:
            return
        current = self._verify(action)
        tmp = os.path.join(parent, TMP_PREFIX + secrets.token_hex(8))
        try:
            self._build_entry(action, tmp, owner_source="dest")
            # Re-check immediately before the atomic install; this narrows the
            # window in which an external file can appear to microseconds.
            current = self._verify(action)
            if current.get("exists"):
                os.replace(tmp, dp)
            else:
                try:
                    rename_noreplace(tmp, dp)
                except FileExistsError:
                    raise RestoreError(
                        f"destination {action.path!r} appeared during restore; "
                        "refusing to overwrite it"
                    ) from None
        except BaseException:
            _unlink_quiet(tmp)
            raise
        fsync_dir(parent)

    # -- switch ------------------------------------------------------------

    def _run_switch(self) -> None:
        root = self.staging_root()
        build = self.journal.data.get("staging_build")
        if self.journal.data.get("build_complete") and build and os.path.isdir(build):
            self.journal.data["phase"] = "applying"
            self.journal.save()
            self._commit(build)
            return
        # Build has not completed: the destination is untouched, so any
        # previous partial build is safe to discard and redo.
        if build and os.path.isdir(build):
            shutil.rmtree(build, ignore_errors=True)
        unit_paths = {a.path for a in switch_units(self.plan, self.manifest)}
        build = os.path.join(root, "build-" + secrets.token_hex(6))
        os.makedirs(build, exist_ok=False)
        self.journal.data["staging_build"] = build
        self.journal.data["phase"] = "staging"
        self.journal.save()
        self._build(build, unit_paths)
        self.journal.data["build_complete"] = True
        self.journal.data["phase"] = "applying"
        self.journal.save()
        self._commit(build)

    def _build(self, build: str, unit_paths: set[str]) -> None:
        mapping: dict[str, str] = {}

        def under_unit(rel: str) -> bool:
            return any(rel == u or rel.startswith(u + "/") for u in unit_paths)

        # 1. directories that belong to a unit's subtree
        for action in self.dirs_first():
            if not action.path or not under_unit(action.path):
                continue
            sp = self._staged(build, action.path)
            os.makedirs(sp, exist_ok=True)
            self._apply_metadata(sp, action.entry)
            mapping[action.path] = sp
        # 2. payload entries inside units, owners before their link members
        for action in self.files_owner_first():
            if not under_unit(action.path):
                continue
            sp = self._staged(build, action.path)
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            self._build_entry(action, sp, owner_source="staging", mapping=mapping)
            mapping[action.path] = sp
        self.journal.data["staging_paths"] = dict(mapping)
        self.journal.data["unit_paths"] = sorted(unit_paths, key=os.fsencode)

    def _commit(self, build: str) -> None:
        mapping = self.journal.data.get("staging_paths") or {}
        units = switch_units(self.plan, self.manifest)
        unit_paths = {a.path for a in units}

        # Validate every not-yet-committed unit before swapping anything, so
        # an abort caused by one unit leaves the destination as it was.  This
        # runs on every commit attempt (including resume): a subordinate that
        # appeared inside a pending unit after the last attempt must be seen.
        for action in units:
            if self.journal.is_done(action.path):
                continue
            self._verify(action)

        # Ancestors of units that live outside any unit must exist first.
        for action in self.dirs_first():
            if not action.path or action.path in unit_paths:
                continue
            if any(action.path.startswith(u + "/") for u in unit_paths):
                continue  # inside a unit; the swap delivers it
            if self.journal.is_done(action.path):
                continue
            dp = self.dest(action.path)
            current = self._verify(action)
            if not current.get("exists"):
                os.makedirs(dp, exist_ok=True)
                self._apply_metadata(dp, action.entry)
            elif not stat.S_ISDIR(current["mode"]):
                raise RestoreError(
                    f"cannot create ancestor {action.path!r}: destination is not a directory"
                )
            self.journal.record(
                action.path, "done", installed=_state(os.lstat(dp))
            )
        # Swap directory units first (fewer, largest), then file units.
        for action in units:
            if action.entry is None or not action.entry.is_dir:
                continue
            if self.journal.is_done(action.path):
                continue
            staged = mapping.get(action.path)
            if not staged or not os.path.isdir(staged):
                raise RestoreError(f"staging tree missing for {action.path!r}")
            dp = self.dest(action.path)
            current = self._verify(action)
            if not current.get("exists"):
                rename_noreplace(staged, dp)
            elif stat.S_ISDIR(current["mode"]):
                if exchange(staged, dp):
                    shutil.rmtree(staged, ignore_errors=True)
                else:
                    aside = os.path.join(
                        os.path.dirname(dp) or ".", TMP_PREFIX + secrets.token_hex(8)
                    )
                    rename_noreplace(dp, aside)
                    try:
                        rename_noreplace(staged, dp)
                    except BaseException:
                        rename_noreplace(aside, dp)
                        raise
                    shutil.rmtree(aside, ignore_errors=True)
            else:
                raise RestoreError(
                    f"cannot switch {action.path!r}: destination is not a directory"
                )
            fsync_dir(os.path.dirname(dp) or ".")
            self.journal.record(
                action.path, "done", installed=_state(os.lstat(dp))
            )
        for action in units:
            if action.entry is None or action.entry.is_dir:
                continue
            if self.journal.is_done(action.path):
                continue
            staged = mapping.get(action.path)
            if not staged or not os.path.lexists(staged):
                raise RestoreError(f"staging entry missing for {action.path!r}")
            dp = self.dest(action.path)
            current = self._verify(action)
            parent = os.path.dirname(dp) or "."
            if current.get("exists"):
                os.replace(staged, dp)
            else:
                try:
                    rename_noreplace(staged, dp)
                except FileExistsError:
                    raise RestoreError(
                        f"destination {action.path!r} appeared during restore; "
                        "refusing to overwrite it"
                    ) from None
            fsync_dir(parent)
            self.journal.record(
                action.path, "done", installed=_state(os.lstat(dp))
            )

    # -- entry construction ------------------------------------------------

    def _build_entry(
        self,
        action: Action,
        path: str,
        *,
        owner_source: str,
        mapping: dict[str, str] | None = None,
    ) -> None:
        entry = action.entry
        assert entry is not None
        if entry.is_file:
            if action.link_owner is not None:
                owner_path = self._owner_path(action.link_owner, owner_source, mapping)
                if owner_path is not None and os.path.isfile(owner_path):
                    os.link(owner_path, path, follow_symlinks=False)
                    self._apply_metadata(path, entry)
                    return
            # Either no owner in the selection, or it is not on disk yet.  A
            # link member carries no extents of its own (the owner does), so
            # materialise the owner's content under this name.
            source_entry = entry
            if entry.link_to is not None:
                source_entry = self.manifest.entries[entry.link_to]
            self._write_file(source_entry, path)
        elif entry.is_symlink:
            os.symlink(entry.symlink_target or "", path)
        elif entry.kind == "p":
            os.mkfifo(path, 0o600)
        elif entry.kind in ("c", "b"):
            self._mknod(path, entry)
        elif entry.kind == "s":
            raise RestoreError(
                f"socket entry {entry.path!r}: cannot recreate sockets from a snapshot"
            )
        else:
            raise RestoreError(f"unsupported entry kind {entry.kind!r}")
        self._apply_metadata(path, entry)

    def _owner_path(
        self, owner_rel: str, owner_source: str, mapping: dict[str, str] | None
    ) -> str | None:
        if owner_source == "staging":
            return (mapping or {}).get(owner_rel)
        installed = self.journal.installed_of(owner_rel)
        if installed is None:
            return None
        owner_dp = self.dest(owner_rel)
        try:
            st = os.lstat(owner_dp)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        # The owner must be the very inode this restore installed, otherwise
        # something replaced it after we wrote it.
        if st.st_dev != installed["dev"] or st.st_ino != installed["ino"]:
            return None
        return owner_dp

    def _write_file(self, entry: Entry, path: str) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            prev_end = 0
            for off, length, digest in entry.extents.chunks:
                if off < prev_end:
                    raise RestoreError(f"overlapping extents for {entry.path!r}")
                if off > prev_end:
                    os.lseek(fd, off, os.SEEK_SET)  # hole
                data = self.repo.read_object(digest, verify=self.verify_objects)
                if len(data) != length:
                    raise RestoreError(
                        f"chunk {digest} for {entry.path!r}: {len(data)} bytes, "
                        f"expected {length}"
                    )
                view = memoryview(data)
                while view:
                    n = os.write(fd, view)
                    view = view[n:]
                prev_end = off + length
            if entry.size > prev_end:
                os.ftruncate(fd, entry.size)
            elif entry.size < prev_end:
                raise RestoreError(f"extents exceed size for {entry.path!r}")
            os.fsync(fd)
        finally:
            os.close(fd)

    def _mknod(self, path: str, entry: Entry) -> None:
        if entry.rdev is None:
            raise RestoreError(f"device entry {entry.path!r} has no rdev")
        ifmt = stat.S_IFCHR if entry.kind == "c" else stat.S_IFBLK
        try:
            os.mknod(path, ifmt | 0o600, os.makedev(*entry.rdev))
        except OSError as exc:
            raise RestoreError(
                f"cannot create device node {entry.path!r}: {exc}"
            ) from exc

    def _apply_metadata(self, path: str, entry: Entry) -> None:
        if entry is None:
            return
        if entry.kind == "l":
            try:
                os.utime(path, ns=(entry.atime_ns, entry.mtime_ns), follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass
            return
        if entry.uid >= 0 or entry.gid >= 0:
            try:
                os.chown(path, entry.uid, entry.gid, follow_symlinks=False)
            except OSError:
                self.warnings.append(
                    f"{entry.path!r}: owner {entry.uid}:{entry.gid} not applied "
                    "(insufficient privilege); kept current owner"
                )
        try:
            os.chmod(path, entry.mode)
        except OSError as exc:
            raise RestoreError(f"cannot chmod {entry.path!r}: {exc}") from exc
        try:
            os.utime(path, ns=(entry.atime_ns, entry.mtime_ns), follow_symlinks=False)
        except OSError as exc:
            self.warnings.append(f"{entry.path!r}: times not applied: {exc}")

    # -- helpers -----------------------------------------------------------

    def _staged(self, build: str, rel: str) -> str:
        return os.path.join(build, rel.replace("/", os.sep))

    def _verify(self, action: Action) -> dict:
        """Confirm the destination is safe to (re)install.

        Order of acceptance:

        1. a path this restore already recorded is matched by inode;
        2. otherwise the pre-restore baseline must still match;
        3. a crash can land between physically installing an entry and
           journaling it.  Such a path matches neither, so we adopt it only if
           its *content* verifiably equals the snapshot entry.  Identical
           content means skipping it is harmless; anything else is a conflict.

        Directories are special: their timestamps legitimately change when a
        child is added, so they are never adopted on a content match.  Instead
        a changed directory is accepted only if every child is either expected
        or already installed by this restore.  A child created after the
        baseline is a conflict.
        """
        current = dest_state(self.dest(action.path))
        installed = self.journal.installed_of(action.path)
        if installed is not None:
            same = (
                current.get("exists")
                and current.get("dev") == installed["dev"]
                and current.get("ino") == installed["ino"]
            )
            if same:
                return current
            raise RestoreError(
                f"destination {action.path!r} was replaced after it was restored; "
                "refusing to overwrite it"
            )
        base = self.baselines[action.path]
        if states_equal(current, base):
            return current
        if current.get("exists") and action.entry is not None and action.entry.is_dir:
            foreign = self._foreign_children(action)
            if foreign:
                raise RestoreError(
                    f"{foreign[0]!r} was created or changed after this restore "
                    f"began; refusing to replace {action.path!r}"
                )
            self.journal.record(action.path, "done", installed=current)
            return current
        # Adoption is only legitimate for an entry this restore installed and
        # crashed before journaling.  A name that was absent from the baseline
        # cannot be ours: it was created by someone else, so never touch it,
        # even if its bytes happen to match.
        if (
            base.get("exists")
            and current.get("exists")
            and self._matches_snapshot(action)
        ):
            self.journal.record(action.path, "done", installed=current)
            return current
        raise RestoreError(
            f"destination changed since planning: {action.path!r}; "
            "refusing to overwrite it"
        )

    def _foreign_children(self, action: Action) -> list[str]:
        """Paths under a directory action that this restore does not own and
        that were absent (or different) at baseline."""
        root = self.dest(action.path)
        foreign: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames + dirnames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.plan.dest_root).replace(os.sep, "/")
                if self.journal.installed_of(rel) is not None:
                    continue
                if rel not in self.baselines:
                    foreign.append(rel)
                    continue
                try:
                    st = os.lstat(full)
                except OSError:
                    foreign.append(rel)
                    continue
                if states_equal(stat_state(st), self.baselines[rel]):
                    continue
                if self._matches_snapshot_rel(rel, full):
                    continue
                foreign.append(rel)
        return foreign

    def _matches_snapshot(self, action: Action) -> bool:
        """True when ``action.path`` on disk already equals the manifest entry."""
        entry = action.entry
        if entry is None:
            return False
        dp = self.dest(action.path)
        try:
            st = os.lstat(dp)
        except OSError:
            return False
        if entry.is_file:
            source = entry
            if entry.link_to is not None:
                source = self.manifest.entries[entry.link_to]
            return stat.S_ISREG(st.st_mode) and self._file_content_matches(source, dp)
        if entry.is_dir:
            return stat.S_ISDIR(st.st_mode) and (st.st_mode & 0o7777) == entry.mode
        if entry.is_symlink:
            if not stat.S_ISLNK(st.st_mode):
                return False
            try:
                return os.readlink(dp) == entry.symlink_target
            except OSError:
                return False
        if entry.kind == "p":
            return stat.S_ISFIFO(st.st_mode)
        if entry.kind in ("c", "b"):
            want = stat.S_IFCHR if entry.kind == "c" else stat.S_IFBLK
            if not stat.S_ISCHR(st.st_mode) and not stat.S_ISBLK(st.st_mode):
                return False
            if (st.st_mode & stat.S_IFMT) != want or entry.rdev is None:
                return False
            return (os.major(st.st_rdev), os.minor(st.st_rdev)) == tuple(entry.rdev)
        return False

    def _matches_snapshot_rel(self, rel: str, path: str) -> bool:
        entry = self.manifest.entries.get(rel)
        if entry is None or entry.kind not in ("f", "d", "l"):
            return False
        fake = Action(path=rel, entry=entry, role="member")
        return self._matches_snapshot(fake)

    def _file_content_matches(self, entry: Entry, path: str) -> bool:
        """Compare size and every stored byte; data where the snapshot has a
        hole must be zero bytes."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if st.st_size != entry.size:
                return False
            covered = 0
            for off, length, digest in entry.extents.chunks:
                if off < covered:
                    return False
                if off > covered and not _range_is_zero(fd, covered, off):
                    return False
                os.lseek(fd, off, os.SEEK_SET)
                data = _read_full(fd, length)
                if len(data) != length:
                    return False
                if hashlib.sha256(data).hexdigest() != digest:
                    return False
                covered = off + length
            if entry.size > covered and not _range_is_zero(fd, covered, entry.size):
                return False
            # Data allocated outside the stored chunk ranges means the bytes
            # differ even if the stored ranges match.  Only probe intervals the
            # filesystem reports as data, so huge holes cost nothing.
            for start, end in _data_runs(fd, entry.size):
                for gap_start, gap_end in _subtract_ranges(
                    start, end, entry.extents.chunks
                ):
                    if not _range_is_zero(fd, gap_start, gap_end):
                        return False
            return True
        finally:
            os.close(fd)

    def _drop_staging(self) -> None:
        root = self.journal.data.get("staging_root")
        build = self.journal.data.get("staging_build")
        for path in (build, root):
            if path and os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)



def _state(st) -> dict:
    return stat_state(st)


def _read_full(fd: int, length: int) -> bytes:
    parts = []
    remaining = length
    while remaining:
        block = os.read(fd, min(remaining, 1 << 20))
        if not block:
            break
        parts.append(block)
        remaining -= len(block)
    return b"".join(parts)


def _range_is_zero(fd: int, start: int, end: int) -> bool:
    os.lseek(fd, start, os.SEEK_SET)
    remaining = end - start
    while remaining:
        block = os.read(fd, min(remaining, 1 << 20))
        if not block:
            return False
        if block.count(0) != len(block):
            return False
        remaining -= len(block)
    return True


def _data_runs(fd: int, size: int) -> list[tuple[int, int]]:
    """SEEK_DATA/SEEK_HOLE runs; whole file as data if unsupported."""
    runs: list[tuple[int, int]] = []
    off = 0
    while off < size:
        try:
            start = os.lseek(fd, off, os.SEEK_DATA)
        except OSError:
            break
        if start >= size:
            break
        end = min(os.lseek(fd, start, os.SEEK_HOLE), size)
        if end <= start:
            break
        runs.append((start, end))
        off = end
    if not runs and size:
        runs = [(0, size)]
    return runs


def _subtract_ranges(start: int, end: int, chunks) -> list[tuple[int, int]]:
    """Portions of ``[start, end)`` not covered by any stored chunk."""
    pieces = [(start, end)]
    for off, length, _digest in chunks:
        c0, c1 = off, off + length
        out = []
        for p0, p1 in pieces:
            if c1 <= p0 or c0 >= p1:
                out.append((p0, p1))
                continue
            if p0 < c0:
                out.append((p0, c0))
            if c1 < p1:
                out.append((c1, p1))
        pieces = out
        if not pieces:
            break
    return pieces


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
