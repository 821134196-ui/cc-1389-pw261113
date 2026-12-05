"""Exception hierarchy.  A caller can distinguish "the snapshot store is
damaged" from "the restore was asked to do something unsafe"."""


class SnapshotError(Exception):
    """Base class for all non-recoverable tool errors."""


class SnapshotCorruptError(SnapshotError):
    """The store or manifest failed an integrity check."""


class SnapshotUnsupportedError(SnapshotError):
    """The current filesystem cannot represent something the snapshot holds."""


class RestoreError(SnapshotError):
    """A restore could not proceed."""


class RestoreAborted(RestoreError):
    """A restore was interrupted.  Its on-disk state is resumable."""
