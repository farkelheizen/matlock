from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
_LOG_NAME = "mcp-access.jsonl"
_MAX_BYTES = 10_000_000
_MAX_RECORD_BYTES = 256 * 1024
_BACKUPS = 5
_REQUEST_ID = "matlock.request_id"


class AccessLog:
    def __init__(self, state_dir: Path) -> None:
        if not isinstance(state_dir, Path) or not state_dir.is_absolute():
            raise ValueError("access log state directory must be an absolute path")
        root = os.path.realpath(state_dir)
        directory = os.open(os.sep, _DIRECTORY_FLAGS)
        try:
            for component in root.split(os.sep):
                if not component:
                    continue
                try:
                    child = os.open(component, _DIRECTORY_FLAGS, dir_fd=directory)
                except FileNotFoundError:
                    try:
                        os.mkdir(component, 0o700, dir_fd=directory)
                    except FileExistsError:
                        pass
                    child = os.open(component, _DIRECTORY_FLAGS, dir_fd=directory)
                os.close(directory)
                directory = child
            self._validate_directory(directory)
            try:
                os.mkdir("logs", 0o700, dir_fd=directory)
            except FileExistsError:
                pass
            logs = os.open("logs", _DIRECTORY_FLAGS, dir_fd=directory)
        finally:
            os.close(directory)
        try:
            self._validate_directory(logs)
            self._directory = logs
            self._lock = threading.Lock()
            self._closed = False
            with self._lock:
                fcntl.flock(self._directory, fcntl.LOCK_EX)
                try:
                    fd = self._open_file()
                    os.close(fd)
                finally:
                    fcntl.flock(self._directory, fcntl.LOCK_UN)
        except BaseException:
            os.close(logs)
            raise

    @staticmethod
    def _validate_directory(fd: int) -> None:
        info = os.fstat(fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("access log directory must be owned and private")

    @staticmethod
    def _validate_file(info: os.stat_result) -> None:
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValueError("access log must be an owned private file")

    def _open_file(self) -> int:
        fd = os.open(_LOG_NAME, _FILE_FLAGS, 0o600, dir_fd=self._directory)
        try:
            self._validate_file(os.fstat(fd))
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _rotate(self) -> None:
        for index in range(_BACKUPS, 0, -1):
            source = _LOG_NAME if index == 1 else f"{_LOG_NAME}.{index - 1}"
            target = f"{_LOG_NAME}.{index}"
            try:
                info = os.stat(source, dir_fd=self._directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            self._validate_file(info)
            try:
                target_info = os.stat(target, dir_fd=self._directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                self._validate_file(target_info)
            os.rename(source, target, src_dir_fd=self._directory, dst_dir_fd=self._directory)

    def emit(self, event: Mapping[str, object]) -> None:
        encoded = (
            json.dumps(event, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("ascii")
        if len(encoded) > _MAX_RECORD_BYTES:
            raise ValueError("access log event exceeds the size limit")
        with self._lock:
            if self._closed:
                raise ValueError("access log is closed")
            fcntl.flock(self._directory, fcntl.LOCK_EX)
            try:
                fd = self._open_file()
                try:
                    size = os.fstat(fd).st_size
                    if size and size + len(encoded) > _MAX_BYTES:
                        os.close(fd)
                        fd = -1
                        self._rotate()
                        fd = self._open_file()
                    remaining = memoryview(encoded)
                    while remaining:
                        written = os.write(fd, remaining)
                        if written <= 0:
                            raise OSError("access log write made no progress")
                        remaining = remaining[written:]
                finally:
                    if fd >= 0:
                        os.close(fd)
            finally:
                fcntl.flock(self._directory, fcntl.LOCK_UN)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                os.close(self._directory)
                self._closed = True


class HTTPAccessEvents:
    def __init__(self, app: ASGIApp, access_log: AccessLog, mcp_path: str) -> None:
        self.app = app
        self.access_log = access_log
        self.mcp_path = mcp_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = uuid4().hex
        scope[_REQUEST_ID] = request_id
        started = time.monotonic()
        status: int | None = None
        disconnected = False
        completed = False

        async def receive_message() -> Message:
            nonlocal disconnected
            message = await receive()
            disconnected = disconnected or message["type"] == "http.disconnect"
            return message

        async def send_message(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive_message, send_message)
            completed = True
        finally:
            method = scope.get("method", "")
            path = scope.get("path", "")
            route = (
                "mcp"
                if path == self.mcp_path
                else "oauth"
                if path in {"/register", "/authorize", "/token", "/auth/callback"}
                or path.startswith("/.well-known/")
                else "other"
            )
            event: dict[str, object] = {
                "event": "http_request",
                "timestamp": datetime.now(UTC).isoformat(),
                "request_id": request_id,
                "method": method if method in {"GET", "POST", "DELETE", "HEAD"} else "OTHER",
                "route": route,
                "outcome": (
                    "disconnect" if disconnected else "complete" if completed else "aborted"
                ),
                "duration_ms": max(0, round((time.monotonic() - started) * 1000)),
            }
            if status is not None:
                event["status"] = status
            try:
                self.access_log.emit(event)
            except Exception as exc:
                logging.getLogger(__name__).critical(
                    "HTTP access event emission failed request_id=%s (%s)",
                    request_id,
                    type(exc).__name__,
                )
