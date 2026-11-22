from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from matlock_models import (
    Action,
    ModelValidationError,
    Principal,
    ResourceScope,
    canonical_relative_path,
)

from .errors import PolicyValidationError


class RuleEffect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class ACLRule:
    subject: str
    actions: frozenset[Action]
    effect: RuleEffect
    path_prefix: str | None = None
    content_type: str | None = None
    project: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.subject, str):
            raise PolicyValidationError("subject must be a string")
        subject = self.subject.strip()
        if subject != "*":
            kind, separator, value = subject.partition(":")
            if not separator or kind not in {"user", "role"} or not value.strip():
                raise PolicyValidationError("subject must be '*', 'user:<name>', or 'role:<name>'")
            subject = f"{kind}:{value.strip().lower()}"
        object.__setattr__(self, "subject", subject)
        if isinstance(self.actions, (str, bytes)):
            raise PolicyValidationError("actions must be a collection")
        try:
            actions = frozenset(Action(action) for action in self.actions)
        except (TypeError, ValueError) as exc:
            raise PolicyValidationError("actions contain an unsupported action") from exc
        if not actions:
            raise PolicyValidationError("actions must not be empty")
        object.__setattr__(self, "actions", actions)
        try:
            effect = RuleEffect(self.effect)
        except ValueError as exc:
            raise PolicyValidationError("effect must be 'allow' or 'deny'") from exc
        object.__setattr__(self, "effect", effect)
        if self.path_prefix is not None:
            try:
                canonical_relative_path(self.path_prefix)
            except ModelValidationError as exc:
                raise PolicyValidationError(
                    "path_prefix must be a canonical relative path"
                ) from exc
        for field_name in ("content_type", "project"):
            value = getattr(self, field_name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise PolicyValidationError(f"{field_name} must be a non-empty string")


@dataclass(frozen=True, slots=True)
class PolicySnapshot:
    policy_version: int
    rules: tuple[ACLRule, ...]

    def __post_init__(self) -> None:
        if (
            isinstance(self.policy_version, bool)
            or not isinstance(self.policy_version, int)
            or self.policy_version < 1
        ):
            raise PolicyValidationError("policy_version must be a positive integer")
        if not isinstance(self.rules, tuple) or any(
            not isinstance(rule, ACLRule) for rule in self.rules
        ):
            raise PolicyValidationError("rules must be a tuple of ACLRule values")


def _rule_matches(rule: ACLRule, principal: Principal, resource: ResourceScope) -> bool:
    if not _rule_matches_path(rule, principal, resource.path):
        return False
    if rule.content_type is not None and rule.content_type != resource.content_type:
        return False
    if rule.project is not None and rule.project != resource.project:
        return False
    return True


def _rule_matches_path(rule: ACLRule, principal: Principal, path: str) -> bool:
    if rule.subject == "*":
        subject_matches = True
    elif rule.subject.startswith("user:"):
        subject_matches = rule.subject[5:] == principal.user_name
    else:
        subject_matches = rule.subject[5:] in principal.roles
    if not subject_matches:
        return False
    if rule.path_prefix is not None and not (
        path == rule.path_prefix or path.startswith(f"{rule.path_prefix}/")
    ):
        return False
    return True
