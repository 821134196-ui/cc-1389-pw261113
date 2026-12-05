"""Manifest data model and serialization.

A manifest is a newline-delimited JSON document: the first line is a header,
every following line is one entry.  Paths are stored as base64 of the raw bytes
returned by ``os.fsencode`` so that non-UTF-8 names round-trip exactly.  File
contents are never inline: each extent points at a SHA-256-addressed chunk in
the object store.

Extents are the *data* runs reported by ``SEEK_DATA``/``SEEK_HOLE``, split into
chunks of at most ``MAX_CHUNK`` bytes.  Gaps between extents are holes and are
recreated as holes, which is how sparse files stay sparse.
"""

from __future__ import annotations

import base64
import json
import os
import stat
from dataclasses import dataclass, field
from typing import Iterable

from .errors import SnapshotCorruptError

FORMAT = "fstree-snapshot/1"
KIND_OF_MODE = {
    stat.S_IFREG: "f",
    stat.S_IFDIR: "d",
    stat.S_IFLNK: "l",
    stat.S_IFIFO: "p",
    stat.S_IFSOCK: "s",
    stat.S_IFCHR: "c",
    stat.S_IFBLK: "b",
}
KIND_TO_IFMT = {v: k for k, v in KIND_OF_MODE.items()}

HEX = frozenset("0123456789abcdef")


def b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def b64d(text: str) -> bytes:
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except Exception as exc:  # noqa: BLE001 - any decode failure is corruption
        raise SnapshotCorruptError(f"invalid base64 path/target: {exc}") from exc


def path_to_text(path: str) -> str:
    return b64e(os.fsencode(path))


def text_to_path(text: str) -> str:
    return os.fsdecode(b64d(text))


def path_key(path: str) -> bytes:
    return os.fsencode(path)


@dataclass(frozen=True)
class Extent:
    """A contiguous run of chunk records describing stored data."""

    chunks: tuple[tuple[int, int, str], ...] = ()  # (offset, length, sha256)

    @property
    def length(self) -> int:
        return sum(c[1] for c in self.chunks)

    def to_json(self) -> list:
        return [list(c) for c in self.chunks]

    @classmethod
    def from_json(cls, raw) -> "Extent":
        return cls(tuple(_chunk_from_json(c) for c in raw))


def _chunk_from_json(raw) -> tuple[int, int, str]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise SnapshotCorruptError(f"bad chunk record: {raw!r}")
    off, length, digest = raw
    if not isinstance(off, int) or not isinstance(length, int) or length <= 0:
        raise SnapshotCorruptError(f"bad chunk offset/length: {raw!r}")
    if not isinstance(digest, str) or len(digest) != 64 or not set(digest) <= HEX:
        raise SnapshotCorruptError(f"bad chunk digest: {raw!r}")
    return (off, length, digest)


def validate_relpath(path: str, *, allow_empty: bool = False) -> str:
    """Reject absolute paths and any component that could escape a root."""
    if path == "":
        if allow_empty:
            return path
        raise SnapshotCorruptError("empty path in manifest")
    if path.startswith("/") or "\x00" in path:
        raise SnapshotCorruptError(f"unsafe path in manifest: {path!r}")
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise SnapshotCorruptError(f"unsafe path in manifest: {path!r}")
    return path


