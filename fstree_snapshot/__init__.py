"""Incremental file-tree snapshots with hardlink, sparse-extent and permission
preservation, selective subtree restore, and resumable non-destructive recovery.

Public entry points live in :mod:`fstree_snapshot.cli`.  The package deliberately
depends only on the Python standard library so it can run on a bare recovery
image.
"""

from .errors import SnapshotError, SnapshotCorruptError, SnapshotUnsupportedError, RestoreError
from .model import Entry, Extent, Manifest
from .snapshot import Snapshotter, create_snapshot, open_manifest
from .restore import RestorePlan, Planner
from .restorer import Restorer, Journal

__all__ = [
    "SnapshotError",
    "SnapshotCorruptError",
    "SnapshotUnsupportedError",
    "RestoreError",
    "Entry",
    "Extent",
    "Manifest",
    "Snapshotter",
    "create_snapshot",
    "open_manifest",
    "RestorePlan",
    "Planner",
    "Restorer",
    "Journal",
]

__version__ = "1.0.0"
