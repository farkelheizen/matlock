from __future__ import annotations

import json
import logging
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from cryptography.fernet import Fernet
from fastmcp.server.auth.auth import AccessToken as FastMCPAccessToken
from fastmcp.server.auth.jwt_issuer import derive_jwt_key
from fastmcp.server.auth.oauth_proxy import ProxyDCRClient
from fastmcp.server.auth.providers.google import GoogleProvider
from key_value.aio.stores.disk import DiskStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from matlock_auth import AuthService, InvalidToken, VerifiedIdentity
from matlock_models import Principal
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyHttpUrl, AnyUrl

from .config import MCPLocalOAuthConfig, MCPServerConfig

GOOGLE_ISSUER = "https://accounts.google.com"
_LOCAL_REDIRECT = re.compile(r"http://(localhost|127\.0\.0\.1):\*(/[^?#]*)?\Z")
_LOGGER = logging.getLogger(__name__)
_REDIRECT_LOG_LIMIT = 20
_REDIRECT_LOG_LENGTH = 2048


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
    email = verified_google_email(token, config)
    if email is None or token is None:
        return None
    expiry = token.expires_at
    if isinstance(expiry, bool) or not isinstance(expiry, int):
        return None
    try:
        expires_at = datetime.fromtimestamp(expiry, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    try:
        return auth_service.resolve_verified_identity(
            VerifiedIdentity(GOOGLE_ISSUER, email, expires_at)
        )
    except InvalidToken:
        return None


def principal_from_local_access_token(
    token: FastMCPAccessToken | None,
    config: MCPLocalOAuthConfig,
    auth_service: AuthService,
) -> Principal | None:
    if token is None or not isinstance(token.claims, dict):
        return None
    username = token.claims.get("matlock_local_user")
    expiry = token.expires_at
    if (
        not isinstance(username, str)
        or not username
        or token.subject != username
        or token.resource != str(AnyHttpUrl(config.base_url.rstrip("/") + config.transport.path))
        or isinstance(expiry, bool)
        or not isinstance(expiry, int)
    ):
        return None
    try:
        identity = VerifiedIdentity(
            config.base_url.rstrip("/"), username, datetime.fromtimestamp(expiry, UTC)
        )
        return auth_service.resolve_verified_identity(identity)
    except (InvalidToken, OverflowError, OSError, ValueError):
        return None


class _StrictRedirectClient(ProxyDCRClient):
    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        selected = OAuthClientInformationFull.validate_redirect_uri(self, redirect_uri)
        patterns = tuple(self.allowed_redirect_uri_patterns or ())
        if not _redirect_allowed(str(selected), patterns):
            raise InvalidRedirectUriError("Redirect URI is not allowed")
        return selected


class MCPGoogleProvider(GoogleProvider):
    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        diagnostic_redirects = os.environ.get("MATLOCK_MCP_DIAGNOSTIC_REDIRECTS", "0")
        if diagnostic_redirects not in {"0", "1"}:
            raise ValueError("MATLOCK_MCP_DIAGNOSTIC_REDIRECTS must be 0 or 1")
        self._diagnostic_redirects = diagnostic_redirects == "1"
        _secure_state_directory(config.state_dir)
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

    async def load_access_token(self, token: str) -> FastMCPAccessToken | None:
        verified = await super().load_access_token(token)
        if not isinstance(verified, FastMCPAccessToken):
            return None
        return verified if verified_google_email(verified, self.config) is not None else None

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
