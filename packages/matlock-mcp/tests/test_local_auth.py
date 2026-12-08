from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import json
import logging
import os
import re
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from matlock_auth import ACLRule, AuthService, PrincipalResolver, RuleEffect
from matlock_mcp import local_auth
from matlock_mcp.auth import principal_from_local_access_token
from matlock_mcp.config import MCPLocalOAuthConfig, MCPServerConfig, MCPTransportConfig
from matlock_mcp.local_auth import MCPLocalProvider, provision_local_account, remove_local_account
from matlock_mcp.server import _create_listener_servers
from matlock_mcp.transport import LocalOriginGuard, _listener_app
from matlock_models import Action, ResourceScope, SearchResult
from matlock_vault import AccessDenied
from mcp.server.auth.provider import RegistrationError, TokenError
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette

BASE = "http://127.0.0.1:8765"
RESOURCE = BASE + "/mcp"
CALLBACK = "http://127.0.0.1:9000/callback"
PASSWORD = "correct horse battery staple"
VERIFIER = "a" * 43
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
)


def setup_provider(path: Path) -> MCPLocalProvider:
    path.chmod(0o700)
    provision_local_account(path / "accounts.json", " Alice ", PASSWORD)
    return MCPLocalProvider(BASE, path / "accounts.json", path / "state", (CALLBACK,))


async def register(client: httpx.AsyncClient, redirect: str = CALLBACK) -> httpx.Response:
    return await client.post(
        "/register",
        json={
            "redirect_uris": [redirect],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )


async def begin(client: httpx.AsyncClient, client_id: str, **extra: str) -> httpx.Response:
    return await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            "state": "expected-state",
            **extra,
        },
    )


async def sign_in(
    client: httpx.AsyncClient, location: str, password: str = PASSWORD
) -> httpx.Response:
    page = await client.get(location)
    assert page.status_code == 200
    fields = dict(re.findall(r'name="(transaction|csrf)" value="([^"]+)"', page.text))
    return await client.post(
        "/local-login",
        data={**fields, "username": "ALICE", "password": password},
        headers={"Origin": BASE},
    )


def code_from(response: httpx.Response) -> str:
    assert response.status_code == 303
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["state"] == ["expected-state"]
    return query["code"][0]


async def exchange(
    client: httpx.AsyncClient, client_id: str, code: str, **extra: str
) -> httpx.Response:
    return await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": CALLBACK,
            "code_verifier": VERIFIER,
            "resource": RESOURCE,
            **extra,
        },
    )


def test_oauth_http_roundtrip_pkce_replay_refresh_and_revocation(tmp_path: Path) -> None:
    provider = setup_provider(tmp_path)
    app = Starlette(routes=provider.get_routes("/mcp"))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            discovery = await client.get("/.well-known/oauth-authorization-server")
            assert discovery.status_code == 200
            registration = await register(client)
            assert registration.status_code == 201, registration.text
            client_id = registration.json()["client_id"]
            authorization = await begin(client, client_id)
            assert authorization.status_code == 302, authorization.text
            code = code_from(await sign_in(client, authorization.headers["location"]))
            wrong = await exchange(client, client_id, code, code_verifier="b" * 43)
            assert wrong.status_code == 400
            token = await exchange(client, client_id, code)
            assert token.status_code == 200, token.text
            data = token.json()
            verified = await provider.verify_token(data["access_token"])
            assert verified is not None
            assert verified.client_id == client_id
            assert verified.claims["matlock_local_user"] == "alice"
            assert verified.expires_at and verified.resource == RESOURCE
            assert (await exchange(client, client_id, code)).status_code == 400
            refreshed = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": data["refresh_token"],
                    "resource": RESOURCE,
                },
            )
            assert refreshed.status_code == 200, refreshed.text
            assert await provider.verify_token(data["access_token"]) is None
            new = refreshed.json()
            assert await provider.verify_token(new["access_token"]) is not None
            other_client = (await register(client)).json()["client_id"]
            assert (
                await client.post(
                    "/token",
                    data={
                        "grant_type": "refresh_token",
                        "client_id": other_client,
                        "refresh_token": data["refresh_token"],
                    },
                )
            ).status_code == 400
            assert await provider.verify_token(new["access_token"]) is not None
            assert (
                await client.post(
                    "/token",
                    data={
                        "grant_type": "refresh_token",
                        "client_id": client_id,
                        "refresh_token": data["refresh_token"],
                    },
                )
            ).status_code == 400
            assert await provider.verify_token(new["access_token"]) is None
            authorization = await begin(client, client_id)
            code = code_from(await sign_in(client, authorization.headers["location"]))
            new = (await exchange(client, client_id, code)).json()
            revoked = await client.post(
                "/revoke", data={"client_id": client_id, "token": new["refresh_token"]}
            )
            assert revoked.status_code == 200
            assert await provider.verify_token(new["access_token"]) is None

    asyncio.run(run())


