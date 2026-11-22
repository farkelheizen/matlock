from __future__ import annotations

import importlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import matlock_text.embedding as embedding_module
from matlock_text import (
    EmbeddingConfig,
    EmbeddingError,
    EmbeddingUnavailable,
    FastEmbedder,
    KeywordTokenizer,
    Tokenizer,
    create_embedder,
    embed_query,
)


class _FakeTokenizer:
    identity = "fake-tokenizer"
    version = "1"
    max_input_tokens: int | None = None

    @classmethod
    def from_pretrained(cls, model_name: str) -> _FakeTokenizer:
        return cls()

    def encode(self, text: str, add_special_tokens: bool = True) -> SimpleNamespace:
        return SimpleNamespace(ids=[0] * len(text))

    def count(self, text: str) -> int:
        return len(text)


class _FakeEmbedding:
    def __init__(self, vector: list[float]) -> None:
        self.vector = vector

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.vector for _ in texts]


class EmbeddingTests(unittest.TestCase):
    def test_missing_optional_backend_fails_explicitly(self) -> None:
        with patch("matlock_text.embedding.importlib.import_module", side_effect=ImportError):
            with self.assertRaises(EmbeddingUnavailable):
                create_embedder(EmbeddingConfig())

    def test_embedder_and_query_validate_dimensions_and_token_limits(self) -> None:
        fake_fastembed = SimpleNamespace(TextEmbedding=lambda **kwargs: _FakeEmbedding([1.0, 0.5]))
        fake_tokenizers = SimpleNamespace(Tokenizer=_FakeTokenizer)

        def fake_import(name: str) -> SimpleNamespace:
            return {"fastembed": fake_fastembed, "tokenizers": fake_tokenizers}[name]

        with patch.object(
            importlib, "import_module", side_effect=fake_import
        ), patch.object(
            embedding_module, "version", side_effect=lambda name: f"{name}-test"
        ):
            embedder = create_embedder(
                EmbeddingConfig(model_name="test/model", dimensions=2, max_input_tokens=5)
            )

        self.assertIsInstance(embedder, FastEmbedder)
        self.assertEqual(embed_query(embedder, "hello"), (1.0, 0.5))
        with self.assertRaises(EmbeddingError):
            embed_query(embedder, "too long")

    def test_incompatible_and_zero_query_vectors_are_rejected(self) -> None:
        class BadEmbedder:
            model_name = "bad"
            version = "1"
            dimensions = 2
            max_input_tokens = 10
            tokenizer: Tokenizer = KeywordTokenizer()

            def embed(self, texts: list[str]) -> list[tuple[float, ...]]:
                return [(0.0, 0.0)]

        with self.assertRaises(EmbeddingError):
            embed_query(BadEmbedder(), "query")


if __name__ == "__main__":
    unittest.main()
