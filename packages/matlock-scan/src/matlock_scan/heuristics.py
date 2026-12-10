from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from matlock_models import ScanItem


@dataclass(frozen=True, slots=True)
class Finding:
    rule_id: str
    risk: int

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not self.rule_id.strip():
            raise ValueError("finding rule_id must be non-empty")
        if (
            isinstance(self.risk, bool)
            or not isinstance(self.risk, int)
            or not 0 <= self.risk <= 10
        ):
            raise ValueError("finding risk must be between zero and ten")


class HeuristicScanner(Protocol):
    @property
    def identity(self) -> str: ...

    @property
    def version(self) -> str: ...

    def scan(self, item: ScanItem) -> Sequence[Finding]: ...


class SecretHeuristicScanner:
    identity = "matlock-secret-heuristics"
    version = "1"

    _RULES: tuple[tuple[str, re.Pattern[str], int], ...] = (
        (
            "aws_access_key",
            re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
            9,
        ),
        (
            "github_token",
            re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
            9,
        ),
        (
            "private_key",
            re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
            10,
        ),
        (
            "credential_assignment",
            re.compile(
                r"""(?i)\b(?:api[_-]?key|secret|token|password)\b\s*[:=]\s*["']?[A-Za-z0-9_+/=-]{12,}"""
            ),
            8,
        ),
    )

    def scan(self, item: ScanItem) -> tuple[Finding, ...]:
        findings = [
            Finding(rule_id, risk)
            for rule_id, pattern, risk in self._RULES
            if pattern.search(item.content) is not None
        ]
        return tuple(findings)
