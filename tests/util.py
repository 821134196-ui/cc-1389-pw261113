"""Shared fixtures: source tree builder, store, and block-usage helpers."""

import os
import stat


def write(path, data=b"", mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fp:
        fp.write(data)
    if mode is not None:
        os.chmod(path, mode)


def sparse(path, head=b"head", tail=b"tail", hole=1 << 20):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fp:
        fp.write(head)
        fp.seek(hole)
        fp.write(tail)


def tree(root):
    """Return {relpath: (kind, mode, nlink, size)} for a tree."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            st = os.lstat(full)
            kind = "d" if stat.S_ISDIR(st.st_mode) else (
                "f" if stat.S_ISREG(st.st_mode) else (
                    "l" if stat.S_ISLNK(st.st_mode) else "?"
                )
            )
            out[rel] = (kind, st.st_mode & 0o7777, st.st_nlink, st.st_size)
    return out


def inode(path):
    st = os.lstat(path)
    return (st.st_dev, st.st_ino)
