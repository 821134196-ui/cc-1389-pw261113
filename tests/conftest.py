import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tests.util import sparse, write


@pytest.fixture
def sample_tree(tmp_path):
    """A source tree covering the interesting cases."""
    src = tmp_path / "src"
    write(str(src / "docs" / "guide.txt"), b"guide\n", 0o640)
    write(str(src / "docs" / "notes.md"), b"notes\n", 0o600)
    write(str(src / "bin" / "run.sh"), b"#!/bin/sh\necho hi\n", 0o755)
    write(str(src / "empty"), b"", 0o644)
    sparse(str(src / "data" / "blob.bin"))
    a = src / "links" / "a"
    write(str(a), b"shared content\n", 0o644)
    os.makedirs(str(src / "links"), exist_ok=True)
    os.link(str(a), str(src / "links" / "b"))
    os.symlink("../docs/guide.txt", str(src / "links" / "to-guide"))
    os.makedirs(str(src / "sub"), exist_ok=True)
    os.chmod(str(src / "sub"), 0o750)
    return str(src)
