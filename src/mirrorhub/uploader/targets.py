"""Upload targets. All paths are relative to the target's root, with "/" separators.

A target only needs to store a stream under a name, report its size and delete
it; the upload logic (upload.py) is the same for every target.
Add new transports (SFTP, S3, ...) here and in config.py.
"""

from __future__ import annotations

import ftplib
import os
import posixpath
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from mirrorhub.uploader.config import DirectoryTarget, FtpTarget, Target
from mirrorhub.uploader.errors import TargetError

BLOCK_SIZE = 1024 * 1024
_FTP_ERRORS: tuple[type[BaseException], ...] = (*ftplib.all_errors, ValueError)
_CLOSE_ERRORS: tuple[type[BaseException], ...] = (*ftplib.all_errors, AttributeError)


class SizeUnsupported(TargetError):
    """The target cannot report file sizes (FTP server without SIZE)."""


class Reader(Protocol):
    """Anything with read(size) -> bytes."""

    def read(self, size: int = -1, /) -> bytes:
        """Read up to size bytes; b"" at the end."""


class Client(Protocol):
    """An open connection to an upload target."""

    def ensure_dir(self, relative: str) -> None:
        """Create the directory (and its parents) if it does not exist."""

    def size(self, relative: str) -> int | None:
        """Size of a file, or None if it does not exist (SizeUnsupported if unknown)."""

    def put(self, reader: Reader, relative: str) -> None:
        """Store everything read from reader as the file relative (overwrites)."""

    def delete(self, relative: str) -> None:
        """Delete a file; a missing file is not an error."""

    def close(self) -> None:
        """Close the connection."""


def _check(relative: str) -> str:
    parts = relative.split("/")
    if (
        relative.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
        or any(ord(char) < 32 or char == "\\" for char in relative)
    ):
        raise TargetError(f"unsafe target path {relative!r}")
    return relative


@contextmanager
def _ftp_errors(action: str) -> Iterator[None]:
    try:
        yield
    except _FTP_ERRORS as exc:
        raise TargetError(f"FTP {action} failed: {exc}") from exc


class FtpClient:
    """FTP or explicit FTPS (AUTH TLS with protected data channel)."""

    def __init__(self, target: FtpTarget) -> None:
        self.target = target
        self._known_dirs: set[str] = set()
        ftp: ftplib.FTP
        with _ftp_errors(f"connection to {target.host}:{target.port}"):
            if target.tls:
                context = ssl.create_default_context(
                    cafile=str(target.ca_file) if target.ca_file else None
                )
                ftp = ftplib.FTP_TLS(context=context, timeout=target.timeout)  # noqa: S321
            else:
                ftp = ftplib.FTP(timeout=target.timeout)  # noqa: S321 - plain FTP is opt-in
            ftp.connect(target.host, target.port)
            ftp.login(target.user, target.password)
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            ftp.set_pasv(target.passive)
            ftp.voidcmd("TYPE I")
            self._root = posixpath.normpath(posixpath.join(ftp.pwd(), target.remote_dir))
        self._ftp = ftp

    def _path(self, relative: str) -> str:
        return posixpath.join(self._root, _check(relative))

    def ensure_dir(self, relative: str) -> None:
        """Create the directory and its parents (MKD; existing ones are fine)."""
        current = ""
        for part in _check(relative).split("/"):
            current = f"{current}/{part}" if current else part
            if current in self._known_dirs:
                continue
            path = self._path(current)
            try:
                self._ftp.mkd(path)
            except ftplib.error_perm:
                with _ftp_errors(f"creating directory {path}"):
                    self._ftp.cwd(path)  # exists? otherwise the MKD error stands
            except ftplib.all_errors as exc:
                raise TargetError(f"FTP MKD {path} failed: {exc}") from exc
            self._known_dirs.add(current)

    def size(self, relative: str) -> int | None:
        """SIZE of the file; None for 550 (missing), SizeUnsupported for 500/502/504."""
        path = self._path(relative)
        try:
            value = self._ftp.size(path)
        except ftplib.error_perm as exc:
            if str(exc).startswith("550"):
                return None
            if str(exc)[:3] in ("500", "501", "502", "504"):
                raise SizeUnsupported(f"FTP SIZE not supported: {exc}") from exc
            raise TargetError(f"FTP SIZE {path} failed: {exc}") from exc
        except ftplib.all_errors as exc:
            raise TargetError(f"FTP SIZE {path} failed: {exc}") from exc
        if value is None:
            raise SizeUnsupported(f"FTP SIZE {path} returned no size")
        return int(value)

    def put(self, reader: Reader, relative: str) -> None:
        """STOR in binary mode under the final name (overwrites)."""
        path = self._path(relative)
        with _ftp_errors(f"STOR {path}"):
            self._ftp.storbinary(f"STOR {path}", reader, blocksize=BLOCK_SIZE)

    def delete(self, relative: str) -> None:
        """DELE; 550 (missing) is ignored."""
        path = self._path(relative)
        try:
            self._ftp.delete(path)
        except ftplib.error_perm as exc:
            if not str(exc).startswith("550"):
                raise TargetError(f"FTP DELE {path} failed: {exc}") from exc
        except ftplib.all_errors as exc:
            raise TargetError(f"FTP DELE {path} failed: {exc}") from exc

    def close(self) -> None:
        """QUIT, or just close the socket if the server is gone."""
        try:
            self._ftp.quit()
        except _CLOSE_ERRORS:
            self._ftp.close()


class DirectoryClient:
    """Local directory with the same layout; files are written in place and fsynced."""

    def __init__(self, target: DirectoryTarget) -> None:
        self.root = target.path
        if not self.root.is_dir():
            raise TargetError(f"target directory {self.root} does not exist")

    def _path(self, relative: str) -> Path:
        return self.root / _check(relative)

    def ensure_dir(self, relative: str) -> None:
        """Mkdir -p."""
        self._path(relative).mkdir(parents=True, exist_ok=True)

    def size(self, relative: str) -> int | None:
        """Stat size or None."""
        try:
            return self._path(relative).stat().st_size
        except FileNotFoundError:
            return None

    def put(self, reader: Reader, relative: str) -> None:
        """Copy under the final name and fsync."""
        with self._path(relative).open("wb") as handle:
            while chunk := reader.read(BLOCK_SIZE):
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())

    def delete(self, relative: str) -> None:
        """Unlink, missing is fine."""
        self._path(relative).unlink(missing_ok=True)

    def close(self) -> None:
        """Nothing to close."""


def connect(target: Target) -> Client:
    """Open a client for the configured target."""
    if isinstance(target, FtpTarget):
        return FtpClient(target)
    return DirectoryClient(target)


def describe(target: Target) -> str:
    """Short description for logs (no password)."""
    if isinstance(target, FtpTarget):
        scheme = "ftps" if target.tls else "ftp"
        return f"{scheme}://{target.user}@{target.host}:{target.port}{target.remote_dir}"
    return str(target.path)
