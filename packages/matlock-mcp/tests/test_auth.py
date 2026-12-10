from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from time import time
from unittest.mock import patch

from fastmcp.server.auth.auth import AccessToken
from matlock_auth import AuthService, OIDCConfig, OIDCVerifier, PrincipalResolver
from matlock_mcp.auth import (
    BEARER_ISSUER,
    MCPBearerProvider,
    MCPGoogleProvider,
    _redirect_allowed,
    authenticated_principal_from_access_token,
    principal_from_access_token,
    verified_google_email,
)
from matlock_mcp.config import MCPServerConfig
from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser,
    authorization_context,
)
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl


def server_config(state_dir: Path) -> MCPServerConfig:
    return MCPServerConfig(
        base_url="https://mcp.example.test",
        google_client_id="client.apps.googleusercontent.com",
        google_client_secret="oauth-client-secret",
        signing_key="s" * 40,
        allowed_emails=frozenset({"Alice@example.test"}),
        allowed_redirect_uris=("http://localhost:*/callback",),
        state_dir=state_dir,
    )


def access_token(
    *,
    email: str = "alice@example.test",
    verified: bool = True,
    client_id: str = "client.apps.googleusercontent.com",
    expires_at: int | None = None,
    include_expiry: bool = True,
) -> AccessToken:
    return AccessToken(
        token="opaque-provider-token",
        client_id=client_id,
        scopes=["openid", "https://www.googleapis.com/auth/userinfo.email"],
        expires_at=(int(time()) + 60 if expires_at is None else expires_at)
        if include_expiry
        else None,
        claims={
            "google_user_data": {
                "email": email,
                "verified_email": verified,
            }
        },
    )


