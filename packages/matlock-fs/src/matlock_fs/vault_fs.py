from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import secrets
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TypeAlias

from matlock_models import (
    FileIdentity,
    FileSnapshot,
    ModelValidationError,
    canonical_relative_path,
    canonical_sha256,
)

from .errors import (
    ConcurrentModification,
    FileTooLarge,
    FileUnavailable,
    IncompleteDiscovery,
    UnsafePath,
)

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC
_TEMP_PREFIX = ".matlock-tmp-"
_CreatedDirectory: TypeAlias = tuple[int, str]


@dataclass(frozen=True, slots=True)
class MarkdownInventory:
    paths: tuple[str, ...]
    complete: bool
    failures: tuple[IncompleteDiscovery, ...] = ()


class VaultFS:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = os.fspath(root)
        if not isinstance(self.root, str) or not os.path.isabs(self.root):
            raise UnsafePath("vault root must be an absolute path")
        if "\x00" in self.root or any(part in (".", "..") for part in self.root.split(os.sep)):
            raise UnsafePath("vault root must be canonical")
        if not all(
            (
                os.open in os.supports_dir_fd,
                os.stat in os.supports_dir_fd,
                os.mkdir in os.supports_dir_fd,
                os.unlink in os.supports_dir_fd,
                os.rename in os.supports_dir_fd,
                os.link in os.supports_dir_fd,
                os.listdir in os.supports_fd,
                hasattr(os, "O_DIRECTORY"),
                hasattr(os, "O_NOFOLLOW"),
            )
        ):
            raise FileUnavailable("this platform lacks required safe filesystem operations")
        try:
            self.root = os.path.realpath(self.root, strict=True)
        except (OSError, RuntimeError) as exc:
            raise FileUnavailable("cannot canonicalize vault root") from exc
        self._root_fd = self._open_absolute_directory(self.root)
        self._thread_lock = threading.RLock()
        self._lock_state = threading.local()
        self._closed = False

    @staticmethod
    def _open_absolute_directory(path: str) -> int:
        current_fd = os.open(os.sep, _DIR_FLAGS)
        try:
            for component in path.split(os.sep):
                if not component:
                    continue
                next_fd = os.open(component, _DIR_FLAGS, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except OSError as exc:
            os.close(current_fd)
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise UnsafePath(
                    "vault root contains a symlink or non-directory component"
                ) from exc
            raise FileUnavailable("cannot open vault root safely") from exc

    def __enter__(self) -> VaultFS:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            os.close(self._root_fd)
            self._closed = True

    def _ensure_open(self) -> None:
        if self._closed:
            raise FileUnavailable("vault filesystem is closed")

    @staticmethod
    def _canonical_path(path: str) -> str:
        try:
            canonical_relative_path(path)
        except (ModelValidationError, TypeError) as exc:
            raise UnsafePath("path must be canonical and vault-relative") from exc
        return path

    @contextmanager
    def _parent(self, path: str, *, create_parents: bool = False) -> Iterator[tuple[int, str]]:
        self._ensure_open()
        canonical = self._canonical_path(path)
        components = canonical.split("/")
        current_fd = os.dup(self._root_fd)
        created: list[_CreatedDirectory] = []
        try:
            for component in components[:-1]:
                try:
                    next_fd = os.open(component, _DIR_FLAGS, dir_fd=current_fd)
                except FileNotFoundError:
                    if not create_parents:
                        raise
                    cleanup_fd = os.dup(current_fd)
                    try:
                        os.mkdir(component, 0o700, dir_fd=current_fd)
                    except FileExistsError:
                        os.close(cleanup_fd)
                        next_fd = os.open(component, _DIR_FLAGS, dir_fd=current_fd)
                    except OSError:
                        os.close(cleanup_fd)
                        raise
                    else:
                        created.append((cleanup_fd, component))
                        next_fd = os.open(component, _DIR_FLAGS, dir_fd=current_fd)
                        try:
                            os.fchmod(next_fd, 0o700)
                        except OSError:
                            os.close(next_fd)
                            raise
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise UnsafePath("path traverses a symlink or non-directory") from exc
                    raise FileUnavailable("cannot traverse vault path safely") from exc
                os.close(current_fd)
                current_fd = next_fd
            yield current_fd, components[-1]
        except Exception as exc:
            failures = self._remove_created_directories(created)
            if failures:
                raise FileUnavailable(
                    f"filesystem operation failed and {len(failures)} created directories "
                    f"could not be cleaned up: {', '.join(failures)}"
                ) from exc
            if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError):
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise UnsafePath("path traverses a symlink or non-directory") from exc
                raise FileUnavailable("cannot access vault path safely") from exc
            raise
        finally:
            os.close(current_fd)
            self._close_created_directory_handles(created)

    @staticmethod
    def _remove_created_directories(created: list[_CreatedDirectory]) -> tuple[str, ...]:
        failures: list[str] = []
        for parent_fd, name in reversed(created):
            try:
                os.rmdir(name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                failures.append(f"{name}:{exc.errno}")
        return tuple(failures)

    @staticmethod
    def _close_created_directory_handles(created: list[_CreatedDirectory]) -> None:
        for parent_fd, _ in created:
            os.close(parent_fd)

    @staticmethod
    def _identity(info: os.stat_result) -> FileIdentity:
        return FileIdentity(
            device=info.st_dev,
            inode=info.st_ino,
            mode=info.st_mode,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            link_count=info.st_nlink,
        )

    @staticmethod
    def _check_regular(info: os.stat_result, path: str) -> None:
        if stat.S_ISLNK(info.st_mode):
            raise UnsafePath(f"symlink is not a vault file: {path}")
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePath(f"not a regular file: {path}")
        if info.st_nlink != 1:
            raise UnsafePath(f"hard-linked files are not supported: {path}")

    def _read_at(self, parent_fd: int, name: str, path: str, max_bytes: int | None) -> FileSnapshot:
        try:
            fd = os.open(name, _OPEN_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError as exc:
            raise FileUnavailable(f"file does not exist: {path}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise UnsafePath(f"symlink is not a vault file: {path}") from exc
            raise FileUnavailable(f"cannot open file safely: {path}") from exc
        try:
            before = os.fstat(fd)
            self._check_regular(before, path)
            if max_bytes is not None and before.st_size > max_bytes:
                raise FileTooLarge(f"file exceeds the {max_bytes}-byte limit: {path}")
            data = bytearray()
            while True:
                remaining = None if max_bytes is None else max_bytes + 1 - len(data)
                if remaining is not None and remaining <= 0:
                    raise FileTooLarge(f"file exceeds the {max_bytes}-byte limit: {path}")
                read_size = 1024 * 1024 if remaining is None else min(1024 * 1024, remaining)
                block = os.read(fd, read_size)
                if not block:
                    break
                data.extend(block)
                if max_bytes is not None and len(data) > max_bytes:
                    raise FileTooLarge(f"file exceeds the {max_bytes}-byte limit: {path}")
            after = os.fstat(fd)
            current_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            self._check_regular(current_path, path)
            if (
                self._identity(before) != self._identity(after)
                or self._identity(after) != self._identity(current_path)
                or len(data) != after.st_size
            ):
                raise ConcurrentModification(f"file changed while reading: {path}")
            raw_bytes = bytes(data)
            return FileSnapshot(
                path=path,
                raw_bytes=raw_bytes,
                raw_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                identity=self._identity(after),
            )
        except OSError as exc:
            raise FileUnavailable(f"cannot read file safely: {path}") from exc
        finally:
            os.close(fd)

    def list_markdown(self) -> MarkdownInventory:
        self._ensure_open()
        paths: list[str] = []
        failures: list[IncompleteDiscovery] = []

        def visit(directory_fd: int, prefix: str) -> None:
            try:
                names = os.listdir(directory_fd)
            except OSError as exc:
                failures.append(IncompleteDiscovery(prefix, self._error_code(exc)))
                return
            for name in sorted(names):
                relative = f"{prefix}/{name}" if prefix else name
                try:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        child_fd = os.open(name, _DIR_FLAGS, dir_fd=directory_fd)
                        try:
                            visit(child_fd, relative)
                        finally:
                            os.close(child_fd)
                    elif stat.S_ISREG(info.st_mode) and name.endswith(".md"):
                        if info.st_nlink != 1:
                            failures.append(IncompleteDiscovery(relative, "hard_link"))
                        else:
                            paths.append(relative)
                except OSError as exc:
                    failures.append(IncompleteDiscovery(relative, self._error_code(exc)))

        visit(self._root_fd, "")
        return MarkdownInventory(
            paths=tuple(sorted(paths)),
            complete=not failures,
            failures=tuple(failures),
        )

    @staticmethod
    def _error_code(exc: OSError) -> str:
        if exc.errno is None:
            return "io_error"
        return f"errno_{exc.errno}"

    def read_file(self, path: str, max_bytes: int | None = None) -> FileSnapshot:
        if max_bytes is not None and (
            isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0
        ):
            raise ValueError("max_bytes must be a non-negative integer or None")
        try:
            with self._parent(path) as (parent_fd, name):
                return self._read_at(parent_fd, name, path, max_bytes)
        except FileNotFoundError as exc:
            raise FileUnavailable(f"file does not exist: {path}") from exc

    def file_exists(self, path: str) -> bool:
        try:
            with self._parent(path) as (parent_fd, name):
                try:
                    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                if stat.S_ISLNK(info.st_mode):
                    raise UnsafePath(f"symlink is not a vault file: {path}")
                return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        except FileNotFoundError:
            return False

    def get_file_sha256(self, path: str) -> str:
        return self.read_file(path).raw_sha256

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        self._ensure_open()
        self._thread_lock.acquire()
        depth = getattr(self._lock_state, "depth", 0)
        try:
            if depth == 0:
                try:
                    fcntl.flock(self._root_fd, fcntl.LOCK_EX)
                except OSError as exc:
                    raise FileUnavailable("cannot acquire the vault write lock") from exc
            self._lock_state.depth = depth + 1
            try:
                yield
            finally:
                self._lock_state.depth = depth
                if depth == 0:
                    try:
                        fcntl.flock(self._root_fd, fcntl.LOCK_UN)
                    except OSError as exc:
                        raise FileUnavailable("cannot release the vault write lock") from exc
        finally:
            self._thread_lock.release()

    def write_file_atomic(
        self,
        path: str,
        data: bytes,
        expected_sha256: str | None = None,
        create_only: bool = False,
        create_parents: bool = False,
    ) -> FileSnapshot:
        try:
            return self._write_file_atomic(path, data, expected_sha256, create_only, create_parents)
        except FileNotFoundError as exc:
            raise FileUnavailable(f"parent directory does not exist: {path}") from exc

    def _write_file_atomic(
        self,
        path: str,
        data: bytes,
        expected_sha256: str | None,
        create_only: bool,
        create_parents: bool,
    ) -> FileSnapshot:
        if not isinstance(data, bytes):
            raise TypeError("data must be bytes")
        if expected_sha256 is not None:
            try:
                canonical_sha256(expected_sha256)
            except (ModelValidationError, TypeError) as exc:
                raise ValueError("expected_sha256 must be a canonical SHA-256 digest") from exc
        self._canonical_path(path)
        if not isinstance(create_only, bool) or not isinstance(create_parents, bool):
            raise TypeError("create_only and create_parents must be bools")

        with (
            self.write_lock(),
            self._parent(path, create_parents=create_parents) as (
                parent_fd,
                name,
            ),
        ):
            existing: os.stat_result | None
            try:
                existing = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            if existing is not None:
                self._check_regular(existing, path)
            if create_only and existing is not None:
                raise ConcurrentModification(f"file already exists: {path}")
            if expected_sha256 is not None:
                if existing is None or (
                    self._read_at(parent_fd, name, path, None).raw_sha256 != expected_sha256
                ):
                    raise ConcurrentModification(f"file version does not match: {path}")

            mode = stat.S_IMODE(existing.st_mode) if existing is not None else 0o600
            temporary_name = _TEMP_PREFIX + secrets.token_hex(16)
            temporary_fd = -1
            published = False
            try:
                temporary_fd = os.open(
                    temporary_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                    0o600,
                    dir_fd=parent_fd,
                )
                if existing is not None:
                    os.fchmod(temporary_fd, mode)
                view = memoryview(data)
                while view:
                    written = os.write(temporary_fd, view)
                    if written <= 0:
                        raise FileUnavailable(f"temporary write made no progress: {path}")
                    view = view[written:]
                os.fsync(temporary_fd)
                fd_to_close = temporary_fd
                temporary_fd = -1
                os.close(fd_to_close)

                if expected_sha256 is not None:
                    latest = self._read_at(parent_fd, name, path, None)
                    if latest.raw_sha256 != expected_sha256:
                        raise ConcurrentModification(f"file version changed before publish: {path}")
                if create_only:
                    try:
                        os.link(
                            temporary_name,
                            name,
                            src_dir_fd=parent_fd,
                            dst_dir_fd=parent_fd,
                            follow_symlinks=False,
                        )
                    except FileExistsError as exc:
                        raise ConcurrentModification(f"file already exists: {path}") from exc
                    published = True
                    os.unlink(temporary_name, dir_fd=parent_fd)
                    temporary_name = ""
                else:
                    os.replace(
                        temporary_name,
                        name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                    )
                    published = True
                    temporary_name = ""
                os.fsync(parent_fd)
            except Exception as exc:
                if temporary_fd >= 0:
                    os.close(temporary_fd)
                if temporary_name:
                    try:
                        os.unlink(temporary_name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as cleanup_error:
                        raise FileUnavailable(
                            f"write failed and temporary file cleanup failed: {path}"
                        ) from cleanup_error
                if isinstance(exc, OSError):
                    phase = "published but durability is uncertain" if published else "failed"
                    raise FileUnavailable(f"atomic write {phase}: {path}") from exc
                raise
            return self._read_at(parent_fd, name, path, None)

    def delete_file(self, path: str, expected_sha256: str) -> None:
        try:
            canonical_sha256(expected_sha256)
        except (ModelValidationError, TypeError) as exc:
            raise ValueError("expected_sha256 must be a canonical SHA-256 digest") from exc
        try:
            with self.write_lock(), self._parent(path) as (parent_fd, name):
                snapshot = self._read_at(parent_fd, name, path, None)
                if snapshot.raw_sha256 != expected_sha256:
                    raise ConcurrentModification(f"file version does not match: {path}")
                try:
                    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError as exc:
                    raise ConcurrentModification(
                        f"file disappeared before deletion: {path}"
                    ) from exc
                if self._identity(current) != snapshot.identity:
                    raise ConcurrentModification(f"file changed before deletion: {path}")
                try:
                    os.unlink(name, dir_fd=parent_fd)
                except OSError as exc:
                    raise FileUnavailable(f"cannot delete file safely: {path}") from exc
                try:
                    os.fsync(parent_fd)
                except OSError as exc:
                    raise FileUnavailable(
                        f"delete committed but directory durability is uncertain: {path}"
                    ) from exc
        except FileNotFoundError as exc:
            raise FileUnavailable(f"file does not exist: {path}") from exc
