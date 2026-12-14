from __future__ import annotations

import asyncio
import io
import json
import ssl
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastmcp import FastMCP
from matlock_mcp.access_log import AccessLog
from matlock_mcp.auth import MCPGoogleProvider
from matlock_mcp.config import MCPServerConfig, MCPTransportConfig
from matlock_mcp.controls import AccessEvents
from matlock_mcp.transport import RegistrationFailureEvents, RequestSizeLimit, run_server
from starlette.middleware import Middleware


def write_certificate(directory: Path, dns_name: str) -> tuple[Path, Path]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_name)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(dns_name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(private_key, hashes.SHA256())
    )
    cert_path = directory / "server.crt"
    key_path = directory / "server.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class AccessLogTests(unittest.TestCase):
    def test_rotates_when_next_record_exceeds_ten_mb(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = AccessLog(root)
            try:
                path = root / "logs" / "mcp-access.jsonl"
                record_size = len(b'{"event":"test"}\n')
                with path.open("r+b") as stream:
                    stream.truncate(10_000_000 - record_size)
                log.emit({"event": "test"})
                self.assertEqual(path.stat().st_size, 10_000_000)
                self.assertFalse((path.parent / f"{path.name}.1").exists())
                log.emit({"event": "test"})
                self.assertEqual((path.parent / f"{path.name}.1").stat().st_size, 10_000_000)
                self.assertEqual(json.loads(path.read_text()), {"event": "test"})
            finally:
                log.close()

    def test_rotation_retention_and_private_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = AccessLog(root)
            try:
                path = root / "logs" / "mcp-access.jsonl"
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                with patch("matlock_mcp.access_log._MAX_BYTES", 100):
                    for index in range(8):
                        log.emit({"index": index, "padding": "x" * 75})
                self.assertEqual(json.loads(path.read_text())["index"], 7)
                oldest = path.parent / f"{path.name}.5"
                self.assertEqual(json.loads(oldest.read_text())["index"], 2)
                self.assertFalse((path.parent / f"{path.name}.6").exists())
            finally:
                log.close()

    def test_refuses_symlink_and_insecure_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            logs = root / "logs"
            logs.mkdir(mode=0o700)
            path = logs / "mcp-access.jsonl"
            target = root / "target"
            target.write_text("unchanged", encoding="utf-8")
            path.symlink_to(target)
            with self.assertRaises(OSError):
                AccessLog(root)
            self.assertEqual(target.read_text(), "unchanged")
            path.unlink()
            path.write_text("", encoding="utf-8")
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "private file"):
                AccessLog(root)

    def test_concurrent_instances_keep_complete_records(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = AccessLog(root)
            second = AccessLog(root)
            try:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    list(
                        pool.map(
                            lambda index: (first if index % 2 else second).emit({"index": index}),
                            range(200),
                        )
                    )
                lines = (root / "logs" / "mcp-access.jsonl").read_text().splitlines()
                self.assertEqual({json.loads(line)["index"] for line in lines}, set(range(200)))
            finally:
                first.close()
                second.close()


class RequestSizeLimitTests(unittest.TestCase):
    def test_server_uses_loopback_transport_without_proxy_header_trust(self) -> None:
        server = FastMCP("transport-test", tasks=False)
        config = MCPTransportConfig(host="::1", port=8123, path="/rpc", max_request_bytes=4096)
        with patch.object(server, "run") as run:
            run_server(server, config)

        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["host"], "::1")
        self.assertEqual(kwargs["port"], 8123)
        self.assertEqual(kwargs["path"], "/rpc")
        self.assertEqual(kwargs["transport"], "http")
        self.assertFalse(kwargs["uvicorn_config"]["proxy_headers"])
        self.assertFalse(kwargs["uvicorn_config"]["access_log"])
        middleware = kwargs["middleware"]
        self.assertEqual(len(middleware), 2)
        self.assertIs(middleware[0].cls, RegistrationFailureEvents)
        self.assertIs(middleware[1].cls, RequestSizeLimit)
        self.assertEqual(middleware[1].kwargs["max_bytes"], 4096)

    def test_native_tls_validates_certificate_pair_and_uses_verified_https(self) -> None:
        async def exercise_tls(cert_path: Path, key_path: Path) -> None:
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(cert_path, key_path)

            async def close_connection(
                reader: asyncio.StreamReader,
                writer: asyncio.StreamWriter,
            ) -> None:
                writer.close()
                await writer.wait_closed()

            listener = await asyncio.start_server(
                close_connection,
                "127.0.0.1",
                0,
                ssl=server_context,
            )
            try:
                port = listener.sockets[0].getsockname()[1]
                plain_reader, plain_writer = await asyncio.open_connection(
                    "127.0.0.1",
                    port,
                )
                plain_writer.write(
                    b"GET /mcp HTTP/1.1\r\nHost: mcp.example.test\r\n\r\n"
                )
                await plain_writer.drain()
                with self.assertRaises(
                    (ConnectionError, asyncio.IncompleteReadError)
                ):
                    await asyncio.wait_for(plain_reader.readexactly(1), timeout=1)
                plain_writer.close()
                await plain_writer.wait_closed()

                client_context = ssl.create_default_context(cafile=str(cert_path))
                client_context.check_hostname = True
                _reader, writer = await asyncio.open_connection(
                    "127.0.0.1",
                    port,
                    ssl=client_context,
                    server_hostname="mcp.example.test",
                )
                writer.close()
                await writer.wait_closed()
                with self.assertRaises(ssl.SSLCertVerificationError):
                    await asyncio.open_connection(
                        "127.0.0.1",
                        port,
                        ssl=client_context,
                        server_hostname="wrong.example.test",
                    )
            finally:
                listener.close()
                await listener.wait_closed()

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            cert_path, key_path = write_certificate(directory, "mcp.example.test")
            transport = MCPTransportConfig(
                tls_certfile=cert_path,
                tls_keyfile=key_path,
            )
            config = MCPServerConfig(
                base_url="https://mcp.example.test",
                google_client_id="fictional-client",
                google_client_secret="fictional-secret",
                signing_key="s" * 40,
                allowed_emails=frozenset({"reader@example.test"}),
                allowed_redirect_uris=("http://localhost:*/callback",),
                state_dir=directory / "state",
                transport=transport,
            )
            server = FastMCP("tls-test", tasks=False)
            with patch.object(server, "run") as run:
                run_server(server, config.transport)
            options = run.call_args.kwargs["uvicorn_config"]
            self.assertEqual(options["ssl_certfile"], str(cert_path))
            self.assertEqual(options["ssl_keyfile"], str(key_path))
            self.assertTrue(config.google_enabled)

            other_key_path = directory / "different.key"
            different_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            other_key_path.write_bytes(
                different_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                )
            )
            with self.assertRaisesRegex(ValueError, "valid, and matching"):
                MCPServerConfig(
                    base_url="https://mcp.example.test",
                    google_client_id="fictional-client",
                    google_client_secret="fictional-secret",
                    signing_key="s" * 40,
                    allowed_emails=frozenset({"reader@example.test"}),
                    allowed_redirect_uris=("http://localhost:*/callback",),
                    state_dir=directory / "state",
                    transport=MCPTransportConfig(
                        tls_certfile=cert_path,
                        tls_keyfile=other_key_path,
                    ),
                )
            asyncio.run(exercise_tls(cert_path, key_path))

    def test_content_length_over_limit_is_rejected_before_body_read_or_app(self) -> None:
        called = False
        responses: list[dict[str, Any]] = []

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        async def receive() -> dict[str, Any]:
            raise AssertionError("oversized request body was read")

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(app, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": [(b"content-length", b"5")]},
                receive,
                send,
            )
        )
        self.assertFalse(called)
        self.assertEqual(responses[0]["status"], 413)
        self.assertEqual(responses[1]["body"], b"too_large")

    def test_extremely_long_content_length_is_rejected_without_integer_parsing(self) -> None:
        responses: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            raise AssertionError("oversized request body was read")

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(lambda scope, receive, send: None, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": [(b"content-length", b"9" * 5000)]},
                receive,
                send,
            )
        )
        self.assertEqual(responses[0]["status"], 413)
        self.assertEqual(responses[1]["body"], b"too_large")

    def test_chunked_request_is_bounded_and_replayed_to_application(self) -> None:
        delivered = b""
        responses: list[dict[str, Any]] = []
        messages = iter(
            (
                {"type": "http.request", "body": b"ab", "more_body": True},
                {"type": "http.request", "body": b"cd", "more_body": False},
            )
        )

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            nonlocal delivered
            message = await receive()
            delivered = message["body"]

        async def receive() -> dict[str, Any]:
            return next(messages)

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(app, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": []},
                receive,
                send,
            )
        )
        self.assertEqual(delivered, b"abcd")
        self.assertEqual(responses, [])

    def test_chunked_request_over_limit_never_reaches_application(self) -> None:
        called = False
        responses: list[dict[str, Any]] = []
        messages = iter(
            (
                {"type": "http.request", "body": b"abc", "more_body": True},
                {"type": "http.request", "body": b"de", "more_body": False},
            )
        )

        async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
            nonlocal called
            called = True

        async def receive() -> dict[str, Any]:
            return next(messages)

        async def send(message: dict[str, Any]) -> None:
            responses.append(message)

        middleware = RequestSizeLimit(app, max_bytes=4)
        asyncio.run(
            middleware(
                {"type": "http", "headers": []},
                receive,
                send,
            )
        )
        self.assertFalse(called)
        self.assertEqual(responses[0]["status"], 413)