def test_rejects_bad_redirect_resource_login_csrf_and_password(tmp_path: Path) -> None:
    provider = setup_provider(tmp_path)
    app = Starlette(routes=provider.get_routes("/mcp"))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            assert (await register(client, CALLBACK + "?evil=1")).status_code == 400
            client_id = (await register(client)).json()["client_id"]
            bad = await begin(client, client_id, resource="http://evil.example/mcp")
            assert bad.status_code == 400
            authorization = await begin(client, client_id)
            page = await client.get(authorization.headers["location"])
            fields = dict(re.findall(r'name="(transaction|csrf)" value="([^"]+)"', page.text))
            payload = {**fields, "username": "alice", "password": PASSWORD}
            assert (
                await client.post(
                    "/local-login", data=payload, headers={"Origin": "http://evil.test"}
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/local-login", data={**payload, "csrf": "bad"}, headers={"Origin": BASE}
                )
            ).status_code == 403
            assert (
                await client.get(authorization.headers["location"], headers={"Host": "evil.test"})
            ).status_code == 403
            assert (
                await client.post(
                    "/local-login", data={**payload, "password": "wrong"}, headers={"Origin": BASE}
                )
            ).status_code == 401
            assert (
                await client.post("/local-login", data=payload, headers={"Origin": BASE})
            ).status_code == 403
            good = await begin(client, client_id)
            code = code_from(await sign_in(client, good.headers["location"]))
            assert (
                await exchange(client, client_id, code, resource="http://evil.example/mcp")
            ).status_code == 400
            assert (await exchange(client, client_id, code, code_verifier="bad")).status_code == 400
            token = await exchange(client, client_id, code)
            assert token.status_code == 200
            provision_local_account(tmp_path / "accounts.json", "alice", "a different password")
            assert await provider.verify_token(token.json()["access_token"]) is None

    asyncio.run(run())


