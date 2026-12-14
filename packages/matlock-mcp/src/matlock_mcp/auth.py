from __future__ import annotations

import hmac
import json
import logging
import os
import re
import stat
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import Fernet
from fastmcp.server.auth.auth import (
    AccessToken as FastMCPAccessToken,
)
from fastmcp.server.auth.auth import (
    AuthProvider,
)
from fastmcp.server.auth.jwt_issuer import derive_jwt_key
from fastmcp.server.auth.oauth_proxy import ProxyDCRClient
from fastmcp.server.auth.providers.google import GoogleProvider
from key_value.aio.stores.disk import DiskStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from matlock_auth import AuthService, InvalidToken, VerifiedIdentity
from matlock_models import Principal
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.middleware import Middleware
from starlette.types import ASGIApp, Receive, Scope, Send

from .access_log import AccessLog, HTTPAccessEvents
from .config import MCPServerConfig, bearer_token_digest

GOOGLE_ISSUER = "https://accounts.google.com"
BEARER_ISSUER = "urn:matlock:mcp:bearer"
_BEARER_CLIENT_ID = "matlock-static-bearer"
_BEARER_TOKEN_LABEL = "matlock-static-bearer"
_BEARER_IDENTITY_TTL_SECONDS = 60
_LOCAL_REDIRECT = re.compile(r"http://(localhost|127\.0\.0\.1):\*(/[^?#]*)?\Z")
_LOGGER = logging.getLogger(__name__)
_REDIRECT_LOG_LIMIT = 20
_REDIRECT_LOG_LENGTH = 2048
_MAX_AUTHORIZATION_HEADER_BYTES = 8192


def _access_middleware(config: MCPServerConfig, access_log: AccessLog | None) -> list[Middleware]:
    if access_log is None:
        return []
    return [
        Middleware(
            HTTPAccessEvents,
            access_log=access_log,
            mcp_path=config.transport.path,
        )
    ]


class AuthorizationHeaderGuard:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            authorization = [
                value
                for key, value in scope.get("headers", [])
                if key.lower() == b"authorization"
            ]
            if len(authorization) > 1:
                await self._reject(send, 400, b"invalid_request")
                return
            if authorization and len(authorization[0]) > _MAX_AUTHORIZATION_HEADER_BYTES:
                await self._reject(send, 431, b"header_too_large")
                return
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send: Send, status: int, body: bytes) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class MCPBearerVerifier(AuthProvider):
    def __init__(
        self,
        config: MCPServerConfig,
        *,
        token_scopes: tuple[str, ...] = (),
    ) -> None:
        super().__init__(base_url=config.base_url, required_scopes=[])
        self.config = config
        self._token_digest = config.bearer_token_digest
        self._token_scopes = token_scopes

    async def verify_token(self, token: str) -> FastMCPAccessToken | None:
        if self._token_digest is None or not isinstance(token, str):
            return None
        try:
            candidate = bearer_token_digest(token)
        except ValueError:
            return None
        if not hmac.compare_digest(candidate, self._token_digest):
            return None
        if not self.config.bearer_username:
            return None
        return FastMCPAccessToken(
            token=_BEARER_TOKEN_LABEL,
            client_id=_BEARER_CLIENT_ID,
            subject=self.config.bearer_username,
            scopes=list(self._token_scopes),
            expires_at=int(time.time()) + _BEARER_IDENTITY_TTL_SECONDS,
            claims={"matlock_auth_method": "bearer"},
        )


class MCPBearerProvider(AuthProvider):
    def __init__(self, config: MCPServerConfig, access_log: AccessLog | None = None) -> None:
        if config.google_enabled or not config.bearer_enabled:
            raise ValueError("MCPBearerProvider requires bearer-only authentication")
        super().__init__(
            base_url=config.base_url,
            required_scopes=[],
        )
        self.config = config
        self._verifier = MCPBearerVerifier(config)
        self._header_guard = Middleware(AuthorizationHeaderGuard)
        self._access_log = access_log

    async def verify_token(self, token: str) -> FastMCPAccessToken | None:
        return await self._verifier.verify_token(token)

    def get_middleware(self) -> list[Middleware]:
        return [
            *_access_middleware(self.config, self._access_log),
            self._header_guard,
            *super().get_middleware(),
        ]


def _redirect_allowed(uri: str, patterns: tuple[str, ...]) -> bool:
    try:
        parsed = urlsplit(uri)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            return False
        port = parsed.port
    except ValueError:
        return False
    for pattern in patterns:
        wildcard = _LOCAL_REDIRECT.fullmatch(pattern)
        if wildcard is not None:
            if (
                parsed.scheme == "http"
                and parsed.hostname == wildcard.group(1)
                and port is not None
                and not parsed.query
                and (wildcard.group(2) is None or parsed.path == wildcard.group(2))
            ):
                return True
        elif uri == pattern:
            return True
    return False


def _secure_state_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("OAuth state path must be a directory, not a symlink")
    if os.name != "nt":
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("OAuth state directory must be owner-only and owned by this process")


def verified_google_email(token: FastMCPAccessToken | None, config: MCPServerConfig) -> str | None:
    if token is None or token.client_id != config.google_client_id:
        return None
    if not isinstance(token.claims, dict):
        return None
    user_data = token.claims.get("google_user_data")
    if not isinstance(user_data, dict) or user_data.get("verified_email") is not True:
        return None
    email = user_data.get("email")
    if not isinstance(email, str):
        return None
    normalized = email.strip().casefold()
    if normalized not in config.allowed_emails:
        return None
    return normalized


