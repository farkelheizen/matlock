from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client
from matlock_cli import ConfigurationError, build_services, load_config
from matlock_db import DatabaseConfig, RepositoryError, initialize_repository
from matlock_history import HistoryError
from matlock_models import SearchRequest
from matlock_text import EmbeddingUnavailable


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

    def test_explicit_lexical_mode_starts_selected_tools_without_embedding_runtime(self) -> None:
        token = "test_token-0.123456789012345678901234567890"
        self.config_path.write_text(
            f'[vault]\nroot = "{self.vault_root}"\nvault_id = "{self.vault_id}"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[auth]\ntrusted_local = false\n"
            '[auth.users]\n"alice@example.test" = ["reader"]\n'
            "[mcp]\nenabled = true\ngoogle_enabled = false\nbearer_enabled = true\n"
            'bearer_username = "alice@example.test"\nallow_bearer_http = true\n'
            'base_url = "http://127.0.0.1:8081"\n'
            'enabled_tools = ["vector_search", "semantic_search", "hybrid_knowledge_search"]\n'
            "[embedding]\nenabled = false\n",
            encoding="utf-8",
        )
        config = load_config(
            self.config_path,
            env={"MATLOCK_MCP_BEARER_TOKEN": token},
        )
        self.database_path.unlink()
        repository = initialize_repository(config.database_config(self.vault_id))
        repository.close()

        with patch(
            "matlock_cli.services.create_embedder",
            side_effect=AssertionError("lexical mode must not initialize an embedder"),
        ):
            with build_services(config, include_mcp=True) as services:
                self.assertIsNone(services.embedder)
                self.assertFalse(services.vault.embedding_enabled)

                async def list_tools() -> set[str]:
                    assert services.mcp_server is not None
                    async with Client(services.mcp_server) as client:
                        return {tool.name for tool in await client.list_tools()}

                self.assertEqual(
                    asyncio.run(list_tools()),
                    {"vector_search", "semantic_search", "hybrid_knowledge_search"},
                )
        log_file = self.base / ".matlock" / "logs" / "mcp-access.jsonl"
        self.assertTrue(log_file.is_file())
        log_file.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private file"):
            build_services(config, include_mcp=True)

    def test_neural_initialization_failure_remains_an_error(self) -> None:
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
            side_effect=EmbeddingUnavailable("model unavailable"),
        ):
            with self.assertRaisesRegex(EmbeddingUnavailable, "model unavailable"):
                build_services(config)


if __name__ == "__main__":
    unittest.main()
