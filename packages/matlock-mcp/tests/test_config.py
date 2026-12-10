from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

from matlock_mcp import MCPServerConfig, MCPTransportConfig, tool_selection
from matlock_mcp.config import ALL_TOOLS, DEFAULT_TOOLS, bearer_token_digest


def config(**overrides: object) -> MCPServerConfig:
    values: dict[str, object] = {
        "base_url": "https://mcp.example.test",
        "google_client_id": "client.apps.googleusercontent.com",
        "google_client_secret": "secret-value",
        "signing_key": "s" * 40,
        "allowed_emails": frozenset({"Alice@example.test"}),
        "allowed_redirect_uris": ("http://localhost:*/callback",),
        "state_dir": Path("/tmp/matlock-mcp-test-state"),
    }
    values.update(overrides)
    return MCPServerConfig(**values)  # type: ignore[arg-type]


def bearer_config(**overrides: object) -> MCPServerConfig:
    values: dict[str, object] = {
        "base_url": "http://127.0.0.1:8081",
        "google_enabled": False,
        "bearer_enabled": True,
        "bearer_username": "Alice@example.test",
        "bearer_token_digest": bearer_token_digest("test_token-0.123456789012345678901234567890"),
        "allow_bearer_http": True,
    }
    values.update(overrides)
    return MCPServerConfig(**values)  # type: ignore[arg-type]


class MCPConfigTests(unittest.TestCase):
    def test_distinct_string_metadata_tool_is_allowed_and_enabled_by_default(self) -> None:
        tool_name = "get_distinct_metadata_strings"
        self.assertIn(tool_name, ALL_TOOLS)
        self.assertIn(tool_name, DEFAULT_TOOLS)
        self.assertIn(tool_name, config().enabled_tools)
        self.assertEqual(
            tool_selection(config(enabled_tools=frozenset({tool_name}))).enabled_tools,
            frozenset({tool_name}),
        )

    def test_server_config_normalizes_allowlisted_email_and_hides_secrets(self) -> None:
        selected = config()
        self.assertEqual(selected.allowed_emails, frozenset({"alice@example.test"}))
        self.assertNotIn("secret-value", repr(selected))
        self.assertNotIn("s" * 40, repr(selected))
        self.assertTrue(selected.google_enabled)
        self.assertFalse(selected.bearer_enabled)

    def test_bearer_only_http_requires_explicit_loopback_opt_in_and_hides_digest(self) -> None:
        selected = bearer_config()
        self.assertEqual(selected.bearer_username, "alice@example.test")
        self.assertNotIn(
            hashlib.sha256(b"test_token-0.123456789012345678901234567890").hexdigest(),
            repr(selected),
        )
        with self.assertRaisesRegex(ValueError, "at least one"):
            config(google_enabled=False)
        with self.assertRaisesRegex(ValueError, "native TLS or explicit HTTP opt-in"):
            bearer_config(
                base_url="https://mcp.example.test",
                allow_bearer_http=False,
            )
        with self.assertRaisesRegex(ValueError, "loopback HTTP opt-in"):
            bearer_config(
                base_url="http://mcp.example.test",
            )

    def test_bearer_token_syntax_is_bounded_and_interoperable(self) -> None:
        token = "A_test.token-0123456789+/0123456789=="
        self.assertEqual(
            bearer_token_digest(token),
            hashlib.sha256(token.encode("ascii")).digest(),
        )
        minimum_length_token = "x" * 32
        self.assertEqual(
            bearer_token_digest(minimum_length_token),
            hashlib.sha256(minimum_length_token.encode("ascii")).digest(),
        )
        for invalid in (
            "",
            "x" * 31,
            "has spaces",
            "non-ascii-\u2603",
            "x" * 4097,
        ):
            with self.subTest(length=len(invalid)), self.assertRaises(ValueError):
                bearer_token_digest(invalid)

    def test_transport_must_bind_loopback_and_use_a_valid_path(self) -> None:
        with self.assertRaisesRegex(ValueError, "loopback"):
            MCPTransportConfig(host="0.0.0.0")
        with self.assertRaisesRegex(ValueError, "absolute URL path"):
            MCPTransportConfig(path="//external.example/mcp")
        self.assertEqual(MCPTransportConfig(host="::1").host, "::1")
        with self.assertRaisesRegex(ValueError, "both tls_certfile and tls_keyfile"):
            MCPTransportConfig(tls_certfile=Path("/tmp/server.crt"))

    def test_redirect_wildcards_are_limited_to_local_clients(self) -> None:
        with self.assertRaisesRegex(ValueError, "wildcard"):
            config(allowed_redirect_uris=("https://*.example.test/callback",))
        with self.assertRaisesRegex(ValueError, "unique"):
            config(
                allowed_redirect_uris=(
                    "https://client.example.test/callback",
                    "https://client.example.test/callback",
                )
            )

    def test_semantic_and_vector_tool_prerequisites_are_checked(self) -> None:
        with self.assertRaisesRegex(ValueError, "embedding_space"):
            tool_selection(config(enabled_tools=frozenset({"vector_search"})))
        with self.assertRaisesRegex(ValueError, "query embedding provider"):
            tool_selection(
                config(
                    enabled_tools=frozenset({"semantic_search"}),
                    embedding_space="demo-space",
                )
            )
        selected = tool_selection(
            config(
                enabled_tools=frozenset({"semantic_search", "vector_search"}),
                embedding_space="demo-space",
                query_embedding_available=True,
            )
        )
        self.assertEqual(
            selected.enabled_tools,
            frozenset({"semantic_search", "vector_search"}),
        )

    def test_unknown_tools_and_untrusted_bind_addresses_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown tools"):
            config(enabled_tools=frozenset({"get_file"}))
        with self.assertRaisesRegex(ValueError, "loopback"):
            config(transport=MCPTransportConfig(host="192.0.2.1"))


if __name__ == "__main__":
    unittest.main()