def principal_from_access_token(
    token: FastMCPAccessToken | None,
    config: MCPServerConfig,
    auth_service: AuthService,
) -> Principal | None:
    resolved = authenticated_principal_from_access_token(token, config, auth_service)
    return None if resolved is None else resolved[0]


def authenticated_principal_from_access_token(
    token: FastMCPAccessToken | None,
    config: MCPServerConfig,
    auth_service: AuthService,
) -> tuple[Principal, str] | None:
    if token is None or not isinstance(token.claims, dict):
        return None
    if (
        config.bearer_enabled
        and token.client_id == _BEARER_CLIENT_ID
        and token.claims.get("matlock_auth_method") == "bearer"
        and token.subject == config.bearer_username
    ):
        user_name = config.bearer_username
        issuer = BEARER_ISSUER
        method = "bearer"
    else:
        user_name = verified_google_email(token, config)
        issuer = GOOGLE_ISSUER
        method = "google"
    if user_name is None:
        return None
    expiry = token.expires_at
    if isinstance(expiry, bool) or not isinstance(expiry, int):
        return None
    try:
        expires_at = datetime.fromtimestamp(expiry, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    try:
        principal = auth_service.resolve_verified_identity(
            VerifiedIdentity(issuer, user_name, expires_at)
        )
    except InvalidToken:
        return None
    return principal, method


class _StrictRedirectClient(ProxyDCRClient):
    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        selected = OAuthClientInformationFull.validate_redirect_uri(self, redirect_uri)
        patterns = tuple(self.allowed_redirect_uri_patterns or ())
        if not _redirect_allowed(str(selected), patterns):
            raise InvalidRedirectUriError("Redirect URI is not allowed")
        return selected


class MCPGoogleProvider(GoogleProvider):
    def __init__(self, config: MCPServerConfig, access_log: AccessLog | None = None) -> None:
        if not config.google_enabled or config.state_dir is None:
            raise ValueError("MCPGoogleProvider requires Google authentication")
        self.config = config
        self._bearer_verifier: MCPBearerVerifier | None = None
        self._header_guard = Middleware(AuthorizationHeaderGuard)
        self._access_log = access_log
        diagnostic_redirects = os.environ.get("MATLOCK_MCP_DIAGNOSTIC_REDIRECTS", "0")
        if diagnostic_redirects not in {"0", "1"}:
            raise ValueError("MATLOCK_MCP_DIAGNOSTIC_REDIRECTS must be 0 or 1")
        self._diagnostic_redirects = diagnostic_redirects == "1"
        _secure_state_directory(config.state_dir)
        assert config.google_client_id is not None
        assert config.google_client_secret is not None
        assert config.signing_key is not None
        jwt_key = derive_jwt_key(
            low_entropy_material=config.signing_key,
            salt="fastmcp-jwt-signing-key",
        )
        storage_key = derive_jwt_key(
            high_entropy_material=jwt_key.decode(),
            salt="fastmcp-storage-encryption-key",
        )
        storage = FernetEncryptionWrapper(
            key_value=DiskStore(directory=config.state_dir),
            fernet=Fernet(key=storage_key),
        )
        super().__init__(
            client_id=config.google_client_id,
            client_secret=config.google_client_secret,
            required_scopes=["openid", "https://www.googleapis.com/auth/userinfo.email"],
            base_url=config.base_url,
            jwt_signing_key=config.signing_key,
            allowed_client_redirect_uris=list(config.allowed_redirect_uris),
            client_storage=storage,
            require_authorization_consent=True,
        )
        if config.bearer_enabled:
            # FastMCP enforces the combined provider's scopes on every token.
            self._bearer_verifier = MCPBearerVerifier(
                config,
                token_scopes=tuple(self.required_scopes),
            )

    async def load_access_token(self, token: str) -> FastMCPAccessToken | None:
        if self._bearer_verifier is not None:
            bearer_token = await self._bearer_verifier.verify_token(token)
            if bearer_token is not None:
                return bearer_token
        verified = await super().load_access_token(token)
        if not isinstance(verified, FastMCPAccessToken):
            return None
        return verified if verified_google_email(verified, self.config) is not None else None

    def get_middleware(self) -> list[Middleware]:
        return [
            *_access_middleware(self.config, self._access_log),
            self._header_guard,
            *super().get_middleware(),
        ]

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        redirects = client_info.redirect_uris or []
        rejected = [
            str(uri)
            for uri in redirects
            if not _redirect_allowed(str(uri), self.config.allowed_redirect_uris)
        ]
        if not redirects or rejected:
            if self._diagnostic_redirects:
                details = []
                for uri in rejected[:_REDIRECT_LOG_LIMIT]:
                    parsed = urlsplit(uri)
                    redacted = urlunsplit(
                        (parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", "")
                    )
                    details.append(
                        {
                            "redirect": redacted[:_REDIRECT_LOG_LENGTH],
                            "truncated": len(redacted) > _REDIRECT_LOG_LENGTH,
                            "userinfo_omitted": "@" in parsed.netloc,
                            "query_omitted": "?" in uri.partition("#")[0],
                            "fragment_omitted": "#" in uri,
                        }
                    )
                _LOGGER.warning(
                    "%s",
                    json.dumps(
                        {
                            "event": "oauth_rejected_redirects",
                            "submitted_count": len(redirects),
                            "rejected_count": len(rejected),
                            "rejected_redirects": details,
                        },
                        ensure_ascii=True,
                    ),
                )
            raise RegistrationError("invalid_redirect_uri", "Redirect URI is not allowed")
        await super().register_client(client_info)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        client = await super().get_client(client_id)
        if client is None:
            return None
        data = client.model_dump()
        data["allowed_redirect_uri_patterns"] = list(self.config.allowed_redirect_uris)
        return _StrictRedirectClient.model_validate(data)
