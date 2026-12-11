from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from matlock_db import (
    BusyError,
    DatabaseConfig,
    RepositoryError,
    SchemaMigrationRequired,
    VaultBindingError,
    VectorUnavailable,
    initialize_repository,
    open_repository,
    open_repository_for_binding,
)
from matlock_db.repository import SQLiteReadSnapshot, _document_from_row
from matlock_models import (
    Chunk,
    IndexedDocument,
    LegacyBackfillTarget,
    LegacyDocumentBackfill,
    SearchCandidate,
    SearchChannel,
    SearchRequest,
)


def digest(value: str | bytes) -> str:
    data = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def doc(path: str, body: str, *, raw: str | None = None) -> IndexedDocument:
    return IndexedDocument(
        path=path,
        raw_sha256=digest(raw if raw is not None else body),
        body=body,
        body_sha256=digest(body),
        effective_metadata={"topic": path.split(".", 1)[0], "visible": True},
        processing_fingerprint=digest("processing-v1"),
        embedding_model="fake-model",
        embedding_version="1",
    )


def chunk(path: str, ordinal: int, text: str, *, chunk_id: str | None = None) -> Chunk:
    return Chunk(
        chunk_id=chunk_id or f"{digest(f'{path}:{ordinal}')[:24]}",
        source_path=path,
        ordinal=ordinal,
        text=text,
        content_sha256=digest(text),
    )


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "index.sqlite3"
        self.config = DatabaseConfig(
            self.path,
            "vault-test",
            busy_timeout_ms=50,
            vector_dimensions=2,
            embedding_space="test-space",
        )
        self.repository = initialize_repository(self.config)

    def tearDown(self) -> None:
        self.repository.close()
        self.temp.cleanup()

    def test_path_patterns_filter_all_candidate_channels_and_bind_cursors(self) -> None:
        paths = (
            "notes/a.md",
            "notes/.hidden.md",
            "notes/sub/b.md",
            "notes/a*.md",
            "notes/a[*].md",
            "notes/[x]?.md",
            "notes/café.md",
            "notes/\U0010ffffa.md",
            "notes/' OR 1=1 --.md",
            "Notes/a.md",
            "notes-other/a.md",
        )
        for path in paths:
            document = doc(path, "shared")
            self.repository.replace_document(document, [chunk(path, 0, "shared")], [[1.0, 0.0]])
        cases = {
            "notes/*.md": set(paths[:2] + paths[3:9]),
            "notes/**/*.md": set(paths[:9]),
            "notes/**": set(paths[:9]),
            "notes/a[*].md": {"notes/a*.md"},
            "notes/[x]?.md": {"notes/[x]?.md"},
            "notes/caf*.md": {"notes/café.md"},
            "notes/\U0010ffff*.md": {"notes/\U0010ffffa.md"},
            "notes/' OR 1=1 --.md": {"notes/' OR 1=1 --.md"},
            "Notes/a.md": {"Notes/a.md"},
        }
        with self.repository.read_snapshot() as snapshot:
            for pattern, expected in cases.items():
                for channel in (SearchChannel.METADATA, SearchChannel.FTS, SearchChannel.VECTOR):
                    request = SearchRequest(
                        mode="vector" if channel is SearchChannel.VECTOR else "fts",
                        query="shared",
                        query_vector=(1.0, 0.0),
                        embedding_space="test-space",
                        path_pattern=pattern,
                    )
                    with self.subTest(pattern=pattern, channel=channel):
                        page = snapshot.search_candidates(request, channel, None, 100)
                        self.assertEqual(
                            {candidate.document.path for candidate in page.candidates}, expected
                        )
            request = SearchRequest(mode="metadata", path_pattern="notes/**/*.md")
            first = snapshot.search_candidates(request, SearchChannel.METADATA, None, 1)
            self.assertIsNotNone(first.next_cursor)
            with self.assertRaises(ValueError):
                snapshot.search_candidates(
                    replace(request, path_pattern="notes/*.md"),
                    SearchChannel.METADATA,
                    first.next_cursor,
                    1,
                )

    def test_initialize_wal_binding_and_schema_validation(self) -> None:
        self.repository.validate()
        self.assertEqual(self.repository.get_vault_id(), "vault-test")
        connection = sqlite3.connect(self.path)
        try:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            connection.close()
        with self.assertRaises(VaultBindingError):
            open_repository(DatabaseConfig(self.path, "another-vault"))

    def test_index_mode_changes_are_rejected_without_mutating_either_index(self) -> None:
        neural = doc("neural.md", "preserved vector")
        self.repository.replace_document(
            neural,
            [chunk(neural.path, 0, "preserved vector")],
            [[1, 0]],
        )
        with self.assertRaisesRegex(VectorUnavailable, "separate fts_only index"):
            open_repository(DatabaseConfig(self.path, "vault-test"))
        with self.assertRaisesRegex(VectorUnavailable, "dimensions are incompatible"):
            open_repository(
                DatabaseConfig(
                    self.path,
                    "vault-test",
                    vector_dimensions=3,
                    embedding_space="test-space",
                )
            )
        with self.repository.read_snapshot() as snapshot:
            page = snapshot.search_candidates(
                SearchRequest(
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_space="test-space",
                ),
                SearchChannel.VECTOR,
                None,
                10,
            )
            self.assertEqual([item.document.path for item in page.candidates], ["neural.md"])
        lexical_path = Path(self.temp.name) / "lexical.sqlite3"
        lexical = initialize_repository(DatabaseConfig(lexical_path, "vault-test"))
        try:
            with self.assertRaisesRegex(VectorUnavailable, "separate neural index"):
                open_repository(
                    DatabaseConfig(
                        lexical_path,
                        "vault-test",
                        vector_dimensions=2,
                        embedding_space="test-space",
                    )
                )
            with lexical.read_snapshot() as snapshot:
                self.assertIsNone(snapshot.get_document("neural.md"))
        finally:
            lexical.close()

    def test_fts_index_with_embedding_space_label_remains_compatible(self) -> None:
        path = Path(self.temp.name) / "fts-space-label.sqlite3"
        config = DatabaseConfig(path, "vault-test", embedding_space="unused-label")
        repository = initialize_repository(config)
        repository.validate()
        repository.close()
        reopened = open_repository(config)
        try:
            reopened.validate()
        finally:
            reopened.close()

    def test_legacy_migration_rejects_mode_change_before_writes(self) -> None:
        neural = doc("legacy-neural.md", "preserved legacy vector")
        self.repository.replace_document(
            neural,
            [chunk(neural.path, 0, "preserved legacy vector")],
            [[1, 0]],
        )
        self.repository.close()
        connection = sqlite3.connect(self.path)
        try:
            connection.execute(
                "UPDATE database_metadata SET value='2' WHERE key='schema_version'"
            )
            connection.commit()
        finally:
            connection.close()
        lexical = open_repository(DatabaseConfig(self.path, "vault-test"))
        try:
            with self.assertRaisesRegex(VectorUnavailable, "separate fts_only index"):
                lexical.migrate_legacy_schema([])
        finally:
            lexical.close()
        connection = sqlite3.connect(self.path)
        try:
            import sqlite_vec

            connection.enable_load_extension(True)
            try:
                sqlite_vec.load(connection)
            finally:
                connection.enable_load_extension(False)
            self.assertEqual(
                connection.execute(
                    "SELECT value FROM database_metadata WHERE key='schema_version'"
                ).fetchone()[0],
                "2",
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM source_documents").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0],
                1,
            )
        finally:
            connection.close()

    def test_competing_neural_writer_cannot_change_bound_embedding_identity(self) -> None:
        path = Path(self.temp.name) / "competing.sqlite3"
        base = DatabaseConfig(path, "vault-test", vector_dimensions=2, embedding_space="shared")
        initialized = initialize_repository(base)
        initialized.close()
        identity_a = DatabaseConfig(
            path,
            "vault-test",
            vector_dimensions=2,
            embedding_space="shared",
            embedding_identity=digest("identity-a"),
            embedding_model="model-a",
            embedding_version="version-a",
        )
        identity_b = DatabaseConfig(
            path,
            "vault-test",
            vector_dimensions=2,
            embedding_space="shared",
            embedding_identity=digest("identity-b"),
            embedding_model="model-b",
            embedding_version="version-b",
        )
        writer_a = open_repository(identity_a)
        writer_b = open_repository(identity_b)
        try:
            document_a = replace(
                doc("a.md", "identity A"),
                embedding_model="model-a",
                embedding_version="version-a",
            )
            writer_a.replace_document(document_a, [chunk("a.md", 0, "identity A")], [[1, 0]])
            document_b = replace(
                doc("b.md", "identity B"),
                embedding_model="model-b",
                embedding_version="version-b",
            )
            with self.assertRaisesRegex(VectorUnavailable, "incompatible"):
                writer_b.replace_document(document_b, [chunk("b.md", 0, "identity B")], [[0, 1]])
            with writer_a.read_snapshot() as snapshot:
                self.assertIsNotNone(snapshot.get_document("a.md"))
                self.assertIsNone(snapshot.get_document("b.md"))
        finally:
            writer_a.close()
            writer_b.close()

    def test_legacy_neural_index_requires_provable_compatible_identity(self) -> None:
        legacy_path = Path(self.temp.name) / "legacy-compatible.sqlite3"
        legacy = initialize_repository(
            DatabaseConfig(
                legacy_path,
                "vault-test",
                vector_dimensions=2,
                embedding_space="test-space",
            )
        )
        legacy.replace_document(
            doc("legacy.md", "legacy"),
            [chunk("legacy.md", 0, "legacy")],
            [[1, 0]],
        )
        legacy.close()
        with sqlite3.connect(legacy_path) as connection:
            connection.execute(
                "DELETE FROM database_metadata WHERE key IN "
                "('index_mode','embedding_identity','embedding_model','embedding_version')"
            )
        compatible = open_repository(
            DatabaseConfig(
                legacy_path,
                "vault-test",
                vector_dimensions=2,
                embedding_space="test-space",
                embedding_identity=digest("legacy-identity"),
                embedding_model="fake-model",
                embedding_version="1",
            )
        )
        compatible.close()

        with sqlite3.connect(legacy_path) as connection:
            connection.execute(
                "UPDATE source_documents SET embedding_model=NULL,embedding_version=NULL"
            )
        with self.assertRaisesRegex(VectorUnavailable, "identity is missing"):
            open_repository(
                DatabaseConfig(
                    legacy_path,
                    "vault-test",
                    vector_dimensions=2,
                    embedding_space="test-space",
                    embedding_identity=digest("legacy-identity"),
                    embedding_model="fake-model",
                    embedding_version="1",
                )
            )

        mixed_path = Path(self.temp.name) / "legacy-mixed.sqlite3"
        mixed = initialize_repository(
            DatabaseConfig(
                mixed_path,
                "vault-test",
                vector_dimensions=2,
                embedding_space="test-space",
            )
        )
        mixed.replace_document(doc("a.md", "a"), [chunk("a.md", 0, "a")], [[1, 0]])
        mixed.replace_document(doc("b.md", "b"), [chunk("b.md", 0, "b")], [[0, 1]])
        mixed.close()
        with sqlite3.connect(mixed_path) as connection:
            connection.execute(
                "DELETE FROM database_metadata WHERE key IN "
                "('index_mode','embedding_identity','embedding_model','embedding_version')"
            )
            connection.execute(
                "UPDATE source_documents SET embedding_model='other-model' WHERE path='b.md'"
            )
        with self.assertRaisesRegex(VectorUnavailable, "identity is missing, mixed"):
            open_repository(
                DatabaseConfig(
                    mixed_path,
                    "vault-test",
                    vector_dimensions=2,
                    embedding_space="test-space",
                    embedding_identity=digest("legacy-identity"),
                    embedding_model="fake-model",
                    embedding_version="1",
                )
            )

    def test_vector_candidates_materialize_each_document_once(self) -> None:
        first = replace(
            doc("a.md", "first"),
            effective_metadata={"topic": "a", "nested": {"tag": "original"}},
        )
        chunks = [chunk(first.path, ordinal, f"chunk {ordinal}") for ordinal in range(3)]
        self.repository.replace_document(first, chunks, [[1.0, 0.0]] * len(chunks))
        second = doc("b.md", "second")
        self.repository.replace_document(second, [chunk(second.path, 0, "chunk")], [[0.0, 1.0]])
        unindexed = doc("unindexed.md", "unindexed")
        self.repository.replace_document(unindexed, [])
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "UPDATE source_documents SET body=? WHERE path=?", ("tampered", unindexed.path)
            )
        request = SearchRequest(
            mode="vector", query_vector=(1.0, 0.0), embedding_space="test-space"
        )
        with (
            patch("matlock_db.repository._VECTOR_DOCUMENT_BATCH_SIZE", 1),
            patch("matlock_db.repository._document_from_row", wraps=_document_from_row) as load,
        ):
            with self.repository.read_snapshot() as snapshot:
                page = snapshot.search_candidates(request, SearchChannel.VECTOR, None, 2)
                self.assertEqual(
                    [
                        (item.document.path, item.chunk.ordinal, item.rank)
                        for item in page.candidates
                        if item.chunk is not None
                    ],
                    [("a.md", 0, 1), ("a.md", 1, 2)],
                )
                self.assertEqual([item.score for item in page.candidates], [1.0, 1.0])
                self.assertEqual(load.call_count, 2)
                nested = page.candidates[0].document.effective_metadata["nested"]
                assert isinstance(nested, dict)
                nested["tag"] = "modified"
                self.assertEqual(
                    page.candidates[1].document.effective_metadata["nested"], {"tag": "original"}
                )
                next_page = snapshot.search_candidates(
                    request, SearchChannel.VECTOR, page.next_cursor, 2
                )
                self.assertEqual(
                    [
                        (item.document.path, item.chunk.ordinal, item.rank)
                        for item in next_page.candidates
                        if item.chunk is not None
                    ],
                    [("a.md", 2, 3), ("b.md", 0, 4)],
                )
                self.assertEqual(
                    next_page.candidates[0].document.effective_metadata["nested"],
                    {"tag": "original"},
                )
                self.assertEqual([item.score for item in next_page.candidates], [1.0, 0.0])
                self.assertIsNone(next_page.next_cursor)
                self.assertEqual(load.call_count, 2)

                filtered = SearchRequest(
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_space="test-space",
                    metadata_filters={"topic": "b"},
                )
                result = snapshot.search_candidates(filtered, SearchChannel.VECTOR, None, 2)
                self.assertEqual(
                    [(c.document.path, c.rank) for c in result.candidates], [("b.md", 4)]
                )
                empty = replace(filtered, metadata_filters={"topic": "none"})
                result = snapshot.search_candidates(empty, SearchChannel.VECTOR, None, 2)
                self.assertEqual(result.candidates, ())
                self.assertIsNone(result.next_cursor)

    def test_vector_candidates_reject_corrupt_document_even_when_filtered(self) -> None:
        document = doc("a.md", "body")
        self.repository.replace_document(
            document, [chunk(document.path, 0, "chunk")], [[1.0, 0.0]]
        )
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "UPDATE source_documents SET body=? WHERE path=?", ("tampered", document.path)
            )
        request = SearchRequest(
            mode="vector",
            query_vector=(1.0, 0.0),
            embedding_space="test-space",
            metadata_filters={"topic": "unrelated"},
        )
        with self.repository.read_snapshot() as snapshot:
            with self.assertRaisesRegex(ValueError, "body_sha256"):
                snapshot.search_candidates(request, SearchChannel.VECTOR, None, 2)

    def test_vector_pages_reuse_snapshot_results_without_leaking_mutations(self) -> None:
        for path, vector in (
            ("a.md", [1.0, 0.0]),
            ("b.md", [0.8, 0.2]),
            ("c.md", [0.0, 1.0]),
        ):
            document = doc(path, path)
            if path == "a.md":
                document = replace(
                    document, effective_metadata={"topic": "a", "nested": {"tag": "original"}}
                )
            self.repository.replace_document(document, [chunk(path, 0, path)], [vector])
        request = SearchRequest(
            mode="vector", query_vector=(1.0, 0.0), embedding_space="test-space"
        )
        original = SQLiteReadSnapshot._vector_candidates
        passes = 0

        def count_passes(
            snapshot: SQLiteReadSnapshot, search: SearchRequest
        ) -> list[SearchCandidate]:
            nonlocal passes
            passes += 1
            return original(snapshot, search)

        with patch.object(SQLiteReadSnapshot, "_vector_candidates", count_passes):
            with self.repository.read_snapshot() as snapshot:
                first = snapshot.search_candidates(request, SearchChannel.VECTOR, None, 1)
                self.assertEqual(first.candidates[0].document.path, "a.md")
                first.candidates[0].document.effective_metadata["topic"] = "modified"
                nested = first.candidates[0].document.effective_metadata["nested"]
                assert isinstance(nested, dict)
                nested["tag"] = "modified"
                second = snapshot.search_candidates(
                    request, SearchChannel.VECTOR, first.next_cursor, 1
                )
                self.assertEqual(second.candidates[0].document.path, "b.md")
                again = snapshot.search_candidates(request, SearchChannel.VECTOR, None, 1)
                self.assertEqual(again.candidates[0].document.effective_metadata["topic"], "a")
                self.assertEqual(
                    again.candidates[0].document.effective_metadata["nested"],
                    {"tag": "original"},
                )
                self.assertEqual(passes, 1)
                with self.assertRaises(ValueError):
                    snapshot.search_candidates(request, SearchChannel.VECTOR, "invalid", 1)
                self.assertEqual(passes, 1)

                changed = doc("a.md", "updated")
                self.repository.replace_document(
                    changed, [chunk("a.md", 0, "updated")], [[1.0, 0.0]]
                )
                self.assertEqual(
                    snapshot.search_candidates(request, SearchChannel.VECTOR, None, 1)
                    .candidates[0]
                    .document.body,
                    "a.md",
                )
                filtered = SearchRequest(
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_space="test-space",
                    metadata_filters={"topic": "b"},
                )
                result = snapshot.search_candidates(filtered, SearchChannel.VECTOR, None, 1)
                self.assertEqual(result.candidates[0].document.path, "b.md")
                self.assertEqual(passes, 2)
                other_vector = SearchRequest(
                    mode="vector", query_vector=(0.0, 1.0), embedding_space="test-space"
                )
                result = snapshot.search_candidates(other_vector, SearchChannel.VECTOR, None, 1)
                self.assertEqual(result.candidates[0].document.path, "c.md")
                self.assertEqual(passes, 3)

            with self.assertRaises(sqlite3.ProgrammingError):
                snapshot.search_candidates(other_vector, SearchChannel.VECTOR, None, 1)
            self.assertEqual(passes, 4)

            with self.repository.read_snapshot() as snapshot:
                result = snapshot.search_candidates(request, SearchChannel.VECTOR, None, 1)
                self.assertEqual(result.candidates[0].document.body, "updated")
                self.assertEqual(passes, 5)

    def test_upsert_atomicity_fts_vector_and_single_read_snapshot(self) -> None:
        first = doc("first.md", "lunar note", raw="raw-first")
        second = doc("second.md", "solar note", raw="raw-second")
        first_chunk = chunk(first.path, 0, "lunar rocks")
        second_chunk = chunk(second.path, 0, "solar flares")
        self.repository.replace_document(first, [first_chunk], [[1.0, 0.0]])
        self.repository.replace_document(second, [second_chunk], [[0.0, 1.0]])
        self.repository.set_attributes(
            "document", first.body_sha256, {"scan": {"status": "clean"}}
        )

        with self.repository.read_snapshot() as snapshot:
            self.assertEqual(snapshot.document_paths(), ("first.md", "second.md"))
            self.assertEqual(snapshot.get_chunk(first_chunk.chunk_id), first_chunk)
            self.assertEqual(snapshot.get_chunks_for_document(first.path), (first_chunk,))
            self.assertEqual(
                snapshot.get_attributes("document", first.body_sha256),
                {"scan": {"status": "clean"}},
            )
            self.assertEqual(snapshot.get_document("first.md"), first)
            fts = snapshot.search_candidates(
                SearchRequest(query="lunar", mode="fts"), SearchChannel.FTS, None, 1
            )
            self.assertEqual(fts.candidates[0].chunk, first_chunk)
            vector = snapshot.search_candidates(
                SearchRequest(
                    mode="vector",
                    query_vector=(1.0, 0.0),
                    embedding_space="test-space",
                ),
                SearchChannel.VECTOR,
                None,
                1,
            )
            self.assertEqual(vector.candidates[0].chunk, first_chunk)
            page = snapshot.search_candidates(
                SearchRequest(mode="metadata"),
                SearchChannel.METADATA,
                None,
                1,
            )
            self.assertIsNotNone(page.next_cursor)
            next_page = snapshot.search_candidates(
                SearchRequest(mode="metadata"),
                SearchChannel.METADATA,
                page.next_cursor,
                1,
            )
            self.assertEqual(next_page.candidates[0].document.path, "second.md")

            changed = doc("first.md", "new body", raw="raw-new")
            self.repository.replace_document(
                changed, [chunk("first.md", 0, "new body")], [[1.0, 0.0]]
            )
            self.repository.set_attributes(
                "document", first.body_sha256, {"concurrent": True}
            )
            self.assertEqual(snapshot.get_document("first.md"), first)
            self.assertEqual(
                snapshot.get_attributes("document", first.body_sha256),
                {"scan": {"status": "clean"}},
            )

        with self.repository.read_snapshot() as snapshot:
            self.assertEqual(snapshot.get_document("first.md"), changed)
            self.assertEqual(
                snapshot.get_attributes("document", first.body_sha256),
                {"concurrent": True, "scan": {"status": "clean"}},
            )

    def test_failed_chunk_replacement_rolls_back_last_good_document(self) -> None:
        original = doc("stable.md", "original", raw="original-raw")
        original_chunk = chunk("stable.md", 0, "original")
        self.repository.replace_document(original, [original_chunk], [[1.0, 1.0]])
        other = doc("other.md", "other", raw="other-raw")
        self.repository.replace_document(
            other, [chunk("other.md", 0, "other", chunk_id="shared-id")], [[0.0, 1.0]]
        )
        replacement = doc("stable.md", "replacement", raw="replacement-raw")
        duplicated = chunk("stable.md", 0, "replacement", chunk_id="shared-id")
        second = chunk("stable.md", 1, "other", chunk_id="second-id")
        with self.assertRaises(RepositoryError):
            self.repository.replace_document(
                replacement, [duplicated, second], [[1.0, 0.0], [0.0, 1.0]]
            )
        with self.repository.read_snapshot() as snapshot:
            self.assertEqual(snapshot.get_document("stable.md"), original)
            self.assertEqual(snapshot.get_chunk(original_chunk.chunk_id), original_chunk)
        with self.assertRaises(ValueError):
            self.repository.replace_document(replacement, [chunk("stable.md", 0, "x")], [])

    def test_content_attributes_merge_and_fingerprint_reset_preserve_other_namespaces(self) -> None:
        body = "scannable"
        body_hash = digest(body)
        self.repository.set_attributes(
            "document",
            body_hash,
            {"secret_scan": {"fingerprint": digest("scan"), "status": "clean"}},
        )
        self.repository.set_attributes("document", body_hash, {"custom": {"score": 3}})
        attrs = self.repository.get_attributes("document", body_hash)
        self.assertIn("secret_scan", attrs)
        self.assertIn("custom", attrs)
        self.assertEqual(
            self.repository.unscanned_content("document", digest("scan"), 10), ()
        )
        selector = {"domain": "document", "fingerprint": digest("scan")}
        self.assertEqual(self.repository.reset_scan_results(selector, dry_run=True), 1)
        self.assertIn("secret_scan", self.repository.get_attributes("document", body_hash))
        self.assertEqual(self.repository.reset_scan_results(selector), 1)
        attrs = self.repository.get_attributes("document", body_hash)
        self.assertNotIn("secret_scan", attrs)
        self.assertIn("custom", attrs)

    def test_replace_attributes_updates_selected_namespaces_atomically(self) -> None:
        body_hash = digest("scan content")
        self.repository.set_attributes(
            "document",
            body_hash,
            {
                "secret_scan": {"status": "blocked"},
                "old_hook": {"value": "stale"},
                "custom": {"keep": True},
            },
        )

        self.repository.replace_attributes(
            "document",
            body_hash,
            {
                "secret_scan": {"status": "pending"},
                "new_hook": {"value": "fresh"},
            },
            namespaces=("secret_scan", "old_hook", "new_hook"),
        )

        self.assertEqual(
            self.repository.get_attributes("document", body_hash),
            {
                "secret_scan": {"status": "pending"},
                "new_hook": {"value": "fresh"},
                "custom": {"keep": True},
            },
        )

    def test_unscanned_content_paginates_by_hash(self) -> None:
        for position in range(3):
            body = f"scan body {position}"
            self.repository.replace_document(doc(f"scan/{position}.md", body), [])
        fingerprint = digest("scan profile")

        first = self.repository.unscanned_content("document", fingerprint, 1)
        second = self.repository.unscanned_content(
            "document",
            fingerprint,
            1,
            after_sha256=first[-1].sha256,
        )
        third = self.repository.unscanned_content(
            "document",
            fingerprint,
            1,
            after_sha256=second[-1].sha256,
        )

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(len(third), 1)
        self.assertEqual(
            self.repository.unscanned_content(
                "document",
                fingerprint,
                1,
                after_sha256=third[-1].sha256,
            ),
            (),
        )
        self.assertEqual(
            len({first[0].sha256, second[0].sha256, third[0].sha256}),
            3,
        )

    def test_pruning_requires_complete_inventory(self) -> None:
        document = doc("gone.md", "body")
        self.repository.replace_document(document, [])
        with self.assertRaises(ValueError):
            self.repository.remove_missing_documents(set(), inventory_complete=False)
        self.assertEqual(
            self.repository.remove_missing_documents(set(), inventory_complete=True), 1
        )

    def test_removal_companions_return_hashes_from_the_delete_transaction(self) -> None:
        single = doc("single.md", "one")
        missing = doc("missing.md", "two")
        self.repository.replace_document(single, [])
        self.repository.replace_document(missing, [])

        self.assertEqual(
            self.repository.remove_document_with_hash("single.md"),
            ("single.md", single.raw_sha256),
        )
        self.assertFalse(self.repository.remove_document("single.md"))
        self.assertEqual(
            self.repository.remove_missing_documents_with_hashes(
                set(),
                inventory_complete=True,
            ),
            (("missing.md", missing.raw_sha256),),
        )
        self.assertEqual(
            self.repository.remove_missing_documents(set(), inventory_complete=True),
            0,
        )

    def test_busy_retries_exhaust_and_recover_after_writer_releases(self) -> None:
        blocker = sqlite3.connect(self.path, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(BusyError):
                self.repository.set_attributes("document", digest("body"), {"k": "v"})
        finally:
            blocker.rollback()
            blocker.close()
        self.repository.set_attributes("document", digest("body"), {"k": "v"})

    def test_busy_retry_succeeds_after_writer_releases_lock(self) -> None:
        blocker = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False
        )
        blocker.execute("BEGIN IMMEDIATE")

        def release() -> None:
            time.sleep(0.06)
            blocker.rollback()

        releaser = threading.Thread(target=release)
        releaser.start()
        try:
            self.repository.set_attributes("document", digest("body"), {"retried": True})
        finally:
            releaser.join(timeout=2)
            blocker.close()
        self.assertEqual(
            self.repository.get_attributes("document", digest("body")),
            {"retried": True},
        )

    def test_supported_legacy_migration_requires_complete_verified_backfills(self) -> None:
        self.repository.close()
        legacy_path = Path(self.temp.name) / "legacy.sqlite3"
        raw = b"---\ntitle: legacy\n---\nbody"
        body = "body"
        chunk_text = "legacy chunk"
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
                    "legacy.md",
                    digest(raw),
                    digest("process"),
                    '{"title":"legacy"}',
                    None,
                    None,
                    "now",
                ),
            )
            connection.execute(
                "INSERT INTO chunks(chunk_id,source_path,ordinal,content) VALUES(?,?,?,?)",
                ("legacy-chunk", "legacy.md", 0, chunk_text),
            )
            connection.commit()
        finally:
            connection.close()

        legacy_config = DatabaseConfig(legacy_path, "legacy-vault")
        repository = open_repository(legacy_config)
        self.assertEqual(
            repository.legacy_backfill_targets(),
            (
                LegacyBackfillTarget(
                    "legacy.md",
                    digest(raw),
                    (digest(chunk_text),),
                ),
            ),
        )
        self.assertIsNone(repository.get_vault_id())
        with self.assertRaises(SchemaMigrationRequired):
            repository.validate()
        with self.assertRaises(ValueError):
            repository.migrate_legacy_schema([])
        connection = sqlite3.connect(legacy_path)
        try:
            self.assertEqual(
                connection.execute(
                    "SELECT value FROM database_metadata WHERE key='schema_version'"
                ).fetchone()[0],
                "1",
            )
        finally:
            connection.close()

        backfill = LegacyDocumentBackfill(
            "legacy.md",
            digest(raw),
            body,
            digest(body),
            (digest(chunk_text),),
        )
        repository.migrate_legacy_schema([backfill])
        with self.assertRaises(VaultBindingError):
            repository.validate()
        with self.assertRaises(VaultBindingError):
            repository.bind_vault_id("legacy-vault")
        repository.bind_vault_id("legacy-vault", explicit_legacy_confirmation=True)
        repository.validate()
        with repository.read_snapshot() as snapshot:
            self.assertEqual(snapshot.get_document("legacy.md").body, body)
            self.assertEqual(snapshot.get_chunk("legacy-chunk").content_sha256, digest(chunk_text))
        repository.close()

    def test_scan_reset_selects_status_and_risk_and_preserves_other_namespaces(self) -> None:
        blocked_hash = digest("blocked")
        clean_hash = digest("clean")
        self.repository.set_attributes(
            "document",
            blocked_hash,
            {
                "secret_scan": {
                    "status": "blocked",
                    "risk": 5,
                    "fingerprint": digest("scan-v1"),
                },
                "custom": {"label": "keep"},
            },
        )
        self.repository.set_attributes(
            "document",
            clean_hash,
            {
                "secret_scan": {
                    "status": "clean",
                    "risk": 0,
                    "fingerprint": digest("scan-v1"),
                }
            },
        )
        selector = {"status": "blocked", "risk": 5}

        self.assertEqual(self.repository.reset_scan_results(selector, dry_run=True), 1)
        self.assertEqual(
            self.repository.reset_scan_results(selector),
            1,
        )
        self.assertEqual(
            self.repository.get_attributes("document", blocked_hash),
            {"custom": {"label": "keep"}},
        )
        self.assertEqual(
            self.repository.get_attributes("document", clean_hash)["secret_scan"][
                "status"
            ],
            "clean",
        )

    def test_schema_binding_cannot_be_replaced(self) -> None:
        with self.assertRaises(VaultBindingError):
            self.repository.bind_vault_id("different-vault", explicit_legacy_confirmation=True)

    def test_clone_rebinding_requires_explicit_confirmation_and_restricted_open(self) -> None:
        binding = open_repository_for_binding(
            DatabaseConfig(
                self.path,
                "clone-vault",
                vector_dimensions=2,
                embedding_space="test-space",
            )
        )
        try:
            self.assertEqual(binding.get_vault_id(), "vault-test")
            with self.assertRaises(VaultBindingError):
                with binding.read_snapshot():
                    pass
            with self.assertRaises(VaultBindingError):
                binding.bind_vault_id("clone-vault")
            with self.assertRaises(VaultBindingError):
                binding.bind_vault_id(
                    "clone-vault",
                    explicit_legacy_confirmation=True,
                )
            binding.bind_vault_id(
                "clone-vault",
                explicit_clone_confirmation=True,
            )
            self.assertEqual(binding.get_vault_id(), "clone-vault")
        finally:
            binding.close()

        rebound = open_repository(
            DatabaseConfig(
                self.path,
                "clone-vault",
                vector_dimensions=2,
                embedding_space="test-space",
            )
        )
        try:
            rebound.validate()
        finally:
            rebound.close()


if __name__ == "__main__":
    unittest.main()
