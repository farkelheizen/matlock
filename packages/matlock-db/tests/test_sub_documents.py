from __future__ import annotations

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from matlock_db import (
    DatabaseConfig,
    RepositoryError,
    SchemaError,
    SubDocumentCacheMiss,
    initialize_repository,
)
from matlock_models import (
    IndexedDocument,
    SubDocumentBatch,
    SubDocumentDefinition,
    SubDocumentField,
)


def _document(body: str) -> IndexedDocument:
    digest = hashlib.sha256(body.encode()).hexdigest()
    return IndexedDocument("note.md", digest, body, digest, {}, "0" * 64)


def _definition(*, auto_create: bool = True) -> SubDocumentDefinition:
    return SubDocumentDefinition(
        "headings",
        "1",
        "headings",
        (
            SubDocumentField("sub_document_id", "text"),
            SubDocumentField("title", "text"),
        ),
        "1" * 64,
        auto_create,
    )


def test_versions_are_atomic_and_reused_on_revert(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite"
    repository = initialize_repository(DatabaseConfig(path, "vault"))
    definition = _definition()
    first, second = _document("# First"), _document("# Second")
    try:
        repository.configure_sub_documents((definition,))
        repository.replace_document(
            first, (), sub_documents=(SubDocumentBatch(definition, (("one", "First"),)),)
        )
        with pytest.raises(SubDocumentCacheMiss):
            repository.replace_document(
                second, (), sub_documents=(SubDocumentBatch(definition, None),)
            )
        with repository.read_snapshot() as snapshot:
            assert snapshot.get_document("note.md") == first
        repository.replace_document(
            second, (), sub_documents=(SubDocumentBatch(definition, ()),)
        )
        assert repository.has_sub_document_version(first.raw_sha256, definition)
        repository.replace_document(first, (), sub_documents=(SubDocumentBatch(definition, None),))
        with sqlite3.connect(path) as connection:
            versions = connection.execute("SELECT COUNT(*) FROM sub_document_versions").fetchone()
            assert versions == (2,)
            assert connection.execute("SELECT title FROM headings").fetchone() == ("First",)
            assert connection.execute(
                "SELECT doc_sha256 FROM sub_document_references"
            ).fetchone() == (first.raw_sha256,)
        with pytest.raises(RepositoryError, match="version bump"):
            repository.replace_document(
                first, (), sub_documents=(SubDocumentBatch(definition, (("one", "Changed"),)),)
            )
        with repository.read_snapshot() as snapshot:
            assert snapshot.get_document("note.md") == first
    finally:
        repository.close()


def test_table_creation_requires_opt_in_and_core_tables_are_protected(tmp_path: Path) -> None:
    repository = initialize_repository(DatabaseConfig(tmp_path / "index.sqlite", "vault"))
    try:
        with pytest.raises(SchemaError, match="does not exist"):
            repository.configure_sub_documents((_definition(auto_create=False),))
        unsafe = SubDocumentDefinition(
            "parser", "1", "chunks", _definition().fields, "1" * 64, True
        )
        with pytest.raises(SchemaError, match="core"):
            repository.configure_sub_documents((unsafe,))
    finally:
        repository.close()


def test_cleanup_preserves_shared_versions_and_supports_dry_run(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite"
    repository = initialize_repository(DatabaseConfig(path, "vault"))
    definition = _definition()
    first = _document("# First")
    other = IndexedDocument(
        "other.md",
        first.raw_sha256,
        first.body,
        first.body_sha256,
        {},
        first.processing_fingerprint,
    )
    try:
        repository.configure_sub_documents((definition,))
        repository.replace_document(
            first, (), sub_documents=(SubDocumentBatch(definition, (("one", "First"),)),)
        )
        repository.replace_document(other, (), sub_documents=(SubDocumentBatch(definition, None),))
        repository.remove_document(first.path)
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE sub_document_versions SET created_at='2000-01-01T00:00:00+00:00'"
            )
        assert repository.cleanup_sub_documents(min_age_days=1, limit=10, dry_run=True) == 0
        repository.remove_document(other.path)
        assert repository.cleanup_sub_documents(min_age_days=1, limit=10, dry_run=True) == 1
        assert repository.has_sub_document_version(first.raw_sha256, definition)
        assert repository.cleanup_sub_documents(min_age_days=1, limit=10, dry_run=False) == 1
        assert not repository.has_sub_document_version(first.raw_sha256, definition)
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT COUNT(*) FROM headings").fetchone() == (0,)
    finally:
        repository.close()


def test_failure_after_first_batch_rolls_back_all_changes(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite"
    repository = initialize_repository(DatabaseConfig(path, "vault"))
    first = _definition()
    second = SubDocumentDefinition("other", "1", "other_items", first.fields, "2" * 64, True)
    original, changed = _document("# First"), _document("# Changed")
    try:
        repository.configure_sub_documents((first, second))
        repository.replace_document(
            original, (), sub_documents=(SubDocumentBatch(first, (("one", "First"),)),)
        )
        with pytest.raises(SubDocumentCacheMiss):
            repository.replace_document(
                changed,
                (),
                sub_documents=(
                    SubDocumentBatch(first, (("two", "Changed"),)),
                    SubDocumentBatch(second, None),
                ),
            )
        with repository.read_snapshot() as snapshot:
            assert snapshot.get_document("note.md") == original
        assert not repository.has_sub_document_version(changed.raw_sha256, first)
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT title FROM headings").fetchall() == [("First",)]
    finally:
        repository.close()


def test_concurrent_writers_share_identical_version(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite"
    repository = initialize_repository(DatabaseConfig(path, "vault"))
    definition = _definition()
    document = _document("# First")
    barrier = Barrier(2)
    try:
        repository.configure_sub_documents((definition,))

        def write() -> None:
            barrier.wait(timeout=5)
            repository.replace_document(
                document, (), sub_documents=(SubDocumentBatch(definition, (("one", "First"),)),)
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(write) for _ in range(2)]
            for future in futures:
                future.result()
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT COUNT(*) FROM headings").fetchone() == (1,)
            assert connection.execute("SELECT COUNT(*) FROM sub_document_versions").fetchone() == (
                1,
            )
    finally:
        repository.close()
