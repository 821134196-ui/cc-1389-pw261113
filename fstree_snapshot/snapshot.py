"""Snapshot creation.

The scanner walks the tree once, lstat-ing (never following) every entry.  For
regular files it enumerates data runs with ``SEEK_DATA``/``SEEK_HOLE`` and reads
only those runs; gaps stay holes.  Files sharing an inode are collapsed into a
hardlink group with one owner entry carrying the extents.

Incremental snapshots: when a parent is given, each entry is first checked for
identity with the parent's corresponding entry (same kind, mode, uid/gid,
mtime, size, and -- for files -- the same data extents).  Identical files are
recorded with the parent's chunk digests and no bytes are read at all.  Files
whose metadata is the same but whose data may differ are re-read; the store's
content addressing then deduplicates any unchanged chunks.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time

from .errors import SnapshotError
from .model import (
    KIND_OF_MODE,
    Entry,
    Extent,
    Manifest,
)
from .model import read_manifest, write_manifest
from .store import CHUNK_SIZE, Repository, fsync_dir, rename_noreplace

ST_IFMT = 0o170000


def _mode_of(st: os.stat_result) -> int:
    return st.st_mode & 0o7777


def _kind_of(st: os.stat_result) -> str:
    kind = KIND_OF_MODE.get(st.st_mode & ST_IFMT)
    if kind is None:
        raise SnapshotError(f"unsupported file type for inode {st.st_ino}")
    return kind


class Snapshotter:
    def __init__(
        self,
        repo: Repository,
        *,
        chunk_size: int = CHUNK_SIZE,
        one_file_system: bool = False,
        exclude=None,
    ):
        self.repo = repo
        self.chunk_size = chunk_size
        self.one_file_system = one_file_system
        self.exclude = exclude or (lambda path, rel: False)
        self.stats = {
            "files": 0,
            "dirs": 0,
            "symlinks": 0,
            "specials": 0,
            "hardlinked_files": 0,
            "bytes_total": 0,
            "bytes_stored": 0,
            "bytes_reused": 0,
            "new_objects": 0,
            "reused_objects": 0,
            "sparse_files": 0,
            "holes_bytes": 0,
            "skipped_excluded": 0,
            "errors": 0,
        }
        self._warnings: list[str] = []

    # -- public ------------------------------------------------------------

    def run(
        self,
        source: str,
        *,
        parent: Manifest | None = None,
        label: str | None = None,
    ) -> Manifest:
        source = os.path.abspath(source)
        try:
            root_st = os.lstat(source)
        except OSError as exc:
            raise SnapshotError(f"cannot read source {source!r}: {exc}") from exc
        if not stat.S_ISDIR(root_st.st_mode):
            raise SnapshotError(f"snapshot source is not a directory: {source!r}")
        if not os.access(source, os.R_OK | os.X_OK):
            raise SnapshotError(f"snapshot source is not readable: {source!r}")

        self._root_dev = root_st.st_dev
        self._source = source
        self._reused_paths: set[str] = set()

        manifest = Manifest(entries={}, created_ns=time.time_ns(), root=label or source)
        manifest.stats = self.stats

        # The root directory itself is entry "" so its mode/times round-trip.
        manifest.entries[""] = Entry(
            path="",
            kind="d",
            mode=_mode_of(root_st),
            uid=root_st.st_uid,
            gid=root_st.st_gid,
            atime_ns=root_st.st_atime_ns,
            mtime_ns=root_st.st_mtime_ns,
            inode=(root_st.st_dev, root_st.st_ino),
        )

        # First pass: walk and build entries.
        self._walk(source, "", manifest, parent)
        # Second pass: fill in extents / content.
        self._capture_content(source, manifest, parent)
        manifest.stats = dict(self.stats)
        if parent is not None:
            manifest.reused_from = {
                path: path for path in self._reused_paths
            }
        return manifest

    # -- walking -----------------------------------------------------------

    def _walk(self, dir_abs: str, rel_prefix: str, manifest: Manifest, parent: Manifest | None) -> None:
        try:
            names = sorted(os.listdir(dir_abs), key=os.fsencode)
        except OSError as exc:
            self.stats["errors"] += 1
            self._warnings.append(f"cannot list {dir_abs}: {exc}")
            return
        for name in names:
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            abs_path = os.path.join(dir_abs, name)
            if self.exclude(abs_path, rel):
                self.stats["skipped_excluded"] += 1
                continue
            try:
                st = os.lstat(abs_path)
            except OSError as exc:
                self.stats["errors"] += 1
                self._warnings.append(f"cannot stat {abs_path}: {exc}")
                continue
            if self.one_file_system and st.st_dev != self._root_dev:
                self.stats["skipped_excluded"] += 1
                continue
            try:
                kind = _kind_of(st)
            except SnapshotError as exc:
                self.stats["errors"] += 1
                self._warnings.append(str(exc))
                continue
            entry = Entry(
                path=rel,
                kind=kind,
                mode=_mode_of(st),
                uid=st.st_uid,
                gid=st.st_gid,
                atime_ns=st.st_atime_ns,
                mtime_ns=st.st_mtime_ns,
                size=st.st_size if kind == "f" else 0,
                inode=(st.st_dev, st.st_ino),
            )
            if kind == "l":
                try:
                    entry.symlink_target = os.readlink(abs_path)
                except OSError as exc:
                    self.stats["errors"] += 1
                    self._warnings.append(f"cannot readlink {abs_path}: {exc}")
                    continue
            elif kind in ("c", "b"):
                entry.rdev = (os.major(st.st_rdev), os.minor(st.st_rdev))
            manifest.entries[rel] = entry
            if kind == "d":
                self.stats["dirs"] += 1
                self._walk(abs_path, rel, manifest, parent)
            elif kind == "f":
                self.stats["files"] += 1
                self.stats["bytes_total"] += entry.size
            elif kind == "l":
                self.stats["symlinks"] += 1
            else:
                self.stats["specials"] += 1

    # -- content -----------------------------------------------------------

    def _capture_content(self, source: str, manifest: Manifest, parent: Manifest | None) -> None:
        # Group regular files by inode so hardlinks are captured once.
        groups: dict[tuple[int, int], list[Entry]] = {}
        for entry in manifest.entries.values():
            if entry.is_file and entry.inode is not None:
                groups.setdefault(entry.inode, []).append(entry)

        for inode, members in groups.items():
            members.sort(key=lambda e: os.fsencode(e.path))
            owner = members[0]
            for other in members[1:]:
                other.link_to = owner.path
                other.extents = Extent()
                # Keep sizes for accounting; link members are not stored twice.
                self.stats["hardlinked_files"] += 1

            abs_owner = os.path.join(source, owner.path.replace("/", os.sep))
            parent_entry = None
            if parent is not None:
                parent_entry = parent.entries.get(owner.path)
                if parent_entry is not None and parent_entry.link_to is not None:
                    parent_entry = parent.entries.get(parent_entry.link_to)
            reused = self._try_reuse(owner, parent_entry)
            if reused:
                self.stats["bytes_reused"] += owner.size
                self._reused_paths.add(owner.path)
            else:
                self._read_extents(abs_owner, owner, parent_entry)

        # Symlink/hardlink bookkeeping is already complete from the walk.

    def _try_reuse(self, owner: Entry, parent_entry: Entry | None) -> bool:
        if parent_entry is None or not parent_entry.is_file:
            return False
        if parent_entry.kind != owner.kind:
            return False
        if (
            parent_entry.size != owner.size
            or parent_entry.mtime_ns != owner.mtime_ns
            or parent_entry.mode != owner.mode
            or parent_entry.uid != owner.uid
            or parent_entry.gid != owner.gid
        ):
            return False
        # Same data extents = same content, without reading the file.
        owner.extents = parent_entry.extents
        return True

    def _open_no_follow(self, abs_path: str) -> int:
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        return os.open(abs_path, flags)

    def _read_extents(self, abs_path: str, entry: Entry, parent_entry: Entry | None) -> None:
        fd = self._open_no_follow(abs_path)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise SnapshotError(f"file changed type during snapshot: {abs_path!r}")
            runs = _data_runs(fd, st.st_size)
            hole_bytes = max(0, st.st_size - sum(end - start for start, end in runs))
            if runs and hole_bytes:
                self.stats["sparse_files"] += 1
                self.stats["holes_bytes"] += hole_bytes
            chunks: list[tuple[int, int, str]] = []
            reused_chunks = self._parent_chunks_by_offset(parent_entry)
            for start, end in runs:
                off = start
                while off < end:
                    length = min(self.chunk_size, end - off)
                    digest = None
                    if reused_chunks:
                        digest = self._chunk_digest_for(off, length, reused_chunks)
                    if digest is not None and self.repo.has_object(digest):
                        self.stats["reused_objects"] += 1
                        self.stats["bytes_reused"] += length
                    else:
                        os.lseek(fd, off, os.SEEK_SET)
                        data = _read_exact(fd, length)
                        digest = hashlib.sha256(data).hexdigest()
                        if self.repo.put_object(digest, data):
                            self.stats["new_objects"] += 1
                            self.stats["bytes_stored"] += length
                        else:
                            self.stats["reused_objects"] += 1
                            self.stats["bytes_reused"] += length
                    chunks.append((off, length, digest))
                    off += length
            entry.extents = Extent(tuple(chunks))
            # A file that grew/shrank between lstat and open: trust fstat.
            if (st.st_mtime_ns, st.st_mode) != (entry.mtime_ns, entry.mode):
                entry.mtime_ns = st.st_mtime_ns
                entry.mode = _mode_of(st)
                entry.uid = st.st_uid
                entry.gid = st.st_gid
            if st.st_size != entry.size and runs and st.st_size > entry.size:
                # Report the larger size but keep captured extents; the grow
                # happened mid-read and the extra bytes are not reliably there.
                self._warnings.append(
                    f"file grew during snapshot: {abs_path!r} "
                    f"({entry.size} -> {st.st_size})"
                )
            entry.size = st.st_size
        finally:
            os.close(fd)

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    @staticmethod
    def _parent_chunks_by_offset(parent_entry: Entry | None) -> dict[int, tuple[int, str]]:
        if parent_entry is None:
            return {}
        return {
            off: (length, digest)
            for off, length, digest in parent_entry.extents.chunks
        }

    @staticmethod
    def _chunk_digest_for(off: int, length: int, table: dict[int, tuple[int, str]]) -> str | None:
        rec = table.get(off)
        if rec is None:
            return None
        plen, digest = rec
        return digest if plen == length else None


def _read_exact(fd: int, length: int) -> bytes:
    parts = []
    remaining = length
    while remaining:
        block = os.read(fd, min(remaining, 1 << 20))
        if not block:
            raise SnapshotError("file truncated while reading")
        parts.append(block)
        remaining -= len(block)
    return b"".join(parts)


def _data_runs(fd: int, size: int) -> list[tuple[int, int]]:
    if size == 0:
        return []
    runs: list[tuple[int, int]] = []
    off = 0
    while off < size:
        try:
            start = os.lseek(fd, off, os.SEEK_DATA)
        except OSError:
            break  # ENXIO: no more data
        if start >= size:
            break
        end = os.lseek(fd, start, os.SEEK_HOLE)
        end = min(end, size)
        if end <= start:
            break
        runs.append((start, end))
        off = end
    if not runs and size:
        # Filesystem without sparse support treats everything as data.
        runs = [(0, size)]
    return runs


# public API ---------------------------------------------------------------

def create_snapshot(
    repo: Repository,
    source: str,
    *,
    parent_id: str | None = None,
    label: str | None = None,
    chunk_size: int = CHUNK_SIZE,
    one_file_system: bool = False,
    exclude=None,
) -> tuple[str, Manifest]:
    """Create and durably commit a snapshot; return (id, manifest)."""
    parent = None
    if parent_id:
        parent = open_manifest(repo, parent_id)
    snap = Snapshotter(
        repo,
        chunk_size=chunk_size,
        one_file_system=one_file_system,
        exclude=exclude,
    )
    manifest = snap.run(source, parent=parent, label=label)
    if parent is not None:
        manifest.parent = parent_id
        manifest.reused_from = dict(manifest.reused_from)
    # A snapshot whose objects went missing would only fail at restore time.
    missing = [
        digest
        for entry in manifest.entries.values()
        for _o, _l, digest in entry.extents.chunks
        if not repo.has_object(digest)
    ]
    if missing:
        raise SnapshotError(
            f"{len(missing)} chunk(s) missing from the store; refusing to commit"
        )

    snap_id = repo.new_snapshot_id()
    snap_dir = repo.snapshot_dir(snap_id)
    staging = os.path.join(repo.tmp, f"snap-{snap_id}")
    os.makedirs(staging, exist_ok=False)
    try:
        mf_path = os.path.join(staging, "manifest.jsonl")
        digest = None
        with open(mf_path, "wb") as fp:
            digest = write_manifest(manifest, fp)
            fp.flush()
            os.fsync(fp.fileno())
        with open(os.path.join(staging, "manifest.sha256"), "w", encoding="ascii") as fp:
            fp.write(digest + "\n")
            fp.flush()
            os.fsync(fp.fileno())
        meta = {
            "id": snap_id,
            "label": manifest.root,
            "created_ns": manifest.created_ns,
            "parent": manifest.parent,
            "manifest_sha256": digest,
            "stats": manifest.stats,
            "warnings": snap.warnings,
            "entries": len(manifest.entries),
        }
        with open(os.path.join(staging, "meta.json"), "w", encoding="ascii") as fp:
            fp.write(_json(meta))
            fp.flush()
            os.fsync(fp.fileno())
        # Rename the complete directory into place.  rename of a directory is
        # atomic; the staged name never appears under snapshots/.
        rename_noreplace(staging, snap_dir)
        fsync_dir(repo.snapshots)
    except BaseException:
        _rmtree_quiet(staging)
        raise
    return snap_id, manifest


def open_manifest(repo: Repository, snap_id: str) -> Manifest:
    snap_dir = repo.snapshot_dir(snap_id)
    mf = os.path.join(snap_dir, "manifest.jsonl")
    try:
        with open(mf, "rb") as fp:
            manifest, actual = read_manifest(fp)
    except FileNotFoundError as exc:
        raise SnapshotError(f"snapshot {snap_id!r} does not exist") from exc
    expected_path = os.path.join(snap_dir, "manifest.sha256")
    try:
        with open(expected_path, "r", encoding="ascii") as fp:
            expected = fp.readline().strip()
    except OSError as exc:
        raise SnapshotError(f"snapshot {snap_id!r} is missing its digest") from exc
    if expected and actual != expected:
        from .errors import SnapshotCorruptError as _SCE

        raise _SCE(f"manifest digest mismatch for snapshot {snap_id!r}")
    return manifest


def _json(obj) -> str:
    import json

    return json.dumps(obj, indent=1, sort_keys=True) + "\n"


def _rmtree_quiet(path: str) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)
