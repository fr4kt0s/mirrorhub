"""Uploader exceptions."""


class UploaderError(RuntimeError):
    """Base class of all uploader errors."""


class ConfigError(UploaderError):
    """The configuration file is missing or invalid."""


class LockError(UploaderError):
    """Another uploader process holds the lock."""


class NotReady(UploaderError):
    """A file or export is still being written (or was written too recently)."""


class ChangedDuringUpload(UploaderError):
    """A source file changed while it was uploaded; the upload is discarded."""


class TargetError(UploaderError):
    """The upload target failed (connection, permission, size mismatch)."""
