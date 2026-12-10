from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from matlock_auth import (
    ACLRule,
    AuthService,
    InvalidToken,
    OIDCConfig,
    OIDCVerifier,
    PrincipalResolver,
    RuleEffect,
    VerifiedIdentity,
)
from matlock_models import Action, Principal, ResourceScope


class PolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        config = OIDCConfig(
            issuer="https://accounts.google.com",
            audience="matlock-test-client",
            jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
        )
        self.auth = AuthService(
            OIDCVerifier(config),
            PrincipalResolver({"alice@example.com": {"reader"}}),
        )
        self.principal = Principal(
            user_name="alice@example.com",
            issuer="https://accounts.google.com",
            roles=frozenset({"reader"}),
        )
        self.resource = ResourceScope("docs/guide.md", "note", "alpha")

    def test_default_deny_and_explicit_deny_precedence(self) -> None:
        self.assertFalse(self.auth.authorize(self.principal, Action.READ, self.resource).allowed)
        self.auth.replace_policy(
            (
                ACLRule(
                    "role:reader",
                    frozenset({Action.READ}),
                    RuleEffect.ALLOW,
                    path_prefix="docs",
                ),
                ACLRule(
                    "user:alice@example.com",
                    frozenset({Action.READ}),
                    RuleEffect.DENY,
                    path_prefix="docs/private",
                ),
            )
        )
        self.assertTrue(self.auth.authorize(self.principal, Action.READ, self.resource).allowed)
        private_resource = ResourceScope("docs/private/secret.md", "note", "alpha")
        denied = self.auth.authorize(self.principal, Action.READ, private_resource)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason_code, "explicit_deny")

    def test_resolve_verified_provider_identity_uses_current_trusted_roles(self) -> None:
        identity = VerifiedIdentity(
            "https://accounts.google.com",
            "ALICE@example.com",
            datetime.now(UTC) + timedelta(minutes=1),
        )
        principal = self.auth.resolve_verified_identity(identity)
        self.assertEqual(principal.user_name, "alice@example.com")
        self.assertEqual(principal.roles, frozenset({"reader"}))

        self.auth.replace_principal_mappings({"alice@example.com": {"writer"}})
        self.assertEqual(
            self.auth.resolve_verified_identity(identity).roles,
            frozenset({"writer"}),
        )

        expired = VerifiedIdentity(
            identity.issuer,
            identity.user_name,
            datetime.now(UTC) - timedelta(seconds=1),
        )
        with self.assertRaisesRegex(InvalidToken, "expired"):
            self.auth.resolve_verified_identity(expired)

    def test_verified_identity_requires_a_current_user_mapping(self) -> None:
        identity = VerifiedIdentity(
            "https://accounts.google.com",
            "alice@example.com",
            datetime.now(UTC) + timedelta(minutes=1),
        )
        self.auth.replace_principal_mappings({"alice@example.com": {"reader"}})
        self.assertEqual(self.auth.resolve_verified_identity(identity).roles, frozenset({"reader"}))

        self.auth.replace_principal_mappings({})
        with self.assertRaisesRegex(InvalidToken, "no configured user mapping"):
            self.auth.resolve_verified_identity(identity)

    def test_auth_service_without_oidc_still_resolves_verified_static_identity(self) -> None:
        auth = AuthService(None, PrincipalResolver({"alice@example.com": {"reader"}}))
        identity = VerifiedIdentity(
            "urn:matlock:mcp:bearer",
            "alice@example.com",
            datetime.now(UTC) + timedelta(minutes=1),
        )
        self.assertEqual(auth.resolve_verified_identity(identity).roles, frozenset({"reader"}))
        with self.assertRaisesRegex(InvalidToken, "not configured"):
            auth.authenticate_bearer("token")

    def test_scope_predicates_use_path_boundaries_and_resource_metadata(self) -> None:
        self.auth.replace_policy(
            (
                ACLRule(
                    "role:reader",
                    frozenset({Action.READ}),
                    RuleEffect.ALLOW,
                    path_prefix="docs",
                    content_type="note",
                    project="alpha",
                ),
            )
        )
        self.assertTrue(self.auth.authorize(self.principal, Action.READ, self.resource).allowed)
        for resource in (
            ResourceScope("docs-extra/file.md", "note", "alpha"),
            ResourceScope("docs/file.md", "pdf", "alpha"),
            ResourceScope("docs/file.md", "note", "beta"),
        ):
            with self.subTest(resource=resource):
                self.assertFalse(self.auth.authorize(self.principal, Action.READ, resource).allowed)

    def test_search_requires_both_search_and_read(self) -> None:
        self.auth.replace_policy((ACLRule("*", frozenset({Action.SEARCH}), RuleEffect.ALLOW),))
        decision = self.auth.authorize(self.principal, Action.SEARCH, self.resource)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "default_deny")
        self.auth.replace_policy(
            (
                ACLRule(
                    "*",
                    frozenset({Action.SEARCH, Action.READ}),
                    RuleEffect.ALLOW,
                ),
            )
        )
        self.assertTrue(self.auth.authorize(self.principal, Action.SEARCH, self.resource).allowed)

    def test_path_preauthorization_defers_metadata_scopes(self) -> None:
        default_denied = self.auth.preauthorize_path(
            self.principal, Action.READ, self.resource.path
        )
        self.assertIsNotNone(default_denied)
        assert default_denied is not None
        self.assertEqual(default_denied.reason_code, "default_deny")
        self.auth.replace_policy(
            (
                ACLRule(
                    "role:reader",
                    frozenset({Action.READ}),
                    RuleEffect.ALLOW,
                    path_prefix="docs",
                ),
                ACLRule(
                    "role:reader",
                    frozenset({Action.READ}),
                    RuleEffect.DENY,
                    path_prefix="docs/private",
                ),
            )
        )
        path_allowed = self.auth.preauthorize_path(self.principal, Action.READ, self.resource.path)
        self.assertIsNotNone(path_allowed)
        assert path_allowed is not None
        self.assertTrue(path_allowed.allowed)
        denied = self.auth.preauthorize_path(self.principal, Action.READ, "docs/private/secret.md")
        self.assertIsNotNone(denied)
        assert denied is not None
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason_code, "explicit_deny")

        self.auth.replace_policy(
            (
                ACLRule(
                    "role:reader",
                    frozenset({Action.READ}),
                    RuleEffect.ALLOW,
                    path_prefix="docs",
                    content_type="note",
                ),
            )
        )
        self.assertIsNone(
            self.auth.preauthorize_path(self.principal, Action.READ, self.resource.path)
        )

    def test_policy_replacement_cannot_reuse_old_cached_decision(self) -> None:
        allow = ACLRule("*", frozenset({Action.READ}), RuleEffect.ALLOW)
        self.auth.replace_policy((allow,))
        first = self.auth.authorize(self.principal, Action.READ, self.resource)
        next_version = self.auth.replace_policy(())
        second = self.auth.authorize(self.principal, Action.READ, self.resource)
        self.assertTrue(first.allowed)
        self.assertFalse(second.allowed)
        self.assertEqual(second.policy_version, next_version)

    def test_rules_reject_invalid_subjects_actions_and_scopes(self) -> None:
        with self.assertRaises(ValueError):
            ACLRule("team:reader", frozenset({Action.READ}), RuleEffect.ALLOW)
        with self.assertRaises(ValueError):
            ACLRule("role:reader", frozenset(), RuleEffect.ALLOW)
        with self.assertRaises(ValueError):
            ACLRule("role:reader", frozenset({Action.READ}), RuleEffect.ALLOW, "../private")


if __name__ == "__main__":
    unittest.main()
