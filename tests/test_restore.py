"""Restore: subtree selection, hardlink semantics, no-clobber, resume,
and the two strategies."""

import os

import pytest

from fstree_snapshot.errors import RestoreError
from fstree_snapshot.restore import Planner, compare_strategies
from fstree_snapshot.restorer import Journal, Restorer
from fstree_snapshot.snapshot import create_snapshot
from fstree_snapshot.store import Repository

from .util import inode, tree, write


@pytest.fixture
def snap(tmp_path, sample_tree):
    repo = Repository.open(str(tmp_path / "store"), create=True)
    sid, manifest = create_snapshot(repo, sample_tree)
    return repo, sid, manifest


def restore(repo, sid, manifest, dest, selections, strategy):
    return Restorer(repo, manifest, snap_id=sid).run(str(dest), selections, strategy=strategy)


@pytest.mark.parametrize("strategy", ["in-place", "switch"])
def test_full_restore_matches_source(tmp_path, snap, strategy):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    restore(repo, sid, manifest, dest, [], strategy)
    assert tree(str(dest)) == tree(manifest.root)


@pytest.mark.parametrize("strategy", ["in-place", "switch"])
def test_subtree_selection_restores_only_that_subtree(tmp_path, snap, strategy):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    write(str(dest / "keep.txt"), b"untouched")
    write(str(dest / "docs" / "notes.md"), b"OLD NOTES")
    restore(repo, sid, manifest, dest, ["docs/notes.md"], strategy)
    assert (dest / "docs" / "notes.md").read_bytes() == b"notes\n"
    assert (dest / "keep.txt").read_bytes() == b"untouched"
    # nothing outside the selection was created
    assert not (dest / "bin").exists()
    assert not (dest / "links").exists()
    assert not (dest / "data").exists()


def test_selection_of_directory_restores_descendants(tmp_path, snap):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    restore(repo, sid, manifest, dest, ["links"], "in-place")
    assert (dest / "links" / "a").read_bytes() == b"shared content\n"
    assert (dest / "links" / "to-guide").is_symlink()
    assert not (dest / "docs").exists()


def test_hardlink_pair_recreated_when_both_selected(tmp_path, snap):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    restore(repo, sid, manifest, dest, ["links"], "switch")
    assert inode(str(dest / "links" / "a")) == inode(str(dest / "links" / "b"))


def test_hardlink_member_materialised_when_owner_outside_selection(tmp_path, snap):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    # Only b is selected; a is outside, so b cannot link to it and must be
    # a real independent file.
    restore(repo, sid, manifest, dest, ["links/b"], "in-place")
    assert (dest / "links" / "b").read_bytes() == b"shared content\n"
    assert not (dest / "links" / "a").exists()
    st = os.lstat(str(dest / "links" / "b"))
    assert st.st_nlink == 1


@pytest.mark.parametrize("strategy", ["in-place", "switch"])
def test_external_hardlink_preserved(tmp_path, snap, strategy):
    """A name inside the restore target also has a link outside it: restoring
    must replace the directory entry, not mutate the shared inode."""
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    write(str(dest / "docs" / "guide.txt"), b"PRE-EXISTING")
    os.link(str(dest / "docs" / "guide.txt"), str(tmp_path / "outside"))
    before = inode(str(tmp_path / "outside"))
    restore(repo, sid, manifest, dest, ["docs/guide.txt"], strategy)
    # destination now matches the snapshot
    assert (dest / "docs" / "guide.txt").read_bytes() == b"guide\n"
    # the outside link kept the original inode and its old content
    assert inode(str(tmp_path / "outside")) == before
    assert (tmp_path / "outside").read_bytes() == b"PRE-EXISTING"
    assert inode(str(dest / "docs" / "guide.txt")) != before


