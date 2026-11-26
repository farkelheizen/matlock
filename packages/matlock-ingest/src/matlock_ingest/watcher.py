from __future__ import annotations

import os
import queue
import time
from collections.abc import Callable
from threading import Event

from matlock_db import BusyError, RepositoryError
from matlock_fs import ConcurrentModification, FileUnavailable, UnsafePath
from matlock_models import IngestFailure, IngestReport, canonical_relative_path
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from .errors import IngestError
from .models import PathOutcome, ProgressCallback
from .pipeline import IngestPipeline, _log_failure, _report_progress


class _VaultEventHandler(FileSystemEventHandler):
    def __init__(self, root: str, events: queue.Queue[str | None]) -> None:
        self._root = root
        self._events = events

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "modified", "deleted", "moved"}:
            return
        if event.is_directory:
            self._events.put(None)
            return
        if event.event_type == "moved":
            self._enqueue(getattr(event, "src_path", ""))
            self._enqueue(getattr(event, "dest_path", ""))
        else:
            self._enqueue(getattr(event, "src_path", ""))

    def _enqueue(self, raw_path: str) -> None:
        if not raw_path:
            return
        try:
            relative = os.path.relpath(raw_path, self._root).replace(os.sep, "/")
            relative = canonical_relative_path(relative)
        except (ValueError, TypeError):
            return
        if relative.endswith(".md"):
            self._events.put(relative)


class VaultWatcher:
    def __init__(
        self,
        pipeline: IngestPipeline,
        *,
        observer_factory: Callable[[], BaseObserver] = Observer,
    ) -> None:
        self.pipeline = pipeline
        self.observer_factory = observer_factory

    def run(
        self,
        stop_event: Event,
        on_progress: ProgressCallback | None = None,
        on_report: Callable[[IngestReport], None] | None = None,
    ) -> None:
        events: queue.Queue[str | None] = queue.Queue()
        handler = _VaultEventHandler(self.pipeline.filesystem.root, events)
        observer = self.observer_factory()
        observer.schedule(handler, self.pipeline.filesystem.root, recursive=True)
        observer.start()
        try:
            self._emit_report(self.pipeline.run_once(on_progress), on_report)
            now = time.monotonic()
            next_reconciliation = now + self.pipeline.config.reconciliation_interval
            pending: dict[str, float] = {}
            full_scan_at: float | None = None
            while not stop_event.is_set():
                now = time.monotonic()
                next_due = min((next_reconciliation, *pending.values()))
                if full_scan_at is not None:
                    next_due = min(next_due, full_scan_at)
                timeout = max(
                    0.0,
                    min(
                        self.pipeline.config.queue_poll_interval,
                        next_due - now,
                    ),
                )
                try:
                    event_path = events.get(timeout=timeout)
                except queue.Empty:
                    event_path = ""
                now = time.monotonic()
                if event_path is None:
                    full_scan_at = now + self.pipeline.config.coalesce_window
                elif event_path:
                    pending[event_path] = now + self.pipeline.config.coalesce_window

                if now >= next_reconciliation:
                    full_scan_at = now
                    next_reconciliation = now + self.pipeline.config.reconciliation_interval

                if full_scan_at is not None and full_scan_at <= now:
                    pending.clear()
                    full_scan_at = None
                    self._emit_report(self.pipeline.run_once(on_progress), on_report)
                    continue

                due_paths = sorted(
                    path for path, deadline in pending.items() if deadline <= now
                )
                for path in due_paths:
                    del pending[path]
                    self._process_path(path, on_progress, on_report)
        finally:
            observer.stop()
            observer.join()

    @staticmethod
    def _emit_report(
        report: IngestReport,
        callback: Callable[[IngestReport], None] | None,
    ) -> None:
        if callback is not None:
            callback(report)
        for failure in report.failures:
            _log_failure(failure)

    def _process_path(
        self,
        path: str,
        on_progress: ProgressCallback | None,
        on_report: Callable[[IngestReport], None] | None,
    ) -> None:
        try:
            if self.pipeline.filesystem.file_exists(path):
                outcome = self.pipeline.process_path(path)
                _report_progress(on_progress, path, outcome)
                if on_report is not None:
                    processed = int(outcome is PathOutcome.PROCESSED)
                    skipped = int(outcome is PathOutcome.SKIPPED)
                    on_report(
                        IngestReport(
                            discovered=1,
                            processed=processed,
                            skipped=skipped,
                        )
                    )
                return
            removed_record: tuple[str, str] | None = None
            for attempt in range(self.pipeline.config.file_attempts):
                try:
                    removed_record = self.pipeline.repository.remove_document_with_hash(path)
                    break
                except (BusyError, ConcurrentModification, RepositoryError):
                    if attempt + 1 == self.pipeline.config.file_attempts:
                        raise
                    delay = min(
                        self.pipeline.config.backoff_base * (2**attempt),
                        self.pipeline.config.backoff_cap,
                    )
                    if delay:
                        time.sleep(delay)
            if removed_record is not None:
                self.pipeline.record_observed_delete(*removed_record)
            outcome = PathOutcome.REMOVED
            _report_progress(on_progress, path, outcome)
            if on_report is not None:
                on_report(IngestReport(discovered=1, removed=int(removed_record is not None)))
        except RepositoryError as exc:
            failure = IngestFailure(path, "delete", type(exc).__name__.lower())
            _report_progress(on_progress, path, failure)
            self._emit_report(IngestReport(failures=(failure,)), on_report)
        except IngestError as exc:
            _report_progress(on_progress, path, exc.failure)
            self._emit_report(IngestReport(failures=(exc.failure,)), on_report)
        except (FileUnavailable, UnsafePath) as exc:
            failure = IngestFailure(path, "watch_event", type(exc).__name__.lower())
            _report_progress(on_progress, path, failure)
            self._emit_report(IngestReport(failures=(failure,)), on_report)
