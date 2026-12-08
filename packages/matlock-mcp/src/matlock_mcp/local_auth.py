"""Local OAuth provider.

Deployment contract: mount only on a dedicated loopback listener, with one worker.
Before *all* routes, including MCP, reject duplicate or unexpected Host headers and
reject any Origin other than the exact configured origin. Limit request bodies and
disable access logging of query strings and credentials. Never mount this provider
on the public listener. OAuth state is process-local; a restart revokes all grants.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import stat
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastmcp.server.auth.auth import AccessToken, OAuthProvider
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import _redirect_allowed
from .config import _validate_registration_only_redirect_uris

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

_LOGGER = logging.getLogger(__name__)
_USER = re.compile(r"[a-z0-9][a-z0-9._@-]{0,127}\Z")
_PKCE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}\Z")
_SALT_SIZE = 16
_HASH_SIZE = 32
_N = 1 << 14
_R = 8
_P = 5
_SCHEME = "scrypt-16384-8-5"
_DUMMY_SALT = b"\x00" * _SALT_SIZE
_DUMMY_HASH = hashlib.scrypt(
    b"not-a-real-password", salt=_DUMMY_SALT, n=_N, r=_R, p=_P, dklen=_HASH_SIZE
)
_LIMIT = 1024
_USED_REFRESH_LIMIT = 100_000


def _local_host_and_origin_forms(base_url: str) -> tuple[frozenset[str], frozenset[str]]:
    origin = base_url.rstrip("/")
    parsed = urlsplit(origin)
    hosts = {parsed.netloc}
    origins = {origin}
    if parsed.port == 80:
        host = parsed.netloc.rsplit(":", 1)[0]
        hosts.update((host, f"{host}:80"))
        origins.update((f"http://{host}", f"http://{host}:80"))
    return frozenset(hosts), frozenset(origins)


def _canonical_username(username: str) -> str:
    if not isinstance(username, str):
        raise ValueError("Invalid username")
    username = username.strip().lower()
    if not _USER.fullmatch(username):
        raise ValueError("Invalid username")
    return username


def _private_directory(path: Path, *, create: bool = False) -> None:
    if (
        os.name != "posix"
        or fcntl is None
        or not hasattr(os, "getuid")
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(fcntl, "flock")
    ):
        raise ValueError("Private credential storage is not supported on this platform")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Private directory must not be a symlink")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("Private directory must be owner-only")


def _private_file(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ValueError("Credential file must be a private regular file")


def _read_accounts(path: Path) -> dict[str, dict[str, str]]:
    _private_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        _private_file(fd)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("Credential file is too large")
        value = json.loads(data)
        if not isinstance(value, dict) or len(value) > _LIMIT:
            raise ValueError("Invalid credential file")
        for username, record in value.items():
            if _canonical_username(username) != username or not isinstance(record, dict):
                raise ValueError("Invalid credential file")
            if set(record) not in ({"salt", "hash"}, {"salt", "hash", "scheme"}):
                raise ValueError("Invalid credential file")
            if "scheme" in record and record["scheme"] != _SCHEME:
                raise ValueError("Invalid credential file")
            if (
                len(bytes.fromhex(record["salt"])) != _SALT_SIZE
                or len(bytes.fromhex(record["hash"])) != _HASH_SIZE
            ):
                raise ValueError("Invalid credential file")
        return value
    finally:
        os.close(fd)


def _update_accounts(
    credential_file: Path,
    change: Callable[[dict[str, dict[str, str]]], None],
    *,
    create: bool,
) -> None:
    credential_file = Path(credential_file)
    _private_directory(credential_file.parent)
    lock_path = credential_file.with_name(credential_file.name + ".lock")
    lock = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    temp = credential_file.with_name(credential_file.name + "." + secrets.token_hex(16))
    created = False
    try:
        _private_file(lock)
        assert fcntl is not None
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            accounts = _read_accounts(credential_file)
        except FileNotFoundError:
            if not create:
                raise
            accounts = {}
        change(accounts)
        data = json.dumps(accounts, sort_keys=True, separators=(",", ":")).encode()
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created = True
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(data)
                stream.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, credential_file)
    finally:
        try:
            if created:
                temp.unlink(missing_ok=True)
        finally:
            os.close(lock)


def provision_local_account(credential_file: Path, username: str, password: str) -> str:
    """Create or replace an account using a privately obtained password."""
    username = _canonical_username(username)
    if not isinstance(password, str) or not 12 <= len(password.encode("utf-8")) <= 1024:
        raise ValueError("Password must contain 12 to 1024 UTF-8 bytes")
    salt = secrets.token_bytes(_SALT_SIZE)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=_HASH_SIZE)

    def change(accounts: dict[str, dict[str, str]]) -> None:
        if username not in accounts and len(accounts) >= _LIMIT:
            raise ValueError("Too many accounts")
        accounts[username] = {"salt": salt.hex(), "hash": digest.hex(), "scheme": _SCHEME}

    _update_accounts(credential_file, change, create=True)
    return username


def remove_local_account(credential_file: Path, username: str) -> str:
    """Remove an account, invalidating its existing grants."""
    username = _canonical_username(username)

    def change(accounts: dict[str, dict[str, str]]) -> None:
        if username not in accounts:
            raise ValueError("Local account does not exist")
        del accounts[username]

    _update_accounts(credential_file, change, create=False)
    return username


def _password_matches(path: Path, username: str, password: str) -> tuple[str | None, str | None]:
    try:
        raw = password.encode("utf-8")
    except UnicodeError:
        return None, None
    if len(raw) > 1024:
        return None, None
    try:
        username = _canonical_username(username)
    except ValueError:
        username = ""
    try:
        accounts = _read_accounts(path)
        record = accounts.get(username)
        salt = bytes.fromhex(record["salt"]) if record else _DUMMY_SALT
        expected = bytes.fromhex(record["hash"]) if record else _DUMMY_HASH
        p = 1 if record and "scheme" not in record else _P
        actual = hashlib.scrypt(raw, salt=salt, n=_N, r=_R, p=p, dklen=_HASH_SIZE)
        if hmac.compare_digest(actual, expected) and record:
            if "scheme" not in record:
                new_salt = secrets.token_bytes(_SALT_SIZE)
                new_hash = hashlib.scrypt(
                    raw, salt=new_salt, n=_N, r=_R, p=_P, dklen=_HASH_SIZE
                ).hex()

                def upgrade(current: dict[str, dict[str, str]]) -> None:
                    if current.get(username) != record:
                        raise ValueError("Credential changed during authentication")
                    current[username] = {
                        "salt": new_salt.hex(),
                        "hash": new_hash,
                        "scheme": _SCHEME,
                    }

                _update_accounts(path, upgrade, create=False)
                return username, new_hash
            return username, record["hash"]
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        _LOGGER.warning("Local credential store unavailable or invalid; authentication denied")
    return None, None


class _ProtocolGuard:
    def __init__(self, app: ASGIApp, provider: MCPLocalProvider) -> None:
        self.app = app
        self.provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        if scope["method"] == "GET":
            params = request.query_params
            body = b""
        else:
            if (
                request.headers.get("content-type", "").split(";")[0]
                != "application/x-www-form-urlencoded"
            ):
                await Response(status_code=400)(scope, receive, send)
                return
            body = b""
            async for chunk in request.stream():
                body += chunk
                if len(body) > 16384:
                    await Response(status_code=413)(scope, receive, send)
                    return
            from starlette.datastructures import QueryParams

            params = QueryParams(body.decode("latin-1"))
        resource = params.get("resource")
        verifier = params.get("code_verifier")
        # Reject registration-only redirects before the SDK can redirect an error to them.
        if (
            any(len(params.getlist(key)) != 1 for key in params.keys())
            or (resource is not None and not self.provider._resource_matches(resource))
            or (verifier is not None and not _VERIFIER.fullmatch(verifier))
            or (
                scope["path"] == "/authorize"
                and self.provider.registration_only_redirect_uris
                and (
                    len(params.getlist("redirect_uri")) != 1
                    or not _redirect_allowed(
                        params["redirect_uri"], self.provider.allowed_redirect_uris
                    )
                )
            )
        ):
            await Response(status_code=400)(scope, receive, send)
            return
        if scope["path"] == "/revoke" and "client_secret" not in params:
            # MCP SDK's revocation request model currently requires this optional field.
            body += b"&client_secret="
        pending = True

        async def replay() -> Message:
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class MCPLocalProvider(OAuthProvider):
    """Single-process local authorization server with opaque, revocable grants."""

    def __init__(
        self,
        base_url: str,
        credential_file: Path,
        state_dir: Path,
        allowed_redirect_uris: tuple[str, ...],
        *,
        registration_only_redirect_uris: tuple[str, ...] = (),
    ) -> None:
        parsed = urlsplit(base_url)
        try:
            loopback = parsed.hostname == "localhost" or ipaddress.ip_address(
                parsed.hostname or ""
            ).is_loopback
        except ValueError:
            loopback = False
        if (
            parsed.scheme != "http"
            or not loopback
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.port is None
        ):
            raise ValueError("Local OAuth base URL must be an explicit loopback HTTP origin")
        if not allowed_redirect_uris:
            raise ValueError("At least one redirect URI pattern is required")
        for uri in allowed_redirect_uris:
            probe = uri.replace(":*", ":12345", 1) if "*" in uri else uri
            if ("*" in uri and probe == uri) or not _redirect_allowed(probe, (uri,)):
                raise ValueError("Invalid redirect URI pattern")
        _validate_registration_only_redirect_uris(registration_only_redirect_uris)
        _private_directory(Path(state_dir), create=True)
        _read_accounts(Path(credential_file))
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
        )
        self.credential_file = Path(credential_file)
        self.allowed_redirect_uris = allowed_redirect_uris
        self.registration_only_redirect_uris = registration_only_redirect_uris
        self._origin = base_url.rstrip("/")
        self._hosts, self._origins = _local_host_and_origin_forms(base_url)
        self._clients: dict[str, OAuthClientInformationFull] = {}
        self._pending: dict[str, dict] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._code_hashes: dict[str, str] = {}
        self._access: dict[str, tuple[AccessToken, str, str]] = {}
        self._refresh: dict[str, tuple[RefreshToken, str, str]] = {}
        self._used_refresh: dict[str, tuple[str, str, float]] = {}
        self._attempts: deque[float] = deque()

    def _cleanup(self) -> None:
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v["expires"] > now}
        self._codes = {k: v for k, v in self._codes.items() if v.expires_at > now}
        self._code_hashes = {k: v for k, v in self._code_hashes.items() if k in self._codes}
        self._access = {
            k: v for k, v in self._access.items() if v[0].expires_at and v[0].expires_at > now
        }
        self._refresh = {
            k: v for k, v in self._refresh.items() if v[0].expires_at and v[0].expires_at > now
        }
        self._used_refresh = {k: v for k, v in self._used_refresh.items() if v[2] > now}

    def _resource_matches(self, resource: str) -> bool:
        if self._resource_url is None:
            return False
        expected = str(self._resource_url)
        if resource == expected:
            return True
        parsed = urlsplit(self._origin)
        if parsed.port != 80:
            return False
        expected_url = urlsplit(expected)
        return any(
            resource == urlunsplit((expected_url.scheme, host, expected_url.path, "", ""))
            for host in self._hosts
        )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise RegistrationError("invalid_client_metadata", "Client ID is required")
        if not client_info.redirect_uris or any(
            not _redirect_allowed(
                str(uri), self.allowed_redirect_uris + self.registration_only_redirect_uris
            )
            for uri in client_info.redirect_uris
        ):
            raise RegistrationError("invalid_redirect_uri", "Redirect URI is not allowed")
        if client_info.token_endpoint_auth_method != "none":
            raise RegistrationError("invalid_client_metadata", "Only public clients are supported")
        if len(self._clients) >= _LIMIT:
            raise RegistrationError("invalid_client_metadata", "Client limit reached")
        self._clients[client_info.client_id] = client_info

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        self._cleanup()
        if (
            self._resource_url is None
            or not client.client_id
            or (params.resource is not None and not self._resource_matches(params.resource))
            or not _redirect_allowed(str(params.redirect_uri), self.allowed_redirect_uris)
            or not _PKCE.fullmatch(params.code_challenge)
            or len(self._pending) >= _LIMIT
        ):
            raise AuthorizeError("invalid_request", "Invalid authorization request")
        transaction = secrets.token_urlsafe(32)
        self._pending[transaction] = {
            "params": params,
            "client_id": client.client_id,
            "expires": time.time() + 300,
            "csrf": None,
        }
        return f"{self._origin}/local-login?transaction={transaction}"

    def _browser_request_allowed(self, request: Request) -> bool:
        hosts = request.headers.getlist("host")
        origins = request.headers.getlist("origin")
        return len(hosts) == 1 and hosts[0] in self._hosts and (
            not origins
            if request.method == "GET"
            else len(origins) == 1 and origins[0] in self._origins
        )

    async def _login(self, request: Request) -> Response:
        policy = "default-src 'none'; form-action 'self'; "
        policy += "base-uri 'none'; frame-ancestors 'none'"
        headers = {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": policy,
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
        if not self._browser_request_allowed(request):
            return Response(status_code=403, headers=headers)
        self._cleanup()
        if request.method == "GET":
            values = request.query_params.getlist("transaction")
            if len(values) != 1 or values[0] not in self._pending:
                return Response(status_code=400, headers=headers)
            transaction = values[0]
            csrf = secrets.token_urlsafe(32)
            self._pending[transaction]["csrf"] = csrf
            escaped_transaction = html.escape(transaction, quote=True)
            page = (
                "<!doctype html><title>Local sign in</title><h1>Local sign in</h1>"
                '<form method="post" action="/local-login">'
                f'<input type="hidden" name="transaction" value="{escaped_transaction}">'
                f'<input type="hidden" name="csrf" value="{html.escape(csrf, quote=True)}">'
                '<label>Username <input name="username" autocomplete="username" required></label>'
                '<label>Password <input type="password" name="password" '
                'autocomplete="current-password" required></label>'
                '<button type="submit">Sign in</button></form>'
            )
            login_page = HTMLResponse(page, headers=headers)
            login_page.set_cookie(
                "matlock_local_csrf",
                csrf,
                httponly=True,
                samesite="strict",
                path="/local-login",
                max_age=300,
            )
            return login_page
        if (
            request.headers.get("content-type", "").split(";")[0]
            != "application/x-www-form-urlencoded"
        ):
            return Response(status_code=400, headers=headers)
        form = await request.form()
        if set(form.keys()) != {"transaction", "csrf", "username", "password"} or any(
            len(form.getlist(key)) != 1 or not isinstance(form.get(key), str) for key in form.keys()
        ):
            return Response(status_code=400, headers=headers)
        transaction = str(form["transaction"])
        pending = self._pending.get(transaction)
        csrf = str(form["csrf"])
        cookie = request.cookies.get("matlock_local_csrf", "")
        if (
            not pending
            or not pending["csrf"]
            or not csrf.isascii()
            or not cookie.isascii()
            or not hmac.compare_digest(csrf, pending["csrf"])
            or not hmac.compare_digest(csrf, cookie)
        ):
            return Response(status_code=403, headers=headers)
        now = time.monotonic()
        while self._attempts and self._attempts[0] <= now - 60:
            self._attempts.popleft()
        if len(self._attempts) >= 10:
            return Response("Try again later", status_code=429, headers=headers)
        self._attempts.append(now)
        pending["csrf"] = None
        username, credential_hash = await asyncio.to_thread(
            _password_matches, self.credential_file, str(form["username"]), str(form["password"])
        )
        if not username or not credential_hash:
            self._pending.pop(transaction, None)
            return Response("Sign-in failed", status_code=401, headers=headers)
        pending = self._pending.pop(transaction, None)
        if not pending or pending["expires"] <= time.time() or len(self._codes) >= _LIMIT:
            return Response(status_code=400, headers=headers)
        params = pending["params"]
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + 120,
            client_id=pending["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=str(self._resource_url),
            subject=username,
        )
        # A password change invalidates pending and issued grants.
        self._code_hashes[code] = credential_hash
        response = RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
            status_code=303,
            headers=headers,
        )
        response.delete_cookie("matlock_local_csrf", path="/local-login")
        return response

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        guarded = []
        for route in routes:
            if route.path in {"/authorize", "/token", "/revoke"}:
                route = Route(
                    route.path, _ProtocolGuard(route.endpoint, self), methods=route.methods
                )
            guarded.append(route)
        routes = guarded
        routes.append(Route("/local-login", self._login, methods=["GET", "POST"]))
        return routes

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._cleanup()
        code = self._codes.get(authorization_code)
        return code if code and code.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        code = self._codes.pop(authorization_code.code, None)
        credential_hash = self._code_hashes.pop(authorization_code.code, None)
        if (
            not code
            or not credential_hash
            or not client.client_id
            or code.client_id != client.client_id
            or code.expires_at <= time.time()
            or not self._current_account(code.subject, credential_hash)
        ):
            raise TokenError("invalid_grant", "Authorization code is invalid")
        return self._issue(client.client_id, code.subject or "", code.scopes, credential_hash)

    def _current_account(self, username: str | None, credential_hash: str) -> bool:
        try:
            record = _read_accounts(self.credential_file).get(username or "")
            return bool(record and hmac.compare_digest(record["hash"], credential_hash))
        except (OSError, ValueError, TypeError, KeyError):
            _LOGGER.warning("Local credential store unavailable or invalid; authentication denied")
            return False

    def _issue(
        self,
        client_id: str,
        username: str,
        scopes: list[str],
        credential_hash: str,
        *,
        family: str | None = None,
    ) -> OAuthToken:
        self._cleanup()
        if (
            len(self._access) >= _LIMIT
            or len(self._refresh) >= _LIMIT
            or self._resource_url is None
        ):
            raise TokenError("invalid_grant", "Token capacity reached")
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        family = family or secrets.token_urlsafe(32)
        resource = str(self._resource_url)
        self._access[access] = (
            AccessToken(
                token=access,
                client_id=client_id,
                scopes=scopes,
                expires_at=int(time.time()) + 900,
                resource=resource,
                subject=username,
                claims={"matlock_local_user": username},
            ),
            credential_hash,
            family,
        )
        self._refresh[refresh] = (
            RefreshToken(
                token=refresh,
                client_id=client_id,
                scopes=scopes,
                expires_at=int(time.time()) + 86400,
                resource=resource,
                subject=username,
            ),
            credential_hash,
            family,
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=900,
            refresh_token=refresh,
            scope=" ".join(scopes) or None,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        self._cleanup()
        item = self._access.get(token)
        if (
            not item
            or item[0].resource != str(self._resource_url)
            or not self._current_account(item[0].subject, item[1])
        ):
            return None
        return item[0]

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        self._cleanup()
        used = self._used_refresh.get(refresh_token)
        if used is not None and used[0] == client.client_id:
            self._revoke_family(used[1])
            return None
        item = self._refresh.get(refresh_token)
        if (
            not item
            or item[0].client_id != client.client_id
            or item[0].resource != str(self._resource_url)
            or not self._current_account(item[0].subject, item[1])
        ):
            return None
        return item[0]

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        item = self._refresh.get(refresh_token.token)
        if item is None:
            used = self._used_refresh.get(refresh_token.token)
            if used is not None and used[0] == client.client_id:
                self._revoke_family(used[1])
            raise TokenError("invalid_grant", "Refresh token is invalid")
        if (
            item[0].client_id != client.client_id
            or not item[0].expires_at
            or item[0].expires_at <= time.time()
            or not self._current_account(item[0].subject, item[1])
            or not set(scopes).issubset(item[0].scopes)
        ):
            raise TokenError("invalid_grant", "Refresh token is invalid")
        if len(self._used_refresh) >= _USED_REFRESH_LIMIT:
            raise TokenError("invalid_grant", "Refresh token capacity reached")
        self._refresh.pop(refresh_token.token)
        self._used_refresh[refresh_token.token] = (
            item[0].client_id,
            item[2],
            item[0].expires_at,
        )
        self._revoke_family(item[2])
        return self._issue(
            client.client_id, item[0].subject or "", scopes, item[1], family=item[2]
        )

    def _revoke_family(self, family: str) -> None:
        self._access = {k: v for k, v in self._access.items() if v[2] != family}
        self._refresh = {k: v for k, v in self._refresh.items() if v[2] != family}

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        item = self._access.get(token.token) or self._refresh.get(token.token)
        if item:
            self._revoke_family(item[2])
