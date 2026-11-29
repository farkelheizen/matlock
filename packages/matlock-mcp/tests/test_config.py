from __future__ import annotations

import unittest
from pathlib import Path

from matlock_mcp import MCPServerConfig, MCPTransportConfig, tool_selection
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
