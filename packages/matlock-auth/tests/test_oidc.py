from __future__ import annotations

import base64
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Lock, Thread
from typing import cast

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from matlock_auth import (
    AuthService,
    InvalidToken,
    OIDCConfig,
    OIDCUnavailable,
    OIDCVerifier,
    PrincipalResolver,
)


def _b64url_uint(value: int) -> str:
    encoded = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(encoded).rstrip(b"=").decode("ascii")


def _jwk(private_key: rsa.RSAPrivateKey, kid: str) -> dict[str, str]:
    numbers = private_key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": kid,
        "n": _b64url_uint(numbers.n),
        "e": _b64url_uint(numbers.e),
    }


class _Clock:
    def __init__(self) -> None:
        self.current = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current += timedelta(seconds=seconds)


class _TestHTTPServer(ThreadingHTTPServer):
    owner: _LocalOIDCServer


class _OIDCHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = cast(_TestHTTPServer, self.server)
        owner = server.owner
        if self.path == "/.well-known/openid-configuration":
            with owner.lock:
                owner.discovery_requests += 1
                issuer = owner.discovery_issuer or owner.issuer
                response: object = {
                    "issuer": issuer,
                    "jwks_uri": f"{owner.issuer}/jwks",
                }
        elif self.path == "/jwks":
            with owner.lock:
                owner.jwks_requests += 1
                if (
                    owner.rotate_after_request is not None
                    and owner.jwks_requests >= owner.rotate_after_request
                ):
                    keys = owner.rotated_keys
                else:
                    keys = owner.initial_keys
                response = {"keys": keys}
        else:
            self.send_error(404)
            return
        payload = json.dumps(response).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return None


class _LocalOIDCServer:
    def __init__(self, initial_keys: list[dict[str, str]]) -> None:
        self.initial_keys = initial_keys
        self.rotated_keys = initial_keys
        self.rotate_after_request: int | None = None
        self.discovery_issuer: str | None = None
        self.discovery_requests = 0
        self.jwks_requests = 0
        self.lock = Lock()
        self.server = _TestHTTPServer(("127.0.0.1", 0), _OIDCHandler)
        self.issuer = f"http://127.0.0.1:{self.server.server_port}"
        self.server.owner = self
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def _token(
    private_key: rsa.RSAPrivateKey,
    kid: str,
    issuer: str,
    clock: _Clock,
    **overrides: object,
) -> str:
    now = int(clock().timestamp())
    claims: dict[str, object] = {
        "iss": issuer,
        "aud": "matlock-test-client",
        "sub": "google-user-id",
        "email": "Alice@Example.com",
        "email_verified": True,
        "exp": now + 120,
        "iat": now - 1,
        "nbf": now - 1,
        "roles": ["untrusted-admin"],
    }
    claims.update(overrides)
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


def _verifier(server: _LocalOIDCServer, clock: _Clock | None = None) -> OIDCVerifier:
    return OIDCVerifier(
        OIDCConfig(issuer=server.issuer, audience="matlock-test-client"),
        wall_clock=clock or _Clock(),
    )


class OIDCVerifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock()
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.server = _LocalOIDCServer([_jwk(self.key, "key-1")])
        self.addCleanup(self.server.close)
        self.verifier = _verifier(self.server, self.clock)

    def test_verifies_signature_claims_and_canonical_google_email(self) -> None:
        token = _token(self.key, "key-1", self.server.issuer, self.clock)

        identity = self.verifier.verify_bearer(token)

        self.assertEqual(identity.user_name, "alice@example.com")
        self.assertEqual(identity.issuer, self.server.issuer)
        self.assertEqual(identity.expires_at.tzinfo, UTC)
        self.assertEqual(self.server.discovery_requests, 1)
        self.assertEqual(self.server.jwks_requests, 1)

    def test_rejects_invalid_claims_and_signature(self) -> None:
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        invalid_tokens = (
            _token(self.key, "key-1", self.server.issuer, self.clock, iss="https://evil.example"),
            _token(self.key, "key-1", self.server.issuer, self.clock, aud="wrong-client"),
            _token(
                self.key,
                "key-1",
                self.server.issuer,
                self.clock,
                exp=int(self.clock().timestamp()) - 1,
            ),
            _token(
                self.key,
                "key-1",
                self.server.issuer,
                self.clock,
                nbf=int((self.clock() + timedelta(minutes=1)).timestamp()),
            ),
            _token(
                self.key,
                "key-1",
                self.server.issuer,
                self.clock,
                iat=int((self.clock() + timedelta(minutes=1)).timestamp()),
            ),
            _token(
                self.key,
                "key-1",
                self.server.issuer,
                self.clock,
                email_verified=False,
            ),
            _token(
                self.key,
                "key-1",
                self.server.issuer,
                self.clock,
                exp=10**1000,
            ),
            _token(other_key, "key-1", self.server.issuer, self.clock),
        )
        self.verifier.verify_bearer(
            _token(self.key, "key-1", self.server.issuer, self.clock)
        )
        for token in invalid_tokens:
            with self.subTest(token="invalid bearer"), self.assertRaises(InvalidToken):
                self.verifier.verify_bearer(token)

    def test_unknown_key_refresh_is_coalesced_across_threads(self) -> None:
        old_key = self.key
        new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.server.rotated_keys = [_jwk(new_key, "key-2")]
        self.server.rotate_after_request = 2
        self.verifier.verify_bearer(
            _token(old_key, "key-1", self.server.issuer, self.clock)
        )
        new_token = _token(new_key, "key-2", self.server.issuer, self.clock)
        barrier = Barrier(8)

        def verify_after_barrier() -> str:
            barrier.wait(timeout=5)
            return self.verifier.verify_bearer(new_token).user_name

        with ThreadPoolExecutor(max_workers=8) as executor:
            users = list(executor.map(lambda _: verify_after_barrier(), range(8)))

        self.assertEqual(users, ["alice@example.com"] * 8)
        self.assertEqual(self.server.jwks_requests, 2)

    def test_unknown_key_after_refresh_is_rejected(self) -> None:
        self.verifier.verify_bearer(
            _token(self.key, "key-1", self.server.issuer, self.clock)
        )
        unknown_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with self.assertRaises(InvalidToken):
            self.verifier.verify_bearer(
                _token(unknown_key, "unknown", self.server.issuer, self.clock)
            )
        self.assertEqual(self.server.jwks_requests, 2)

    def test_auth_service_uses_versioned_trusted_roles_and_token_expiry(self) -> None:
        resolver = PrincipalResolver({"alice@example.com": {"reader"}})
        auth = AuthService(self.verifier, resolver, wall_clock=self.clock)
        token = _token(
            self.key,
            "key-1",
            self.server.issuer,
            self.clock,
            exp=int((self.clock() + timedelta(seconds=30)).timestamp()),
        )

        first = auth.authenticate_bearer(token)
        self.assertEqual(first.roles, frozenset({"reader"}))
        auth.replace_principal_mappings({"alice@example.com": {"writer"}})
        second = auth.authenticate_bearer(token)
        self.assertEqual(second.roles, frozenset({"writer"}))
        self.assertNotIn("untrusted-admin", second.roles)

        self.clock.advance(31)
        with self.assertRaises(InvalidToken):
            auth.authenticate_bearer(token)

    def test_discovery_issuer_mismatch_and_unbounded_urls_fail(self) -> None:
        self.server.discovery_issuer = "https://evil.example"
        with self.assertRaises(OIDCUnavailable):
            self.verifier.verify_bearer(
                _token(self.key, "key-1", self.server.issuer, self.clock)
            )
        with self.assertRaises(ValueError):
            OIDCConfig(
                issuer="http://example.com",
                audience="client",
                jwks_uri="http://example.com/keys",
            )
        with self.assertRaises(ValueError):
            OIDCConfig(
                issuer="https://accounts.google.com",
                audience="client",
                jwks_uri="https://keys.example:invalid/keys",
            )
        with self.assertRaises(ValueError):
            OIDCConfig(
                issuer="https://accounts.google.com",
                audience="client",
                jwks_uri="https://keys.example",
                jwks_ttl_seconds=60,
            )

    def test_jwks_response_size_is_bounded(self) -> None:
        verifier = OIDCVerifier(
            OIDCConfig(
                issuer=self.server.issuer,
                audience="matlock-test-client",
                jwks_uri=f"{self.server.issuer}/jwks",
                max_response_bytes=256,
            ),
            wall_clock=self.clock,
        )
        with self.assertRaises(OIDCUnavailable):
            verifier.verify_bearer(
                _token(self.key, "key-1", self.server.issuer, self.clock)
            )

    def test_malformed_rsa_jwk_fails_as_provider_unavailability(self) -> None:
        self.server.initial_keys = [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": "malformed",
                "n": "AA",
                "e": "AQAB",
            }
        ]
        verifier = OIDCVerifier(
            OIDCConfig(
                issuer=self.server.issuer,
                audience="matlock-test-client",
                jwks_uri=f"{self.server.issuer}/jwks",
            ),
            wall_clock=self.clock,
        )
        with self.assertRaises(OIDCUnavailable):
            verifier.verify_bearer(
                _token(self.key, "malformed", self.server.issuer, self.clock)
            )


if __name__ == "__main__":
    unittest.main()
