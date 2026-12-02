"""Minimal threaded FTP server for the uploader tests (passive mode, binary only).

Implements just what ftplib needs for the uploader: USER, PASS, PWD, TYPE, PASV, STOR,
SIZE, MKD, CWD, RNFR/RNTO, DELE, QUIT. Not for anything but tests.
"""

from __future__ import annotations

import socket
import socketserver
import threading
from pathlib import Path


class _Handler(socketserver.StreamRequestHandler):
    server: _Server

    def _reply(self, line: str) -> None:
        self.wfile.write(f"{line}\r\n".encode())

    def _resolve(self, argument: str) -> Path | None:
        path = argument if argument.startswith("/") else f"{self.cwd.rstrip('/')}/{argument}"
        parts = [part for part in path.split("/") if part]
        if any(part in (".", "..") for part in parts):
            return None
        return self.server.root.joinpath(*parts)

    def handle(self) -> None:
        self.cwd = "/"
        self.user = ""
        self.passive: socket.socket | None = None
        self.rename_from: Path | None = None
        self._reply("220 test ftp")
        for raw in self.rfile:
            line = raw.decode().rstrip("\r\n")
            command, _, argument = line.partition(" ")
            command = command.upper()
            self.server.log.append(line if command != "PASS" else "PASS ***")
            if command == "QUIT":
                self._reply("221 bye")
                return
            getattr(self, f"_cmd_{command.lower()}", self._unknown)(argument)

    def _unknown(self, _argument: str) -> None:
        self._reply("502 not implemented")

    def _cmd_user(self, argument: str) -> None:
        self.user = argument
        self._reply("331 password please")

    def _cmd_pass(self, argument: str) -> None:
        if (self.user, argument) == (self.server.user, self.server.password):
            self._reply("230 logged in")
        else:
            self._reply("530 login incorrect")

    def _cmd_pwd(self, _argument: str) -> None:
        self._reply(f'257 "{self.cwd}" is current directory')

    def _cmd_type(self, _argument: str) -> None:
        self._reply("200 type set")

    def _cmd_pasv(self, _argument: str) -> None:
        self.passive = socket.create_server(("127.0.0.1", 0))
        port = self.passive.getsockname()[1]
        self._reply(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 255})")

    def _cmd_stor(self, argument: str) -> None:
        path = self._resolve(argument)
        if path is None or self.passive is None or not path.parent.is_dir():
            self._reply("553 cannot store")
            return
        self._reply("150 ok to send data")
        connection, _ = self.passive.accept()
        with connection, path.open("wb") as handle:
            while chunk := connection.recv(65536):
                handle.write(chunk)
        self.passive.close()
        self.passive = None
        self._reply("226 transfer complete")

    def _cmd_size(self, argument: str) -> None:
        if self.server.size_unsupported:
            self._reply("502 SIZE not implemented")
            return
        path = self._resolve(argument)
        if path is None or not path.is_file():
            self._reply("550 no such file")
        else:
            self._reply(f"213 {path.stat().st_size + self.server.size_offset}")

    def _cmd_mkd(self, argument: str) -> None:
        path = self._resolve(argument)
        if path is None or path.exists() or not path.parent.is_dir():
            self._reply("550 cannot create")
        else:
            path.mkdir()
            self._reply(f'257 "{argument}" created')

    def _cmd_cwd(self, argument: str) -> None:
        path = self._resolve(argument)
        if path is None or not path.is_dir():
            self._reply("550 no such directory")
        else:
            self.cwd = "/" + str(path.relative_to(self.server.root)).strip(".")
            self._reply("250 ok")

    def _cmd_rnfr(self, argument: str) -> None:
        self.rename_from = self._resolve(argument)
        if self.rename_from is None or not self.rename_from.exists():
            self._reply("550 no such file")
        else:
            self._reply("350 ready for RNTO")

    def _cmd_rnto(self, argument: str) -> None:
        target = self._resolve(argument)
        if self.rename_from is None or target is None or target.exists():
            self._reply("553 cannot rename")
        else:
            self.rename_from.rename(target)
            self._reply("250 renamed")
        self.rename_from = None

    def _cmd_dele(self, argument: str) -> None:
        path = self._resolve(argument)
        if path is None or not path.is_file():
            self._reply("550 no such file")
        else:
            path.unlink()
            self._reply("250 deleted")


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    root: Path
    user: str
    password: str
    size_offset: int
    size_unsupported: bool
    log: list[str]


class FtpServer:
    """Context manager: FTP server on 127.0.0.1 serving root."""

    def __init__(self, root: Path, user: str = "up", password: str = "secret") -> None:
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.root = root
        self.server.user = user
        self.server.password = password
        self.server.size_offset = 0
        self.server.size_unsupported = False
        self.server.log = []
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def log(self) -> list[str]:
        """Commands received (passwords masked)."""
        return self.server.log

    def lie_about_size(self, offset: int) -> None:
        """Make SIZE report wrong values (to test the size check)."""
        self.server.size_offset = offset

    def without_size(self) -> None:
        """Answer SIZE with 502, like servers that do not implement it."""
        self.server.size_unsupported = True

    def __enter__(self) -> FtpServer:
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
