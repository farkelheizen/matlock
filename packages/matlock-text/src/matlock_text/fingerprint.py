from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict

from .config import ChunkOptions
from .embedding import EmbeddingSpace


def embedding_identity_fingerprint(embedding_space: EmbeddingSpace) -> str:
    if not isinstance(embedding_space, EmbeddingSpace):
        raise TypeError("embedding_space must be an EmbeddingSpace")
    payload = asdict(embedding_space)
    payload.pop("max_input_tokens")
    try:
        encoded = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("embedding identity is not canonical JSON") from exc
    return hashlib.sha256(encoded).hexdigest()


def processing_fingerprint(
    parser_version: str,
    chunk_options: ChunkOptions,
    tokenizer_identity: str,
    embedding_space: EmbeddingSpace | None,
    hook_fingerprints: Sequence[str] = (),
) -> str:
    if not isinstance(parser_version, str) or not parser_version:
        raise ValueError("parser_version must be a non-empty string")
    if not isinstance(tokenizer_identity, str) or not tokenizer_identity:
        raise ValueError("tokenizer_identity must be a non-empty string")
    if isinstance(hook_fingerprints, (str, bytes)) or any(
        not isinstance(item, str) or not item for item in hook_fingerprints
    ):
        raise ValueError("hook fingerprints must be non-empty strings")
    options = asdict(chunk_options)
    space: object = asdict(embedding_space) if embedding_space is not None else None
    payload: dict[str, object] = {
        "parser_version": parser_version,
        "chunk_options": options,
        "tokenizer_identity": tokenizer_identity,
        "embedding_space": space,
        "hook_fingerprints": list(hook_fingerprints),
    }
    try:
        encoded = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("processing fingerprint inputs are not canonical JSON") from exc
    return hashlib.sha256(encoded).hexdigest()
