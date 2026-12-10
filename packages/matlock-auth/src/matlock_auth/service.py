from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from threading import RLock

from matlock_models import Action, PermissionDecision, Principal, ResourceScope

from .cache import BoundedTTLCache
from .errors import InvalidToken, PolicyValidationError
from .identity import PrincipalResolver, VerifiedIdentity
from .oidc import OIDCVerifier
from .policy import ACLRule, PolicySnapshot, RuleEffect, _rule_matches, _rule_matches_path

_IdentityCacheKey = tuple[str, str, str, int]
_DecisionCacheKey = tuple[int, str, tuple[str, ...], Action, str, str | None, str | None]


class AuthService:
    def __init__(
        self,
        verifier: OIDCVerifier | None,
        principal_resolver: PrincipalResolver,
        rules: Iterable[ACLRule] = (),
        *,
        decision_cache_capacity: int = 10_000,
        decision_cache_ttl_seconds: float = 30.0,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            isinstance(decision_cache_ttl_seconds, bool)
            or not isinstance(decision_cache_ttl_seconds, (int, float))
            or not math.isfinite(decision_cache_ttl_seconds)
            or decision_cache_ttl_seconds <= 0
        ):
            raise ValueError("decision_cache_ttl_seconds must be finite and positive")
        initial_rules = self._validated_rules(rules)
        self._verifier = verifier
        self._principal_resolver = principal_resolver
        self._identity_cache: BoundedTTLCache[_IdentityCacheKey, Principal] = BoundedTTLCache(
            10_000 if verifier is None else verifier.config.identity_cache_capacity,
            monotonic_clock,
        )
        self._decision_cache: BoundedTTLCache[_DecisionCacheKey, PermissionDecision] = (
            BoundedTTLCache(decision_cache_capacity, monotonic_clock)
        )
        self._decision_cache_ttl_seconds = float(decision_cache_ttl_seconds)
        self._wall_clock = wall_clock
        self._policy_lock = RLock()
        self._policy_snapshot = PolicySnapshot(1, initial_rules)

    @staticmethod
    def _validated_rules(rules: Iterable[ACLRule]) -> tuple[ACLRule, ...]:
        if isinstance(rules, (str, bytes)):
            raise PolicyValidationError("rules must be a collection of ACLRule values")
        try:
            values = tuple(rules)
        except TypeError as exc:
            raise PolicyValidationError("rules must be iterable") from exc
        if any(not isinstance(rule, ACLRule) for rule in values):
            raise PolicyValidationError("rules must contain only ACLRule values")
        return values

    @property
    def policy_snapshot(self) -> PolicySnapshot:
        with self._policy_lock:
            return self._policy_snapshot

    def authenticate_bearer(self, token: str) -> Principal:
        if self._verifier is None:
            raise InvalidToken("OIDC token verification is not configured")
        if not isinstance(token, str) or not token:
            raise InvalidToken("bearer token is required")
        try:
            token_size = len(token.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise InvalidToken("bearer token is not valid UTF-8 text") from exc
        if token_size > self._verifier.config.max_token_bytes:
            raise InvalidToken("bearer token exceeds its configured size limit")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        mapping_version = self._principal_resolver.version
        cache_key = (
            digest,
            self._verifier.config.issuer,
            self._verifier.config.audience,
            mapping_version,
        )
        cached = self._identity_cache.get(cache_key)
        if cached is not None:
            now = self._wall_clock()
            if now.tzinfo is None or now.utcoffset() is None:
                raise RuntimeError("authentication clock must return an aware datetime")
            if (
                cached.expires_at is not None
                and cached.expires_at > now
                and mapping_version == self._principal_resolver.version
            ):
                return cached

        identity = self._verifier.verify_bearer(token)
        resolved = self._principal_resolver.resolve_mapped_versioned(identity)
        if resolved is None:
            raise InvalidToken("verified identity has no configured user mapping")
        principal, mapping_version = resolved
        now = self._wall_clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise RuntimeError("authentication clock must return an aware datetime")
        remaining = (identity.expires_at - now).total_seconds()
        ttl = min(self._verifier.config.identity_ttl_seconds, remaining)
        if ttl > 0:
            cache_key = (
                digest,
                self._verifier.config.issuer,
                self._verifier.config.audience,
                mapping_version,
            )
            self._identity_cache.put(cache_key, principal, ttl)
        return principal

    def resolve_verified_identity(self, identity: VerifiedIdentity) -> Principal:
        """Resolve roles for an identity already verified by a trusted provider."""
        if not isinstance(identity, VerifiedIdentity):
            raise TypeError("identity must be a VerifiedIdentity")
        now = self._wall_clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise RuntimeError("authentication clock must return an aware datetime")
        if identity.expires_at <= now:
            raise InvalidToken("verified identity has expired")
        resolved = self._principal_resolver.resolve_mapped_versioned(identity)
        if resolved is None:
            raise InvalidToken("verified identity has no configured user mapping")
        principal, _ = resolved
        return principal

    def authorize(
        self, principal: Principal, action: Action | str, resource: ResourceScope
    ) -> PermissionDecision:
        if not isinstance(principal, Principal):
            raise TypeError("principal must be a Principal")
        if not isinstance(resource, ResourceScope):
            raise TypeError("resource must be a ResourceScope")
        try:
            resolved_action = Action(action)
        except (TypeError, ValueError) as exc:
            raise ValueError("action is unsupported") from exc
        snapshot = self.policy_snapshot
        cache_key: _DecisionCacheKey = (
            snapshot.policy_version,
            principal.user_name,
            tuple(sorted(principal.roles)),
            resolved_action,
            resource.path,
            resource.content_type,
            resource.project,
        )
        cached = self._decision_cache.get(cache_key)
        if cached is not None:
            return cached

        required_actions = (
            (Action.SEARCH, Action.READ) if resolved_action is Action.SEARCH else (resolved_action,)
        )
        reason_code: str | None = None
        allowed = True
        for required_action in required_actions:
            matching_rules = tuple(
                rule
                for rule in snapshot.rules
                if required_action in rule.actions and _rule_matches(rule, principal, resource)
            )
            if any(rule.effect is RuleEffect.DENY for rule in matching_rules):
                allowed = False
                reason_code = "explicit_deny"
                break
            if not any(rule.effect is RuleEffect.ALLOW for rule in matching_rules):
                allowed = False
                reason_code = "default_deny"
                break
        decision = PermissionDecision(
            allowed=allowed,
            action=resolved_action,
            policy_version=snapshot.policy_version,
            reason_code=reason_code,
        )
        self._decision_cache.put(cache_key, decision, self._decision_cache_ttl_seconds)
        return decision

    def preauthorize_path(
        self, principal: Principal, action: Action | str, path: str
    ) -> PermissionDecision | None:
        """Decide without content metadata, or return None when metadata is required."""
        if not isinstance(principal, Principal):
            raise TypeError("principal must be a Principal")
        ResourceScope(path)
        try:
            resolved_action = Action(action)
        except (TypeError, ValueError) as exc:
            raise ValueError("action is unsupported") from exc

        required_actions = (
            (Action.SEARCH, Action.READ) if resolved_action is Action.SEARCH else (resolved_action,)
        )
        snapshot = self.policy_snapshot
        for required_action in required_actions:
            matching = tuple(
                rule
                for rule in snapshot.rules
                if required_action in rule.actions and _rule_matches_path(rule, principal, path)
            )
            path_rules = tuple(
                rule for rule in matching if rule.content_type is None and rule.project is None
            )
            if any(rule.effect is RuleEffect.DENY for rule in path_rules):
                return PermissionDecision(
                    False, resolved_action, snapshot.policy_version, "explicit_deny"
                )
            if not any(rule.effect is RuleEffect.ALLOW for rule in matching):
                return PermissionDecision(
                    False, resolved_action, snapshot.policy_version, "default_deny"
                )
            if any(rule.content_type is not None or rule.project is not None for rule in matching):
                return None
        return PermissionDecision(True, resolved_action, snapshot.policy_version)

    def replace_policy(self, rules: Iterable[ACLRule]) -> int:
        validated_rules = self._validated_rules(rules)
        with self._policy_lock:
            version = self._policy_snapshot.policy_version + 1
            self._policy_snapshot = PolicySnapshot(version, validated_rules)
        return version

    def replace_principal_mappings(self, user_roles: Mapping[str, Iterable[str]]) -> int:
        version = self._principal_resolver.replace_mappings(user_roles)
        self._identity_cache.clear()
        return version

    def clear_caches(self) -> None:
        self._identity_cache.clear()
        self._decision_cache.clear()
        if self._verifier is not None:
            self._verifier.clear_cache()