def test_private_file_and_directory_boundaries(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    path = tmp_path / "accounts.json"
    provision_local_account(path, "alice", PASSWORD)
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    with pytest.raises(ValueError):
        MCPLocalProvider(BASE, path, tmp_path / "state", (CALLBACK,))
    path.chmod(0o600)
    linked = tmp_path / "linked"
    linked.symlink_to(path)
    with pytest.raises(OSError):
        MCPLocalProvider(BASE, linked, tmp_path / "state", (CALLBACK,))
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        provision_local_account(path, "bob", PASSWORD)
    tmp_path.chmod(0o700)
    assert os.path.exists(path)


def test_removing_account_revokes_its_existing_tokens(tmp_path: Path) -> None:
    provider = setup_provider(tmp_path)
    provider.get_routes("/mcp")
    credential_hash = local_auth._read_accounts(tmp_path / "accounts.json")["alice"]["hash"]
    token = provider._issue("client", "alice", [], credential_hash)
    assert asyncio.run(provider.verify_token(token.access_token)) is not None
    assert remove_local_account(tmp_path / "accounts.json", "ALICE") == "alice"
    assert asyncio.run(provider.verify_token(token.access_token)) is None
    with pytest.raises(ValueError, match="does not exist"):
        remove_local_account(tmp_path / "accounts.json", "alice")


def test_legacy_password_hash_upgrades_after_successful_login(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    salt = b"s" * 16
    digest = hashlib.scrypt(PASSWORD.encode(), salt=salt, n=1 << 14, r=8, p=1, dklen=32)
    credentials = tmp_path / "accounts.json"
    credentials.write_text(json.dumps({"alice": {"salt": salt.hex(), "hash": digest.hex()}}))
    credentials.chmod(0o600)
    assert local_auth._password_matches(credentials, "alice", "wrong") == (None, None)
    assert "scheme" not in json.loads(credentials.read_text())["alice"]
    username, upgraded_hash = local_auth._password_matches(credentials, "alice", PASSWORD)
    upgraded = json.loads(credentials.read_text())["alice"]
    assert username == "alice"
    assert upgraded["scheme"] == "scrypt-16384-8-5"
    assert upgraded["hash"] == upgraded_hash
    expected = hashlib.scrypt(
        PASSWORD.encode(), salt=bytes.fromhex(upgraded["salt"]), n=1 << 14, r=8, p=5, dklen=32
    )
    assert upgraded_hash == expected.hex()
    assert local_auth._password_matches(credentials, "alice", PASSWORD) == ("alice", upgraded_hash)


def test_login_rate_limit_and_atomic_code_consumption(tmp_path: Path) -> None:
    provider = setup_provider(tmp_path)
    app = Starlette(routes=provider.get_routes("/mcp"))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            client_id = (await register(client)).json()["client_id"]
            authorization = await begin(client, client_id)
            code = code_from(await sign_in(client, authorization.headers["location"]))
            attempts = await asyncio.gather(
                exchange(client, client_id, code),
                exchange(client, client_id, code),
            )
            assert sorted(result.status_code for result in attempts) == [200, 400]
            for _ in range(9):
                authorization = await begin(client, client_id)
                response = await sign_in(client, authorization.headers["location"], "wrong")
                assert response.status_code == 401
            authorization = await begin(client, client_id)
            assert (await sign_in(client, authorization.headers["location"])).status_code == 429

    asyncio.run(run())


def test_oauth_over_loopback_http(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    provision_local_account(tmp_path / "accounts.json", "alice", PASSWORD)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    provider = MCPLocalProvider(origin, tmp_path / "accounts.json", tmp_path / "state", (CALLBACK,))
    app = Starlette(routes=provider.get_routes("/mcp"))
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None))

    async def run() -> None:
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            for _ in range(200):
                if server.started:
                    break
                await asyncio.sleep(0.01)
            assert server.started
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
                client_id = (await register(client)).json()["client_id"]
                response = await begin(client, client_id, resource=origin + "/mcp")
                page = await client.get(response.headers["location"])
                fields = dict(re.findall(r'name="(transaction|csrf)" value="([^"]+)"', page.text))
                login = await client.post(
                    "/local-login",
                    data={**fields, "username": "alice", "password": PASSWORD},
                    headers={"Origin": origin},
                )
                code = code_from(login)
                token = await exchange(client, client_id, code, resource=origin + "/mcp")
                assert token.status_code == 200
                assert await provider.verify_token(token.json()["access_token"])
        finally:
            server.should_exit = True
            await task
            listener.close()

    asyncio.run(run())


def memory_provider(monkeypatch: pytest.MonkeyPatch, patterns: tuple[str, ...]) -> MCPLocalProvider:
    salt = b"s" * 16
    digest = hashlib.scrypt(PASSWORD.encode(), salt=salt, n=1 << 14, r=8, p=5, dklen=32)
    accounts = {
        "alice": {"salt": salt.hex(), "hash": digest.hex(), "scheme": "scrypt-16384-8-5"}
    }
    monkeypatch.setattr(local_auth, "_private_directory", lambda *args, **kwargs: None)
    monkeypatch.setattr(local_auth, "_read_accounts", lambda path: accounts)
    return MCPLocalProvider(BASE, Path("unused-credentials"), Path("unused-state"), patterns)


def test_wildcard_callback_registration_and_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = memory_provider(
        monkeypatch, ("http://localhost:*/callback", "http://127.0.0.1:*/callback")
    )
    app = Starlette(routes=provider.get_routes("/mcp"))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            for callback in ("http://localhost:34123/callback", "http://127.0.0.1:41234/callback"):
                result = await register(client, callback)
                assert result.status_code == 201
                client_id = result.json()["client_id"]
                assert (await begin(client, client_id, redirect_uri=callback)).status_code == 302
                other_port = callback.replace("34123", "34124").replace("41234", "41235")
                assert (await begin(client, client_id, redirect_uri=other_port)).status_code == 400
            for callback in (
                "http://localhost:34123/other",
                "http://localhost:34123/callback?x=1",
                "http://localhost.evil.test:34123/callback",
                "https://localhost:34123/callback",
                "http://user@localhost:34123/callback",
            ):
                assert (await register(client, callback)).status_code == 400

    asyncio.run(run())
    for pattern in (
        "http://evil.test:*/callback",
        "http://localhost:*/callback?x=1",
        "https://localhost:*/callback",
    ):
        with pytest.raises(ValueError):
            memory_provider(monkeypatch, (pattern,))


@pytest.mark.parametrize("failure", [OSError("secret path and token"), ValueError("secret data")])
def test_credential_store_errors_fail_closed_and_are_redacted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception
) -> None:
    provider = memory_provider(monkeypatch, (CALLBACK,))
    app = Starlette(routes=provider.get_routes("/mcp"))
    issued = provider._issue("client", "alice", [], "credential-hash")

    def broken_store(path: Path) -> dict:
        raise failure

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            client_id = (await register(client)).json()["client_id"]
            authorization = await begin(client, client_id)
            monkeypatch.setattr(local_auth, "_read_accounts", broken_store)
            assert (await sign_in(client, authorization.headers["location"])).status_code == 401
            assert await provider.verify_token(issued.access_token) is None

    with caplog.at_level(logging.WARNING, logger="matlock_mcp.local_auth"):
        asyncio.run(run())
    assert len(caplog.records) == 2
    assert all(
        record.message == "Local credential store unavailable or invalid; authentication denied"
        for record in caplog.records
    )
    assert "secret" not in caplog.text
    assert issued.access_token not in caplog.text