class RegistrationFailureEventsTests(unittest.TestCase):
    def test_registration_failure_records_only_safe_error_category(self) -> None:
        events = io.StringIO()

        async def exercise() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                config = MCPServerConfig(
                    base_url="https://mcp.example.test",
                    google_client_id="fictional-client",
                    google_client_secret="fictional-secret",
                    signing_key="s" * 40,
                    allowed_emails=frozenset({"reader@example.test"}),
                    allowed_redirect_uris=("https://allowed.example.test/callback",),
                    state_dir=Path(temporary) / "state",
                )
                server = FastMCP("registration-test", auth=MCPGoogleProvider(config), tasks=False)
                app = server.http_app(
                    middleware=[Middleware(RegistrationFailureEvents, events=AccessEvents(events))]
                )
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="https://mcp.example.test",
                    ) as client:
                        response = await client.post(
                            "/register",
                            json={
                                "redirect_uris": ["https://private.example.test/secret"],
                                "client_name": "private-client-name",
                                "token_endpoint_auth_method": "none",
                            },
                        )
                        self.assertEqual(response.status_code, 400)
                        self.assertEqual(response.json()["error"], "invalid_redirect_uri")
                        await client.get("/.well-known/oauth-authorization-server")
                        response = await client.post(
                            "/register",
                            json={
                                "redirect_uris": ["https://allowed.example.test/callback"],
                                "client_name": "private-client-name",
                                "token_endpoint_auth_method": "none",
                            },
                        )
                        self.assertEqual(response.status_code, 201)

        asyncio.run(exercise())
        self.assertEqual(
            [json.loads(line) for line in events.getvalue().splitlines()],
            [
                {
                    "event": "oauth_registration_failure",
                    "status": 400,
                    "error": "invalid_redirect_uri",
                }
            ],
        )

    def test_unknown_or_oversized_errors_never_log_response_contents(self) -> None:
        async def exercise(body: bytes) -> dict[str, Any]:
            events = io.StringIO()

            async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
                await send({"type": "http.response.start", "status": 400, "headers": []})
                await send({"type": "http.response.body", "body": body[:5], "more_body": True})
                await send({"type": "http.response.body", "body": body[5:]})

            async def receive() -> dict[str, Any]:
                return {"type": "http.request", "body": b""}

            messages: list[dict[str, Any]] = []

            async def send(message: dict[str, Any]) -> None:
                messages.append(message)

            await RegistrationFailureEvents(app, AccessEvents(events))(
                {"type": "http", "method": "POST", "path": "/register"},
                receive,
                send,
            )
            self.assertEqual(messages[1]["body"] + messages[2]["body"], body)
            return json.loads(events.getvalue())

        unknown = asyncio.run(exercise(b'{"error":"private-secret"}'))
        self.assertEqual(unknown["error"], "other")
        oversized = asyncio.run(exercise(b"x" * 4097))
        self.assertEqual(oversized["error"], "unavailable")
        deeply_nested = asyncio.run(exercise(b"[" * 1500 + b"]" * 1500))
        self.assertIn(deeply_nested["error"], {"other", "unavailable"})


if __name__ == "__main__":
    unittest.main()
