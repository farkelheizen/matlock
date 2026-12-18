from __future__ import annotations

import hashlib
import json
import unittest
from datetime import UTC, datetime

from matlock_models import (
    Action,
    FileIdentity,
    FileSnapshot,
    IndexedDocument,
    LegacyBackfillTarget,
    ModelValidationError,
    ParsedDocument,
    PermissionDecision,
    Principal,
    ResourceScope,
    SearchCandidate,
    SearchChannel,
    SearchRequest,
    SearchResult,
    canonical_relative_path,
    json_object_copy,
)

_DIGEST = "a" * 64


class PathAndJSONTests(unittest.TestCase):
    def test_search_path_pattern_validation(self) -> None:
        self.assertIsNone(SearchRequest().path_pattern)
        self.assertEqual(
            SearchRequest(path_pattern="notes/**/a[*].md").path_pattern, "notes/**/a[*].md"
        )
        for pattern in ("", "/absolute", "a/../b", "a//b", "a\\b", "\ud800", "x" * 4097):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                SearchRequest(path_pattern=pattern)

    def test_canonical_paths_preserve_unicode_and_reject_unsafe_components(self) -> None:
        self.assertEqual(canonical_relative_path("notes/café.md"), "notes/café.md")
        for path in ("", "/absolute.md", "C:/notes.md", "a//b.md", "./a.md", "a/../b.md"):
            with self.subTest(path=path), self.assertRaises(ModelValidationError):
                canonical_relative_path(path)
        for path in ("a\\b.md", "a/\x00b.md", "//server/share.md"):
            with self.subTest(path=path), self.assertRaises(ModelValidationError):
                canonical_relative_path(path)

    def test_json_mapping_is_copied_and_rejects_non_json_values(self) -> None:
        source = {"nested": [1, {"ok": True}]}
        copied = json_object_copy(source)
        source["nested"][1]["ok"] = False
        self.assertTrue(copied["nested"][1]["ok"])
        self.assertEqual(json.loads(json.dumps(copied)), {"nested": [1, {"ok": True}]})
        with self.assertRaises(ModelValidationError):
            json_object_copy({1: "not a JSON key"})
        with self.assertRaises(ModelValidationError):
            json_object_copy({"number": float("nan")})
        cyclic: list[object] = []
        cyclic.append(cyclic)
        with self.assertRaises(ModelValidationError):
            json_object_copy({"cycle": cyclic})

    def test_json_depth_is_bounded(self) -> None:
        value: object = "leaf"
        for _ in range(17):
            value = [value]
        with self.assertRaises(ModelValidationError):
            json_object_copy({"value": value})


class DomainModelTests(unittest.TestCase):
    def test_legacy_backfill_target_validates_source_and_chunk_hashes(self) -> None:
        target = LegacyBackfillTarget("legacy.md", _DIGEST, (_DIGEST,))
        self.assertEqual(target.chunk_sha256s, (_DIGEST,))
        with self.assertRaises(ModelValidationError):
            LegacyBackfillTarget("../legacy.md", _DIGEST)
        with self.assertRaises(ModelValidationError):
            LegacyBackfillTarget("legacy.md", _DIGEST, ("not-a-hash",))

    def test_principal_roles_are_immutable_and_expiry_must_be_aware(self) -> None:
        principal = Principal(
            user_name="alice@example.test",
            issuer="https://issuer.example.test",
            roles={"reader"},
            expires_at=datetime.now(UTC),
        )
        self.assertEqual(principal.roles, frozenset({"reader"}))
        with self.assertRaises(AttributeError):
            principal.roles.add("admin")  # type: ignore[attr-defined]
        with self.assertRaises(ValueError):
            Principal("alice", "issuer", expires_at=datetime(2026, 1, 1))
        with self.assertRaises(ValueError):
            Principal("alice", "issuer", roles="admin")  # type: ignore[arg-type]

    def test_permission_and_resource_models_validate_contracts(self) -> None:
        self.assertTrue(
            PermissionDecision(True, Action.READ, 2, "allowed").allowed
        )
        with self.assertRaises(ValueError):
            ResourceScope("notes/../private.md")
        with self.assertRaises(ValueError):
            PermissionDecision(True, Action.READ, True)

    def test_file_snapshot_binds_hash_to_exact_bytes(self) -> None:
        body = b"# note\n"
        snapshot = FileSnapshot(
            "notes.md",
            body,
            hashlib.sha256(body).hexdigest(),
            FileIdentity(1, 2, 0o100600, len(body), 10, 1),
        )
        self.assertEqual(snapshot.version, snapshot.raw_sha256)
        with self.assertRaises(ValueError):
            FileSnapshot("notes.md", body, _DIGEST, snapshot.identity)

    def test_search_candidates_carry_validated_document_context(self) -> None:
        body = "text"
        body_digest = hashlib.sha256(body.encode()).hexdigest()
        document = IndexedDocument(
            path="notes.md",
            raw_sha256=_DIGEST,
            body=body,
            body_sha256=body_digest,
            effective_metadata={"title": "Notes"},
            processing_fingerprint=_DIGEST,
        )
        candidate = SearchCandidate(document, 0.5, SearchChannel.FTS, rank=1)
        self.assertEqual(candidate.document.path, "notes.md")
        self.assertEqual(SearchResult((candidate,), 1).total_count, 1)
        with self.assertRaises(ValueError):
            SearchRequest(mode="unknown")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            SearchResult((), 1.5)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            IndexedDocument(
                path="notes.md",
                raw_sha256=_DIGEST,
                body=body,
                body_sha256=_DIGEST,
                effective_metadata={},
                processing_fingerprint=_DIGEST,
            )
        self.assertEqual(
            SearchRequest(mode="vector", query_vector=(1.0, 0.0)).query_vector,
            (1.0, 0.0),
        )
        with self.assertRaises(ValueError):
            SearchRequest(mode="vector", query_vector=(float("inf"),))
        with self.assertRaises(ValueError):
            SearchRequest(mode="fts", sort="last_indexed_desc")

    def test_document_metadata_is_detached_from_callers(self) -> None:
        metadata = {"tags": ["draft"]}
        document = ParsedDocument("notes.md", metadata, "body")
        metadata["tags"].append("private")
        self.assertEqual(document.frontmatter, {"tags": ["draft"]})


if __name__ == "__main__":
    unittest.main()