def test_windows_import_and_unavailable_private_storage() -> None:
    import builtins

    real_import = builtins.__import__

    def without_fcntl(name: str, *args: object, **kwargs: object) -> object:
        if name == "fcntl":
            raise ImportError("not available")
        return real_import(name, *args, **kwargs)

    spec = importlib.util.spec_from_file_location(
        "matlock_mcp._local_auth_windows_test", local_auth.__file__
    )
    assert spec and spec.loader
    windows_module = importlib.util.module_from_spec(spec)
    with patch("builtins.__import__", side_effect=without_fcntl):
        spec.loader.exec_module(windows_module)
    assert windows_module.fcntl is None
    with pytest.raises(ValueError, match="not supported"):
        windows_module.provision_local_account(Path("never-created"), "alice", PASSWORD)
    with pytest.raises(ValueError, match="not supported"):
        windows_module.MCPLocalProvider(
            BASE, Path("never-created"), Path("never-created-state"), (CALLBACK,)
        )


def test_registration_rejects_missing_client_id(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = memory_provider(monkeypatch, (CALLBACK,))
    client = OAuthClientInformationFull(
        client_id=None, redirect_uris=[CALLBACK], token_endpoint_auth_method="none"
    )
    with pytest.raises(RegistrationError):
        asyncio.run(provider.register_client(client))


def test_provider_accepts_configured_loopback_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = memory_provider(monkeypatch, (CALLBACK,))
    monkeypatch.setattr(local_auth, "_private_directory", lambda *args, **kwargs: None)
    alternative = MCPLocalProvider(
        "http://127.0.0.2:8765",
        provider.credential_file,
        Path("unused-state"),
        (CALLBACK,),
    )
    assert alternative._origin == "http://127.0.0.2:8765"


@pytest.mark.parametrize("port", ["80", "080"])
def test_default_http_port_accepts_normalized_host_origin_and_resource(
    tmp_path: Path, port: str
) -> None:
    tmp_path.chmod(0o700)
    credentials = tmp_path / "accounts.json"
    provision_local_account(credentials, "alice", PASSWORD)
    origin = f"http://127.0.0.1:{port}"
    provider = MCPLocalProvider(origin, credentials, tmp_path / "state", (CALLBACK,))
    app = LocalOriginGuard(Starlette(routes=provider.get_routes("/mcp")), origin)
    local = MCPLocalOAuthConfig(
        base_url=origin,
        credential_file=credentials,
        state_dir=tmp_path / "state",
        allowed_redirect_uris=(CALLBACK,),
        transport=MCPTransportConfig(port=80),
    )
    auth = AuthService(None, PrincipalResolver({"alice": {"reader"}}))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin
        ) as client:
            client_id = (await register(client)).json()["client_id"]
            authorization = await begin(client, client_id, resource=origin + "/mcp")
            assert authorization.status_code == 302, authorization.text
            canonical = await begin(client, client_id, resource="http://127.0.0.1:80/mcp")
            assert canonical.status_code == 302, canonical.text
            page = await client.get(authorization.headers["location"])
            fields = dict(re.findall(r'name="(transaction|csrf)" value="([^"]+)"', page.text))
            login = await client.post(
                "/local-login",
                data={**fields, "username": "alice", "password": PASSWORD},
                headers={"Origin": "http://127.0.0.1"},
            )
            token_response = await exchange(
                client, client_id, code_from(login), resource="http://127.0.0.1/mcp"
            )
            assert token_response.status_code == 200, token_response.text
            token = await provider.verify_token(token_response.json()["access_token"])
            assert principal_from_local_access_token(token, local, auth) is not None
            assert (await client.get("/mcp", headers={"Host": "127.0.0.1:80"})).status_code != 403
            assert (await client.get("/mcp", headers={"Host": "127.0.0.1:81"})).status_code == 403

    asyncio.run(run())


