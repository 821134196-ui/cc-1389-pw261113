"""Durable snapshot repository and crash-safe primitives.

Layout::

    <store>/manifest.json                 repository marker + version
    <store>/objects/<sha256>              content-addressed chunk data
    <store>/snapshots/<id>/manifest.jsonl snapshot entry stream
    <store>/snapshots/<id>/manifest.sha256 digests the stream
    <store>/snapshots/<id>/meta.json      summary (counts, sizes, parent)
    <store>/restores/<id>/journal.json    resumable restore journal
    <store>/tmp/                          atomic-write scratch (same filesystem)

Every object and journal write goes to a temp file in ``tmp/`` followed by
``fsync`` and an atomic rename, so a crash leaves either the old or the new
version, never a torn one.  Restore staging trees live in a *local* work
directory (see :mod:`fstree_snapshot.restore`); only the journal and chunk
store need to be durable on the store filesystem.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
import uuid

from .errors import SnapshotCorruptError, SnapshotError

REPO_VERSION = 1
CHUNK_SIZE = 1 << 20  # 1 MiB, aligned to absolute file offsets
READ_BLOCK = 1 << 16
TMP_PREFIX = ".fstree-tmp-"


# ---------------------------------------------------------------------------
# low-level helpers
# ---------------------------------------------------------------------------

_libc = None


def _get_libc():
    global _libc
    if _libc is None:
        try:
            _libc = ctypes.CDLL(None, use_errno=True)
        except OSError:  # pragma: no cover - unusual
            _libc = False
    return _libc


AT_FDCWD = -100
RENAME_NOREPLACE = 1
RENAME_EXCHANGE = 2


def rename_noreplace(src: str, dst: str) -> None:
    """Rename ``src`` to ``dst``, failing if ``dst`` exists.

    Prefers ``renameat2(RENAME_NOREPLACE)``, which is atomic on every kernel
    and filesystem that implements it.  Where it is unavailable (e.g. some
    network filesystems reject the flag), regular files fall back to
    ``link()`` (itself atomic and never replacing a name) plus unlink, and
    other node types to a check-then-``rename``.  The latter is *not* atomic:
    callers that need a guarantee should already hold the store lock or have
    re-verified a baseline immediately beforehand.  ``src`` and ``dst`` must
    be on the same filesystem for all paths.
    """
    libc = _get_libc()
    if libc and hasattr(libc, "renameat2"):
        if libc.renameat2(
            AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), RENAME_NOREPLACE
        ) == 0:
            return
        err = ctypes.get_errno()
        if err == errno.ENOSYS or err == errno.EINVAL:
            pass  # kernel/filesystem does not understand the flag
        elif err == errno.EEXIST:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
        elif err == errno.EXDEV:
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), dst)
        else:
            raise OSError(err, os.strerror(err), dst)
    # Fallback for kernels/filesystems without RENAME_NOREPLACE.
    src_is_regular = stat.S_ISREG(os.lstat(src).st_mode)
    if not src_is_regular:
        # link() cannot move a directory, and symlinks/specials may not be
        # linkable on this filesystem.  Check then rename; under the store
        # lock (or after a baseline re-check) this is safe, and on the common
        # Linux path renameat2 above is used instead.
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
        os.rename(src, dst)
        return
    # link() does not follow a symlink at ``dst`` (dst must not exist) and is
    # atomic; it fails with EEXIST if the name appeared since we checked.
    try:
        os.link(src, dst, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno not in (errno.ENOSYS, errno.EMLINK, errno.EPERM, errno.EACCES):
            raise
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
        _exclusive_copy(src, dst)
        os.unlink(src)
        return
    os.unlink(src)


def _exclusive_copy(src: str, dst: str) -> None:
    src_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        dst_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        os.close(src_fd)
        raise
    try:
        while True:
            block = os.read(src_fd, READ_BLOCK)
            if not block:
                break
            os.write(dst_fd, block)
        os.fsync(dst_fd)
    finally:
        os.close(src_fd)
        os.close(dst_fd)


def exchange(src: str, dst: str) -> bool:
    """Atomically exchange two paths.  Returns False if unsupported."""
    libc = _get_libc()
    if libc is None or not hasattr(libc, "renameat2"):
        return False
    if libc.renameat2(
        AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), RENAME_EXCHANGE
    ) == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
        return False
    raise OSError(err, os.strerror(err), dst)


def fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def fsync_file(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sha256_file(path: str, *, follow_symlinks: bool = False) -> str:
    flags = os.O_RDONLY | (0 if follow_symlinks else os.O_NOFOLLOW)
    fd = os.open(path, flags)
    h = hashlib.sha256()
    try:
        while True:
            block = os.read(fd, READ_BLOCK)
            if not block:
                break
            h.update(block)
    finally:
        os.close(fd)
    return h.hexdigest()


def atomic_write_bytes(path: str, data: bytes, *, mode: int = 0o644) -> None:
    parent = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, dir=parent)
    try:
        os.fchmod(fd, mode)
        os.write(fd, data)
        os.fsync(fd)
        os.close(fd)
        os.replace(tmp, path)
        fsync_dir(parent)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def json_bytes(obj) -> bytes:
    return (
        json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=True) + "\n"
    ).encode("ascii")


# ---------------------------------------------------------------------------
# repository
# ---------------------------------------------------------------------------

class Repository:
    """A durable snapshot store plus a resumable-restore journal area."""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.objects = os.path.join(self.root, "objects")
        self.snapshots = os.path.join(self.root, "snapshots")
        self.restores = os.path.join(self.root, "restores")
        self.tmp = os.path.join(self.root, "tmp")

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def create(cls, root: str) -> "Repository":
        repo = cls(root)
        if os.path.exists(os.path.join(repo.root, "manifest.json")):
            raise SnapshotError(f"store already exists: {repo.root}")
        for d in (repo.objects, repo.snapshots, repo.restores, repo.tmp):
            os.makedirs(d, exist_ok=True)
        atomic_write_bytes(
            os.path.join(repo.root, "manifest.json"),
            json_bytes({"format": "fstree-store", "version": REPO_VERSION}),
        )
        # objects are immutable; tmp is disposable
        fsync_dir(repo.root)
        return repo

    @classmethod
    def open(cls, root: str, *, create: bool = False) -> "Repository":
        if create:
            return cls.create(root)
        repo = cls(root)
        marker = os.path.join(repo.root, "manifest.json")
        if not os.path.isfile(marker):
            raise SnapshotError(f"not a snapshot store: {repo.root}")
        try:
            with open(marker, "rb") as fp:
                meta = json.load(fp)
        except (OSError, ValueError) as exc:
            raise SnapshotCorruptError(f"unreadable store marker: {exc}") from exc
        if meta.get("format") != "fstree-store":
            raise SnapshotError(f"unrecognised store format in {marker}")
        if int(meta.get("version", 0)) > REPO_VERSION:
            raise SnapshotError(
                f"store version {meta.get('version')} is newer than this tool"
            )
        # A crash between create()'s mkdir calls can leave a store missing
        # directories; recreate the empty ones, never the object dir.
        for d in (repo.snapshots, repo.restores, repo.tmp):
            os.makedirs(d, exist_ok=True)
        return repo

    def lock(self):
        path = os.path.join(self.root, "lock")
        return _FileLock(path)

    # -- objects -----------------------------------------------------------

    def object_path(self, digest: str) -> str:
        if len(digest) != 64 or not set(digest) <= set("0123456789abcdef"):
            raise SnapshotCorruptError(f"invalid object digest: {digest!r}")
        return os.path.join(self.objects, digest)

    def has_object(self, digest: str) -> bool:
        return os.path.exists(self.object_path(digest))

    def put_object(self, digest: str, data: bytes) -> bool:
        """Store bytes under its digest.  Returns True if newly written."""
        dst = self.object_path(digest)
        if os.path.exists(dst):
            # Immutable object; verify length lazily (restore hashes pulls).
            return False
        fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, dir=self.tmp)
        try:
            os.fchmod(fd, 0o400)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
            os.close(fd)
            try:
                rename_noreplace(tmp, dst)
            except FileExistsError:
                os.unlink(tmp)
                return False
            fsync_dir(self.objects)
            return True
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def put_object_buffered(self, data: bytes) -> str:
        """Hash and store ``data``; returns the digest."""
        digest = hashlib.sha256(data).hexdigest()
        self.put_object(digest, data)
        return digest

    def read_object(self, digest: str, *, verify: bool = True) -> bytes:
        path = self.object_path(digest)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError as exc:
            raise SnapshotCorruptError(f"missing chunk object {digest}") from exc
        try:
            chunks = []
            while True:
                block = os.read(fd, READ_BLOCK)
                if not block:
                    break
                chunks.append(block)
        finally:
            os.close(fd)
        data = b"".join(chunks)
        if verify:
            actual = hashlib.sha256(data).hexdigest()
            if actual != digest:
                raise SnapshotCorruptError(
                    f"chunk {digest} is corrupt (content hashes to {actual})"
                )
        return data

    def new_tmp_path(self) -> str:
        fd, path = tempfile.mkstemp(prefix=TMP_PREFIX, dir=self.tmp)
        os.close(fd)
        return path

    def atomic_json(self, path: str, obj) -> None:
        atomic_write_bytes(path, json_bytes(obj), mode=0o644)

    # -- snapshots ---------------------------------------------------------

    def snapshot_dir(self, snap_id: str) -> str:
        validate_id(snap_id, "snapshot")
        return os.path.join(self.snapshots, snap_id)

    def snapshot_ids(self) -> list[str]:
        try:
            names = os.listdir(self.snapshots)
        except OSError:
            return []
        return sorted(
            n for n in names
            if not n.startswith(".") and os.path.isdir(os.path.join(self.snapshots, n))
        )

    def latest_snapshot(self) -> str | None:
        ids = self.snapshot_ids()
        return ids[-1] if ids else None

    def new_snapshot_id(self) -> str:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        return f"{stamp}-{uuid.uuid4().hex[:8]}"

    # -- restore journals --------------------------------------------------

    def restore_dir(self, restore_id: str) -> str:
        validate_id(restore_id, "restore")
        return os.path.join(self.restores, restore_id)

    def new_restore_id(self) -> str:
        return f"r-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"

    def gc_objects(self, dry_run: bool = True) -> list[str]:
        """Remove objects not referenced by any snapshot manifest."""
        from .model import read_manifest

        referenced: set[str] = set()
        for sid in self.snapshot_ids():
            mf = os.path.join(self.snapshot_dir(sid), "manifest.jsonl")
            try:
                with open(mf, "rb") as fp:
                    manifest, _ = read_manifest(fp)
            except OSError:
                continue
            for entry in manifest.entries.values():
                for _o, _l, digest in entry.extents.chunks:
                    referenced.add(digest)
        victims = []
        for name in os.listdir(self.objects):
            if name in referenced:
                continue
            path = os.path.join(self.objects, name)
            victims.append(path)
            if not dry_run:
                os.unlink(path)
        return victims


def validate_id(value: str, what: str) -> str:
    if not value or "/" in value or "\x00" in value or value.startswith("."):
        raise SnapshotError(f"invalid {what} id: {value!r}")
    return value


class _FileLock:
    def __init__(self, path: str):
        self.path = path
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None
