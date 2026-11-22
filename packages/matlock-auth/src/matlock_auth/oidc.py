from __future__ import annotations

import json
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt
from jwt.exceptions import InvalidKeyError, PyJWKError

from .config import OIDCConfig, _validate_url
from .errors import InvalidToken, OIDCUnavailable
from .identity import VerifiedIdentity


@dataclass(frozen=True, slots=True)
class _JWKSCacheEntry:
    keys: dict[str, Any]
    expires_at: float
    generation: int


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        request: Request,
        file_pointer: object,
        code: int,
        message: str,
        headers: object,
        new_url: str,
    ) -> None:
        return None


def _fetch_json(url: str, config: OIDCConfig) -> dict[str, object]:
    request = Request(url, headers={"Accept": "application/json"})
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=config.request_timeout_seconds) as response:
            payload = response.read(config.max_response_bytes + 1)
    except (HTTPError, URLError, OSError, TimeoutError) as exc:
        raise OIDCUnavailable("trusted OIDC metadata is unavailable") from exc
    if len(payload) > config.max_response_bytes:
        raise OIDCUnavailable("trusted OIDC metadata exceeds its configured size limit")
    try:
        decoded: object = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OIDCUnavailable("trusted OIDC metadata is not valid JSON") from exc
    if not isinstance(decoded, dict) or any(
        not isinstance(key, str) for key in decoded
    ):
        raise OIDCUnavailable("trusted OIDC metadata must be a JSON object")
    return {key: value for key, value in decoded.items() if isinstance(key, str)}


