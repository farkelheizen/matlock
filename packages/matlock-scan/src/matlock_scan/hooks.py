from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from matlock_models import (
    ScanItem,
    ScanResult,
    canonical_relative_path,
    canonical_sha256,
)

from .heuristics import Finding

_NAMESPACE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_RESULT_NAMESPACE = "secret_scan"
_RESULT_KEYS = frozenset(
    {
        "status",
        "risk",
        "fingerprint",
        "error_code",
        "skip_reason",
        "risk_policy_denied",
        "findings",
        "failure_stage",
    }
)

PreScanHook = Callable[[ScanItem], Awaitable[str | None]]
PromptContextHook = Callable[[ScanItem, tuple[Finding, ...]], Awaitable[str]]
RiskPolicyHook = Callable[[ScanItem, tuple[Finding, ...], int], Awaitable[bool]]
PostScanHook = Callable[[ScanItem, ScanResult], Awaitable[None]]
AttributeEvaluator = Callable[[ScanItem], Awaitable[Mapping[str, object]]]
HeuristicRuleEvaluator = Callable[[ScanItem], Awaitable[tuple[Finding, ...]]]


class Auditor(Protocol):
    @property
    def identity(self) -> str: ...

    @property
    def version(self) -> str: ...

    async def audit(self, prompt: str) -> str: ...


@dataclass(frozen=True, slots=True)
class HeuristicRule:
    name: str
    fingerprint: str
    evaluate: HeuristicRuleEvaluator

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("heuristic rule name must be non-empty")
        canonical_sha256(self.fingerprint)
        if not callable(self.evaluate):
            raise ValueError("heuristic rule evaluate must be callable")


@dataclass(frozen=True, slots=True)
class AttributeHook:
    name: str
    fingerprint: str
    evaluate: AttributeEvaluator
    allowlisted_keys: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.name, str)
            or _NAMESPACE.fullmatch(self.name) is None
            or self.name == _RESULT_NAMESPACE
        ):
            raise ValueError("attribute hook name must be a non-reserved identifier")
        canonical_sha256(self.fingerprint)
        if not callable(self.evaluate):
            raise ValueError("attribute hook evaluate must be callable")
        keys = frozenset(self.allowlisted_keys)
        if any(not isinstance(key, str) or not key for key in keys):
            raise ValueError("allowlisted attribute keys must be non-empty strings")
        if keys & _RESULT_KEYS:
            raise ValueError("attribute hook keys collide with reserved scan result keys")
        object.__setattr__(self, "allowlisted_keys", keys)


@dataclass(frozen=True, slots=True)
class ScanJobContext:
    source_paths: tuple[str, ...] = ()
    chunk_ordinals: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        paths = tuple(self.source_paths)
        ordinals = tuple(self.chunk_ordinals)
        for path in paths:
            canonical_relative_path(path)
        if any(
            isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0
            for ordinal in ordinals
        ):
            raise ValueError("chunk ordinals must be non-negative integers")
        object.__setattr__(self, "source_paths", paths)
        object.__setattr__(self, "chunk_ordinals", ordinals)
