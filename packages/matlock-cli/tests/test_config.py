from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from matlock_cli import (
    ConfigurationError,
    load_config,
    parse_cli_overrides,
    resolve_config_path,
)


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

    def test_local_oauth_does_not_require_google_credentials(self) -> None:
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "test"\n'
            '[auth.users]\n"alice@example.test" = ["reader"]\n'
            '[mcp]\nenabled = true\ngoogle_enabled = false\n'
            '[mcp.local]\nenabled = true\ncredential_file = "accounts.json"\n'
            'allowed_redirect_uris = ["http://127.0.0.1:*/callback"]\n'
            'registration_only_redirect_uris = ["https://client.example.test/redirect"]\n'
        )
        selected = load_config(self.config_path, env={})
        assert selected.mcp is not None
        assert selected.mcp.local_oauth is not None
        self.assertFalse(selected.mcp.google_enabled)
        self.assertIsNone(selected.auth.oidc)
        self.assertEqual(selected.mcp.local_oauth.base_url, "http://127.0.0.1:8082")
        self.assertEqual(
            selected.mcp.local_oauth.registration_only_redirect_uris,
            ("https://client.example.test/redirect",),
        )
        self.assertEqual(
            selected.mcp.local_oauth.credential_file, self.base.resolve() / "accounts.json"
        )

    def test_mcp_requires_enabled_listener(self) -> None:
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "test"\n'
            '[auth.users]\n"alice@example.test" = ["reader"]\n'
            '[mcp]\nenabled = true\ngoogle_enabled = false\n'
        )
        with self.assertRaisesRegex(ValueError, "at least one MCP listener"):
            load_config(self.config_path, env={})

    def test_local_only_argument_limit_ignores_disabled_google_transport(self) -> None:
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "test"\n'
            '[auth.users]\nalice = ["reader"]\n'
            '[mcp]\nenabled = true\ngoogle_enabled = false\nmax_argument_bytes = 8192\n'
            '[mcp.transport]\nmax_request_bytes = 1024\n'
            '[mcp.local]\nenabled = true\ncredential_file = "accounts.json"\n'
            'max_request_bytes = 16384\n'
            'allowed_redirect_uris = ["http://127.0.0.1:*/callback"]\n'
        )
        selected = load_config(self.config_path, env={})
        assert selected.mcp is not None
        self.assertEqual(selected.mcp.max_argument_bytes, 8192)


if __name__ == "__main__":
    unittest.main()