def _numeric_date(value: object, claim: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidToken(f"token {claim} claim is invalid")
    try:
        numeric_value = float(value)
    except (OverflowError, ValueError) as exc:
        raise InvalidToken(f"token {claim} claim is invalid") from exc
    if not math.isfinite(numeric_value):
        raise InvalidToken(f"token {claim} claim is invalid")
    return numeric_value


class OIDCVerifier:
    def __init__(
        self,
        config: OIDCConfig,
        *,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self._jwks_uri = config.jwks_uri
        self._discovery_lock = Lock()
        self._refresh_lock = Lock()
        self._jwks_cache: OrderedDict[str, _JWKSCacheEntry] = OrderedDict()

    def _resolve_jwks_uri(self) -> str:
        if self._jwks_uri is not None:
            return self._jwks_uri
        with self._discovery_lock:
            if self._jwks_uri is not None:
                return self._jwks_uri
            discovery_url = self.config.discovery_url or (
                self.config.issuer.rstrip("/") + "/.well-known/openid-configuration"
            )
            document = _fetch_json(discovery_url, self.config)
            if document.get("issuer") != self.config.issuer:
                raise OIDCUnavailable("discovery issuer does not match configured issuer")
            jwks_uri = document.get("jwks_uri")
            if not isinstance(jwks_uri, str):
                raise OIDCUnavailable("discovery document has no valid JWKS URI")
            try:
                self._jwks_uri = _validate_url(jwks_uri, "jwks_uri")
            except ValueError as exc:
                raise OIDCUnavailable("discovery document contains an unsafe JWKS URI") from exc
            return self._jwks_uri

    def _load_signing_keys(self, uri: str) -> dict[str, Any]:
        document = _fetch_json(uri, self.config)
        raw_keys = document.get("keys")
        if not isinstance(raw_keys, list):
            raise OIDCUnavailable("JWKS document has no key list")
        keys: dict[str, Any] = {}
        for raw_key in raw_keys:
            if not isinstance(raw_key, dict):
                raise OIDCUnavailable("JWKS contains a malformed key")
            if raw_key.get("use", "sig") != "sig" or raw_key.get("kty") != "RSA":
                continue
            if raw_key.get("alg") not in (None, "RS256"):
                continue
            key_ops = raw_key.get("key_ops")
            if key_ops is not None and (
                not isinstance(key_ops, list) or "verify" not in key_ops
            ):
                continue
            kid = raw_key.get("kid")
            if not isinstance(kid, str) or not kid:
                raise OIDCUnavailable("JWKS contains a signing key without a key ID")
            if kid in keys:
                raise OIDCUnavailable("JWKS contains duplicate key IDs")
            try:
                keys[kid] = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(raw_key))
            except (InvalidKeyError, PyJWKError, TypeError, ValueError) as exc:
                raise OIDCUnavailable("JWKS contains an invalid RSA signing key") from exc
        if not keys:
            raise OIDCUnavailable("JWKS contains no supported signing keys")
        return keys

    def _public_key_for(self, kid: str) -> Any:
        uri = self._resolve_jwks_uri()
        with self._refresh_lock:
            initial = self._jwks_cache.get(uri)
            if initial is not None and kid in initial.keys:
                self._jwks_cache.move_to_end(uri)
        now = self._monotonic_clock()
        if initial is not None and initial.expires_at > now and kid in initial.keys:
            return initial.keys[kid]
        observed_generation = (
            initial.generation
            if initial is not None and initial.expires_at > now
            else None
        )
        with self._refresh_lock:
            current = self._jwks_cache.get(uri)
            now = self._monotonic_clock()
            if current is not None and current.expires_at > now:
                if kid in current.keys:
                    self._jwks_cache.move_to_end(uri)
                    return current.keys[kid]
                if observed_generation is None or current.generation != observed_generation:
                    raise InvalidToken("token signing key is unknown")
            keys = self._load_signing_keys(uri)
            generation = current.generation + 1 if current is not None else 1
            entry = _JWKSCacheEntry(
                keys=keys,
                expires_at=self._monotonic_clock() + self.config.jwks_ttl_seconds,
                generation=generation,
            )
            self._jwks_cache[uri] = entry
            self._jwks_cache.move_to_end(uri)
            while len(self._jwks_cache) > 8:
                self._jwks_cache.popitem(last=False)
            key = keys.get(kid)
            if key is None:
                raise InvalidToken("token signing key is unknown")
            return key

    def verify_bearer(self, token: str) -> VerifiedIdentity:
        if not isinstance(token, str) or not token:
            raise InvalidToken("bearer token is required")
        try:
            token_size = len(token.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise InvalidToken("bearer token is not valid UTF-8 text") from exc
        if token_size > self.config.max_token_bytes:
            raise InvalidToken("bearer token exceeds its configured size limit")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as exc:
            raise InvalidToken("bearer token header is invalid") from exc
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
            raise InvalidToken("bearer token uses an unsupported signing header")
        key = self._public_key_for(kid)
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.config.audience,
                issuer=self.config.issuer,
                options={
                    "require": ["aud", "exp", "iss", "sub"],
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except jwt.InvalidTokenError as exc:
            raise InvalidToken("bearer token claims or signature are invalid") from exc

        subject = claims.get("sub")
        email = claims.get("email")
        if not isinstance(subject, str) or not subject.strip():
            raise InvalidToken("token subject claim is invalid")
        if not isinstance(email, str) or not email.strip():
            raise InvalidToken("token email claim is invalid")
        if claims.get("email_verified") is not True:
            raise InvalidToken("token email is not verified")

        now = self._wall_clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise RuntimeError("OIDC verifier clock must return an aware datetime")
        now_seconds = now.timestamp()
        expires_at_seconds = _numeric_date(claims.get("exp"), "exp")
        if expires_at_seconds <= now_seconds:
            raise InvalidToken("bearer token has expired")
        issued_at = claims.get("iat")
        if issued_at is not None and _numeric_date(issued_at, "iat") > now_seconds:
            raise InvalidToken("bearer token was issued in the future")
        not_before = claims.get("nbf")
        if not_before is not None and _numeric_date(not_before, "nbf") > now_seconds:
            raise InvalidToken("bearer token is not yet valid")
        try:
            expires_at = datetime.fromtimestamp(expires_at_seconds, UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise InvalidToken("token exp claim is outside the supported range") from exc
        return VerifiedIdentity(
            issuer=self.config.issuer,
            user_name=email.strip().lower(),
            expires_at=expires_at,
        )

    def clear_cache(self) -> None:
        with self._refresh_lock:
            self._jwks_cache.clear()
        if self.config.jwks_uri is None:
            with self._discovery_lock:
                self._jwks_uri = None
