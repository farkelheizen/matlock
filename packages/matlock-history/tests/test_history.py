from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from matlock_history import (
    HistoryEvent,
    HistoryIntegrityError,
    HistoryLogCorrupt,
    HistoryQuery,
    HistoryStore,
)
from matlock_history.models import HistoryOperation, HistorySource


def _event(
    timestamp: datetime,
    *,
    source: HistorySource = "mcp",
    op: HistoryOperation = "update",
    path: str = "notes/example.md",
    before: str | None = None,
    after: str | None = None,
    snapshot: str | None = None,
    restored_from: str | None = None,
) -> HistoryEvent:
    return HistoryEvent(
        ts=timestamp.isoformat().replace("+00:00", "Z"),
        source=source,
        op=op,
        path=path,
        principal="test",
        before_sha256=before,
        after_sha256=after,
        status="ok",
        snapshot_sha256=snapshot,
        restored_from_sha256=restored_from,
    )


class HistoryModelTests(unittest.TestCase):
    def test_event_json_round_trip_and_duplicate_fields_are_rejected(self) -> None:
        timestamp = datetime(2026, 1, 2, tzinfo=UTC)
        event = _event(timestamp, snapshot="a" * 64)
        decoded = HistoryEvent.from_json(
            json.dumps(event.to_dict(), separators=(",", ":"))
        )
        self.assertEqual(decoded, event)
        with self.assertRaises(ValueError):
            HistoryEvent.from_json(
                '{"ts":"2026-01-02T00:00:00Z","ts":"2026-01-02T00:00:00Z"}'
            )

    def test_event_requires_matching_source_operation_and_canonical_path(self) -> None:
        timestamp = datetime(2026, 1, 2, tzinfo=UTC)
        with self.assertRaises(ValueError):
            _event(timestamp, source="ingest", op="update")
        with self.assertRaises(ValueError):
            _event(timestamp, path="../outside.md")


class HistoryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / ".matlock" / "history"
        self.store = HistoryStore(self.root)
        self.addCleanup(self.store.close)

    def test_snapshots_are_content_addressed_private_and_idempotent(self) -> None:
        content = b"# Example\r\n"
        digest = hashlib.sha256(content).hexdigest()
        self.assertEqual(self.store.put_snapshot(content), digest)
        self.assertEqual(self.store.put_snapshot(content), digest)
        self.assertEqual(self.store.read_snapshot(digest), content)
        blob = self.root / "snapshots" / digest[:2] / digest[2:4] / f"{digest}.md"
        self.assertEqual(blob.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(blob.parent.glob("*.md")), [blob])
        self.assertEqual(list(blob.parent.iterdir()), [blob])

    def test_snapshot_reader_rejects_symlink_blobs(self) -> None:
        content = b"private note"
        digest = self.store.put_snapshot(content)
        blob = self.root / "snapshots" / digest[:2] / digest[2:4] / f"{digest}.md"
        outside = Path(self.temporary.name) / "outside.md"
        outside.write_bytes(content)
        blob.unlink()
        blob.symlink_to(outside)

        with self.assertRaises(HistoryIntegrityError):
            self.store.read_snapshot(digest)

    def test_history_query_reads_events_and_detects_torn_records(self) -> None:
        timestamp = datetime(2026, 2, 3, 10, tzinfo=UTC)
        self.store.record_event(_event(timestamp, path="notes/one.md"))
        self.store.record_event(_event(timestamp, path="notes/two.md"))
        found = list(self.store.iter_history(HistoryQuery(path="notes/one.md")))
        self.assertEqual([event.path for event in found], ["notes/one.md"])

        log_path = self.root / "mutations-2026-02-03.jsonl"
        with log_path.open("ab") as log_file:
            log_file.write(b'{"broken":')
        with self.assertRaises(HistoryLogCorrupt):
            list(self.store.iter_history())

    def test_concurrent_appends_produce_complete_history_records(self) -> None:
        timestamp = datetime.now(UTC).replace(microsecond=0)

        def append(index: int) -> None:
            self.store.record_event(_event(timestamp, after=f"{index:064x}"))

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(append, range(64)))

        events = list(self.store.iter_history())
        self.assertEqual(len(events), 64)
        self.assertEqual({event.after_sha256 for event in events}, {f"{i:064x}" for i in range(64)})

    def test_compaction_keeps_only_first_and_last_observed_write(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        day = (now.date() - timedelta(days=1))
        base = datetime(day.year, day.month, day.day, 9, tzinfo=UTC)
        for offset, source, op in (
            (0, "ingest", "observed_write"),
            (1, "ingest", "observed_write"),
            (2, "mcp", "update"),
            (3, "ingest", "observed_write"),
        ):
            self.store.record_event(
                _event(base + timedelta(minutes=offset), source=source, op=op)
            )

        result = self.store.compact_and_prune(
            min_snapshot_age_days=14,
            min_versions_per_path=5,
            now=now,
        )

        self.assertEqual(result["events_before"], 4)
        self.assertEqual(result["events_after"], 3)
        self.assertEqual(
            [event.op for event in self.store.iter_history()],
            ["observed_write", "update", "observed_write"],
        )

    def test_compaction_does_not_rewrite_the_active_daily_log(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        self.store.record_event(_event(now, source="ingest", op="observed_write"))
        log_path = self.root / f"mutations-{now.date().isoformat()}.jsonl"
        original_log = log_path.read_bytes()

        report = self.store.compact_and_prune(
            min_snapshot_age_days=14,
            min_versions_per_path=5,
            now=now,
        )

        self.assertEqual(report["closed_logs"], 0)
        self.assertEqual(log_path.read_bytes(), original_log)

    def test_compaction_preserves_cli_mutations_and_filters(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        day = now.date() - timedelta(days=1)
        timestamp = datetime(day.year, day.month, day.day, 9, tzinfo=UTC)
        self.store.record_event(_event(timestamp, source="mcp", op="update"))
        self.store.record_event(_event(timestamp + timedelta(minutes=1), source="cli", op="update"))
        self.store.compact_and_prune(min_snapshot_age_days=14, min_versions_per_path=5, now=now)
        self.assertEqual([event.source for event in self.store.iter_history()], ["mcp", "cli"])
        self.assertEqual(
            [event.source for event in self.store.iter_history(HistoryQuery(source="cli"))], ["cli"]
        )

    def test_expired_restore_blob_is_pruned_without_losing_provenance(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        old_time = now - timedelta(days=20)
        newer_time = now - timedelta(days=19)
        old_day = old_time.date()
        old_event_time = datetime(
            old_day.year,
            old_day.month,
            old_day.day,
            9,
            tzinfo=UTC,
        )
        new_day = newer_time.date()
        new_event_time = datetime(
            new_day.year,
            new_day.month,
            new_day.day,
            9,
            tzinfo=UTC,
        )
        old_digest = self.store.put_snapshot(b"restored-from-old")
        new_digest = self.store.put_snapshot(b"new-current-version")
        old_blob = (
            self.root / "snapshots" / old_digest[:2] / old_digest[2:4] / f"{old_digest}.md"
        )
        new_blob = (
            self.root / "snapshots" / new_digest[:2] / new_digest[2:4] / f"{new_digest}.md"
        )
        old_timestamp = (now - timedelta(days=20)).timestamp()
        os.utime(old_blob, (old_timestamp, old_timestamp))
        os.utime(new_blob, (old_timestamp, old_timestamp))
        self.store.record_event(
            _event(
                old_event_time,
                source="restore",
                op="restore",
                after=old_digest,
                restored_from=old_digest,
            )
        )
        self.store.record_event(
            _event(
                new_event_time,
                snapshot=new_digest,
                after=new_digest,
            )
        )

        result = self.store.compact_and_prune(
            min_snapshot_age_days=14,
            min_versions_per_path=1,
            now=now,
        )

        self.assertEqual(result["blobs_pruned"], 1)
        events = list(self.store.iter_history())
        self.assertEqual(events[0].restored_from_sha256, old_digest)
        self.assertIsNone(events[0].snapshot_sha256)
        self.assertFalse(old_blob.exists())
        self.assertTrue(new_blob.exists())

    def test_dry_run_and_pruning_respect_per_path_version_floor(self) -> None:
        now = datetime.now(UTC).replace(microsecond=0)
        day = now.date() - timedelta(days=20)
        base = datetime(day.year, day.month, day.day, 9, tzinfo=UTC)
        digests = []
        for index in range(6):
            digest = self.store.put_snapshot(f"version-{index}".encode())
            digests.append(digest)
            self.store.record_event(
                _event(
                    base + timedelta(minutes=index),
                    snapshot=digest,
                    before=digest,
                )
            )
        for digest in digests:
            blob = self.root / "snapshots" / digest[:2] / digest[2:4] / f"{digest}.md"
            old_timestamp = (now - timedelta(days=20)).timestamp()
            os.utime(blob, (old_timestamp, old_timestamp))

        preview = self.store.compact_and_prune(
            min_snapshot_age_days=14,
            min_versions_per_path=2,
            dry_run=True,
            now=now,
        )
        self.assertEqual(preview["blobs_pruned"], 4)
        self.assertEqual(sum(1 for _ in self.root.glob("snapshots/**/*.md")), 6)

        result = self.store.compact_and_prune(
            min_snapshot_age_days=14,
            min_versions_per_path=2,
            now=now,
        )
        self.assertEqual(result["blobs_pruned"], 4)
        self.assertEqual(sum(1 for _ in self.root.glob("snapshots/**/*.md")), 2)
        retained = [
            event.snapshot_sha256
            for event in self.store.iter_history()
            if event.snapshot_sha256 is not None
        ]
        self.assertEqual(set(retained), set(digests[-2:]))
