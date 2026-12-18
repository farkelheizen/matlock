from __future__ import annotations

import hashlib
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from unittest.mock import patch

from matlock_auth import (
    ACLRule,
    AuthService,
    OIDCConfig,
    OIDCVerifier,
    PrincipalResolver,
    RuleEffect,
)
from matlock_db import DatabaseConfig, initialize_repository
from matlock_db.repository import SQLiteReadSnapshot
from matlock_fs import ConcurrentModification, VaultFS
from matlock_history import HistoryIntegrityError, HistoryStore
from matlock_models import (
    Action,
    Chunk,
    FileSnapshot,
    IndexedDocument,
    JSONObject,
    Principal,
    ResourceScope,
    SearchCandidate,
    SearchMeta,
    SearchRequest,
)
from matlock_text import (
    Embedder,
    KeywordTokenizer,
    Tokenizer,
    chunk_markdown,
    parse_markdown,
    serialize_markdown,
)
from matlock_vault import (
    AccessDenied,
    DocumentNotFound,
    FreshnessBudget,
    InvalidCursor,
    InvalidInput,
    MetadataMergeHook,
    PartialCommitError,
    ReadSanitizeHook,
    ResourceExhausted,
    RestoreIndexError,
    ScanDisclosurePolicy,
    VaultConfigurationError,
    VaultError,
    VaultService,
    VersionConflict,
)

_PROCESSING_FINGERPRINT = hashlib.sha256(b"processing-v1").hexdigest()
_SCAN_FINGERPRINT = hashlib.sha256(b"scan-v1").hexdigest()


def digest(value: str | bytes) -> str:
    data = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class CountingVaultFS(VaultFS):
    def __init__(self, root: str | Path) -> None:
        super().__init__(root)
        self.read_count = 0

    def read_file(self, path: str, max_bytes: int | None = None) -> FileSnapshot:
        self.read_count += 1
        return super().read_file(path, max_bytes)


class QueryEmbedder:
    model_name = "fake-model"
    version = "fake-version"
    dimensions = 2
    max_input_tokens = 512
    tokenizer: Tokenizer = KeywordTokenizer()

    def __init__(self) -> None:
        self.queries: list[str] = []

    def embed(self, texts: list[str]) -> list[tuple[float, ...]]:
        self.queries.extend(texts)
        return [(1.0, 0.0) for _ in texts]


class VaultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "vault"
        self.root.mkdir()
        self.filesystem = CountingVaultFS(self.root)
        self.repository = initialize_repository(
            DatabaseConfig(Path(self.temp.name) / "index.sqlite3", "vault-test")
        )
        self.service = self.make_service()

    def tearDown(self) -> None:
        self.repository.close()
        self.filesystem.close()
        self.temp.cleanup()

    def make_service(
        self,
        *,
        auth_service: AuthService | None = None,
        freshness_budget: FreshnessBudget | None = None,
        disclosure_policy: ScanDisclosurePolicy | None = None,
        query_embedder: Embedder | None = None,
        embedding_space: str | None = None,
        read_sanitize_hook: ReadSanitizeHook | None = None,
        attribute_filter_allowlist: dict[str, tuple[str, ...]] | None = None,
        metadata_merge_hook: MetadataMergeHook | None = None,
        history_store: HistoryStore | None = None,
        snapshot_failure_policy: str = "best_effort",
        restore_indexer: Callable[[str], None] | None = None,
    ) -> VaultService:
        return VaultService(
            self.repository,
            self.filesystem,
            _PROCESSING_FINGERPRINT,
            auth_service,
            trusted_local=auth_service is None,
            query_embedder=query_embedder,
            embedding_enabled=(
                self.repository.config.vector_dimensions is not None
                or query_embedder is not None
                or embedding_space is not None
            ),
            embedding_space=embedding_space,
            freshness_budget=freshness_budget,
            disclosure_policy=disclosure_policy,
            read_sanitize_hook=read_sanitize_hook,
            attribute_filter_allowlist=attribute_filter_allowlist,
            metadata_merge_hook=metadata_merge_hook,
            history_store=history_store,
            snapshot_failure_policy=snapshot_failure_policy,
            restore_indexer=restore_indexer,
        )

    def add_document(
        self,
        path: str,
        body: str,
        metadata: JSONObject | None = None,
        vector: tuple[float, ...] | None = None,
    ) -> tuple[IndexedDocument, Chunk, bytes]:
        current_metadata = {} if metadata is None else metadata
        raw_bytes = serialize_markdown(current_metadata, body)
        file_snapshot = self.filesystem.write_file_atomic(
            path, raw_bytes, create_only=True, create_parents=True
        )
        parsed = parse_markdown(path, raw_bytes)
        chunk = Chunk(
            chunk_id=digest(path + body)[:24],
            source_path=path,
            ordinal=0,
            text=body,
            content_sha256=digest(body),
        )
        document = IndexedDocument(
            path=path,
            raw_sha256=file_snapshot.raw_sha256,
            body=parsed.body,
            body_sha256=digest(parsed.body),
            effective_metadata=current_metadata,
            processing_fingerprint=_PROCESSING_FINGERPRINT,
            embedding_model="fake-model" if vector is not None else None,
            embedding_version="1" if vector is not None else None,
        )
        vectors = None if vector is None else [vector]
        self.repository.replace_document(document, [chunk], vectors)
        return document, chunk, raw_bytes

    def external_write(self, path: str, body: str, metadata: dict[str, object]) -> None:
        target = self.root.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(serialize_markdown(metadata, body))

    def test_search_filters_stale_documents_before_rank_and_cursor_pagination(self) -> None:
        self.add_document("a.md", "shared", {"project": "alpha"})
        self.add_document("b.md", "shared", {"project": "beta"})
        self.add_document("c.md", "shared", {"project": "gamma"})
        self.external_write("a.md", "changed", {"project": "alpha"})

        first_page = self.service.search(SearchRequest(mode="metadata", limit=1))
        self.assertEqual(first_page.total_count, 2)
        self.assertEqual(first_page.candidates[0].document.path, "b.md")
        self.assertEqual(first_page.candidates[0].rank, 1)
        self.assertIsNotNone(first_page.next_cursor)
        second_page = self.service.search(
            SearchRequest(
                mode="metadata",
                limit=1,
                cursor=first_page.next_cursor,
            )
        )
        self.assertEqual(second_page.candidates[0].document.path, "c.md")
        with self.assertRaises(InvalidCursor):
            self.service.search(SearchRequest(mode="metadata", cursor="invalid"))

    def test_metadata_search_can_sort_documents_by_last_indexed_descending(self) -> None:
        with patch(
            "matlock_db.repository._now",
            side_effect=[
                "2026-01-01T00:00:00+00:00",
                "2026-01-02T00:00:00+00:00",
            ],
        ):
            self.add_document("a.md", "first", {})
            self.add_document("b.md", "second", {})

        default_page = self.service.search(SearchRequest(mode="metadata"))
        sorted_page = self.service.search(
            SearchRequest(mode="metadata", sort="last_indexed_desc", limit=1)
        )

        self.assertEqual(
            [candidate.document.path for candidate in default_page.candidates],
            ["a.md", "b.md"],
        )
        self.assertEqual(sorted_page.candidates[0].document.path, "b.md")
        self.assertEqual(
            sorted_page.candidates[0].document.indexed_at,
            "2026-01-02T00:00:00+00:00",
        )
        self.assertEqual(sorted_page.candidates[0].rank, 1)

        next_page = self.service.search(
            SearchRequest(
                mode="metadata",
                sort="last_indexed_desc",
                limit=1,
                cursor=sorted_page.next_cursor,
            )
        )
        self.assertEqual(next_page.candidates[0].document.path, "a.md")
        self.assertEqual(next_page.candidates[0].rank, 2)

        with self.assertRaises(InvalidCursor):
            self.service.search(
                SearchRequest(mode="metadata", cursor=sorted_page.next_cursor)
            )

    def test_lexical_hybrid_falls_back_to_fts_and_reports_empty_and_hit_modes(self) -> None:
        self.add_document("notes/lexical.md", "starlight archive", {"topic": "sky"})
        hit = self.service.search(
            SearchRequest(
                query="starlight archive",
                mode="hybrid",
                path_pattern="notes/**/*.md",
            )
        )
        self.assertEqual(hit.total_count, 1)
        self.assertEqual(hit.candidates[0].document.path, "notes/lexical.md")
        self.assertEqual(
            hit.search_meta,
            SearchMeta(mode="fts", semantic_matching=False, vector_search=False),
        )

        empty = self.service.search(SearchRequest(query="missing phrase", mode="hybrid"))
        self.assertEqual(empty.total_count, 0)
        self.assertEqual(
            empty.search_meta,
            SearchMeta(mode="fts", semantic_matching=False, vector_search=False),
        )
        metadata = self.service.search(
            SearchRequest(mode="metadata", metadata_filters={"topic": "sky"})
        )
        self.assertEqual(metadata.search_meta.mode, "metadata")
        self.assertFalse(metadata.search_meta.vector_search)
        fts = self.service.search(SearchRequest(query="starlight archive", mode="fts"))
        self.assertEqual(fts.search_meta.mode, "fts")

    def test_lexical_mode_rejects_vector_and_semantic_search_explicitly(self) -> None:
        for mode in ("vector", "semantic"):
            with self.subTest(mode=mode), self.assertRaisesRegex(
                VaultConfigurationError, "unavailable in FTS-only mode"
            ):
                self.service.search(
                    SearchRequest(
                        query="meaning",
                        mode=mode,
                        query_vector=(1.0, 0.0) if mode == "vector" else None,
                        embedding_space="untrusted",
                    )
                )

    def test_unfiltered_search_accepts_legacy_cursor(self) -> None:
        self.add_document("a.md", "one")
        self.add_document("b.md", "two")
        legacy_request = {
            "query": "",
            "mode": "metadata",
            "metadata_filters": {},
            "attribute_filters": {},
            "limit": 1,
            "offset": 0,
            "cursor": None,
            "query_vector": None,
            "embedding_space": None,
        }
        fingerprint = self.service._cursor_fingerprint("search", legacy_request, None)
        cursor = self.service._encode_cursor(fingerprint, 1)

        page = self.service.search(SearchRequest(mode="metadata", limit=1, cursor=cursor))
        self.assertEqual([candidate.document.path for candidate in page.candidates], ["b.md"])

    def test_freshness_budget_exact_boundaries_and_all_or_error(self) -> None:
        _, _, first_raw = self.add_document("a.md", "one", {})
        _, _, second_raw = self.add_document("b.md", "two", {})
        _, _, third_raw = self.add_document("c.md", "three", {})
        exact_bytes = len(first_raw) + len(second_raw) + len(third_raw)

        exact_budget_service = self.make_service(
            freshness_budget=FreshnessBudget(max_bytes=exact_bytes, max_files=3)
        )
        self.assertEqual(exact_budget_service.search(SearchRequest(mode="metadata")).total_count, 3)

        byte_limited_service = self.make_service(
            freshness_budget=FreshnessBudget(max_bytes=exact_bytes - 1, max_files=3)
        )
        with self.assertRaises(ResourceExhausted):
            byte_limited_service.search(SearchRequest(mode="metadata"))

        file_limited_service = self.make_service(
            freshness_budget=FreshnessBudget(max_bytes=exact_bytes, max_files=2)
        )
        with self.assertRaises(ResourceExhausted):
            file_limited_service.search(SearchRequest(mode="metadata"))

    def test_stale_processing_fingerprint_is_hidden_without_opening_file(self) -> None:
        document, chunk, _ = self.add_document("stale.md", "old profile", {})
        stale = IndexedDocument(
            path=document.path,
            raw_sha256=document.raw_sha256,
            body=document.body,
            body_sha256=document.body_sha256,
            effective_metadata=document.effective_metadata,
            processing_fingerprint=digest("old-processing"),
        )
        self.repository.replace_document(stale, [chunk])

        result = self.service.search(SearchRequest(mode="metadata"))

        self.assertEqual(result.total_count, 0)
        self.assertEqual(self.filesystem.read_count, 0)

    def test_path_only_denial_does_not_open_a_file(self) -> None:
        self.add_document("private/a.md", "hidden", {})
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience="matlock-test-client",
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({}),
            (
                ACLRule(
                    "*",
                    frozenset({Action.SEARCH}),
                    RuleEffect.DENY,
                    path_prefix="private",
                ),
            ),
        )
        service = self.make_service(auth_service=auth)
        principal = Principal("alice@example.com", "https://accounts.google.com")

        result = service.search(SearchRequest(mode="metadata"), principal)

        self.assertEqual(result.total_count, 0)
        self.assertEqual(self.filesystem.read_count, 0)

    def test_write_denial_precedes_safe_parent_creation(self) -> None:
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience="matlock-test-client",
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({}),
            (
                ACLRule(
                    "*",
                    frozenset({Action.WRITE}),
                    RuleEffect.DENY,
                    path_prefix="private",
                ),
            ),
        )
        service = self.make_service(auth_service=auth)
        principal = Principal("alice@example.com", "https://accounts.google.com")

        with self.assertRaises(AccessDenied):
            service.put_document(
                "private/new/note.md",
                body="not created",
                principal=principal,
            )

        self.assertFalse((self.root / "private").exists())

    def test_metadata_scoped_acl_waits_for_current_metadata(self) -> None:
        self.add_document(
            "docs/alpha.md",
            "visible",
            {"content_type": "note", "project": "alpha"},
        )
        self.add_document(
            "docs/beta.md",
            "hidden",
            {"content_type": "note", "project": "beta"},
        )
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience="matlock-test-client",
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({"alice@example.com": {"reader"}}),
            (
                ACLRule(
                    "role:reader",
                    frozenset({Action.SEARCH, Action.READ}),
                    RuleEffect.ALLOW,
                    path_prefix="docs",
                    content_type="note",
                    project="alpha",
                ),
            ),
        )
        principal = Principal(
            "alice@example.com",
            "https://accounts.google.com",
            frozenset({"reader"}),
        )

        result = self.make_service(
            auth_service=auth,
            metadata_merge_hook=lambda _principal, _path, _operation, _scope, existing, patch: {
                **existing,
                **patch,
            },
        ).search(SearchRequest(mode="metadata"), principal)

        self.assertEqual(result.total_count, 1)
        self.assertEqual(result.candidates[0].document.path, "docs/alpha.md")
        self.assertEqual(self.filesystem.read_count, 2)

    def test_attribute_filters_are_allowlisted_and_applied_before_visibility(self) -> None:
        document, _, _ = self.add_document("attrs.md", "attribute", {})
        self.repository.set_attributes(
            "document",
            document.body_sha256,
            {"labels": {"kind": "guide"}},
        )
        service = self.make_service(attribute_filter_allowlist={"document": ("labels.kind",)})

        filtered = service.search(
            SearchRequest(
                mode="metadata",
                attribute_filters={"document.labels.kind": "guide"},
            )
        )

        self.assertEqual(
            {candidate.document.path for candidate in filtered.candidates},
            {"attrs.md"},
        )
        with self.assertRaises(ValueError):
            self.service.search(
                SearchRequest(
                    mode="metadata",
                    attribute_filters={"document.labels.kind": "guide"},
                )
            )

    def test_distinct_metadata_excludes_stale_documents(self) -> None:
        self.add_document("a.md", "old", {"project": "private"})
        self.add_document("b.md", "current", {"project": "public"})
        self.external_write("a.md", "changed", {"project": "private"})

        result = self.service.get_distinct_metadata("project")

        self.assertEqual(result.values, ("public",))
        self.assertEqual(result.total_count, 1)

    def test_distinct_metadata_strings_merges_and_sorts_exact_string_elements(self) -> None:
        self.add_document(
            "a.md",
            "first",
            {
                "projects": [
                    "matlock3",
                    "matlock2",
                    "matlock3",
                    1,
                    1.5,
                    None,
                    False,
                    {},
                    ["nested"],
                    "",
                    " ",
                    "Tag",
                    "tag",
                ],
                "tags": ["MCP", "mcp", "MCP", 7],
            },
        )
        self.add_document(
            "b.md",
            "second",
            {
                "projects": ["matlock2", "alpha", " Matlock3 "],
                "tags": ["metadata", "mcp"],
            },
        )

        self.assertEqual(
            self.service.get_distinct_metadata_strings("projects"),
            ("", " ", " Matlock3 ", "Tag", "alpha", "matlock2", "matlock3", "tag"),
        )
        self.assertEqual(
            self.service.get_distinct_metadata_strings("tags"),
            ("MCP", "mcp", "metadata"),
        )

    def test_distinct_metadata_strings_ignores_missing_and_non_array_values(self) -> None:
        self.add_document("missing.md", "missing", {"other": ["ignored"]})
        self.add_document("null.md", "null", {"projects": None})
        self.add_document("scalar.md", "scalar", {"projects": "not-an-array"})
        self.add_document("object.md", "object", {"projects": {"name": "ignored"}})
        self.add_document("empty.md", "empty", {"projects": []})

        self.assertEqual(self.service.get_distinct_metadata_strings("projects"), ())

    def test_distinct_metadata_strings_supports_nested_paths_and_existing_validation(self) -> None:
        self.add_document(
            "nested.md",
            "nested",
            {"project": {"labels": ["Beta", "alpha", "Beta"]}},
        )

        self.assertEqual(
            self.service.get_distinct_metadata_strings("project.labels"),
            ("Beta", "alpha"),
        )
        for field in ("project..labels", "x" * 129):
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError, "dot-separated identifiers"
            ):
                self.service.get_distinct_metadata_strings(field)

    def test_distinct_metadata_strings_scans_all_candidate_pages(self) -> None:
        for index in range(5):
            self.add_document(
                f"{index}.md",
                f"document {index}",
                {"projects": [f"project-{index}"]},
            )

        with patch("matlock_vault.service._CANDIDATE_PAGE_SIZE", 2):
            values = self.service.get_distinct_metadata_strings("projects")

        self.assertEqual(
            values,
            ("project-0", "project-1", "project-2", "project-3", "project-4"),
        )

    def test_distinct_metadata_strings_excludes_stale_documents(self) -> None:
        self.add_document("stale.md", "old", {"projects": ["stale"]})
        self.add_document("fresh.md", "current", {"projects": ["current"]})
        self.external_write("stale.md", "changed", {"projects": ["stale"]})

        self.assertEqual(
            self.service.get_distinct_metadata_strings("projects"),
            ("current",),
        )

    def test_distinct_metadata_strings_excludes_denied_documents(self) -> None:
        self.add_document("private/a.md", "private", {"projects": ["hidden", "shared"]})
        self.add_document("public/b.md", "public", {"projects": ["allowed", "shared"]})
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience="matlock-test-client",
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({"alice@example.com": {"reader"}}),
            (
                ACLRule(
                    "role:reader",
                    frozenset({Action.SEARCH, Action.READ}),
                    RuleEffect.ALLOW,
                    path_prefix="public",
                ),
                ACLRule(
                    "*",
                    frozenset({Action.SEARCH, Action.READ}),
                    RuleEffect.DENY,
                    path_prefix="private",
                ),
            ),
        )
        principal = Principal(
            "alice@example.com",
            "https://accounts.google.com",
            frozenset({"reader"}),
        )
        service = self.make_service(auth_service=auth)

        self.assertEqual(
            service.get_distinct_metadata_strings("projects", principal),
            ("allowed", "shared"),
        )

    def test_distinct_metadata_strings_fails_when_freshness_budget_is_exhausted(self) -> None:
        self.add_document("a.md", "first", {"projects": ["first"]})
        self.add_document("b.md", "second", {"projects": ["second"]})
        service = self.make_service(freshness_budget=FreshnessBudget(max_files=1))

        with self.assertRaises(ResourceExhausted):
            service.get_distinct_metadata_strings("projects")

    def test_get_chunk_accepts_identifier_returned_by_search(self) -> None:
        document, _, _ = self.add_document("notes/chunk.md", "searchable starlight")
        chunks = chunk_markdown(document.path, document.body, KeywordTokenizer())
        self.repository.replace_document(document, chunks)

        result = self.service.search(SearchRequest(query="starlight", mode="fts"))
        chunk = result.candidates[0].chunk
        self.assertIsNotNone(chunk)
        assert chunk is not None
        self.assertEqual(self.service.get_chunk(chunk.chunk_id), chunk)
        for invalid_id in ("a" * 63, "a" * 65, "z" * 64):
            with self.subTest(chunk_id=invalid_id), self.assertRaises(ValueError):
                self.service.get_chunk(invalid_id)

    def test_scanner_disclosure_fails_closed_for_search_chunk_and_full_read(self) -> None:
        document, chunk, _ = self.add_document(
            "notes/a.md",
            "secret-free text",
            {"project": "alpha", "projects": ["visible"]},
        )
        blocked_chunk = Chunk(
            chunk_id=digest("notes/a.md:blocked")[:24],
            source_path=document.path,
            ordinal=1,
            text="blocked text",
            content_sha256=digest("blocked text"),
        )
        self.repository.replace_document(document, [chunk, blocked_chunk])
        service = self.make_service(disclosure_policy=ScanDisclosurePolicy(_SCAN_FINGERPRINT))
        request = SearchRequest(mode="metadata", path_pattern="notes/**")
        self.assertEqual(service.search(request).total_count, 0)
        self.assertEqual(service.get_distinct_metadata_strings("projects"), ())
        with self.assertRaises(DocumentNotFound):
            service.get_document(document.path)

        clean_scan = {
            "secret_scan": {
                "status": "clean",
                "risk": 0,
                "fingerprint": _SCAN_FINGERPRINT,
            }
        }
        wrong_fingerprint = {
            "secret_scan": {
                "status": "clean",
                "risk": 0,
                "fingerprint": digest("old-scan"),
            }
        }
        self.repository.set_attributes("document", document.body_sha256, wrong_fingerprint)
        self.repository.set_attributes("chunk", chunk.content_sha256, clean_scan)
        self.repository.set_attributes("chunk", blocked_chunk.content_sha256, clean_scan)
        self.assertEqual(service.search(request).total_count, 0)
        self.assertEqual(service.get_distinct_metadata_strings("projects"), ())

        self.repository.set_attributes("document", document.body_sha256, clean_scan)
        self.assertEqual(service.search(request).total_count, 1)
        self.assertEqual(service.get_distinct_metadata_strings("projects"), ("visible",))
        self.assertEqual(service.get_chunk(chunk.chunk_id), chunk)
        self.assertEqual(service.get_document(document.path).body, "secret-free text")

        self.repository.set_attributes(
            "chunk",
            blocked_chunk.content_sha256,
            {
                "secret_scan": {
                    "status": "blocked",
                    "risk": 5,
                    "fingerprint": _SCAN_FINGERPRINT,
                }
            },
        )
        self.assertEqual(service.search(request).total_count, 0)
        self.assertEqual(service.get_distinct_metadata_strings("projects"), ())
        self.assertEqual(service.get_distinct_metadata("project").total_count, 0)
        self.assertEqual(service.get_chunk(chunk.chunk_id), chunk)
        with self.assertRaises(DocumentNotFound):
            service.get_chunk(blocked_chunk.chunk_id)
        with self.assertRaises(DocumentNotFound):
            service.get_document(document.path)

    def test_metadata_only_update_preserves_body_and_create_is_exclusive(self) -> None:
        original_body = "line one\r\n\r\nline two\r\n"
        document, _, _ = self.add_document(
            "docs/note.md",
            original_body,
            {"nested": {"old": True}, "nullable": "old"},
        )

        updated = self.service.put_document(
            "docs/note.md",
            metadata={"nested": {"new": True}, "nullable": None},
            expected_version=document.raw_sha256,
        )

        parsed = parse_markdown("docs/note.md", (self.root / "docs" / "note.md").read_bytes())
        self.assertEqual(parsed.body, original_body)
        self.assertEqual(parsed.frontmatter["nested"], {"new": True})
        self.assertIsNone(parsed.frontmatter["nullable"])
        self.assertFalse(updated.created)
        self.assertNotEqual(updated.version, document.raw_sha256)
        with self.assertRaises(DocumentNotFound):
            self.service.get_document("docs/note.md")

        created = self.service.put_document(
            "new/nested/note.md", metadata={"created": True}, body=""
        )
        self.assertTrue(created.created)
        self.assertEqual(created.version, digest((self.root / "new/nested/note.md").read_bytes()))
        self.assertEqual((self.root / "new/nested").stat().st_mode & 0o777, 0o700)
        with self.assertRaises(VersionConflict):
            self.service.put_document("new/nested/note.md", metadata={"again": True}, body="x")
        with self.assertRaises(VersionConflict):
            self.service.put_document(
                "docs/note.md",
                body="overwrite",
                expected_version=document.raw_sha256,
            )

    def test_mutation_history_captures_exact_preimages_for_update_and_delete(self) -> None:
        with HistoryStore(Path(self.temp.name) / ".matlock" / "history") as history:
            service = self.make_service(history_store=history)
            original, _, original_bytes = self.add_document("notes/history.md", "old", {})
            updated = service.put_document(
                original.path,
                body="new",
                expected_version=original.raw_sha256,
            )
            deleting, _, deleting_bytes = self.add_document("notes/delete-history.md", "old", {})
            service.delete_document(deleting.path, deleting.raw_sha256)
            created = service.put_document("notes/create-history.md", body="created")

            events = list(history.iter_history())
            self.assertEqual([event.op for event in events], ["update", "delete", "create"])
            self.assertEqual(events[0].before_sha256, original.raw_sha256)
            self.assertEqual(events[0].after_sha256, updated.version)
            first_snapshot = events[0].snapshot_sha256
            assert first_snapshot is not None
            self.assertEqual(history.read_snapshot(first_snapshot), original_bytes)
            self.assertEqual(events[1].before_sha256, deleting.raw_sha256)
            self.assertIsNone(events[1].after_sha256)
            second_snapshot = events[1].snapshot_sha256
            assert second_snapshot is not None
            self.assertEqual(history.read_snapshot(second_snapshot), deleting_bytes)
            self.assertIsNone(events[2].before_sha256)
            self.assertEqual(events[2].after_sha256, created.version)
            self.assertIsNone(events[2].snapshot_sha256)

    def test_write_adapters_preserve_body_merge_metadata_and_record_cli_source(self) -> None:
        with HistoryStore(Path(self.temp.name) / "history") as history:
            service = self.make_service(history_store=history)
            original, _, raw = self.add_document(
                "note.md", "old\r\n", {"keep": True, "nested": {"old": 1}}
            )
            updated = service.put_document_metadata(
                "note.md", original.raw_sha256,
                metadata_yaml="nested: {new: 2}\nnullable: null\n", source="cli",
            )
            parsed = parse_markdown("note.md", (self.root / "note.md").read_bytes())
            self.assertEqual(parsed.body, "old\r\n")
            self.assertEqual(parsed.frontmatter, {
                "keep": True, "nested": {"new": 2}, "nullable": None,
            })
            event = list(history.iter_history())[-1]
            self.assertEqual(event.source, "cli")
            assert event.snapshot_sha256 is not None
            self.assertEqual(history.read_snapshot(event.snapshot_sha256), raw)
            with self.assertRaises(VersionConflict):
                service.put_document_body("note.md", "stale", original.raw_sha256)
            with self.assertRaises(VersionConflict):
                service.put_document_body("note.md", "not indexed", updated.version)

            created = service.put_document_body(
                "new.md", "---\r\nproject: demo\r\n---\r\nbody\r\n", source="cli"
            )
            self.assertTrue(created.created)
            parsed = parse_markdown("new.md", (self.root / "new.md").read_bytes())
            self.assertEqual(parsed.frontmatter, {"project": "demo"})
            self.assertEqual(parsed.body, "body\r\n")
            service.put_document_body("literal.md", "---\r\nliteral\r\n", literal=True)
            parsed = parse_markdown("literal.md", (self.root / "literal.md").read_bytes())
            self.assertEqual(parsed.body, "---\r\nliteral\r\n")

    def test_write_adapters_reject_invalid_inputs_without_writes(self) -> None:
        document, _, original = self.add_document("note.md", "body", {"a": 1})
        for kwargs in (
            {},
            {"metadata": {}, "metadata_yaml": "a: 1"},
            {"metadata_yaml": "a: 1\na: 2"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(InvalidInput):
                self.service.put_document_metadata("note.md", document.raw_sha256, **kwargs)
        with self.assertRaises(InvalidInput):
            self.service.put_document_body("note.md", "---\nbad", document.raw_sha256)
        with self.assertRaises(VersionConflict):
            self.service.put_document_body("note.md", "blind update")
        with self.assertRaises(VersionConflict):
            self.service.put_document_metadata("missing.md", document.raw_sha256, metadata={})
        self.assertEqual((self.root / "note.md").read_bytes(), original)
        self.assertFalse((self.root / "missing.md").exists())

    def test_body_without_frontmatter_preserves_metadata_and_exact_text(self) -> None:
        document, _, _ = self.add_document("note.md", "old", {"keep": "yes"})
        self.service.put_document_body(
            "note.md", "\ufeffnew\r\nline\n", document.raw_sha256
        )
        parsed = parse_markdown("note.md", (self.root / "note.md").read_bytes())
        self.assertEqual(parsed.frontmatter, {"keep": "yes"})
        self.assertEqual(parsed.body, "\ufeffnew\r\nline\n")

    def test_write_adapters_enforce_denial_races_and_snapshot_policy(self) -> None:
        document, _, original = self.add_document("note.md", "old", {"project": "private"})
        auth = AuthService(
            OIDCVerifier(OIDCConfig(issuer="https://accounts.google.com", audience="demo")),
            PrincipalResolver({}),
            (ACLRule("*", frozenset({Action.WRITE}), RuleEffect.DENY),),
        )
        principal = Principal("writer@example.test", "https://accounts.google.com")
        with self.assertRaises(AccessDenied):
            self.make_service(auth_service=auth).put_document_body(
                "note.md", "new", document.raw_sha256, principal=principal
            )
        with patch.object(
            self.filesystem, "write_file_atomic", side_effect=ConcurrentModification("race")
        ), self.assertRaises(VersionConflict):
            self.service.put_document_metadata(
                "note.md", document.raw_sha256, metadata={"project": "new"}
            )
        with HistoryStore(Path(self.temp.name) / "history") as history:
            service = self.make_service(
                history_store=history, snapshot_failure_policy="fail_closed"
            )
            with patch.object(history, "put_snapshot", side_effect=HistoryIntegrityError("failed")):
                with self.assertRaises(VaultError):
                    service.put_document_body(
                        "note.md", "new", document.raw_sha256, source="cli"
                    )
            self.assertEqual(list(history.iter_history()), [])
        self.assertEqual((self.root / "note.md").read_bytes(), original)

    def test_snapshot_failure_policy_is_best_effort_or_fails_before_mutation(self) -> None:
        with HistoryStore(Path(self.temp.name) / ".matlock" / "history") as history:
            document, _, original_bytes = self.add_document("notes/policy.md", "old", {})
            best_effort = self.make_service(
                history_store=history,
                snapshot_failure_policy="best_effort",
            )
            with patch.object(
                history,
                "put_snapshot",
                side_effect=HistoryIntegrityError("snapshot unavailable"),
            ):
                updated = best_effort.put_document(
                    document.path,
                    body="best effort",
                    expected_version=document.raw_sha256,
                )
            event = list(history.iter_history())[-1]
            self.assertEqual(updated.version, digest((self.root / document.path).read_bytes()))
            self.assertEqual(event.status, "ok")
            self.assertIsNone(event.snapshot_sha256)
            self.assertEqual(event.error_code, "snapshot_failed")
            self.assertEqual(event.reason, "pre-image snapshot persistence failed")

            fail_closed = self.make_service(
                history_store=history,
                snapshot_failure_policy="fail_closed",
            )
            closed_document, _, _ = self.add_document("notes/closed.md", "old", {})
            before_failure = (self.root / closed_document.path).read_bytes()
            with patch.object(
                history,
                "put_snapshot",
                side_effect=HistoryIntegrityError("snapshot unavailable"),
            ):
                with self.assertRaisesRegex(VaultError, "mutation was not applied"):
                    fail_closed.put_document(
                        closed_document.path,
                        body="must not commit",
                        expected_version=closed_document.raw_sha256,
                    )
            self.assertEqual((self.root / closed_document.path).read_bytes(), before_failure)
            self.assertEqual(len(list(history.iter_history())), 1)

    def test_partial_delete_commit_is_audited_with_its_preimage(self) -> None:
        with HistoryStore(Path(self.temp.name) / ".matlock" / "history") as history:
            service = self.make_service(history_store=history)
            document, _, original_bytes = self.add_document("notes/partial.md", "old", {})
            with patch.object(
                self.repository,
                "remove_document",
                side_effect=RuntimeError("index unavailable"),
            ):
                with self.assertRaises(PartialCommitError):
                    service.delete_document(document.path, document.raw_sha256)

            events = list(history.iter_history())
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].status, "partial_commit")
            snapshot_sha256 = events[0].snapshot_sha256
            assert snapshot_sha256 is not None
            self.assertEqual(history.read_snapshot(snapshot_sha256), original_bytes)

    def test_restore_writes_exact_snapshot_and_audits_index_catchup(self) -> None:
        with HistoryStore(Path(self.temp.name) / ".matlock" / "history") as history:
            archived = b"---\ntitle: archived\n---\r\nexact bytes\r\n"
            archived_sha256 = history.put_snapshot(archived)
            calls: list[str] = []
            service = self.make_service(
                history_store=history,
                restore_indexer=calls.append,
            )
            current, _, current_bytes = self.add_document("notes/restore.md", "current", {})

            restored = service.restore_document(current.path, archived_sha256)

            self.assertEqual(restored.version, archived_sha256)
            self.assertFalse(restored.created)
            self.assertEqual((self.root / current.path).read_bytes(), archived)
            self.assertEqual(calls, [current.path])
            event = list(history.iter_history())[-1]
            self.assertEqual(event.source, "restore")
            self.assertEqual(event.restored_from_sha256, archived_sha256)
            self.assertEqual(event.before_sha256, current.raw_sha256)
            preimage_sha256 = event.snapshot_sha256
            assert preimage_sha256 is not None
            self.assertEqual(history.read_snapshot(preimage_sha256), current_bytes)

    def test_restore_reports_index_failure_after_committing_bytes(self) -> None:
        with HistoryStore(Path(self.temp.name) / ".matlock" / "history") as history:
            archived = b"# restored\r\n"
            archived_sha256 = history.put_snapshot(archived)
            current, _, _ = self.add_document("notes/partial-restore.md", "current", {})

            def fail_index(_path: str) -> None:
                raise RestoreIndexError("index_failed")

            service = self.make_service(
                history_store=history,
                restore_indexer=fail_index,
            )

            with self.assertRaises(RestoreIndexError):
                service.restore_document(current.path, archived_sha256)

            self.assertEqual((self.root / current.path).read_bytes(), archived)
            event = list(history.iter_history())[-1]
            self.assertEqual(event.status, "partial_commit")
            self.assertEqual(event.error_code, "index_failed")

    def test_metadata_merge_hook_receives_current_scope_and_complete_patch(self) -> None:
        document, _, _ = self.add_document(
            "docs/scoped.md",
            "body",
            {"content_type": "note", "project": "alpha", "existing": True},
        )
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience="matlock-test-client",
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({"alice@example.com": {"writer"}}),
            (
                ACLRule(
                    "role:writer",
                    frozenset({Action.READ, Action.WRITE}),
                    RuleEffect.ALLOW,
                    path_prefix="docs",
                    content_type="note",
                    project="alpha",
                ),
            ),
        )
        principal = Principal(
            "alice@example.com",
            "https://accounts.google.com",
            frozenset({"writer"}),
        )
        hook_calls: list[
            tuple[
                Principal | None,
                str,
                Literal["create", "update"],
                ResourceScope | None,
                JSONObject,
                JSONObject,
            ]
        ] = []

        def merge_hook(
            principal_arg: Principal | None,
            path: str,
            operation: Literal["create", "update"],
            scope: ResourceScope | None,
            existing: JSONObject,
            patch: JSONObject,
        ) -> JSONObject:
            hook_calls.append((principal_arg, path, operation, scope, existing, patch))
            return {**existing, **patch}

        service = self.make_service(
            auth_service=auth,
            metadata_merge_hook=merge_hook,
        )
        service.put_document_metadata(
            document.path,
            document.raw_sha256,
            metadata={"title": "updated"},
            principal=principal,
        )

        self.assertEqual(len(hook_calls), 1)
        principal_arg, path, operation, scope, existing, patch = hook_calls[0]
        self.assertEqual(principal_arg, principal)
        self.assertEqual(path, document.path)
        self.assertEqual(operation, "update")
        self.assertIsNotNone(scope)
        assert scope is not None
        self.assertEqual(scope.project, "alpha")
        self.assertEqual(existing["existing"], True)
        self.assertEqual(patch, {"title": "updated"})
        parsed = parse_markdown(document.path, (self.root / "docs" / "scoped.md").read_bytes())
        self.assertEqual(parsed.frontmatter["title"], "updated")

    def test_read_sanitize_is_response_only_and_delete_reports_partial_commit(self) -> None:
        document, _, raw = self.add_document("docs/read.md", "original", {"x": 1})
        service = self.make_service(
            read_sanitize_hook=lambda _principal, _path, _metadata, body: (
                {"sanitized": True},
                body.upper(),
            )
        )
        result = service.get_document(document.path)
        self.assertEqual(result.metadata, {"sanitized": True})
        self.assertEqual(result.body, "ORIGINAL")
        self.assertEqual((self.root / "docs" / "read.md").read_bytes(), raw)

        deleting, _, _ = self.add_document("docs/delete.md", "delete me", {})
        with patch.object(
            self.repository, "remove_document", side_effect=RuntimeError("database down")
        ):
            with self.assertRaises(PartialCommitError) as raised:
                self.service.delete_document(deleting.path, deleting.raw_sha256)
        self.assertNotIn("database down", str(raised.exception))
        self.assertFalse((self.root / "docs" / "delete.md").exists())

        successful, _, _ = self.add_document("docs/success.md", "delete me", {})
        self.service.delete_document(successful.path, successful.raw_sha256)
        self.assertFalse((self.root / "docs" / "success.md").exists())
        with self.repository.read_snapshot() as snapshot:
            self.assertIsNone(snapshot.get_document(successful.path))

    def test_hybrid_fusion_recomputes_ranks_after_stale_filtering(self) -> None:
        self.repository.close()
        self.repository = initialize_repository(
            DatabaseConfig(
                Path(self.temp.name) / "vector-index.sqlite3",
                "vault-test",
                vector_dimensions=2,
                embedding_space="demo-space",
            )
        )
        self.service = self.make_service()
        self.add_document("a.md", "shared match", {}, (1.0, 0.0))
        expected, _, _ = self.add_document("b.md", "shared match", {}, (0.0, 1.0))
        self.external_write("a.md", "changed", {})

        result = self.service.search(
            SearchRequest(
                query="match",
                mode="hybrid",
                query_vector=(1.0, 0.0),
                embedding_space="demo-space",
            )
        )

        self.assertEqual(result.total_count, 1)
        self.assertEqual(result.candidates[0].document.path, expected.path)
        self.assertEqual(result.candidates[0].rank, 1)
        self.assertAlmostEqual(result.candidates[0].score, 2 / 61)
        self.assertEqual(result.search_meta.mode, "hybrid")
        self.assertIsNone(result.search_meta.semantic_matching)
        self.assertTrue(result.search_meta.vector_search)

    def test_semantic_and_hybrid_queries_use_the_configured_embedder(self) -> None:
        self.repository.close()
        self.repository = initialize_repository(
            DatabaseConfig(
                Path(self.temp.name) / "query-index.sqlite3",
                "vault-test",
                vector_dimensions=2,
                embedding_space="demo-space",
            )
        )
        embedder = QueryEmbedder()
        self.service = self.make_service(
            query_embedder=embedder,
            embedding_space="demo-space",
        )
        self.add_document("a.md", "shared match", {}, (1.0, 0.0))
        self.add_document("b.md", "shared match", {}, (0.0, 1.0))

        semantic = self.service.search(SearchRequest(query="semantic phrase", mode="semantic"))
        hybrid = self.service.search(SearchRequest(query="shared", mode="hybrid"))

        self.assertEqual(semantic.candidates[0].document.path, "a.md")
        self.assertEqual(hybrid.candidates[0].document.path, "a.md")
        self.assertEqual(embedder.queries, ["semantic phrase", "shared"])
        self.assertTrue(semantic.search_meta.semantic_matching)
        self.assertTrue(hybrid.search_meta.semantic_matching)

    def test_paged_semantic_and_hybrid_search_keep_visibility_and_ranking(self) -> None:
        self.repository.close()
        self.repository = initialize_repository(
            DatabaseConfig(
                Path(self.temp.name) / "paged-vector-index.sqlite3",
                "vault-test",
                vector_dimensions=2,
                embedding_space="demo-space",
            )
        )
        for path in ("a.md", "b.md", "c.md", "private/x.md", "z.md"):
            document, first_chunk, _ = self.add_document(path, "common text", {}, (1.0, 0.0))
            if path == "a.md":
                second_chunk = Chunk(
                    chunk_id=digest(path + "second")[:24],
                    source_path=path,
                    ordinal=1,
                    text="common text",
                    content_sha256=digest("common text"),
                )
                self.repository.replace_document(
                    document, [first_chunk, second_chunk], [[1.0, 0.0], [1.0, 0.0]]
                )
        self.external_write("b.md", "changed", {})
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience="matlock-test-client",
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({}),
            (
                ACLRule("*", frozenset({Action.SEARCH, Action.READ}), RuleEffect.ALLOW),
                ACLRule(
                    "*",
                    frozenset({Action.SEARCH, Action.READ}),
                    RuleEffect.DENY,
                    path_prefix="private",
                ),
            ),
        )
        principal = Principal("alice@example.com", "https://accounts.google.com")
        service = self.make_service(
            auth_service=auth, query_embedder=QueryEmbedder(), embedding_space="demo-space"
        )
        original = SQLiteReadSnapshot._vector_candidates
        passes = 0

        def count_passes(
            snapshot: SQLiteReadSnapshot, search: SearchRequest
        ) -> list[SearchCandidate]:
            nonlocal passes
            passes += 1
            return original(snapshot, search)

        with (
            patch("matlock_vault.service._CANDIDATE_PAGE_SIZE", 2),
            patch.object(SQLiteReadSnapshot, "_vector_candidates", count_passes),
            patch.object(self.filesystem, "read_file", wraps=self.filesystem.read_file) as read,
        ):
            for mode in ("semantic", "hybrid"):
                with self.subTest(mode=mode):
                    request = SearchRequest(
                        query="common", mode=mode, limit=2, path_pattern="**/*.md"
                    )
                    first = service.search(request, principal)
                    self.assertEqual(first.total_count, 4)
                    self.assertEqual(
                        [candidate.document.path for candidate in first.candidates],
                        ["a.md", "a.md"],
                    )
                    self.assertEqual([candidate.rank for candidate in first.candidates], [1, 2])
                    self.assertIsNotNone(first.next_cursor)
                    second = service.search(
                        SearchRequest(
                            query="common",
                            mode=mode,
                            limit=2,
                            cursor=first.next_cursor,
                            path_pattern="**/*.md",
                        ),
                        principal,
                    )
                    self.assertEqual(second.total_count, 4)
                    self.assertEqual(
                        [candidate.document.path for candidate in second.candidates],
                        ["c.md", "z.md"],
                    )
                    self.assertEqual(second.candidates[0].rank, 3)
                    self.assertEqual(second.candidates[1].rank, 4)
                    with self.assertRaises(InvalidCursor):
                        service.search(
                            SearchRequest(
                                query="common",
                                mode=mode,
                                cursor=first.next_cursor,
                                path_pattern="*.md",
                            ),
                            principal,
                        )
            self.assertEqual(passes, 4)
            self.assertNotIn("private/x.md", [call.args[0] for call in read.call_args_list])


if __name__ == "__main__":
    unittest.main()
