from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest
from matlock_db import DatabaseConfig, initialize_repository
from matlock_fs import VaultFS
from matlock_ingest import IngestConfig, IngestError, IngestPipeline, SubDocumentExtractor
from matlock_ingest.extractors import record_fields
from matlock_models import SubDocumentDefinition
from matlock_text import MarkdownNode, parse_markdown_ast


@dataclass(frozen=True)
class Heading:
    sub_document_id: str
    title: str


def test_extracts_and_reuses_version_on_revert(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    database = tmp_path / "index.sqlite"
    repository = initialize_repository(DatabaseConfig(database, "vault"))
    calls: list[str] = []

    def extract(ast: MarkdownNode) -> list[object]:
        title = ast.children[0].children[0].content
        calls.append(title)
        return [Heading("heading", title)]

    definition = SubDocumentDefinition(
        "headings", "1", "headings", record_fields(Heading), "1" * 64, True
    )
    try:
        with VaultFS(vault) as filesystem:
            pipeline = IngestPipeline(
                repository,
                filesystem,
                config=IngestConfig(backoff_base=0, backoff_cap=0),
                extractors=(SubDocumentExtractor(definition, Heading, extract),),
            )
            note = vault / "note.md"
            for body in ("# First\n", "# Second\n", "# First\n"):
                note.write_text(body)
                pipeline.process_path("note.md")
            assert calls == ["First", "Second"]
            with sqlite3.connect(database) as connection:
                current = connection.execute(
                    "SELECT h.title FROM headings h JOIN sub_document_references r "
                    "ON h.doc_sha256=r.doc_sha256 AND h.parser_name=r.parser_name "
                    "AND h.parser_version=r.parser_version"
                ).fetchall()
                assert current == [("First",)]
                assert connection.execute("SELECT COUNT(*) FROM headings").fetchone() == (2,)
            without_hooks = IngestPipeline(repository, filesystem)
            without_hooks.process_path("note.md")
            with sqlite3.connect(database) as connection:
                assert connection.execute(
                    "SELECT COUNT(*) FROM sub_document_references"
                ).fetchone() == (0,)
            pipeline.process_path("note.md")
            assert calls == ["First", "Second"]
    finally:
        repository.close()


def test_hook_failure_retains_last_good_document(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    repository = initialize_repository(DatabaseConfig(tmp_path / "index.sqlite", "vault"))
    failing = False

    def extract(ast: MarkdownNode) -> list[object]:
        if failing:
            raise ValueError("invalid input")
        return [Heading("heading", ast.children[0].children[0].content)]

    definition = SubDocumentDefinition(
        "headings", "1", "headings", record_fields(Heading), "1" * 64, True
    )
    try:
        with VaultFS(vault) as filesystem:
            pipeline = IngestPipeline(
                repository,
                filesystem,
                extractors=(SubDocumentExtractor(definition, Heading, extract),),
            )
            note = vault / "note.md"
            note.write_text("# First\n")
            pipeline.process_path("note.md")
            failing = True
            note.write_text("# Second\n")
            with pytest.raises(IngestError):
                pipeline.process_path("note.md")
            with repository.read_snapshot() as snapshot:
                document = snapshot.get_document("note.md")
                assert document is not None
                assert document.body == "# First\n"
    finally:
        repository.close()


def test_multiple_extractors_share_one_ast_parse(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# First\n")
    repository = initialize_repository(DatabaseConfig(tmp_path / "index.sqlite", "vault"))
    fields = record_fields(Heading)
    first = SubDocumentDefinition("first", "1", "first_items", fields, "1" * 64, True)
    second = SubDocumentDefinition("second", "1", "second_items", fields, "2" * 64, True)

    def extract(ast: MarkdownNode) -> list[object]:
        return [Heading("heading", ast.children[0].children[0].content)]

    try:
        with VaultFS(vault) as filesystem:
            pipeline = IngestPipeline(
                repository,
                filesystem,
                extractors=(
                    SubDocumentExtractor(first, Heading, extract),
                    SubDocumentExtractor(second, Heading, extract),
                ),
            )
            with patch("matlock_ingest.pipeline.parse_markdown_ast", wraps=parse_markdown_ast) as p:
                pipeline.process_path("note.md")
                assert p.call_count == 1
    finally:
        repository.close()
