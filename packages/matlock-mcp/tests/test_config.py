from __future__ import annotations

import unittest
from pathlib import Path

from matlock_mcp import MCPLocalOAuthConfig, MCPServerConfig, MCPTransportConfig, tool_selection
from matlock_mcp.config import ALL_TOOLS, DEFAULT_TOOLS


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


class MCPConfigTests(unittest.TestCase):
    def test_local_origin_and_listener_isolation(self) -> None:
        local = MCPLocalOAuthConfig(
            base_url="http://127.0.0.1:8082",
            credential_file=Path("/tmp/accounts.json"),
            state_dir=Path("/tmp/local-state"),
            allowed_redirect_uris=("http://127.0.0.1:*/callback",),
        )
        self.assertIs(config(local_oauth=local).local_oauth, local)
        with self.assertRaisesRegex(ValueError, "different ports"):
            config(local_oauth=local, transport=MCPTransportConfig(port=8082))
        with self.assertRaisesRegex(ValueError, "loopback listener origin"):
            MCPLocalOAuthConfig(
                base_url="http://attacker.example:8082",
                credential_file=local.credential_file,
                state_dir=local.state_dir,
                allowed_redirect_uris=local.allowed_redirect_uris,
            )

    def test_disabled_google_request_limit_does_not_limit_local_listener(self) -> None:
        local = MCPLocalOAuthConfig(
            base_url="http://127.0.0.1:8082",
            credential_file=Path("/tmp/accounts.json"),
            state_dir=Path("/tmp/local-state"),
            allowed_redirect_uris=("http://127.0.0.1:*/callback",),
            transport=MCPTransportConfig(port=8082, max_request_bytes=16384),
        )
        selected = config(
            google_enabled=False,
            local_oauth=local,
            transport=MCPTransportConfig(max_request_bytes=1024),
            max_argument_bytes=8192,
        )
        self.assertEqual(selected.max_argument_bytes, 8192)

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

    def test_transport_must_bind_loopback_and_use_a_valid_path(self) -> None:
        with self.assertRaisesRegex(ValueError, "loopback"):
            MCPTransportConfig(host="0.0.0.0")
        with self.assertRaisesRegex(ValueError, "absolute URL path"):
            MCPTransportConfig(path="//external.example/mcp")
        self.assertEqual(MCPTransportConfig(host="::1").host, "::1")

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

    def test_registration_only_redirects_must_be_exact_urls(self) -> None:
        values = {
            "base_url": "http://127.0.0.1:8082",
            "credential_file": Path("/tmp/accounts.json"),
            "state_dir": Path("/tmp/local-state"),
            "allowed_redirect_uris": ("http://127.0.0.1:*/callback",),
        }
        self.assertEqual(MCPLocalOAuthConfig(**values).registration_only_redirect_uris, ())
        for uri in ("http://127.0.0.1:*/callback", "https://*.example.test/callback", "not-a-url"):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                MCPLocalOAuthConfig(**values, registration_only_redirect_uris=(uri,))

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
