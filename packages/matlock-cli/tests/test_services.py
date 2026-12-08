from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from matlock_auth import InvalidToken, VerifiedIdentity
from matlock_cli import ConfigurationError, build_services, load_config
from matlock_db import DatabaseConfig, RepositoryError, initialize_repository
from matlock_history import HistoryError
from matlock_models import SearchRequest


class ServiceCompositionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.vault_root = self.base / "vault"
        self.vault_root.mkdir()
        self.config_path = self.base / "matlock.toml"
        self.vault_id = "matlock-test-vault"
        self.database_path = self.base / "index.sqlite3"
        repository = initialize_repository(DatabaseConfig(self.database_path, self.vault_id))
        repository.close()
        self.config_path.write_text(
            f'[vault]\nroot = "{self.vault_root}"\nvault_id = "{self.vault_id}"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[auth]\ntrusted_local = true\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_builds_managed_local_services_and_ingests_searchable_content(self) -> None:
        (self.vault_root / "note.md").write_text("# Comet\nbright sparkle\n", encoding="utf-8")
        config = load_config(self.config_path, env={})

        with build_services(config) as services:
            report = services.ingest.run_once()
            self.assertEqual(report.processed, 1)
            result = services.vault.search(
                SearchRequest(query="sparkle", mode="fts"),
            )
            self.assertEqual(result.total_count, 1)
            self.assertEqual(result.candidates[0].document.path, "note.md")
            self.assertIsNone(services.auth)
            self.assertIsNone(services.embedder)
            self.assertIsNone(services.mcp_server)
            self.assertEqual(
                services.history_store.root,
                str((self.base / ".matlock" / "history").resolve()),
            )

        with self.assertRaisesRegex(HistoryError, "closed"):
            list(services.history_store.iter_history())
        with self.assertRaisesRegex(RepositoryError, "closed"):
            services.repository.validate()

    def test_normal_composition_rejects_missing_vault_id(self) -> None:
        self.config_path.write_text(
            f'[vault]\nroot = "{self.vault_root}"\n[auth]\ntrusted_local = true\n',
            encoding="utf-8",
        )
        config = load_config(
            self.config_path,
            env={},
            overrides={"database.path": str(self.database_path)},
        )
        with self.assertRaisesRegex(ConfigurationError, "vault.vault_id is required"):
            build_services(config)

    def test_can_skip_optional_embedding_for_scan_composition(self) -> None:
        self.config_path.write_text(
            f'[vault]\nroot = "{self.vault_root}"\nvault_id = "{self.vault_id}"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[auth]\ntrusted_local = true\n"
            "[embedding]\nenabled = true\n",
            encoding="utf-8",
        )
        config = load_config(self.config_path, env={})
        self.database_path.unlink()
        repository = initialize_repository(config.database_config(self.vault_id))
        repository.close()

        with patch(
            "matlock_cli.services.create_embedder",
            side_effect=AssertionError("embedding runtime should not load"),
        ):
            with build_services(config, load_embedding=False) as services:
                self.assertIsNone(services.embedder)

    def test_local_oauth_composes_auth_without_google_verifier(self) -> None:
        self.config_path.write_text(
            f'[vault]\nroot = "{self.vault_root}"\nvault_id = "{self.vault_id}"\n'
            '[database]\npath = "index.sqlite3"\n'
            '[auth.users]\nalice = ["reader"]\n'
            '[mcp]\nenabled = true\ngoogle_enabled = false\n'
            '[mcp.local]\nenabled = true\ncredential_file = "accounts.json"\n'
            'allowed_redirect_uris = ["http://127.0.0.1:*/callback"]\n',
            encoding="utf-8",
        )
        config = load_config(self.config_path, env={})
        with build_services(config) as services:
            assert services.auth is not None
            identity = VerifiedIdentity("local", "alice", datetime.now(UTC) + timedelta(minutes=5))
            self.assertEqual(services.auth.resolve_verified_identity(identity).roles, {"reader"})
            with self.assertRaises(InvalidToken):
                services.auth.authenticate_bearer("unverified")
        with self.assertRaisesRegex(ValueError, "use run_local_listeners"):
            build_services(config, include_mcp=True)


if __name__ == "__main__":
    unittest.main()
