from __future__ import annotations

import unittest

from matlock_text import ChunkOptions, EmbeddingSpace, processing_fingerprint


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


if __name__ == "__main__":
    unittest.main()
