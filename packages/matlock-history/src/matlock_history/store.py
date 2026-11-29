from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import threading
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from .errors import (
    HistoryConfigurationError,
    HistoryError,
    HistoryIntegrityError,
    HistoryLogCorrupt,
)
from .models import HistoryEvent, HistoryQuery

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_LOG_NAME = re.compile(r"^mutations-(\d{4}-\d{2}-\d{2})\.jsonl$")
_TEMP_PREFIX = ".matlock-tmp-"
_MAX_RECORD_BYTES = 16 * 1024


class HistoryStore:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = os.fspath(root)
        if (
            not isinstance(self.root, str)
            or not os.path.isabs(self.root)
            or "\x00" in self.root
            or any(part in (".", "..") for part in self.root.split(os.sep))
        ):
            raise HistoryConfigurationError("history root must be a canonical absolute path")
        self.root = os.path.realpath(self.root)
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
            raise HistoryConfigurationError(
                "this platform lacks required safe filesystem operations"
            )
        self._root_fd = self._open_absolute_directory(self.root, create=True)
        self._validate_private_directory(self._root_fd, "history root")
        self._thread_lock = threading.RLock()
        self._closed = False

    @staticmethod
    def _open_absolute_directory(path: str, *, create: bool) -> int:
        current_fd = os.open(os.sep, _DIRECTORY_FLAGS)
        try:
            for component in path.split(os.sep):
                if not component:
                    continue
                try:
                    next_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=current_fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(component, 0o700, dir_fd=current_fd)
                    except FileExistsError:
                        pass
                    next_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=current_fd)
                    os.fchmod(next_fd, 0o700)
                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except OSError as exc:
            os.close(current_fd)
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise HistoryConfigurationError(
                    "history root contains a symlink or non-directory component"
                ) from exc
            raise HistoryConfigurationError("cannot safely open history root") from exc

    @staticmethod
    def _validate_private_directory(fd: int, description: str) -> None:
        info = os.fstat(fd)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise HistoryConfigurationError(f"{description} must be owned and private")

    @staticmethod
    def _validate_private_file(info: os.stat_result, description: str) -> None:
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise HistoryConfigurationError(f"{description} must be an owned private file")

    def __enter__(self) -> HistoryStore:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            os.close(self._root_fd)
            self._closed = True

    @contextmanager
    def _locked(self, *, shared: bool = False) -> Generator[None, None, None]:
        self._ensure_open()
        self._thread_lock.acquire()
        try:
            fcntl.flock(
                self._root_fd,
                fcntl.LOCK_SH if shared else fcntl.LOCK_EX,
            )
            try:
                yield
            finally:
                fcntl.flock(self._root_fd, fcntl.LOCK_UN)
        finally:
            self._thread_lock.release()

    def _ensure_open(self) -> None:
        if self._closed:
            raise HistoryError("history store is closed")

    @classmethod
    def _open_child_directory(cls, parent_fd: int, name: str, *, create: bool) -> int:
        if not name or "/" in name or name in (".", ".."):
            raise HistoryConfigurationError("invalid history directory component")
        try:
            child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
            os.fchmod(child_fd, 0o700)
        cls._validate_private_directory(child_fd, f"history directory {name}")
        return child_fd

    def _open_snapshot_directory(self, digest: str, *, create: bool) -> tuple[int, str]:
        snapshots_fd = self._open_child_directory(self._root_fd, "snapshots", create=create)
        try:
            first_fd = self._open_child_directory(snapshots_fd, digest[:2], create=create)
        finally:
            os.close(snapshots_fd)
        try:
            second_fd = self._open_child_directory(first_fd, digest[2:4], create=create)
        finally:
            os.close(first_fd)
        return second_fd, f"{digest}.md"

    @staticmethod
    def _read_all(fd: int) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)

    @classmethod
    def _read_snapshot_at(cls, directory_fd: int, name: str, digest: str) -> bytes:
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=directory_fd)
        except OSError as exc:
            raise HistoryIntegrityError("cannot safely open snapshot blob") from exc
        try:
            cls._validate_private_file(os.fstat(fd), "snapshot blob")
            data = cls._read_all(fd)
        finally:
            os.close(fd)
        if hashlib.sha256(data).hexdigest() != digest:
            raise HistoryIntegrityError("snapshot blob does not match its content address")
        return data

    @staticmethod
    def _write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("history write made no progress")
            view = view[written:]

    def put_snapshot(self, data: bytes) -> str:
        if not isinstance(data, bytes):
            raise TypeError("snapshot data must be bytes")
        digest = hashlib.sha256(data).hexdigest()
        with self._locked():
            directory_fd, name = self._open_snapshot_directory(digest, create=True)
            temporary_name = _TEMP_PREFIX + secrets.token_hex(16)
            temporary_fd = -1
            try:
                try:
                    existing = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    self._validate_private_file(existing, "snapshot blob")
                    self._read_snapshot_at(directory_fd, name, digest)
                    return digest
                temporary_fd = os.open(
                    temporary_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory_fd,
                )
                os.fchmod(temporary_fd, 0o600)
                self._write_all(temporary_fd, data)
                os.fsync(temporary_fd)
                os.close(temporary_fd)
                temporary_fd = -1
                try:
                    os.link(
                        temporary_name,
                        name,
                        src_dir_fd=directory_fd,
                        dst_dir_fd=directory_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    pass
                os.unlink(temporary_name, dir_fd=directory_fd)
                os.fsync(directory_fd)
                self._read_snapshot_at(directory_fd, name, digest)
                return digest
            finally:
                if temporary_fd >= 0:
                    os.close(temporary_fd)
                try:
                    os.unlink(temporary_name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
                finally:
                    os.close(directory_fd)

    def read_snapshot(self, digest: str) -> bytes:
        from matlock_models import canonical_sha256

        canonical_sha256(digest)
        with self._locked(shared=True):
            directory_fd, name = self._open_snapshot_directory(digest, create=False)
            try:
                return self._read_snapshot_at(directory_fd, name, digest)
            finally:
                os.close(directory_fd)

    def record_event(self, event: HistoryEvent) -> None:
        if not isinstance(event, HistoryEvent):
            raise TypeError("event must be a HistoryEvent")
        event_data = (
            json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            + "\n"
        ).encode("utf-8")
        if len(event_data) > _MAX_RECORD_BYTES:
            raise ValueError("history record exceeds the maximum size")
        day = datetime.fromisoformat(event.ts.replace("Z", "+00:00")).date().isoformat()
        name = f"mutations-{day}.jsonl"
        with self._locked():
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY
                    | os.O_APPEND
                    | os.O_CREAT
                    | os.O_NOFOLLOW
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                    dir_fd=self._root_fd,
                )
            except OSError as exc:
                raise HistoryError("cannot safely open history log") from exc
            try:
                self._validate_private_file(os.fstat(fd), "history log")
                self._write_all(fd, event_data)
                os.fsync(fd)
                os.fsync(self._root_fd)
            finally:
                os.close(fd)

    def iter_history(self, query: HistoryQuery | None = None) -> Iterator[HistoryEvent]:
        if query is None:
            query = HistoryQuery()
        if not isinstance(query, HistoryQuery):
            raise TypeError("query must be a HistoryQuery")
        with self._locked(shared=True):
            yield from self._iter_history_unlocked(query)

    def _iter_history_unlocked(self, query: HistoryQuery) -> Iterator[HistoryEvent]:
        for name in sorted(os.listdir(self._root_fd)):
            match = _LOG_NAME.fullmatch(name)
            if match is None:
                continue
            try:
                log_day = date.fromisoformat(match.group(1))
            except ValueError as exc:
                raise HistoryLogCorrupt(f"invalid history log filename: {name}") from exc
            if query.start_date is not None and log_day < query.start_date:
                continue
            if query.end_date is not None and log_day > query.end_date:
                continue
            try:
                fd = os.open(name, _READ_FLAGS, dir_fd=self._root_fd)
            except OSError as exc:
                raise HistoryLogCorrupt(f"cannot safely open history log: {name}") from exc
            try:
                self._validate_private_file(os.fstat(fd), "history log")
                with os.fdopen(fd, "rb", closefd=False) as log_file:
                    for line_number, raw_line in enumerate(log_file, start=1):
                        if (
                            len(raw_line) > _MAX_RECORD_BYTES
                            or not raw_line.endswith(b"\n")
                        ):
                            raise HistoryLogCorrupt(
                                f"invalid history record at {name}:{line_number}"
                            )
                        try:
                            event = HistoryEvent.from_json(raw_line[:-1].decode("utf-8"))
                        except (UnicodeDecodeError, ValueError) as exc:
                            raise HistoryLogCorrupt(
                                f"invalid history record at {name}:{line_number}"
                            ) from exc
                        if datetime.fromisoformat(
                            event.ts.replace("Z", "+00:00")
                        ).date() != log_day:
                            raise HistoryLogCorrupt(
                                f"history event date does not match {name}:{line_number}"
                            )
                        if self._matches(event, query):
                            yield event
            finally:
                os.close(fd)

    @staticmethod
    def _matches(event: HistoryEvent, query: HistoryQuery) -> bool:
        return (
            (query.path is None or event.path == query.path)
            and (query.source is None or event.source == query.source)
            and (query.op is None or event.op == query.op)
        )

    def inspect_snapshot(self, digest: str) -> tuple[str, bytes]:
        return digest, self.read_snapshot(digest)

    def diff_versions(
        self,
        before_sha256: str,
        after_sha256: str,
        *,
        before_label: str = "before",
        after_label: str = "after",
    ) -> str:
        import difflib

        before = self.read_snapshot(before_sha256).decode("utf-8").splitlines(keepends=True)
        after = self.read_snapshot(after_sha256).decode("utf-8").splitlines(keepends=True)
        return "".join(
            difflib.unified_diff(
                before,
                after,
                fromfile=before_label,
                tofile=after_label,
            )
        )

    def compact_and_prune(
        self,
        *,
        min_snapshot_age_days: int,
        min_versions_per_path: int,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> dict[str, int | bool]:
        if (
            isinstance(min_snapshot_age_days, bool)
            or not isinstance(min_snapshot_age_days, int)
            or min_snapshot_age_days < 0
        ):
            raise ValueError("min_snapshot_age_days must be a non-negative integer")
        if (
            isinstance(min_versions_per_path, bool)
            or not isinstance(min_versions_per_path, int)
            or min_versions_per_path < 1
        ):
            raise ValueError("min_versions_per_path must be a positive integer")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be bool")
        now = now or datetime.now(UTC)
        if now.tzinfo is None or now.utcoffset() != timedelta(0):
            raise ValueError("now must use UTC")
        cutoff = now - timedelta(days=min_snapshot_age_days)
        today = now.date()
        with self._locked():
            log_names = [
                name
                for name in sorted(os.listdir(self._root_fd))
                if (match := _LOG_NAME.fullmatch(name)) is not None
                and date.fromisoformat(match.group(1)) < today
            ]
            closed_events: dict[str, list[HistoryEvent]] = {
                name: list(self._read_log_unlocked(name)) for name in log_names
            }
            all_events = list(self._iter_history_unlocked(HistoryQuery()))
            keep_digests = self._retained_digests(
                all_events,
                cutoff=cutoff,
                min_versions_per_path=min_versions_per_path,
            )
            compacted: dict[str, list[HistoryEvent]] = {}
            events_before = 0
            events_after = 0
            for name, events in closed_events.items():
                events_before += len(events)
                reduced = self._compact_events(events, keep_digests)
                compacted[name] = reduced
                events_after += len(reduced)
            references_after: set[str] = set()
            for name in sorted(os.listdir(self._root_fd)):
                if _LOG_NAME.fullmatch(name) is None:
                    continue
                events = (
                    compacted[name]
                    if name in compacted
                    else list(self._read_log_unlocked(name))
                )
                for event in events:
                    if event.snapshot_sha256 is not None:
                        references_after.add(event.snapshot_sha256)
                    if (
                        event.restored_from_sha256 is not None
                        and event.restored_from_sha256 in keep_digests
                    ):
                        references_after.add(event.restored_from_sha256)
            prunable = self._prunable_blobs(references_after, cutoff)
            if not dry_run:
                for name, events in compacted.items():
                    if events != closed_events[name]:
                        self._rewrite_log(name, events)
                for digest in prunable:
                    self._unlink_snapshot(digest)
            return {
                "closed_logs": len(log_names),
                "events_before": events_before,
                "events_after": events_after,
                "blobs_considered": self._count_snapshot_blobs(),
                "blobs_pruned": len(prunable),
                "dry_run": dry_run,
            }

    def _read_log_unlocked(self, name: str) -> Iterator[HistoryEvent]:
        match = _LOG_NAME.fullmatch(name)
        if match is None:
            raise HistoryLogCorrupt("invalid history log name")
        log_day = date.fromisoformat(match.group(1))
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=self._root_fd)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise HistoryLogCorrupt(f"cannot safely open history log: {name}") from exc
        try:
            self._validate_private_file(os.fstat(fd), "history log")
            with os.fdopen(fd, "rb", closefd=False) as log_file:
                for line_number, raw_line in enumerate(log_file, start=1):
                    if len(raw_line) > _MAX_RECORD_BYTES or not raw_line.endswith(b"\n"):
                        raise HistoryLogCorrupt(
                            f"invalid history record at {name}:{line_number}"
                        )
                    try:
                        event = HistoryEvent.from_json(raw_line[:-1].decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise HistoryLogCorrupt(
                            f"invalid history record at {name}:{line_number}"
                        ) from exc
                    if datetime.fromisoformat(event.ts.replace("Z", "+00:00")).date() != log_day:
                        raise HistoryLogCorrupt(
                            f"history event date does not match {name}:{line_number}"
                        )
                    yield event
        finally:
            os.close(fd)

    @staticmethod
    def _retained_digests(
        events: list[HistoryEvent],
        *,
        cutoff: datetime,
        min_versions_per_path: int,
    ) -> set[str]:
        by_path: dict[str, dict[str, datetime]] = {}
        for event in events:
            event_time = datetime.fromisoformat(event.ts.replace("Z", "+00:00"))
            for digest in (event.snapshot_sha256, event.restored_from_sha256):
                if digest is not None:
                    by_path.setdefault(event.path, {})[digest] = max(
                        event_time,
                        by_path.get(event.path, {}).get(digest, event_time),
                    )
        retained = {
            digest
            for versions in by_path.values()
            for digest, timestamp in versions.items()
            if timestamp >= cutoff
        }
        for versions in by_path.values():
            ordered = sorted(versions.items(), key=lambda item: item[1], reverse=True)
            retained.update(digest for digest, _ in ordered[:min_versions_per_path])
        return retained

    @staticmethod
    def _compact_events(
        events: list[HistoryEvent],
        retained_digests: set[str],
    ) -> list[HistoryEvent]:
        observed_positions: dict[str, list[int]] = {}
        for index, event in enumerate(events):
            if event.source == "ingest" and event.op == "observed_write":
                observed_positions.setdefault(event.path, []).append(index)
        keep_positions = {
            index
            for positions in observed_positions.values()
            for index in (positions[0], positions[-1])
        }
        compacted: list[HistoryEvent] = []
        for index, event in enumerate(events):
            if (
                event.source == "ingest"
                and event.op == "observed_write"
                and index not in keep_positions
            ):
                continue
            if (
                event.snapshot_sha256 is not None
                and event.snapshot_sha256 not in retained_digests
            ):
                event = replace(event, snapshot_sha256=None)
            compacted.append(event)
        return compacted

    def _rewrite_log(self, name: str, events: list[HistoryEvent]) -> None:
        temporary_name = _TEMP_PREFIX + secrets.token_hex(16)
        temporary_fd = -1
        try:
            temporary_fd = os.open(
                temporary_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=self._root_fd,
            )
            os.fchmod(temporary_fd, 0o600)
            for event in events:
                line = (
                    json.dumps(
                        event.to_dict(),
                        ensure_ascii=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    )
                    + "\n"
                ).encode("utf-8")
                self._write_all(temporary_fd, line)
            os.fsync(temporary_fd)
            os.close(temporary_fd)
            temporary_fd = -1
            os.rename(
                temporary_name,
                name,
                src_dir_fd=self._root_fd,
                dst_dir_fd=self._root_fd,
            )
            os.fsync(self._root_fd)
        except OSError as exc:
            raise HistoryError(f"cannot compact history log: {name}") from exc
        finally:
            if temporary_fd >= 0:
                os.close(temporary_fd)
            try:
                os.unlink(temporary_name, dir_fd=self._root_fd)
            except FileNotFoundError:
                pass

    def _snapshot_file_entries(self) -> Iterator[tuple[str, float]]:
        try:
            snapshots_fd = self._open_child_directory(
                self._root_fd,
                "snapshots",
                create=False,
            )
        except FileNotFoundError:
            return
        try:
            for first in os.listdir(snapshots_fd):
                if not re.fullmatch(r"[0-9a-f]{2}", first):
                    continue
                try:
                    first_fd = self._open_child_directory(snapshots_fd, first, create=False)
                except FileNotFoundError:
                    continue
                try:
                    for second in os.listdir(first_fd):
                        if not re.fullmatch(r"[0-9a-f]{2}", second):
                            continue
                        try:
                            second_fd = self._open_child_directory(first_fd, second, create=False)
                        except FileNotFoundError:
                            continue
                        try:
                            for name in os.listdir(second_fd):
                                digest = name[:-3] if name.endswith(".md") else ""
                                if (
                                    len(digest) != 64
                                    or digest[:2] != first
                                    or digest[2:4] != second
                                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                                ):
                                    continue
                                try:
                                    info = os.stat(
                                        name,
                                        dir_fd=second_fd,
                                        follow_symlinks=False,
                                    )
                                except FileNotFoundError:
                                    continue
                                self._validate_private_file(info, "snapshot blob")
                                yield digest, info.st_mtime
                        finally:
                            os.close(second_fd)
                finally:
                    os.close(first_fd)
        finally:
            os.close(snapshots_fd)

    def _prunable_blobs(self, references: set[str], cutoff: datetime) -> list[str]:
        prunable: list[str] = []
        for digest, modified_at in self._snapshot_file_entries():
            if digest not in references and datetime.fromtimestamp(
                modified_at, UTC
            ) < cutoff:
                prunable.append(digest)
        return prunable

    def _unlink_snapshot(self, digest: str) -> None:
        directory_fd, name = self._open_snapshot_directory(digest, create=False)
        try:
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            self._validate_private_file(info, "snapshot blob")
            os.unlink(name, dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _count_snapshot_blobs(self) -> int:
        return sum(1 for _ in self._snapshot_file_entries())
