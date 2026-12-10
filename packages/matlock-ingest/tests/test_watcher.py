from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from matlock_db import BusyError, DatabaseConfig, initialize_repository
from matlock_fs import VaultFS
from matlock_history import HistoryStore
from matlock_ingest import (
    IngestConfig,
    IngestPipeline,
    PathOutcome,
    ProgressCallback,
    VaultWatcher,
)
from matlock_models import IngestReport
from watchdog.events import (
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileSystemEventHandler,
    FileSystemMovedEvent,
)
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver


class VaultWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        vault = root / "vault"
        vault.mkdir()
        self.filesystem = VaultFS(vault)
        self.vault = Path(self.filesystem.root)
        self.repository = initialize_repository(
            DatabaseConfig(root / "index.sqlite3", "watcher-test")
        )
        self.history_store = HistoryStore(root / ".matlock" / "history")
        self.pipeline = IngestPipeline(
            self.repository,
            self.filesystem,
            config=IngestConfig(
                reconciliation_interval=10,
                coalesce_window=0.01,
                queue_poll_interval=0.002,
                backoff_base=0,
                backoff_cap=0,
            ),
            history_store=self.history_store,
        )

    def tearDown(self) -> None:
        self.history_store.close()
        self.repository.close()
        self.filesystem.close()
        self.temp.cleanup()

    def make_observer(
        self,
    ) -> tuple[BaseObserver, list[FileSystemEventHandler], Mock, Mock, Mock]:
        observer = Observer()
        handlers: list[FileSystemEventHandler] = []

        def schedule(
            handler: FileSystemEventHandler, _path: str, *, recursive: bool
        ) -> None:
            handlers.append(handler)

        schedule_mock = Mock(side_effect=schedule)
        start_mock = Mock()
        stop_mock = Mock()
        join_mock = Mock()
        observer.schedule = schedule_mock  # type: ignore[method-assign]
        observer.start = start_mock  # type: ignore[method-assign]
        observer.stop = stop_mock  # type: ignore[method-assign]
        observer.join = join_mock  # type: ignore[method-assign]
        return observer, handlers, start_mock, stop_mock, join_mock

    def test_observer_starts_before_initial_scan_and_stops_cleanly(self) -> None:
        stop_event = threading.Event()
        observer, _, start_mock, stop_mock, join_mock = self.make_observer()
        started = [False]
        start_mock.side_effect = lambda: started.__setitem__(0, True)

        def initial_scan(_on_progress: ProgressCallback | None) -> IngestReport:
            self.assertTrue(started[0])
            stop_event.set()
            return IngestReport()

        with patch.object(self.pipeline, "run_once", side_effect=initial_scan):
            VaultWatcher(
                self.pipeline,
                observer_factory=lambda: observer,
            ).run(stop_event)

        stop_mock.assert_called_once_with()
        join_mock.assert_called_once_with()

    def test_duplicate_delete_and_create_hints_recheck_current_file_state(self) -> None:
        stop_event = threading.Event()
        observer, handlers, start_mock, stop_mock, join_mock = self.make_observer()
        target = self.vault / "notes" / "replaced.md"
        target.parent.mkdir()
        target.write_text("replacement", encoding="utf-8")
        stop_guard = threading.Timer(1, stop_event.set)
        stop_guard.start()

        def start_and_emit() -> None:
            for event in (
                FileDeletedEvent(str(target)),
                FileCreatedEvent(str(target)),
                FileModifiedEvent(str(target)),
            ):
                handlers[0].on_any_event(event)

        start_mock.side_effect = start_and_emit

        def process_path(path: str) -> PathOutcome:
            self.assertEqual(path, "notes/replaced.md")
            stop_event.set()
            return PathOutcome.PROCESSED

        try:
            with (
                patch.object(self.pipeline, "run_once", return_value=IngestReport()),
                patch.object(
                    self.pipeline, "process_path", side_effect=process_path
                ) as process,
                patch.object(self.repository, "remove_document_with_hash") as remove,
            ):
                VaultWatcher(
                    self.pipeline,
                    observer_factory=lambda: observer,
                ).run(stop_event)
        finally:
            stop_guard.cancel()

        process.assert_called_once_with("notes/replaced.md")
        remove.assert_not_called()
        stop_mock.assert_called_once_with()
        join_mock.assert_called_once_with()

    def test_move_event_hints_both_paths_and_periodic_scan_reconciles(self) -> None:
        stop_event = threading.Event()
        observer, handlers, start_mock, stop_mock, join_mock = self.make_observer()
        source = self.vault / "notes" / "before.md"
        destination = self.vault / "notes" / "after.md"
        destination.parent.mkdir()
        destination.write_text("moved", encoding="utf-8")
        stop_guard = threading.Timer(1, stop_event.set)
        stop_guard.start()

        def start_and_emit() -> None:
            handlers[0].on_any_event(FileSystemMovedEvent(str(source), str(destination)))

        start_mock.side_effect = start_and_emit

        def file_exists(path: str) -> bool:
            return path == "notes/after.md"

        def process_path(path: str) -> PathOutcome:
            self.assertEqual(path, "notes/after.md")
            stop_event.set()
            return PathOutcome.PROCESSED

        try:
            with (
                patch.object(self.pipeline, "run_once", return_value=IngestReport()),
                patch.object(
                    self.pipeline.filesystem, "file_exists", side_effect=file_exists
                ),
                patch.object(
                    self.pipeline, "process_path", side_effect=process_path
                ) as process,
                patch.object(
                    self.repository,
                    "remove_document_with_hash",
                    return_value=("notes/before.md", "a" * 64),
                ) as remove,
            ):
                VaultWatcher(
                    self.pipeline,
                    observer_factory=lambda: observer,
                ).run(stop_event)
        finally:
            stop_guard.cancel()

        remove.assert_called_once_with("notes/before.md")
        events = list(self.history_store.iter_history())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].op, "observed_delete")
        self.assertEqual(events[0].before_sha256, "a" * 64)
        process.assert_called_once_with("notes/after.md")
        stop_mock.assert_called_once_with()
        join_mock.assert_called_once_with()

    def test_delete_retries_busy_repository_operation(self) -> None:
        stop_event = threading.Event()
        observer, handlers, start_mock, _, _ = self.make_observer()
        deleted = self.vault / "notes" / "retry.md"

        def start_and_emit() -> None:
            handlers[0].on_any_event(FileDeletedEvent(str(deleted)))

        start_mock.side_effect = start_and_emit

        def report_and_stop(report: IngestReport) -> None:
            if report.removed:
                stop_event.set()

        with (
            patch.object(self.pipeline, "run_once", return_value=IngestReport()),
            patch.object(
                self.repository,
                "remove_document_with_hash",
                side_effect=[BusyError("busy"), ("notes/retry.md", "b" * 64)],
            ) as remove,
        ):
            VaultWatcher(
                self.pipeline,
                observer_factory=lambda: observer,
            ).run(stop_event, on_report=report_and_stop)

        self.assertEqual(remove.call_count, 2)
        remove.assert_called_with("notes/retry.md")

    def test_periodic_reconciliation_runs_until_clean_stop(self) -> None:
        stop_event = threading.Event()
        observer, _, _, stop_mock, join_mock = self.make_observer()
        self.pipeline.config = IngestConfig(
            reconciliation_interval=1,
            coalesce_window=0.01,
            queue_poll_interval=0.002,
        )
        timer = threading.Timer(1.1, stop_event.set)
        timer.start()

        try:
            with patch.object(
                self.pipeline, "run_once", return_value=IngestReport()
            ) as run_once:
                VaultWatcher(
                    self.pipeline,
                    observer_factory=lambda: observer,
                ).run(stop_event)
        finally:
            timer.cancel()

        self.assertGreaterEqual(run_once.call_count, 2)
        stop_mock.assert_called_once_with()
        join_mock.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
