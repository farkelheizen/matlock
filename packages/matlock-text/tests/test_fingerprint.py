from __future__ import annotations

import unittest

from matlock_text import (
    ChunkOptions,
    EmbeddingSpace,
    embedding_identity_fingerprint,
    processing_fingerprint,
)


class FingerprintTests(unittest.TestCase):
    def test_fingerprint_is_stable_and_tracks_processing_inputs(self) -> None:
        options = ChunkOptions()
        embedding = EmbeddingSpace("model", "v1", 384, "tokenizer/v1", "1", 512)
        first = processing_fingerprint("parser-v1", options, "keyword/v1", embedding, ("hook-a",))
        repeat = processing_fingerprint("parser-v1", options, "keyword/v1", embedding, ("hook-a",))
        changed = processing_fingerprint("parser-v1", options, "keyword/v1", embedding, ("hook-b",))

        self.assertEqual(first, repeat)
        self.assertNotEqual(first, changed)
        self.assertEqual(len(first), 64)

    def test_fingerprint_rejects_malformed_hook_fingerprints(self) -> None:
        with self.assertRaises(ValueError):
            processing_fingerprint("parser-v1", ChunkOptions(), "keyword/v1", None, "hook")

    def test_embedding_identity_tracks_model_dimension_and_tokenizer(self) -> None:
        baseline = EmbeddingSpace("model", "v1", 384, "tokenizer/v1", "1", 512)
        self.assertEqual(
            embedding_identity_fingerprint(baseline),
            embedding_identity_fingerprint(
                EmbeddingSpace("model", "v1", 384, "tokenizer/v1", "1", 1024)
            ),
        )
        for changed in (
            EmbeddingSpace("other-model", "v1", 384, "tokenizer/v1", "1", 512),
            EmbeddingSpace("model", "v2", 384, "tokenizer/v1", "1", 512),
            EmbeddingSpace("model", "v1", 768, "tokenizer/v1", "1", 512),
            EmbeddingSpace("model", "v1", 384, "tokenizer/v2", "1", 512),
            EmbeddingSpace("model", "v1", 384, "tokenizer/v1", "2", 512),
        ):
            with self.subTest(changed=changed):
                self.assertNotEqual(
                    embedding_identity_fingerprint(baseline),
                    embedding_identity_fingerprint(changed),
                )


if __name__ == "__main__":
    unittest.main()
