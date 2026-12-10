from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from types import MappingProxyType

from matlock_models import Principal


def canonical_user_name(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("user_name must be a non-empty string")
    return value.strip().lower()


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    issuer: str
    user_name: str
    expires_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.issuer, str) or not self.issuer:
            raise ValueError("issuer must be a non-empty string")
        object.__setattr__(self, "user_name", canonical_user_name(self.user_name))
        if (
            not isinstance(self.expires_at, datetime)
            or self.expires_at.tzinfo is None
            or self.expires_at.utcoffset() is None
        ):
            raise ValueError("expires_at must be a timezone-aware datetime")


class PrincipalResolver:
    def __init__(self, user_roles: Mapping[str, Iterable[str]] | None = None) -> None:
        self._lock = RLock()
        self._version = 1
        self._user_roles = self._validated_mappings(user_roles or {})

    @staticmethod
    def _validated_mappings(
        user_roles: Mapping[str, Iterable[str]],
    ) -> Mapping[str, frozenset[str]]:
        normalized: dict[str, frozenset[str]] = {}
        for user_name, roles in user_roles.items():
            canonical_name = canonical_user_name(user_name)
            if canonical_name in normalized:
                raise ValueError("duplicate canonical user mapping")
            if isinstance(roles, (str, bytes)):
                raise ValueError("roles must be a collection of role names")
            role_values = tuple(roles)
            if any(not isinstance(role, str) or not role.strip() for role in role_values):
                raise ValueError("roles must contain only non-empty strings")
            normalized_roles = frozenset(role.strip().lower() for role in role_values)
            normalized[canonical_name] = normalized_roles
        return MappingProxyType(normalized)

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def replace_mappings(self, user_roles: Mapping[str, Iterable[str]]) -> int:
        mappings = self._validated_mappings(user_roles)
        with self._lock:
            self._user_roles = mappings
            self._version += 1
            return self._version

    def resolve(self, identity: VerifiedIdentity) -> Principal:
        principal, _ = self.resolve_versioned(identity)
        return principal

    def resolve_versioned(self, identity: VerifiedIdentity) -> tuple[Principal, int]:
        if not isinstance(identity, VerifiedIdentity):
            raise TypeError("identity must be a VerifiedIdentity")
        with self._lock:
            version = self._version
            roles = self._user_roles.get(identity.user_name, frozenset())
        principal = Principal(
            user_name=identity.user_name,
            issuer=identity.issuer,
            roles=roles,
            expires_at=identity.expires_at,
        )
        return principal, version

    def resolve_mapped_versioned(
        self, identity: VerifiedIdentity
    ) -> tuple[Principal, int] | None:
        if not isinstance(identity, VerifiedIdentity):
            raise TypeError("identity must be a VerifiedIdentity")
        with self._lock:
            if identity.user_name not in self._user_roles:
                return None
            version = self._version
            roles = self._user_roles[identity.user_name]
        principal = Principal(
            user_name=identity.user_name,
            issuer=identity.issuer,
            roles=roles,
            expires_at=identity.expires_at,
        )
        return principal, version
