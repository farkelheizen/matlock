from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import unittest
from collections.abc import MutableMapping
from pathlib import Path
from unittest.mock import patch

from matlock_db import (
    DatabaseConfig,
    VaultBindingError,
    initialize_repository,
    open_repository,
)
from matlock_fs import IncompleteDiscovery, MarkdownInventory, VaultFS
from matlock_history import HistoryStore
from matlock_ingest import (
    DocumentContext,
    IngestConfig,
    IngestError,
    IngestPipeline,
    PathOutcome,
)
from matlock_models import Chunk, IndexedDocument, JSONValue


def digest(value: str | bytes) -> str:
    data = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def indexed_document(path: str, raw: bytes, body: str) -> IndexedDocument:
    return IndexedDocument(
        path=path,
        raw_sha256=digest(raw),
        body=body,
        body_sha256=digest(body),
        effective_metadata={"title": path},
        processing_fingerprint=digest("old-profile"),
    )


def indexed_chunk(path: str, text: str) -> Chunk:
    return Chunk("legacy-chunk", path, 0, text, digest(text))


class IngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "vault"
        self.root.mkdir()
        self.filesystem = VaultFS(self.root)
        self.repository = initialize_repository(
            DatabaseConfig(Path(self.temp.name) / "index.sqlite3", "ingest-test")
        )
        self.history_store = HistoryStore(Path(self.temp.name) / ".matlock" / "history")
        self.pipeline = IngestPipeline(
            self.repository,
            self.filesystem,
            config=IngestConfig(backoff_base=0, backoff_cap=0),
            history_store=self.history_store,
        )

    def tearDown(self) -> None:
        self.history_store.close()
        self.repository.close()
        self.filesystem.close()
        self.temp.cleanup()

    def write(self, path: str, raw: bytes) -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return target

    def test_process_indexes_parsed_content_and_virtual_metadata_without_rewrite(self) -> None:
        raw = b"---\ntitle: note\n---\n# heading\nSome body text.\n"
        self.write("notes/one.md", raw)
        hook_calls: list[tuple[str, str]] = []

        def metadata_hook(
            context: DocumentContext, metadata: MutableMapping[str, JSONValue]
        ) -> None:
            hook_calls.append((context.path, context.body))
            metadata["project"] = "alpha"

        pipeline = IngestPipeline(
            self.repository,
            self.filesystem,
            metadata_hook=metadata_hook,
            metadata_hook_fingerprint=digest("metadata-hook-v1"),
        )

        self.assertEqual(pipeline.process_path("notes/one.md"), PathOutcome.PROCESSED)
        self.assertEqual(
            hook_calls,
            [("notes/one.md", "# heading\nSome body text.\n")],
        )
        self.assertEqual((self.root / "notes/one.md").read_bytes(), raw)
        with self.repository.read_snapshot() as snapshot:
            document = snapshot.get_document("notes/one.md")
            self.assertIsNotNone(document)
            assert document is not None
            self.assertEqual(document.body, "# heading\nSome body text.\n")
            self.assertEqual(document.effective_metadata["project"], "alpha")
            self.assertEqual(len(snapshot.get_chunks_for_document("notes/one.md")), 1)

    def test_idempotency_uses_raw_hash_not_mtime_or_file_size(self) -> None:
        target = self.write("notes/hash.md", b"alpha")
        self.assertEqual(self.pipeline.process_path("notes/hash.md"), PathOutcome.PROCESSED)
        initial = target.stat()

        os.utime(target, ns=(initial.st_atime_ns, initial.st_mtime_ns + 10_000_000))
        self.assertEqual(self.pipeline.process_path("notes/hash.md"), PathOutcome.SKIPPED)

        target.write_bytes(b"bravo")
        os.utime(target, ns=(initial.st_atime_ns, initial.st_mtime_ns))
        self.assertEqual(self.pipeline.process_path("notes/hash.md"), PathOutcome.PROCESSED)
        with self.repository.read_snapshot() as snapshot:
            document = snapshot.get_document("notes/hash.md")
            self.assertIsNotNone(document)
            assert document is not None
            self.assertEqual(document.raw_sha256, digest(b"bravo"))
        events = list(self.history_store.iter_history())
        self.assertEqual(
            [event.after_sha256 for event in events],
            [digest(b"alpha"), digest(b"bravo")],
        )
        self.assertEqual(
            [self.history_store.read_snapshot(event.snapshot_sha256) for event in events],
            [b"alpha", b"bravo"],
        )

    def test_failed_replacement_keeps_last_good_index(self) -> None:
        target = self.write("notes/stable.md", b"valid body")
        self.pipeline.process_path("notes/stable.md")
        with self.repository.read_snapshot() as snapshot:
            original = snapshot.get_document("notes/stable.md")
        self.assertIsNotNone(original)

        target.write_bytes(b"---\nkey: [\n---\nbroken")
        with self.assertRaises(IngestError) as raised:
            self.pipeline.process_path("notes/stable.md")

        self.assertEqual(raised.exception.failure.stage, "parse")
        with self.repository.read_snapshot() as snapshot:
            self.assertEqual(snapshot.get_document("notes/stable.md"), original)

    def test_metadata_hook_fingerprint_change_reindexes_same_raw_file(self) -> None:
        self.write("notes/hook.md", b"body")

        def first_hook(
            context: DocumentContext, metadata: MutableMapping[str, JSONValue]
        ) -> None:
            metadata["virtual"] = "first"

        def second_hook(
            context: DocumentContext, metadata: MutableMapping[str, JSONValue]
        ) -> None:
            metadata["virtual"] = "second"

        first = IngestPipeline(
            self.repository,
            self.filesystem,
            metadata_hook=first_hook,
            metadata_hook_fingerprint=digest("hook-one"),
        )
        second = IngestPipeline(
            self.repository,
            self.filesystem,
            metadata_hook=second_hook,
            metadata_hook_fingerprint=digest("hook-two"),
        )
        first.process_path("notes/hook.md")

        self.assertEqual(second.process_path("notes/hook.md"), PathOutcome.PROCESSED)
        with self.repository.read_snapshot() as snapshot:
            document = snapshot.get_document("notes/hook.md")
            self.assertIsNotNone(document)
            assert document is not None
            self.assertEqual(document.effective_metadata["virtual"], "second")

    def test_incomplete_inventory_never_prunes_indexed_paths(self) -> None:
        self.repository.replace_document(
            indexed_document("notes/retained.md", b"old", "old"),
            [indexed_chunk("notes/retained.md", "old")],
        )
        self.write("notes/live.md", b"live")
        inventory = MarkdownInventory(
            ("notes/live.md",),
            False,
            (IncompleteDiscovery("notes/unreadable", "permission_denied"),),
        )

        with patch.object(self.filesystem, "list_markdown", return_value=inventory):
            report = self.pipeline.run_once()

        self.assertFalse(report.inventory_complete)
        self.assertEqual(report.removed, 0)
        self.assertEqual(report.failures[0].stage, "discovery")
        with self.repository.read_snapshot() as snapshot:
            self.assertIsNotNone(snapshot.get_document("notes/retained.md"))
        self.assertFalse(
            any(event.op == "observed_delete" for event in self.history_store.iter_history())
        )

    def test_complete_inventory_prunes_absent_paths_before_upserts(self) -> None:
        self.repository.replace_document(
            indexed_document("notes/gone.md", b"old", "old"),
            [indexed_chunk("notes/gone.md", "old")],
        )
        self.write("notes/live.md", b"live")

        report = self.pipeline.run_once()

        self.assertTrue(report.inventory_complete)
        self.assertEqual(report.removed, 1)
        self.assertEqual(report.processed, 1)
        with self.repository.read_snapshot() as snapshot:
            self.assertIsNone(snapshot.get_document("notes/gone.md"))
            self.assertIsNotNone(snapshot.get_document("notes/live.md"))
        deleted = [
            event
            for event in self.history_store.iter_history()
            if event.op == "observed_delete"
        ]
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0].path, "notes/gone.md")
        self.assertEqual(deleted[0].before_sha256, digest(b"old"))
        self.assertIsNone(deleted[0].snapshot_sha256)

    def test_legacy_upgrade_backfills_content_before_vault_binding(self) -> None:
        legacy_path = Path(self.temp.name) / "legacy.sqlite3"
        raw = b"---\ntitle: legacy\n---\n# Heading\nlegacy body\n"
        body = "# Heading\nlegacy body\n"
        old_chunk = "legacy chunk"
        connection = sqlite3.connect(legacy_path)
        try:
            connection.executescript(
                """
                CREATE TABLE database_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE source_documents(
                    path TEXT PRIMARY KEY,sha256 TEXT NOT NULL,
                    processing_fingerprint TEXT NOT NULL,metadata_json TEXT NOT NULL,
                    embedding_model TEXT,embedding_version TEXT,ingested_at TEXT NOT NULL
                );
                CREATE TABLE chunks(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,chunk_id TEXT NOT NULL UNIQUE,
                    source_path TEXT NOT NULL,ordinal INTEGER NOT NULL,content TEXT NOT NULL,
                    UNIQUE(source_path,ordinal)
                );
                CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED,content);
                INSERT INTO database_metadata VALUES('schema_version','1');
                """
            )
            connection.execute(
                "INSERT INTO source_documents VALUES(?,?,?,?,?,?,?)",
                (
                    "notes/legacy.md",
                    digest(raw),
                    digest("old-profile"),
                    '{"title":"legacy"}',
                    None,
                    None,
                    "now",
                ),
            )
            connection.execute(
                """
                INSERT INTO chunks(chunk_id,source_path,ordinal,content)
                VALUES(?,?,?,?)
                """,
                ("legacy-chunk", "notes/legacy.md", 0, old_chunk),
            )
            connection.commit()
        finally:
            connection.close()

        self.write("notes/legacy.md", raw)
        legacy_repository = open_repository(
            DatabaseConfig(legacy_path, "legacy-vault")
        )
        try:
            pipeline = IngestPipeline(legacy_repository, self.filesystem)
            pipeline.upgrade_legacy_index()

            with self.assertRaises(VaultBindingError):
                legacy_repository.validate()
            legacy_repository.bind_vault_id(
                "legacy-vault",
                explicit_legacy_confirmation=True,
            )
            legacy_repository.validate()
            with legacy_repository.read_snapshot() as snapshot:
                document = snapshot.get_document("notes/legacy.md")
                chunk = snapshot.get_chunk("legacy-chunk")
                self.assertIsNotNone(document)
                self.assertIsNotNone(chunk)
                assert document is not None
                assert chunk is not None
                self.assertEqual(document.body, body)
                self.assertEqual(document.body_sha256, digest(body))
                self.assertEqual(chunk.content_sha256, digest(old_chunk))
        finally:
            legacy_repository.close()


if __name__ == "__main__":
    unittest.main()
