from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from time import time

from fastmcp.server.auth.auth import AccessToken
from matlock_auth import AuthService, OIDCConfig, OIDCVerifier, PrincipalResolver
from matlock_mcp.auth import (
    MCPGoogleProvider,
    _redirect_allowed,
    principal_from_access_token,
    verified_google_email,
)
from matlock_mcp.config import MCPServerConfig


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


if __name__ == "__main__":
    unittest.main()
