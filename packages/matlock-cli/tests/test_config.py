from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from matlock_cli import (
    ConfigurationError,
    load_config,
    parse_cli_overrides,
    resolve_config_path,
)
from matlock_cli.cli import _write_json


class ConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.config_path = self.base / "matlock.toml"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def write_config(self, content: str) -> None:
        self.config_path.write_text(content, encoding="utf-8")

    def bearer_config(self, *, extra_mcp: str = "", base_url: str = "http://127.0.0.1:8081") -> str:
        return (
            f'[vault]\nroot = "{self.vault}"\nvault_id = "test-vault"\n'
            "[auth]\ntrusted_local = false\n"
            '[auth.users]\n"alice@example.test" = ["reader"]\n'
            "[mcp]\nenabled = true\ngoogle_enabled = false\nbearer_enabled = true\n"
            'bearer_username = "alice@example.test"\nallow_bearer_http = true\n'
            f'base_url = "{base_url}"\n{extra_mcp}'
        )

    def test_mcp_path_logging_requires_explicit_boolean_opt_in(self) -> None:
        token = "test_token-0.123456789012345678901234567890"
        for setting, expected in (("", False), ("log_paths = true\n", True)):
            with self.subTest(setting=setting):
                self.write_config(self.bearer_config(extra_mcp=setting))
                config = load_config(self.config_path, env={"MATLOCK_MCP_BEARER_TOKEN": token})
                assert config.mcp is not None
                self.assertEqual(config.mcp.log_paths, expected)
        self.write_config(self.bearer_config(extra_mcp='log_paths = "yes"\n'))
        with self.assertRaises(ConfigurationError):
            load_config(self.config_path, env={"MATLOCK_MCP_BEARER_TOKEN": token})

    def test_config_path_precedence_and_relative_resolution(self) -> None:
        cwd = self.base / "working"
        cwd.mkdir()
        explicit = self.base / "explicit.toml"
        selected = resolve_config_path("../explicit.toml", {"MATLOCK_CONFIG": "env.toml"}, cwd=cwd)
        self.assertEqual(selected, explicit.resolve())
        self.assertEqual(
            resolve_config_path(None, {"MATLOCK_CONFIG": "env.toml"}, cwd=cwd),
            (cwd / "env.toml").resolve(),
        )
        self.assertEqual(
            resolve_config_path(None, {}, cwd=cwd),
            (cwd / "matlock.toml").resolve(),
        )
        with self.assertRaises(ConfigurationError):
            resolve_config_path(None, {"MATLOCK_CONFIG": ""}, cwd=cwd)

    def test_cli_overrides_toml_and_paths_are_config_relative(self) -> None:
        relative_vault = self.base / "relative-vault"
        relative_vault.mkdir()
        self.write_config(
            '[vault]\nroot = "relative-vault"\n'
            "[auth]\ntrusted_local = true\n"
            "[ingest]\nfile_attempts = 2\n"
        )
        config = load_config(
            self.config_path,
            env={},
            overrides={"ingest.file_attempts": 4},
        )
        self.assertEqual(config.vault.root, relative_vault.resolve())
        self.assertEqual(config.ingest.file_attempts, 4)
        self.assertEqual(config.database.path, (self.base / ".matlock/index.sqlite3").resolve())

    def test_explicit_embedding_false_wins_but_omission_keeps_legacy_inference(self) -> None:
        token = "test_token-0.123456789012345678901234567890"
        selected_tool = 'enabled_tools = ["hybrid_knowledge_search"]\n'
        self.write_config(
            self.bearer_config(extra_mcp=selected_tool)
            + "\n[embedding]\nenabled = false\n"
        )
        lexical = load_config(
            self.config_path,
            env={"MATLOCK_MCP_BEARER_TOKEN": token},
        )
        self.assertIsNone(lexical.embedding)
        assert lexical.mcp is not None
        self.assertIn("hybrid_knowledge_search", lexical.mcp.enabled_tools)
        self.assertFalse(lexical.mcp.query_embedding_available)

        self.write_config(self.bearer_config(extra_mcp=selected_tool))
        legacy = load_config(
            self.config_path,
            env={"MATLOCK_MCP_BEARER_TOKEN": token},
        )
        self.assertIsNotNone(legacy.embedding)
        assert legacy.mcp is not None
        self.assertTrue(legacy.mcp.query_embedding_available)

    def test_state_and_history_defaults_and_validation(self) -> None:
        self.write_config('[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n')
        config = load_config(self.config_path, env={})
        self.assertEqual(config.state.directory, (self.base / ".matlock").resolve())
        self.assertEqual(config.history.snapshot_failure_policy, "best_effort")
        self.assertEqual(config.history.min_snapshot_age_days, 14)
        self.assertEqual(config.history.min_versions_per_path, 5)
        self.assertEqual(config.database.path, (self.base / ".matlock/index.sqlite3").resolve())

        self.write_config(
            '[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n'
            '[state]\ndir = "private-state"\n'
            '[history]\nsnapshot_failure_policy = "fail_closed"\n'
            "min_snapshot_age_days = 21\nmin_versions_per_path = 8\n"
        )
        configured = load_config(self.config_path, env={})
        self.assertEqual(configured.state.directory, (self.base / "private-state").resolve())
        self.assertEqual(configured.history.snapshot_failure_policy, "fail_closed")
        self.assertEqual(configured.history.min_snapshot_age_days, 21)
        self.assertEqual(configured.history.min_versions_per_path, 8)

        self.write_config(
            '[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n'
            '[history]\nsnapshot_failure_policy = "ignore"\n'
        )
        with self.assertRaisesRegex(ConfigurationError, "snapshot_failure_policy"):
            load_config(self.config_path, env={})

    def test_environment_overrides_toml_and_records_confirmation(self) -> None:
        other_vault = self.base / "environment-vault"
        other_vault.mkdir()
        self.write_config('[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n')
        config = load_config(
            self.config_path,
            env={
                "MATLOCK_SECOND_BRAIN_ROOT": str(other_vault),
                "MATLOCK_INDEX_VAULT_ATTESTED": "true",
            },
        )
        self.assertEqual(config.vault.root, other_vault.resolve())
        self.assertTrue(config.legacy_binding_confirmed)

    def test_cli_override_parser_preserves_dotted_keys(self) -> None:
        overrides = parse_cli_overrides(["ingest.file_attempts=5", "vault.vault_id='new-id'"])
        self.assertEqual(overrides, {"ingest.file_attempts": 5, "vault.vault_id": "new-id"})
        with self.assertRaises(ConfigurationError):
            parse_cli_overrides(["ingest.file_attempts="])

    def test_missing_default_config_uses_explicit_local_mode_and_root(self) -> None:
        config = load_config(
            env={
                "MATLOCK_SECOND_BRAIN_ROOT": str(self.vault),
            },
            overrides={"auth.trusted_local": True},
        )
        self.assertEqual(config.vault.root, self.vault.resolve())
        self.assertTrue(config.auth.trusted_local)

    def test_rejects_unknown_keys_and_toml_secrets(self) -> None:
        self.write_config('[vault]\nroot = "vault"\nunknown = true\n[auth]\ntrusted_local = true\n')
        with self.assertRaisesRegex(ConfigurationError, "Unknown key"):
            load_config(self.config_path, env={})
        self.write_config(
            '[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n'
            '[mcp]\ngoogle_client_secret = "do-not-report-this-value"\n'
        )
        with self.assertRaises(ConfigurationError) as raised:
            load_config(self.config_path, env={})
        self.assertNotIn("do-not-report-this-value", str(raised.exception))

    def test_rejects_removed_config_variable_and_empty_environment_values(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "MATLOCK_MCP_CONFIG"):
            load_config(self.config_path, env={"MATLOCK_MCP_CONFIG": "legacy.toml"})
        with self.assertRaisesRegex(ConfigurationError, "must not be empty"):
            load_config(
                self.config_path,
                env={"MATLOCK_SECOND_BRAIN_ROOT": ""},
                overrides={"auth.trusted_local": True},
            )
        with self.assertRaisesRegex(ConfigurationError, "must not be empty"):
            load_config(
                self.config_path,
                env={"MATLOCK_MCP_ENABLED_TOOLS": ""},
                overrides={"vault.root": str(self.vault), "auth.trusted_local": True},
            )

    def test_migrates_legacy_ingest_and_audit_tables(self) -> None:
        relative_vault = self.base / "legacy-vault"
        relative_vault.mkdir()
        self.write_config(
            '[ingest]\nvault_path = "legacy-vault"\ndatabase_path = "legacy.sqlite3"\n'
            "busy_timeout_ms = 2500\nretry_attempts = 5\n"
            "[audit]\nenabled = false\n"
        )
        config = load_config(self.config_path, env={}, overrides={"auth.trusted_local": True})
        self.assertEqual(config.vault.root, relative_vault.resolve())
        self.assertEqual(config.database.path, (self.base / "legacy.sqlite3").resolve())
        self.assertEqual(config.database.busy_timeout_ms, 2500)
        self.assertEqual(config.ingest.file_attempts, 5)
        self.assertFalse(config.scan.enabled)

    def test_rejects_relative_environment_root_and_unknown_mcp_transport_keys(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "absolute directory"):
            load_config(
                self.config_path,
                env={"MATLOCK_SECOND_BRAIN_ROOT": "vault"},
                overrides={"auth.trusted_local": True},
            )
        self.write_config("")
        self.write_config(
            '[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n'
            "[mcp.transport]\nunknown = true\n"
        )
        with self.assertRaisesRegex(ConfigurationError, "Unknown key"):
            load_config(self.config_path, env={})

    def test_bearer_only_config_needs_no_google_credentials_and_hides_digest(self) -> None:
        token = "test_token-0.123456789012345678901234567890"
        self.write_config(self.bearer_config())
        config = load_config(
            self.config_path,
            env={"MATLOCK_MCP_BEARER_TOKEN": token},
        )
        self.assertIsNone(config.auth.oidc)
        assert config.mcp is not None
        self.assertFalse(config.mcp.google_enabled)
        self.assertTrue(config.mcp.bearer_enabled)
        self.assertEqual(config.mcp.bearer_username, "alice@example.test")
        self.assertEqual(config.mcp.bearer_token_digest, hashlib.sha256(token.encode()).digest())
        self.assertNotIn(token, repr(config.mcp))

        output = io.StringIO()
        with redirect_stdout(output):
            _write_json(config.mcp)
        self.assertNotIn("bearer_token_digest", output.getvalue())
        self.assertNotIn(token, output.getvalue())

    def test_existing_google_configuration_defaults_to_google_only(self) -> None:
        self.write_config(
            f'[vault]\nroot = "{self.vault}"\nvault_id = "test-vault"\n'
            "[auth]\ntrusted_local = false\n"
            '[auth.users]\n"alice@example.test" = ["reader"]\n'
            "[mcp]\nenabled = true\nbase_url = \"https://mcp.example.test\"\n"
            'google_client_id = "client.apps.googleusercontent.com"\n'
            'allowed_emails = ["alice@example.test"]\n'
            'allowed_redirect_uris = ["https://client.example.test/callback"]\n'
        )
        config = load_config(
            self.config_path,
            env={
                "MATLOCK_GOOGLE_CLIENT_SECRET": "fictional-client-secret",
                "MATLOCK_MCP_SIGNING_KEY": "s" * 40,
            },
        )
        assert config.mcp is not None
        self.assertTrue(config.mcp.google_enabled)
        self.assertFalse(config.mcp.bearer_enabled)
        self.assertIsNotNone(config.auth.oidc)

    def test_bearer_config_fails_closed_for_missing_mapping_or_secret(self) -> None:
        self.write_config(self.bearer_config())
        with self.assertRaisesRegex(ConfigurationError, "environment variable"):
            load_config(self.config_path, env={})
        with self.assertRaises(ConfigurationError) as raised:
            load_config(
                self.config_path,
                env={"MATLOCK_MCP_BEARER_TOKEN": "invalid token with spaces"},
            )
        self.assertNotIn("invalid token with spaces", str(raised.exception))
        for token in ("", "x" * 4097, "non-ascii-\u2603"):
            with self.subTest(token_length=len(token)), self.assertRaises(
                ConfigurationError
            ):
                load_config(self.config_path, env={"MATLOCK_MCP_BEARER_TOKEN": token})

        self.write_config(
            self.bearer_config().replace(
                'bearer_username = "alice@example.test"',
                'bearer_username = "nobody@example.test"',
            )
        )
        with self.assertRaisesRegex(ConfigurationError, "configured \\[auth.users\\]"):
            load_config(
                self.config_path,
                env={"MATLOCK_MCP_BEARER_TOKEN": "test_token-0.123456789012345678901234567890"},
            )

    def test_bearer_secret_cannot_be_supplied_in_toml_and_google_default_remains_secure(
        self,
    ) -> None:
        self.write_config(
            self.bearer_config(extra_mcp='bearer_token = "do-not-accept-this"\n')
        )
        with self.assertRaisesRegex(ConfigurationError, "environment variables"):
            load_config(
                self.config_path,
                env={"MATLOCK_MCP_BEARER_TOKEN": "test_token-0.123456789012345678901234567890"},
            )


if __name__ == "__main__":
    unittest.main()