@pytest.mark.parametrize("strategy", ["in-place", "switch"])
def test_no_clobber_of_file_created_after_baseline(
    tmp_path, snap, strategy, monkeypatch
):
    """A file that appears *during* the restore, at a name that was absent
    from the baseline, is never overwritten."""
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    # Existing directory so the switch strategy takes the swap path, which
    # must notice the newcomer before replacing anything.
    write(str(dest / "docs" / "notes.md"), b"OLD NOTES")

    from fstree_snapshot.restorer import _Executor

    original = _Executor._build_entry
    injected = {"done": False}

    def inject_competitor(self, action, path, **kw):
        original(self, action, path, **kw)
        if not injected["done"]:
            injected["done"] = True
            write(str(dest / "docs" / "guide.txt"), b"NEW-COMPETITOR")

    monkeypatch.setattr(_Executor, "_build_entry", inject_competitor)
    journal = None
    try:
        journal = restore(repo, sid, manifest, dest, ["docs"], strategy)
    except RestoreError:
        # switch aborts because the newcomer sits inside the directory it
        # would swap; in-place may abort at the occupied name.
        journal = Journal.load(
            repo,
            max(
                (d for d in os.listdir(repo.restores)
                 if os.path.isfile(os.path.join(repo.restores, d, "journal.json"))),
                key=lambda d: os.stat(
                    os.path.join(repo.restores, d, "journal.json")).st_mtime,
            ),
        )
    assert (dest / "docs" / "guide.txt").read_bytes() == b"NEW-COMPETITOR"
    # Resume must also refuse: the competitor is at a name absent from the
    # journal's baseline, so it is never adopted or overwritten.
    monkeypatch.setattr(_Executor, "_build_entry", original)
    with pytest.raises(RestoreError):
        Restorer(repo, manifest, snap_id=sid).run(
            str(dest), [], strategy=strategy, journal_id=journal.id
        )
    assert (dest / "docs" / "guide.txt").read_bytes() == b"NEW-COMPETITOR"


def test_baseline_absent_name_is_never_reused(tmp_path, snap):
    """A file created after the restore began must not be mistaken for the
    restore's own output, even if its bytes match."""
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    # Run a partial restore so a journal + baseline exists.
    plan = Planner(manifest, str(dest), strategy="switch").plan([])
    baseline = {a.path: a.baseline for a in plan.actions}
    assert baseline["docs/guide.txt"]["exists"] is False
    # The competing file has exactly the snapshot's bytes.
    write(str(dest / "docs" / "guide.txt"), manifest.entries["docs/guide.txt"].size * b"g" and b"guide\n")
    replanned = Planner(manifest, str(dest), strategy="switch").plan(
        [], baselines=baseline
    )
    action = next(a for a in replanned.actions if a.path == "docs/guide.txt")
    assert action.need != "conflict", "planner alone cannot know whose file it is"
    # The executor decides: baseline-absent + not adoptable (baseline says
    # absent) => refuse.
    from fstree_snapshot.restorer import _Executor, Journal

    journal = Journal.create(
        repo,
        {
            "version": 1, "snap_id": sid, "dest_root": str(dest),
            "selections": [], "strategy": "switch", "phase": "planned",
            "created_ns": 0, "baselines": baseline, "staging_root": "",
            "build_complete": False, "staging_paths": {}, "actions": {},
        },
    )
    ex = _Executor(repo, manifest, replanned, journal, True)
    with pytest.raises(RestoreError):
        ex._verify(action)
    assert (dest / "docs" / "guide.txt").read_bytes() == b"guide\n"


def test_switch_is_atomic_for_directory_selection(tmp_path, snap):
    """Before the commit, the destination is byte-for-byte unchanged."""
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    write(str(dest / "docs" / "guide.txt"), b"OLD")
    plan = Planner(manifest, str(dest), strategy="switch").plan(["docs"])
    # build the staging tree by hand, then verify destination still says OLD
    from fstree_snapshot.restorer import _Executor

    journal = Journal.create(
        repo,
        {
            "version": 1,
            "snap_id": sid,
            "dest_root": str(dest),
            "selections": plan.selections,
            "strategy": "switch",
            "phase": "planned",
            "created_ns": 0,
            "baselines": {a.path: a.baseline for a in plan.actions},
            "staging_root": os.path.join(repo.restores, "x", "staging"),
            "build_complete": False,
            "staging_paths": {},
            "actions": {},
        },
    )
    journal.data["staging_root"] = os.path.join(str(tmp_path), "stage")
    ex = _Executor(repo, manifest, plan, journal, True)
    build = os.path.join(journal.data["staging_root"], "b")
    ex._build(build, {"docs"})
    assert (dest / "docs" / "guide.txt").read_bytes() == b"OLD"
    assert open(os.path.join(build, "docs", "guide.txt"), "rb").read() == b"guide\n"
    ex._commit(build)
    assert (dest / "docs" / "guide.txt").read_bytes() == b"guide\n"


