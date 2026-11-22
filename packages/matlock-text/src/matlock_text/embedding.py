from __future__ import annotations

import importlib
import math
from dataclasses import dataclass
from importlib.metadata import version
from os import PathLike
from typing import Protocol

from .errors import EmbeddingError, EmbeddingUnavailable
from .tokenizer import Tokenizer, token_count


@dataclass(frozen=True, slots=True)
class EmbeddingConfig:
    model_name: str = "BAAI/bge-small-en-v1.5"
    dimensions: int = 384
    max_input_tokens: int = 512
    cache_dir: str | PathLike[str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.model_name, str) or not self.model_name.strip():
            raise ValueError("model_name must be a non-empty string")
        for field_name in ("dimensions", "max_input_tokens"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{field_name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class EmbeddingSpace:
    model_name: str
    model_version: str
    dimensions: int
    tokenizer_identity: str
    tokenizer_version: str
    max_input_tokens: int


class Embedder(Protocol):
    model_name: str
    version: str
    dimensions: int
    max_input_tokens: int
    tokenizer: Tokenizer

    def embed(self, texts: list[str]) -> list[tuple[float, ...]]: ...


class _Encoding(Protocol):
    ids: list[int]


class _TokenizerBackend(Protocol):
    def encode(self, text: str, *, add_special_tokens: bool = True) -> _Encoding: ...


class _HuggingFaceTokenizer:
    def __init__(
        self,
        tokenizer: _TokenizerBackend,
        identity: str,
        version_string: str,
        limit: int,
    ) -> None:
        self._tokenizer = tokenizer
        self.identity = identity
        self.version = version_string
        self.max_input_tokens: int | None = limit

    def count(self, text: str) -> int:
        return len(self._tokenizer.encode(text, add_special_tokens=True).ids)


class FastEmbedder:
    model_name: str
    version: str
    dimensions: int
    max_input_tokens: int
    tokenizer: Tokenizer

    def __init__(self, config: EmbeddingConfig) -> None:
        try:
            fastembed = importlib.import_module("fastembed")
            tokenizers = importlib.import_module("tokenizers")
        except ImportError as exc:
            raise EmbeddingUnavailable(
                "install the matlock-text[embedding] extra to use semantic search"
            ) from exc
        try:
            kwargs: dict[str, object] = {"model_name": config.model_name}
            if config.cache_dir is not None:
                kwargs["cache_dir"] = str(config.cache_dir)
            self._embedding = fastembed.TextEmbedding(**kwargs)
            tokenizer = tokenizers.Tokenizer.from_pretrained(config.model_name)
            fastembed_version = version("fastembed")
            tokenizer_version = version("tokenizers")
        except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise EmbeddingUnavailable(
                f"could not initialize local embedding model {config.model_name!r}"
            ) from exc

        self.model_name = config.model_name
        self.dimensions = config.dimensions
        self.max_input_tokens = config.max_input_tokens
        self.tokenizer = _HuggingFaceTokenizer(
            tokenizer,
            f"huggingface:{config.model_name}@{tokenizer_version}",
            tokenizer_version,
            config.max_input_tokens,
        )
        self.version = f"fastembed-{fastembed_version};tokenizers-{tokenizer_version}"

    @property
    def embedding_space(self) -> EmbeddingSpace:
        return EmbeddingSpace(
            model_name=self.model_name,
            model_version=self.version,
            dimensions=self.dimensions,
            tokenizer_identity=self.tokenizer.identity,
            tokenizer_version=self.tokenizer.version,
            max_input_tokens=self.max_input_tokens,
        )

    def embed(self, texts: list[str]) -> list[tuple[float, ...]]:
        if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
            raise TypeError("texts must be a list of strings")
        for text in texts:
            if token_count(self.tokenizer, text) > self.max_input_tokens:
                raise EmbeddingError("text exceeds the embedding model input limit")
        try:
            raw_vectors = list(self._embedding.embed(texts))
            vectors = [
                tuple(
                    float(value)
                    for value in (vector.tolist() if hasattr(vector, "tolist") else vector)
                )
                for vector in raw_vectors
            ]
        except (TypeError, ValueError, RuntimeError) as exc:
            raise EmbeddingError("embedding model failed to produce vectors") from exc
        if len(vectors) != len(texts):
            raise EmbeddingError("embedding model returned an unexpected vector count")
        for vector in vectors:
            if len(vector) != self.dimensions:
                raise EmbeddingError("embedding model returned an incompatible vector dimension")
            if not vector or any(not math.isfinite(value) for value in vector):
                raise EmbeddingError("embedding model returned a non-finite or empty vector")
        return vectors


def create_embedder(config: EmbeddingConfig) -> Embedder:
    return FastEmbedder(config)


def embed_query(embedder: Embedder, query: str) -> tuple[float, ...]:
    if not isinstance(query, str):
        raise TypeError("query must be a string")
    if token_count(embedder.tokenizer, query) > embedder.max_input_tokens:
        raise EmbeddingError("query exceeds the embedding model input limit")
    vectors = embedder.embed([query])
    if len(vectors) != 1:
        raise EmbeddingError("embedding model returned an unexpected query vector count")
    raw_vector = vectors[0]
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in raw_vector):
        raise EmbeddingError("query vector contains a non-numeric value")
    vector = tuple(float(value) for value in raw_vector)
    if (
        len(vector) != embedder.dimensions
        or not vector
        or any(not math.isfinite(value) for value in vector)
        or not any(vector)
    ):
        raise EmbeddingError("query vector is zero, non-finite, or dimensionally incompatible")
    return vector