@dataclass
class Entry:
    path: str  # relative POSIX-style path, os.fsdecode form
    kind: str
    mode: int = 0o755  # permission bits incl. setuid/sgid/sticky
    uid: int = -1
    gid: int = -1
    atime_ns: int = 0
    mtime_ns: int = 0
    size: int = 0
    extents: Extent = field(default_factory=Extent)
    #: path of the entry that owns the inode for hardlink groups (None if unique)
    link_to: str | None = None
    symlink_target: str | None = None
    rdev: tuple[int, int] | None = None
    #: (dev, ino) captured at snapshot time -- informational only, never
    #: trusted at restore time (inode numbers are not portable).
    inode: tuple[int, int] | None = None

    @property
    def is_dir(self) -> bool:
        return self.kind == "d"

    @property
    def is_file(self) -> bool:
        return self.kind == "f"

    @property
    def is_symlink(self) -> bool:
        return self.kind == "l"

    def to_json(self) -> dict:
        rec: dict = {
            "p": path_to_text(self.path),
            "k": self.kind,
            "m": self.mode,
            "at": self.atime_ns,
            "mt": self.mtime_ns,
        }
        if self.uid >= 0:
            rec["u"] = self.uid
        if self.gid >= 0:
            rec["g"] = self.gid
        if self.kind == "f":
            rec["sz"] = self.size
            if self.extents.chunks:
                rec["x"] = self.extents.to_json()
        if self.link_to is not None:
            rec["lk"] = path_to_text(self.link_to)
        if self.symlink_target is not None:
            rec["bt"] = b64e(os.fsencode(self.symlink_target))
        if self.rdev is not None:
            rec["rdev"] = list(self.rdev)
        if self.inode is not None:
            rec["inode"] = list(self.inode)
        return rec

    @classmethod
    def from_json(cls, rec: dict) -> "Entry":
        try:
            path = text_to_path(rec["p"])
            kind = rec["k"]
            mode = int(rec["m"])
            at = int(rec["at"])
            mt = int(rec["mt"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SnapshotCorruptError(f"bad entry header: {rec!r}") from exc
        if kind not in KIND_TO_IFMT:
            raise SnapshotCorruptError(f"bad entry kind: {kind!r}")
        validate_relpath(path, allow_empty=(kind == "d"))
        link_to = text_to_path(rec["lk"]) if "lk" in rec else None
        if link_to is not None:
            validate_relpath(link_to)
        target = None
        if kind == "l":
            raw = rec.get("bt")
            if not isinstance(raw, str):
                raise SnapshotCorruptError(f"symlink without target: {path!r}")
            target = os.fsdecode(b64d(raw))
            if "\x00" in target:
                raise SnapshotCorruptError(f"symlink target contains NUL: {path!r}")
        extents = Extent.from_json(rec.get("x") or [])
        size = int(rec.get("sz", 0))
        if kind != "f" and size:
            raise SnapshotCorruptError(f"non-file entry has size: {path!r}")
        _validate_extent_layout(path, extents, size)
        return cls(
            path=path,
            kind=kind,
            mode=mode,
            uid=int(rec.get("u", -1)),
            gid=int(rec.get("g", -1)),
            atime_ns=at,
            mtime_ns=mt,
            size=size,
            extents=extents,
            link_to=link_to,
            symlink_target=target,
            rdev=tuple(rec["rdev"]) if rec.get("rdev") else None,
            inode=tuple(rec["inode"]) if rec.get("inode") else None,
        )


def _validate_extent_layout(path: str, extents: Extent, size: int) -> None:
    prev_end = -1
    for off, length, _digest in extents.chunks:
        if off < prev_end:
            raise SnapshotCorruptError(f"overlapping chunks for {path!r}")
        if size and off + length > size:
            raise SnapshotCorruptError(f"chunk past end of file for {path!r}")
        prev_end = off + length


@dataclass
class Manifest:
    entries: dict[str, Entry]
    created_ns: int = 0
    root: str = "/"
    #: id of the snapshot this one was diffed against, if any
    parent: str | None = None
    #: per-entry reuse decision from an incremental run (path -> base path)
    reused_from: dict[str, str] = field(default_factory=dict)
    stats: dict = field(default_factory=dict)

    def sorted_entries(self) -> Iterable[Entry]:
        return (self.entries[k] for k in sorted(self.entries, key=path_key))

    def regular_files(self) -> Iterable[Entry]:
        return (e for e in self.sorted_entries() if e.is_file)

    def hardlink_groups(self) -> dict[str, list[Entry]]:
        groups: dict[str, list[Entry]] = {}
        for entry in self.entries.values():
            if entry.link_to is not None:
                groups.setdefault(entry.link_to, []).append(entry)
        return groups

    def logical_size(self) -> int:
        return sum(e.size for e in self.entries.values() if e.is_file)

    def stored_bytes(self) -> int:
        """Unique data bytes referenced by this manifest."""
        seen: set[str] = set()
        total = 0
        for entry in self.entries.values():
            for _off, length, digest in entry.extents.chunks:
                if digest not in seen:
                    seen.add(digest)
                    total += length
        return total


def write_manifest(manifest: Manifest, fp) -> str:
    """Write manifest to a binary file object, returning the hex digest."""
    import hashlib

    h = hashlib.sha256()
    header = {
        "format": FORMAT,
        "created_ns": manifest.created_ns,
        "root": manifest.root,
        "parent": manifest.parent,
        "stats": manifest.stats,
        "reused_from": manifest.reused_from,
    }
    _emit(fp, h, header)
    for entry in manifest.sorted_entries():
        _emit(fp, h, entry.to_json())
    return h.hexdigest()


def _emit(fp, hasher, obj) -> None:
    line = json.dumps(obj, separators=(",", ":"), ensure_ascii=True) + "\n"
    data = line.encode("ascii")
    hasher.update(data)
    fp.write(data)


def read_manifest(fp) -> tuple[Manifest, str]:
    """Parse a manifest from a binary file object; verify structural integrity."""
    import hashlib

    h = hashlib.sha256()
    header = None
    entries: dict[str, Entry] = {}
    for lineno, raw in enumerate(fp, 1):
        h.update(raw)
        try:
            text = raw.decode("ascii")
            obj = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SnapshotCorruptError(f"manifest line {lineno}: {exc}") from exc
        if lineno == 1:
            if not isinstance(obj, dict) or obj.get("format") != FORMAT:
                raise SnapshotCorruptError("not a fstree-snapshot manifest")
            header = obj
            continue
        try:
            entry = Entry.from_json(obj)
        except SnapshotCorruptError as exc:
            raise SnapshotCorruptError(f"manifest line {lineno}: {exc}") from exc
        if entry.path in entries:
            raise SnapshotCorruptError(f"duplicate manifest path: {entry.path!r}")
        entries[entry.path] = entry
    if header is None:
        raise SnapshotCorruptError("empty manifest")
    _check_link_targets(entries)
    manifest = Manifest(
        entries=entries,
        created_ns=int(header.get("created_ns", 0)),
        root=header.get("root", "/"),
        parent=header.get("parent"),
        reused_from=header.get("reused_from") or {},
        stats=header.get("stats") or {},
    )
    return manifest, h.hexdigest()


def _check_link_targets(entries: dict[str, Entry]) -> None:
    for path, entry in entries.items():
        if entry.link_to is None:
            continue
        if entry.link_to == path:
            raise SnapshotCorruptError(f"entry links to itself: {path!r}")
        owner = entries.get(entry.link_to)
        if owner is None:
            raise SnapshotCorruptError(f"hardlink target missing: {entry.link_to!r}")
        if not owner.is_file:
            raise SnapshotCorruptError(f"hardlink target is not a file: {entry.link_to!r}")
        if owner.link_to is not None:
            raise SnapshotCorruptError(
                f"hardlink chain not flattened for {path!r} -> {entry.link_to!r}"
            )