def test_resume_inplace_after_crash_midway(tmp_path, snap, monkeypatch):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    crashes = {"n": 0}

    original = Journal.record

    def crash_after_three(self, path, state, **extra):
        result = original(self, path, state, **extra)
        if state == "done":
            crashes["n"] += 1
            if crashes["n"] == 3:
                raise KeyboardInterrupt("simulated crash")
        return result

    monkeypatch.setattr(Journal, "record", crash_after_three)
    with pytest.raises(KeyboardInterrupt):
        restore(repo, sid, manifest, dest, [], "in-place")
    monkeypatch.setattr(Journal, "record", original)

    journals = [d for d in os.listdir(repo.restores) if os.path.exists(
        os.path.join(repo.restores, d, "journal.json"))]
    jid = max(journals, key=lambda d: os.stat(
        os.path.join(repo.restores, d, "journal.json")).st_mtime)
    resumed = Restorer(repo, manifest, snap_id=sid).run(
        str(dest), [], strategy="in-place", journal_id=jid
    )
    assert resumed.data["phase"] == "done"
    assert tree(str(dest)) == tree(manifest.root)


def test_resume_switch_after_crash_during_commit(tmp_path, snap, monkeypatch):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    original = Journal.record
    crashes = {"n": 0}

    def crash_during_commit(self, path, state, **extra):
        result = original(self, path, state, **extra)
        if state == "done" and self.data.get("build_complete"):
            crashes["n"] += 1
            if crashes["n"] == 2:
                raise KeyboardInterrupt("simulated commit crash")
        return result

    monkeypatch.setattr(Journal, "record", crash_during_commit)
    with pytest.raises(KeyboardInterrupt):
        restore(repo, sid, manifest, dest, [], "switch")
    monkeypatch.setattr(Journal, "record", original)

    journals = [d for d in os.listdir(repo.restores) if os.path.exists(
        os.path.join(repo.restores, d, "journal.json"))]
    jid = max(journals, key=lambda d: os.stat(
        os.path.join(repo.restores, d, "journal.json")).st_mtime)
    journal = Journal.load(repo, jid)
    assert journal.data["phase"] == "aborted"
    resumed = Restorer(repo, manifest, snap_id=sid).run(
        str(dest), [], strategy="switch", journal_id=jid
    )
    assert resumed.data["phase"] == "done"
    assert tree(str(dest)) == tree(manifest.root)


def test_resume_refuses_if_destination_changed(tmp_path, snap):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    original = Journal.record
    try:
        with pytest.raises(KeyboardInterrupt):
            def crash(self, path, state, **extra):
                original(self, path, state, **extra)
                if state == "done" and path == "docs/guide.txt":
                    raise KeyboardInterrupt()

            Journal.record = crash
            restore(repo, sid, manifest, dest, [], "in-place")
    finally:
        Journal.record = original
    jid = max(
        (d for d in os.listdir(repo.restores) if os.path.isdir(os.path.join(repo.restores, d))),
        key=lambda d: os.stat(os.path.join(repo.restores, d, "journal.json")).st_mtime,
    )
    # An unrelated, not-yet-restored file is tampered with.
    write(str(dest / "docs" / "notes.md"), b"TAMPERED")
    with pytest.raises(RestoreError):
        Restorer(repo, manifest, snap_id=sid).run(
            str(dest), [], strategy="in-place", journal_id=jid
        )
    assert (dest / "docs" / "notes.md").read_bytes() == b"TAMPERED"


def test_compare_reports_space_and_visibility(tmp_path, snap):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    from fstree_snapshot.restore import Planner

    inplace = Planner(manifest, str(dest), strategy="in-place").plan([])
    switch = Planner(manifest, str(dest), strategy="switch").plan([])
    result = compare_strategies(inplace, switch)
    assert result["switch"]["peak_extra_bytes"] >= result["in-place"]["peak_extra_bytes"]
    assert "progressive" in result["in-place"]["visibility"]
    assert "hidden" in result["switch"]["visibility"]


