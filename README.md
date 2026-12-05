# fstree-snapshot

Snapshot a file tree to a content-addressed store and restore it — a whole
tree, a single file, or a subtree — while preserving **hardlink relationships**,
**sparse extents**, and **file permissions**.  Restores are *resumable* after
an interruption and never overwrite a file that appeared in the destination
after the restore began.

Pure Python standard library; no third-party runtime dependencies.

## Why this is harder than `cp -a`

* **Hardlinks.**  A set of names sharing one inode must be recorded as a
  group, stored once, and re-linked at restore.  But one of those names may
  live *outside* the selected subtree, or the inode may have links the
  snapshot never saw.  Rewriting the file in place would corrupt every other
  name that links to it, so the restore replaces the **directory entry**,
  never the inode.
* **Sparse files.**  Copying a hole as zeros turns a 100 GiB sparse VM image
  into 100 GiB of real data.  Data runs are found with `SEEK_DATA`/`SEEK_HOLE`
  and only those bytes are read and stored; gaps are recreated as `ftruncate`
  holes.
* **Interruption.**  A restore can be killed at any instant.  It must be
  retryable without redoing everything and without ever clobbering
  someone else's work.
* **Selection.**  Restoring `docs/` must not disturb `unrelated/`, and must
  not drag in files the user did not ask to recover.

## Concepts

```
store/
  manifest.json                 store marker
  objects/<sha256>              chunk data (immutable, content-addressed)
  snapshots/<id>/manifest.jsonl NDJSON manifest + its sha256 + meta.json
  restores/<id>/journal.json    resumable restore journal
```

* An **extent** is a run of data reported by the filesystem, split into
  ≤1 MiB chunks.  A file is described as `(offset, length, sha256)` chunk
  records plus a total size.  Gaps between records are holes.
* A **manifest** is one NDJSON line per entry (path stored as base64 of raw
  bytes, so non-UTF-8 names round-trip), plus a header.  Its SHA-256 is
  recorded and verified on open.
* A **hardlink group** has one *owner* entry carrying the extents; members
  carry only `link_to` = the owner's path.

## Usage

```bash
# create a store, snapshot a tree
fstree-snapshot init  ./store
fstree-snapshot create ./store ./src

# incremental snapshot reusing unchanged chunks (nothing is re-read for
# files whose metadata is unchanged)
fstree-snapshot create ./store ./src --parent latest

fstree-snapshot list ./store

# what would a selective restore do?
fstree-snapshot plan ./store <id> ./dest --select docs/ --strategy switch

# compare space and visibility of the two strategies
fstree-snapshot compare ./store <id> ./dest --select docs/

# restore only docs/ (repeatable; --dry-run is equivalent to plan)
fstree-snapshot restore ./store <id> ./dest --select docs/ --strategy switch

# if that restore was interrupted, resume the same journal
fstree-snapshot restore ./store <id> ./dest --resume <restore-id>
fstree-snapshot restores ./store

# reclaim chunks no snapshot references
fstree-snapshot gc ./store --apply
```

## Restore strategies

Both strategies are implemented and tested; `compare` prints the estimates.

| | `in-place` | `switch` |
|---|---|---|
| Staging | a temp name beside each destination file | one staging tree on the destination filesystem |
| Peak extra space | the largest single inode | the whole selected payload (unique inodes) |
| Visibility | **progressive** — each repaired path appears immediately | **hidden** — destination unchanged until the swap |
| Commit | one atomic no-clobber / inode-replacing rename per path | atomic `renameat2(RENAME_EXCHANGE)` per selection root, or a checked rename where unsupported |
| On abort | completed repairs stay; journal resumes the rest | staging tree retained; journal resumes build or commit |
| External hardlinks | preserved (entry replaced, inode untouched) | preserved |

`in-place` is the right choice when space is tight or partial availability is
acceptable.  `switch` is the right choice when the destination must never be
observed half-restored, at the cost of holding a full copy until commit.

Where the filesystem lacks `RENAME_EXCHANGE` (e.g. 9p under WSL), `switch`
falls back to check-then-rename; the baseline is re-verified immediately
before, narrowing the race window but not eliminating it.  On any filesystem
supporting `renameat2`, the swap is atomic.

## Safety model

When a restore starts, every destination path it may touch gets a **baseline**
record (device, inode, mode, size, mtime, ctime).  Before any path is installed
— and again on resume — the current state must equal the baseline, except:

* a path this restore already installed is matched by **inode identity**;
* an entry installed but not yet journaled in a crash window is adopted only
  if its **content verifiably equals the snapshot** (and it existed at
  baseline — a name absent from the baseline is never adopted);
* a directory whose timestamps changed because we filled it is accepted only
  if **every child is expected or already installed**; a stranger aborts.

Consequences:

* A file created *after* the restore began is never overwritten.  It is
  reported as a conflict and the restore aborts with its journal intact.
* A hardlink with names outside the selection keeps its old data; only the
  selected name is pointed at fresh content.
* Restoring an identical tree is idempotent.

Paths in manifests are validated on read (no absolute paths, no `.`/`..`
components), and every chunk is SHA-256 verified on restore unless
`verify_objects=False`.

## Known limitations

* Extended attributes and ACLs are **not** recorded (mode, owner where
  permitted, and timestamps are).
* Ownership changes require privilege; unprivileged restores keep the current
  owner and emit a warning rather than failing.
* Sockets cannot be recreated from a manifest; such entries raise an error.
  Device nodes are recreated only with privilege.
* `switch` staging must live on the same filesystem as the destination for
  renames to be atomic and copy-free; the code picks a suitable directory
  automatically and accepts `--staging`.

## Testing

```bash
python -m pytest tests/ -q
```

The suite covers metadata round-trips, hardlink grouping and external-link
preservation, multi-hole sparse files, incremental reuse, subtree selection,
both strategies, crash/resume mid-build and mid-commit, no-clobber of
post-baseline files, corruption detection, and the no-`RENAME_EXCHANGE`
fallback path.
