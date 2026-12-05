"""Snapshot creation: metadata, hardlinks, sparseness, incrementality."""

import os

from fstree_snapshot.snapshot import create_snapshot
from fstree_snapshot.store import Repository

from .util import sparse, tree, write


def _snapshot(tmp_path, source, **kw):
    root = str(tmp_path / "store")
    repo = Repository.open(root, create=not os.path.exists(root))
    snap_id, manifest = create_snapshot(repo, source, **kw)
    return repo, snap_id, manifest


def _first_snapshot(tmp_path, source):
    return _snapshot(tmp_path, source)


def test_captures_modes_and_types(tmp_path, sample_tree):
    repo, sid, manifest = _snapshot(tmp_path, sample_tree)

    assert manifest.entries["docs/guide.txt"].mode == 0o640
    assert manifest.entries["bin/run.sh"].mode == 0o755
    assert manifest.entries["sub"].mode == 0o750
    assert manifest.entries["links/to-guide"].symlink_target == "../docs/guide.txt"
    assert manifest.entries["empty"].size == 0
    # root directory itself is recorded
    assert manifest.entries[""].kind == "d"


def test_hardlinks_share_one_owner(tmp_path, sample_tree):
    repo, sid, manifest = _snapshot(tmp_path, sample_tree)
    a = manifest.entries["links/a"]
    b = manifest.entries["links/b"]
    assert a.extents.chunks, "owner carries the data"
    assert b.link_to == "links/a"
    assert b.extents.chunks == ()
    # stored_bytes counts each unique chunk once, so a hardlinked name adds
    # nothing: the size equals the sum of unique chunk lengths.
    assert manifest.stored_bytes() == sum(
        c[1] for c in {c[2]: c for e in manifest.entries.values() for c in e.extents.chunks}.values()
    )


def test_sparse_extents_detected(tmp_path):
    src = tmp_path / "src"
    sparse(src / "sparse.bin", head=b"HEAD", tail=b"TAIL", hole=8 << 20)
    repo, sid, manifest = _snapshot(tmp_path, str(src))
    entry = manifest.entries["sparse.bin"]
    assert entry.size == (8 << 20) + 4
    # Only the two data runs were read, not the 8 MiB hole.
    assert all(c[1] <= 4096 for c in entry.extents.chunks)
    assert repo.read_object(entry.extents.chunks[0][2]) == b"HEAD" + b"\x00" * 4092
    assert repo.read_object(entry.extents.chunks[-1][2]) == b"TAIL"
    assert manifest.stats["holes_bytes"] >= (8 << 20) - 8192


def test_chunks_are_content_addressed(tmp_path):
    src = tmp_path / "src"
    write(src / "one", b"same bytes")
    write(src / "two", b"same bytes")
    repo, sid, manifest = _snapshot(tmp_path, str(src))
    digests = {c[2] for c in manifest.entries["one"].extents.chunks}
    digests |= {c[2] for c in manifest.entries["two"].extents.chunks}
    assert len(digests) == 1
    assert manifest.stats["new_objects"] == 1
    # one object on disk, not two
    assert len(os.listdir(repo.objects)) == 1


def test_incremental_reuse_reads_nothing_for_unchanged_files(tmp_path):
    src = tmp_path / "src"
    write(src / "a.txt", b"alpha")
    write(src / "b.txt", b"beta")
    repo, first_id, first = _snapshot(tmp_path, str(src))
    # Mutate one file only, after making it distinct in size/mtime.
    write(src / "a.txt", b"ALPHA-CHANGED")
    os.utime(src / "b.txt", ns=(first.entries["b.txt"].atime_ns, first.entries["b.txt"].mtime_ns))

    snap = _snapshot(tmp_path, str(src), parent_id=first_id)[2]
    assert snap.parent == first_id
    assert snap.entries["b.txt"].extents == first.entries["b.txt"].extents
    assert snap.stats["bytes_stored"] < snap.stats["bytes_total"]
    assert snap.entries["a.txt"].extents != first.entries["a.txt"].extents


def test_restore_roundtrip_equality(tmp_path, sample_tree):
    repo, sid, manifest = _snapshot(tmp_path, sample_tree)
    from fstree_snapshot.restorer import Restorer

    dest = tmp_path / "dest"
    dest.mkdir()
    Restorer(repo, manifest, snap_id=sid).run(
        str(dest), [], strategy="in-place"
    )
    want = tree(sample_tree)
    got = tree(str(dest))
    assert got == want, (got, want)
