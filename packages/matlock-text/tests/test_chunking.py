from __future__ import annotations

import hashlib
import unittest

from matlock_text import (
    ChunkOptions,
    KeywordTokenizer,
    TokenLimitError,
    chunk_markdown,
)
from matlock_text.tokenizer import token_count


class CharacterTokenizer:
    identity = "test-character/v1"
    version = "1"
    max_input_tokens: int | None = None

    def count(self, text: str) -> int:
        return len(text)


class ChunkingTests(unittest.TestCase):
    def test_keyword_tokenizer_is_deterministic(self) -> None:
        tokenizer = KeywordTokenizer()
        self.assertEqual(tokenizer.count("Hello, world!"), 4)
        self.assertEqual(tokenizer.identity, "matlock-keyword-regex/v1")

    def test_heading_context_includes_atx_and_setext_headings(self) -> None:
        body = "# Top\n\nintro\n\nSubheading\n---\nbody"
        chunks = chunk_markdown(
            "notes.md",
            body,
            CharacterTokenizer(),
            ChunkOptions(target_tokens=80, max_tokens=90, overlap_tokens=0),
        )
        combined = "\n".join(chunk.text for chunk in chunks)

        self.assertIn("# Top", combined)
        self.assertIn("## Subheading", combined)
        self.assertIn("intro", combined)
        self.assertIn("body", combined)

    def test_heading_context_counts_against_the_token_budget(self) -> None:
        with self.assertRaises(TokenLimitError):
            chunk_markdown(
                "notes.md",
                f"# {'x' * 40}\n\nbody",
                CharacterTokenizer(),
                ChunkOptions(target_tokens=20, max_tokens=24, overlap_tokens=0),
            )

    def test_fenced_blocks_split_into_valid_bounded_fragments(self) -> None:
        body = "```python\n" + ("print('hello world')\n" * 20) + "```\n"
        chunks = chunk_markdown(
            "code.md",
            body,
            CharacterTokenizer(),
            ChunkOptions(target_tokens=40, max_tokens=50, overlap_tokens=3),
        )

        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertTrue(chunk.text.startswith("```python\n"))
            self.assertTrue(chunk.text.endswith("```"))
            self.assertLessEqual(len(chunk.text), 50)

    def test_ids_are_path_ordinal_stable_and_content_is_hashed(self) -> None:
        tokenizer = CharacterTokenizer()
        options = ChunkOptions(target_tokens=10, max_tokens=12, overlap_tokens=0)
        body = "alpha beta gamma delta epsilon"
        first = chunk_markdown("one.md", body, tokenizer, options)
        repeat = chunk_markdown("one.md", body, tokenizer, options)
        other_path = chunk_markdown("two.md", body, tokenizer, options)

        self.assertEqual([item.chunk_id for item in first], [item.chunk_id for item in repeat])
        self.assertNotEqual(first[0].chunk_id, other_path[0].chunk_id)
        for ordinal, chunk in enumerate(first):
            self.assertEqual(chunk.ordinal, ordinal)
            self.assertEqual(chunk.source_path, "one.md")
            self.assertEqual(chunk.content_sha256, hashlib.sha256(chunk.text.encode()).hexdigest())

    def test_tokenizer_input_limit_cannot_be_exceeded_by_options(self) -> None:
        tokenizer = CharacterTokenizer()
        tokenizer.max_input_tokens = 20
        with self.assertRaises(TokenLimitError):
            chunk_markdown("notes.md", "body", tokenizer, ChunkOptions(20, 21, 0))

    def test_tokenizer_errors_are_wrapped_without_hiding_programming_errors(self) -> None:
        class InvalidTokenizer:
            identity = "invalid"
            version = "1"
            max_input_tokens: int | None = None

            def count(self, text: str) -> int:
                raise ValueError("invalid input")

        class BrokenTokenizer:
            identity = "broken"
            version = "1"
            max_input_tokens: int | None = None

            def count(self, text: str) -> int:
                raise AttributeError("broken implementation")

        with self.assertRaises(TokenLimitError):
            token_count(InvalidTokenizer(), "text")
        with self.assertRaises(AttributeError):
            token_count(BrokenTokenizer(), "text")


if __name__ == "__main__":
    unittest.main()
