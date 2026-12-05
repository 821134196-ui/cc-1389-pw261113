"""Store primitives, manifest integrity, and cross-filesystem behavior."""

import os
import stat

import pytest

from fstree_snapshot.errors import SnapshotCorruptError, SnapshotError
from fstree_snapshot.model import Entry
from fstree_snapshot.restorer import Restorer
from fstree_snapshot.snapshot import create_snapshot, open_manifest
from fstree_snapshot.store import (
    Repository,
    exchange,
    rename_noreplace,
)

from .util import write


# -- rename primitives -----------------------------------------------------

def test_rename_noreplace_moves_when_absent(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    write(str(src), b"payload")
    rename_noreplace(str(src), str(dst))
    assert not src.exists()
    assert dst.read_bytes() == b"payload"


def test_rename_noreplace_refuses_existing_file(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    write(str(src), b"A")
    write(str(dst), b"B")
    with pytest.raises(FileExistsError):
        rename_noreplace(str(src), str(dst))
    assert dst.read_bytes() == b"B"
    assert src.read_bytes() == b"A"


def test_rename_noreplace_moves_directory_when_absent(tmp_path):
    src = tmp_path / "srcdir"
    os.makedirs(str(src))
    write(str(src / "child"), b"c")
    dst = tmp_path / "dst" / "nested"
    os.makedirs(str(tmp_path / "dst"))
    rename_noreplace(str(src), str(dst))
    assert (dst / "child").read_bytes() == b"c"
    assert not src.exists()


def test_rename_noreplace_directory_fallback_not_clobber(tmp_path):
    """The non-regular fallback must still refuse to replace an existing name."""
    src = tmp_path / "srcdir"
    dst = tmp_path / "dstdir"
    os.makedirs(str(src))
    os.makedirs(str(dst))
    write(str(dst / "keep"), b"keep")
    with pytest.raises(FileExistsError):
        rename_noreplace(str(src), str(dst))
    assert (dst / "keep").read_bytes() == b"keep"


def test_exchange_returns_bool(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    write(str(a), b"A")
    write(str(b), b"B")
    if exchange(str(a), str(b)):
        assert a.read_bytes() == b"B" and b.read_bytes() == b"A"
    else:  # pragma: no cover - filesystems without RENAME_EXCHANGE
        pytest.skip("RENAME_EXCHANGE unsupported here")


# -- repository -----------------------------------------------------------

def test_repository_rejects_double_create(tmp_path):
    Repository.open(str(tmp_path / "store"), create=True)
    with pytest.raises(SnapshotError):
        Repository.create(str(tmp_path / "store"))


def test_repository_rejects_non_store(tmp_path):
    with pytest.raises(SnapshotError):
        Repository.open(str(tmp_path))


def test_objects_are_immutable_and_content_addressed(tmp_path):
    repo = Repository.open(str(tmp_path / "store"), create=True)
    digest = repo.put_object_buffered(b"unique-content")
    assert repo.has_object(digest)
    assert repo.put_object(digest, b"unique-content") is False  # already there
    assert (tmp_path / "store" / "objects" / digest).read_bytes() == b"unique-content"


def test_corrupt_object_detected_on_read(tmp_path):
    repo = Repository.open(str(tmp_path / "store"), create=True)
    digest = repo.put_object_buffered(b"good")
    os.chmod(repo.object_path(digest), 0o600)
    with open(repo.object_path(digest), "wb") as fp:
        fp.write(b"evil")
    with pytest.raises(SnapshotCorruptError):
        repo.read_object(digest)


def test_missing_object_fails_snapshot_commit(tmp_path):
    src = tmp_path / "src"
    write(str(src / "f"), b"data")
    repo = Repository.open(str(tmp_path / "store"), create=True)
    snap_id, manifest = create_snapshot(repo, str(src))
    # Delete an object the manifest needs, then try to make a child snapshot
    # that would reuse it: commit must refuse.
    for entry in manifest.entries.values():
        for _o, _l, digest in entry.extents.chunks:
            os.unlink(repo.object_path(digest))
    with pytest.raises(SnapshotError):
        create_snapshot(repo, str(src), parent_id=snap_id)


def test_manifest_digest_mismatch_detected(tmp_path):
    src = tmp_path / "src"
    write(str(src / "f"), b"data")
    repo = Repository.open(str(tmp_path / "store"), create=True)
    snap_id, _ = create_snapshot(repo, str(src))
    mf = os.path.join(repo.snapshot_dir(snap_id), "manifest.jsonl")
    with open(mf, "a", encoding="ascii") as fp:
        fp.write('{"tampered":true}\n')
    with pytest.raises(SnapshotCorruptError):
        open_manifest(repo, snap_id)


# -- manifest model -----------------------------------------------------

def test_unsafe_paths_rejected():
    for bad in ("..", "../x", "/abs", "a/../b", "a//b", "a/./b", ""):
        rec = {"p": __import__("base64").b64encode(os.fsencode(bad)).decode(),
               "k": "f", "m": 420, "at": 0, "mt": 0, "sz": 1,
               "x": [[0, 1, "a" * 64]]}
        with pytest.raises(SnapshotCorruptError):
            Entry.from_json(rec)


def test_overlapping_extents_rejected():
    rec = {"p": "Zg==", "k": "f", "m": 420, "at": 0, "mt": 0, "sz": 10,
           "x": [[0, 2, "a" * 64], [1, 2, "b" * 64]]}
    with pytest.raises(SnapshotCorruptError):
        Entry.from_json(rec)


def test_symlink_without_target_rejected():
    rec = {"p": "bGk=", "k": "l", "m": 0, "at": 0, "mt": 0}
    with pytest.raises(SnapshotCorruptError):
        Entry.from_json(rec)


# -- restore integration on a 9p-like filesystem ---------------------------

@pytest.mark.parametrize("strategy", ["in-place", "switch"])
def test_restore_in_workspace_filesystem(strategy):
    """Run a full restore in the workspace filesystem, which (under WSL) is
    9p and may lack RENAME_EXCHANGE.  Exercises the fallback swap path.

    Skips if the workspace root is not writable or is on the same tmpfs the
    other tests use (in which case this adds no coverage).
    """
    import shutil
    import tempfile

    root = os.environ.get("FSTREE_TEST_FS_ROOT") or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))
    )
    if not os.access(root, os.W_OK):
        pytest.skip(f"workspace {root} not writable")
    if os.stat(root).st_dev == os.stat(tempfile.gettempdir()).st_dev:
        pytest.skip("workspace and /tmp share a filesystem; no extra coverage")

    work = tempfile.mkdtemp(dir=root, prefix=".fstree-fs-")
    try:
        src = os.path.join(work, "src")
        write(os.path.join(src, "d", "f"), b"content", 0o640)
        write(os.path.join(src, "d", "g"), b"other", 0o600)
        repo = Repository.open(os.path.join(work, "store"), create=True)
        snap_id, manifest = create_snapshot(repo, src)
        dest = os.path.join(work, "dest")
        os.makedirs(dest)
        write(os.path.join(dest, "d", "f"), b"OLD", 0o644)
        Restorer(repo, manifest, snap_id=snap_id).run(
            dest, ["d"], strategy=strategy
        )
        assert open(os.path.join(dest, "d", "f"), "rb").read() == b"content"
        assert open(os.path.join(dest, "d", "g"), "rb").read() == b"other"
        assert stat.S_IMODE(os.stat(os.path.join(dest, "d", "f")).st_mode) == 0o640
    finally:
        shutil.rmtree(work, ignore_errors=True)