def test_registration_only_redirects_cannot_receive_authorization(
    tmp_path: Path,
) -> None:
    default_provider = setup_provider(tmp_path)
    hosted = "https://client.example.test/redirect"
    provider = MCPLocalProvider(
        BASE,
        tmp_path / "accounts.json",
        tmp_path / "state",
        (CALLBACK,),
        registration_only_redirect_uris=(hosted,),
    )
    app = Starlette(routes=provider.get_routes("/mcp"))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=Starlette(routes=default_provider.get_routes("/mcp"))),
            base_url=BASE,
        ) as default_client:
            assert (await register(default_client, hosted)).status_code == 400
            default_id = (await register(default_client)).json()["client_id"]
            default_authorization = await default_client.get(
                "/authorize",
                params={
                    "client_id": default_id,
                    "response_type": "code",
                    "code_challenge": CHALLENGE,
                    "code_challenge_method": "S256",
                },
            )
            assert default_authorization.status_code == 302
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            registration = await client.post(
                "/register",
                json={
                    "redirect_uris": [CALLBACK, hosted],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                },
            )
            assert registration.status_code == 201
            client_id = registration.json()["client_id"]
            rejected = await begin(client, client_id, redirect_uri=hosted)
            assert rejected.status_code == 400
            assert "location" not in rejected.headers
            assert not provider._pending
            missing = await client.get(
                "/authorize",
                params={
                    "client_id": client_id,
                    "response_type": "code",
                    "code_challenge": CHALLENGE,
                    "code_challenge_method": "S256",
                },
            )
            assert missing.status_code == 400
            assert "location" not in missing.headers
            duplicate = await client.get(
                "/authorize",
                params=[
                    ("client_id", client_id),
                    ("response_type", "code"),
                    ("redirect_uri", CALLBACK),
                    ("redirect_uri", hosted),
                    ("code_challenge", CHALLENGE),
                    ("code_challenge_method", "S256"),
                ],
            )
            assert duplicate.status_code == 400
            assert "location" not in duplicate.headers
            unexpected = await register(client, "https://other.example.test/redirect")
            assert unexpected.status_code == 400
            hosted_only = await register(client, hosted)
            assert hosted_only.status_code == 201
            missing = await client.get(
                "/authorize",
                params={
                    "client_id": hosted_only.json()["client_id"],
                    "response_type": "code",
                    "code_challenge": CHALLENGE,
                    "code_challenge_method": "S256",
                },
            )
            assert missing.status_code == 400
            assert "location" not in missing.headers
            authorization = await begin(client, client_id)
            assert authorization.status_code == 302
            code = code_from(await sign_in(client, authorization.headers["location"]))
            assert (await exchange(client, client_id, code)).status_code == 200

    asyncio.run(run())


def test_authorization_code_cannot_be_exchanged_by_another_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = memory_provider(monkeypatch, (CALLBACK,))
    app = Starlette(routes=provider.get_routes("/mcp"))

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE
        ) as client:
            client_id = (await register(client)).json()["client_id"]
            authorization = await begin(client, client_id)
            code = code_from(await sign_in(client, authorization.headers["location"]))
            registered = await provider.get_client(client_id)
            assert registered is not None
            grant = await provider.load_authorization_code(registered, code)
            assert grant is not None
            other_client = registered.model_copy(update={"client_id": "different-client"})
            with pytest.raises(TokenError):
                await provider.exchange_authorization_code(other_client, grant)

    asyncio.run(run())