def test_compare_counts_hardlinks_once(tmp_path):
    src = tmp_path / "src"
    write(str(src / "big"), b"x" * 4096)
    os.makedirs(str(src), exist_ok=True)
    for i in range(4):
        os.link(str(src / "big"), str(src / f"link{i}"))
    write(str(src / "small"), b"y" * 8)
    repo = Repository.open(str(tmp_path / "store"), create=True)
    sid, manifest = create_snapshot(repo, str(src))
    dest = tmp_path / "dest"
    dest.mkdir()
    from fstree_snapshot.restore import Planner

    inplace = Planner(manifest, str(dest), strategy="in-place").plan([])
    switch = Planner(manifest, str(dest), strategy="switch").plan([])
    result = compare_strategies(inplace, switch)
    # 5 names but 2 inodes: switching needs 4104 bytes, not 5*4096.
    assert result["switch"]["inodes_to_write"] == 2
    assert result["switch"]["peak_extra_bytes"] == 4096 + 8
    assert result["in-place"]["peak_extra_bytes"] == 4096
    assert (
        result["delta"]["extra_peak_bytes_switch_minus_inplace"]
        == 8
    )


def test_ancestor_that_is_a_file_is_a_conflict(tmp_path, snap):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    write(str(dest / "docs"), b"blocker")
    with pytest.raises(RestoreError):
        restore(repo, sid, manifest, dest, ["docs/guide.txt"], "switch")
    assert (dest / "docs").read_bytes() == b"blocker"


def test_non_utf8_filenames_roundtrip(tmp_path):
    src = tmp_path / "src"
    os.makedirs(str(src))
    raw = b"bad-\xff\xfe-name"
    path = os.path.join(str(src).encode(), raw)
    with open(path, "wb") as fp:
        fp.write(b"payload")
    repo = Repository.open(str(tmp_path / "store"), create=True)
    sid, manifest = create_snapshot(repo, str(src))
    assert len(manifest.entries) == 2  # root + one file
    dest = tmp_path / "dest"
    dest.mkdir()
    Restorer(repo, manifest, snap_id=sid).run(str(dest), [], strategy="in-place")
    landed = os.path.join(str(dest).encode(), raw)
    assert os.path.isfile(landed)
    with open(landed, "rb") as fp:
        assert fp.read() == b"payload"


def test_resume_revalidates_pending_units_after_subordinate_appears(
    tmp_path, snap, monkeypatch
):
    """A crash mid-commit, then someone creates a file inside a unit that has
    not been swapped yet.  Resuming must not swap that unit (which would
    delete the newcomer)."""
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    write(str(dest / "docs" / "notes.md"), b"OLD")  # docs will be a unit
    write(str(dest / "bin" / "run.sh"), b"OLD")     # bin will be a unit
    original = Journal.record
    crashes = {"n": 0}

    def crash_during_commit(self, path, state, **extra):
        result = original(self, path, state, **extra)
        if state == "done" and self.data.get("build_complete"):
            crashes["n"] += 1
            if crashes["n"] == 1:
                raise KeyboardInterrupt("crash after first unit committed")
        return result

    monkeypatch.setattr(Journal, "record", crash_during_commit)
    with pytest.raises(KeyboardInterrupt):
        restore(repo, sid, manifest, dest, [], "switch")
    monkeypatch.setattr(Journal, "record", original)
    jid = max(
        (d for d in os.listdir(repo.restores)
         if os.path.isfile(os.path.join(repo.restores, d, "journal.json"))),
        key=lambda d: os.stat(
            os.path.join(repo.restores, d, "journal.json")).st_mtime,
    )
    journal = Journal.load(repo, jid)
    done = {p for p, r in journal.data["actions"].items() if r.get("state") == "done"}
    pending = [
        p for p in ("bin", "data", "docs", "empty", "links")
        if manifest.entries[p].is_dir and p not in done
    ]
    assert pending, "the crash must leave at least one unit uncommitted"
    target = pending[0]
    write(str(dest / target / "newcomer.txt"), b"LATER")
    with pytest.raises(RestoreError):
        Restorer(repo, manifest, snap_id=sid).run(
            str(dest), [], strategy="switch", journal_id=jid
        )
    assert (dest / target / "newcomer.txt").read_bytes() == b"LATER"


def test_conflicts_detected_before_any_write(tmp_path, snap):
    repo, sid, manifest = snap
    dest = tmp_path / "dest"
    dest.mkdir()
    # A regular file occupies a path the snapshot says is a directory.
    write(str(dest / "docs"), b"i am not a directory")
    with pytest.raises(RestoreError):
        restore(repo, sid, manifest, dest, [], "in-place")
    assert (dest / "docs").read_bytes() == b"i am not a directory"
    # nothing else was written
    assert not (dest / "bin").exists()