class MCPAuthTests(unittest.TestCase):
    def test_google_provider_uses_owner_only_encrypted_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / "oauth-state"
            provider = MCPGoogleProvider(server_config(state_dir))
            self.assertIsInstance(provider, MCPGoogleProvider)
            info = state_dir.lstat()
            self.assertTrue(stat.S_ISDIR(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
            if os.name != "nt":
                self.assertEqual(info.st_uid, os.getuid())

    def test_google_identity_requires_verified_allowlisted_email_and_client(self) -> None:
        config = server_config(Path("/tmp/oauth-state"))
        self.assertEqual(verified_google_email(access_token(), config), "alice@example.test")
        self.assertIsNone(verified_google_email(access_token(verified=False), config))
        self.assertIsNone(verified_google_email(access_token(client_id="another-client"), config))
        self.assertIsNone(verified_google_email(access_token(email="other@example.test"), config))

    def test_provider_identity_is_resolved_without_reverifying_proxy_token(self) -> None:
        config = server_config(Path("/tmp/oauth-state"))
        auth = AuthService(
            OIDCVerifier(
                OIDCConfig(
                    issuer="https://accounts.google.com",
                    audience=config.google_client_id,
                    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
                )
            ),
            PrincipalResolver({"alice@example.test": {"reader"}}),
        )
        principal = principal_from_access_token(access_token(), config, auth)
        self.assertIsNotNone(principal)
        assert principal is not None
        self.assertEqual(principal.user_name, "alice@example.test")
        self.assertEqual(principal.roles, frozenset({"reader"}))
        self.assertIsNone(
            principal_from_access_token(
                access_token(include_expiry=False),
                config,
                auth,
            )
        )

    def test_bearer_verification_uses_mapped_identity_without_google_provider(self) -> None:
        token_value = "test_token-0.123456789012345678901234567890"
        config = MCPServerConfig(
            base_url="http://127.0.0.1:8081",
            google_enabled=False,
            bearer_enabled=True,
            bearer_username="alice@example.test",
            bearer_token_digest=hashlib.sha256(token_value.encode("ascii")).digest(),
            allow_bearer_http=True,
        )
        provider = MCPBearerProvider(config)
        token = asyncio.run(provider.verify_token(token_value))
        self.assertIsNotNone(token)
        assert token is not None
        self.assertEqual(token.client_id, "matlock-static-bearer")
        self.assertEqual(token.subject, "alice@example.test")
        self.assertEqual(token.token, "matlock-static-bearer")
        bearer_owner = authorization_context(AuthenticatedUser(token))
        google_owner = authorization_context(
            AuthenticatedUser(
                AccessToken(
                    token="google-proxy-token",
                    client_id="client.apps.googleusercontent.com",
                    subject="alice@example.test",
                    scopes=["openid", "https://www.googleapis.com/auth/userinfo.email"],
                    expires_at=int(time()) + 60,
                    claims={"iss": "https://accounts.google.com"},
                )
            )
        )
        self.assertEqual(bearer_owner["subject"], google_owner["subject"])
        self.assertNotEqual(bearer_owner["client_id"], google_owner["client_id"])
        self.assertNotEqual(bearer_owner["issuer"], google_owner["issuer"])
        self.assertIsNone(asyncio.run(provider.verify_token("incorrect-token")))
        self.assertIsNone(asyncio.run(provider.verify_token("x" * 4097)))

        auth = AuthService(None, PrincipalResolver({"alice@example.test": {"reader"}}))
        principal = authenticated_principal_from_access_token(token, config, auth)
        self.assertIsNotNone(principal)
        assert principal is not None
        self.assertEqual(principal[0].issuer, BEARER_ISSUER)
        self.assertEqual(principal[0].roles, frozenset({"reader"}))
        self.assertEqual(principal[1], "bearer")
        self.assertEqual(provider.get_routes("/mcp"), [])

    def test_combined_provider_accepts_bearer_and_keeps_google_routes(self) -> None:
        token_value = "test_token-0.123456789012345678901234567890"
        with tempfile.TemporaryDirectory() as temporary:
            config = MCPServerConfig(
                base_url="https://mcp.example.test",
                google_client_id="client.apps.googleusercontent.com",
                google_client_secret="oauth-client-secret",
                signing_key="s" * 40,
                allowed_emails=frozenset({"alice@example.test"}),
                allowed_redirect_uris=("http://localhost:*/callback",),
                state_dir=Path(temporary) / "state",
                bearer_enabled=True,
                bearer_username="alice@example.test",
                bearer_token_digest=hashlib.sha256(token_value.encode("ascii")).digest(),
                allow_bearer_http=True,
            )
            provider = MCPGoogleProvider(config)
            token = asyncio.run(provider.verify_token(token_value))
            self.assertIsNotNone(token)
            assert token is not None
            self.assertEqual(token.client_id, "matlock-static-bearer")
            self.assertEqual(
                token.scopes,
                ["openid", "https://www.googleapis.com/auth/userinfo.email"],
            )
            paths = {route.path for route in provider.get_routes("/mcp")}
            self.assertIn("/.well-known/oauth-authorization-server", paths)

    def test_rotated_token_rejects_previous_credential(self) -> None:
        original_value = "original_token-0123456789abcdefg"
        rotated_value = "rotated_token-0123456789abcdefgh"
        config = MCPServerConfig(
            base_url="http://127.0.0.1:8081",
            google_enabled=False,
            bearer_enabled=True,
            bearer_username="alice@example.test",
            bearer_token_digest=hashlib.sha256(original_value.encode("ascii")).digest(),
            allow_bearer_http=True,
        )
        original_provider = MCPBearerProvider(config)
        self.assertIsNotNone(asyncio.run(original_provider.verify_token(original_value)))

        rotated_provider = MCPBearerProvider(
            replace(
                config,
                bearer_token_digest=hashlib.sha256(rotated_value.encode("ascii")).digest(),
            )
        )
        self.assertIsNone(asyncio.run(rotated_provider.verify_token(original_value)))
        self.assertIsNotNone(asyncio.run(rotated_provider.verify_token(rotated_value)))

    def test_redirect_allowlist_accepts_only_exact_or_local_wildcard_urls(self) -> None:
        patterns = (
            "https://client.example.test/callback",
            "http://localhost:*/callback",
        )
        self.assertTrue(_redirect_allowed("https://client.example.test/callback", patterns))
        self.assertTrue(_redirect_allowed("http://localhost:54321/callback", patterns))
        self.assertFalse(_redirect_allowed("https://evil.example.test/callback", patterns))
        self.assertFalse(_redirect_allowed("http://localhost:54321/other", patterns))
        self.assertFalse(_redirect_allowed("http://localhost:54321/callback?next=evil", patterns))

    def test_redirect_diagnostics_are_opt_in_and_redact_sensitive_url_components(self) -> None:
        client = OAuthClientInformationFull(
            client_id="fictional-client",
            redirect_uris=[
                AnyUrl("https://user:password@example.test/private?token=secret#fragment"),
                AnyUrl("https://example.test/empty?#"),
            ],
            token_endpoint_auth_method="none",
        )
        with tempfile.TemporaryDirectory() as temporary:
            config = server_config(Path(temporary) / "state")
            with patch.dict(os.environ, {"MATLOCK_MCP_DIAGNOSTIC_REDIRECTS": "0"}):
                provider = MCPGoogleProvider(config)
                with self.assertNoLogs("matlock_mcp.auth", level="WARNING"):
                    with self.assertRaises(RegistrationError):
                        asyncio.run(provider.register_client(client))
            with patch.dict(os.environ, {"MATLOCK_MCP_DIAGNOSTIC_REDIRECTS": "1"}):
                provider = MCPGoogleProvider(config)
                with self.assertLogs("matlock_mcp.auth", level="WARNING") as logs:
                    with self.assertRaises(RegistrationError):
                        asyncio.run(provider.register_client(client))
        event = json.loads(logs.records[0].getMessage())
        self.assertEqual(event["submitted_count"], 2)
        self.assertEqual(event["rejected_count"], 2)
        self.assertEqual(
            event["rejected_redirects"],
            [
                {
                    "redirect": "https://example.test/private",
                    "truncated": False,
                    "userinfo_omitted": True,
                    "query_omitted": True,
                    "fragment_omitted": True,
                },
                {
                    "redirect": "https://example.test/empty",
                    "truncated": False,
                    "userinfo_omitted": False,
                    "query_omitted": True,
                    "fragment_omitted": True,
                },
            ],
        )

    def test_redirect_diagnostics_reject_invalid_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with patch.dict(os.environ, {"MATLOCK_MCP_DIAGNOSTIC_REDIRECTS": "yes"}):
                with self.assertRaisesRegex(ValueError, "must be 0 or 1"):
                    MCPGoogleProvider(server_config(Path(temporary) / "state"))


if __name__ == "__main__":
    unittest.main()