def test_concurrent_refresh_replay_revokes_rotated_token(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = memory_provider(monkeypatch, (CALLBACK,))
    provider.get_routes("/mcp")
    client = OAuthClientInformationFull(
        client_id="client", redirect_uris=[CALLBACK], token_endpoint_auth_method="none"
    )
    credential_hash = local_auth._read_accounts(provider.credential_file)["alice"]["hash"]
    initial = provider._issue("client", "alice", [], credential_hash)
    assert initial.refresh_token is not None

    async def run() -> None:
        first = await provider.load_refresh_token(client, initial.refresh_token)
        second = await provider.load_refresh_token(client, initial.refresh_token)
        assert first is not None and second is not None
        rotated = await provider.exchange_refresh_token(client, first, [])
        assert await provider.verify_token(rotated.access_token) is not None
        with pytest.raises(TokenError):
            await provider.exchange_refresh_token(client, second, [])
        assert await provider.verify_token(rotated.access_token) is None

    asyncio.run(run())


def test_local_listener_oauth_mcp_acl_and_google_isolation(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    provision_local_account(tmp_path / "accounts.json", "alice", PASSWORD)
    local = MCPLocalOAuthConfig(
        base_url=BASE,
        credential_file=tmp_path / "accounts.json",
        state_dir=tmp_path / "local-state",
        allowed_redirect_uris=(CALLBACK,),
        transport=MCPTransportConfig(port=8765, max_request_bytes=4096),
        registration_only_redirect_uris=("https://client.example.test/redirect",),
    )
    config = MCPServerConfig(
        base_url="https://mcp.example.test",
        google_client_id="fictional-client",
        google_client_secret="fictional-secret",
        signing_key="s" * 40,
        allowed_emails=frozenset({"alice@example.test"}),
        allowed_redirect_uris=(CALLBACK,),
        state_dir=tmp_path / "google-state",
        enabled_tools=frozenset({"metadata_search"}),
        max_argument_bytes=4096,
        local_oauth=local,
    )
    auth = AuthService(
        None,
        PrincipalResolver({"alice": {"reader"}}),
        (ACLRule("role:reader", frozenset({Action.SEARCH, Action.READ}), RuleEffect.ALLOW),),
    )
    vault = Mock()
    vault.embedding_space = None
    vault.query_embedder = None
    vault.auth_service = auth
    vault.trusted_local = False

    def search(request: Any, principal: Any) -> SearchResult:
        if not auth.authorize(principal, Action.SEARCH, ResourceScope("note.md")).allowed:
            raise AccessDenied()
        return SearchResult((), 0)

    vault.search.side_effect = search
    google_server, local_server = _create_listener_servers(vault, auth, config)
    app = _listener_app(google_server, local_server, config)

    async def run() -> None:
        incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        outgoing: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        await incoming.put({"type": "lifespan.startup"})
        task = asyncio.create_task(
            app(
                {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}},
                incoming.get,
                outgoing.put,
            )
        )
        try:
            startup = await outgoing.get()
            assert startup["type"] == "lifespan.startup.complete", startup
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE
            ) as client:
                hosted = "https://client.example.test/redirect"
                hosted_registration = await register(client, hosted)
                assert hosted_registration.status_code == 201
                denied_redirect = await begin(
                    client, hosted_registration.json()["client_id"], redirect_uri=hosted
                )
                assert denied_redirect.status_code == 400
                assert "location" not in denied_redirect.headers
                client_id = (await register(client)).json()["client_id"]
                authorization = await begin(client, client_id)
                code = code_from(await sign_in(client, authorization.headers["location"]))
                token = (await exchange(client, client_id, code)).json()["access_token"]
                assert (await client.get("/mcp", headers={"Host": "evil.test"})).status_code == 403
                assert (
                    await client.post("/local-login", content=b"x" * 4097)
                ).status_code == 413
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8081"
            ) as public:
                denied = await public.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                )
                assert denied.status_code == 401

            def client_factory(
                headers: Mapping[str, str] | None = None,
                timeout: httpx.Timeout | None = None,
                auth: httpx.Auth | None = None,
                **kwargs: Any,
            ) -> httpx.AsyncClient:
                return httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    headers={**(headers or {}), "Authorization": f"Bearer {token}"},
                    timeout=timeout,
                    auth=auth,
                    **kwargs,
                )

            transport = StreamableHttpTransport(RESOURCE, httpx_client_factory=client_factory)
            async with Client(transport) as mcp_client:
                result = await mcp_client.call_tool_mcp("metadata_search", {})
                assert not result.isError
                auth.replace_policy(())
                denied = await mcp_client.call_tool_mcp("metadata_search", {})
                assert denied.isError
            assert vault.search.call_count == 2
        finally:
            await incoming.put({"type": "lifespan.shutdown"})
            shutdown = await outgoing.get()
            assert shutdown["type"] == "lifespan.shutdown.complete", shutdown
            await task

    asyncio.run(run())
