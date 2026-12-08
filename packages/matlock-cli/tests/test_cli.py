from __future__ import annotations

import asyncio
import base64
import getpass
import hashlib
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from matlock_cli import main
from matlock_cli.cli import _parser, _search_request
from matlock_cli.config import load_config
from matlock_db import DatabaseConfig, initialize_repository, open_repository
from matlock_mcp import provision_local_account


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.config = self.base / "matlock.toml"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def write_config(self, content: str) -> None:
        self.config.write_text(content, encoding="utf-8")

    def invoke(self, *arguments: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=True),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            result = main(["--config", str(self.config), *arguments])
        return result, stdout.getvalue(), stderr.getvalue()

    def test_version_exits_without_loading_configuration(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("matlock_cli.cli.load_config") as load_config,
            self.assertRaises(SystemExit) as exit_context,
        ):
            main(["--config", str(self.config), "--version"])

        self.assertEqual(exit_context.exception.code, 0)
        self.assertEqual(stdout.getvalue(), f"matlock {version('matlock-cli')}\n")
        self.assertEqual(stderr.getvalue(), "")
        load_config.assert_not_called()

    def test_document_write_commands_use_versions_and_cli_history(self) -> None:
        database = self.base / "index.sqlite3"
        repository = initialize_repository(DatabaseConfig(database, "write-vault"))
        repository.close()
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "write-vault"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[auth]\ntrusted_local = true\n"
        )
        note = self.vault / "note.md"
        note.write_bytes(b"---\na: 1\n---\noriginal\r\n")
        self.assertEqual(self.invoke("ingest", "--once")[0], 0)
        original = hashlib.sha256(note.read_bytes()).hexdigest()
        metadata = self.base / "metadata.json"
        metadata.write_text('{"a":2,"nullable":null}')
        result, output, error = self.invoke(
            "put-document-metadata", "note.md", "--expected-version", original,
            "--format", "json", "--file", str(metadata),
        )
        self.assertEqual(result, 0, error)
        updated = json.loads(output)
        self.assertFalse(updated["created"])
        self.assertTrue(note.read_bytes().endswith(b"original\r\n"))
        result, _, _ = self.invoke(
            "put-document-metadata", "note.md", "--expected-version", original,
            "--format", "json", "--file", str(metadata),
        )
        self.assertNotEqual(result, 0)
        result, output, error = self.invoke("history", "--source", "cli")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["events"][0]["before_sha256"], original)
        body = self.base / "body.md"
        body.write_bytes(b"---\r\nliteral\r\n")
        result, output, error = self.invoke(
            "put-document-body", "new.md", "--create", "--literal", "--file", str(body)
        )
        self.assertEqual(result, 0, error)
        self.assertTrue(json.loads(output)["created"])
        self.assertTrue((self.vault / "new.md").read_bytes().endswith(body.read_bytes()))

    def test_document_write_requires_trusted_local_before_reading_input(self) -> None:
        self.write_config('[vault]\nroot = "vault"\n')
        result, _, error = self.invoke(
            "put-document-body", "new.md", "--create", "--file", str(self.base / "missing")
        )
        self.assertEqual(result, 2)
        self.assertIn("trusted_local", error)

    def test_init_creates_parent_and_stores_generated_vault_id_without_auth_config(self) -> None:
        database = self.base / ".matlock" / "index.sqlite3"
        self.write_config('[vault]\nroot = "vault"\n[database]\npath = ".matlock/index.sqlite3"\n')

        result, output, error = self.invoke("init")

        self.assertEqual(result, 0, error)
        payload = json.loads(output)
        self.assertEqual(payload["status"], "initialized")
        repository = open_repository(DatabaseConfig(database, payload["vault_id"]))
        try:
            self.assertEqual(repository.get_vault_id(), payload["vault_id"])
        finally:
            repository.close()

    def test_check_config_validates_and_emits_json_without_opening_the_database(self) -> None:
        self.write_config('[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n')

        result, output, error = self.invoke("check-config")

        self.assertEqual(result, 0, error)
        payload = json.loads(output)
        self.assertEqual(payload["status"], "valid")
        self.assertEqual(payload["vault_root"], str(self.vault.resolve()))
        self.assertFalse((self.base / ".matlock" / "index.sqlite3").exists())

    def test_ingest_watch_dispatches_without_blocking_the_command_test(self) -> None:
        database = self.base / "index.sqlite3"
        repository = initialize_repository(DatabaseConfig(database, "watch-vault"))
        repository.close()
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "watch-vault"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[auth]\ntrusted_local = true\n"
        )

        with patch("matlock_cli.cli._run_watcher") as run_watcher:
            result, _, error = self.invoke("ingest", "--watch")

        self.assertEqual(result, 0, error)
        run_watcher.assert_called_once()

    def test_mcp_command_composes_and_starts_without_network_access(self) -> None:
        database = self.base / "index.sqlite3"
        repository = initialize_repository(DatabaseConfig(database, "mcp-vault"))
        repository.close()
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "mcp-vault"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[mcp]\nenabled = true\n"
            'base_url = "https://matlock.example.test"\n'
            'google_client_id = "client-id"\n'
            'allowed_emails = ["user@example.test"]\n'
            'allowed_redirect_uris = ["https://matlock.example.test/oauth/callback"]\n'
            'enabled_tools = ["metadata_search"]\n'
            '[auth.users]\n"user@example.test" = ["reader"]\n'
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        environment = {
            "MATLOCK_GOOGLE_CLIENT_SECRET": "fake-oauth-client-secret",
            "MATLOCK_MCP_SIGNING_KEY": "test-signing-key-with-at-least-32-bytes",
        }

        with (
            patch.dict(os.environ, environment, clear=True),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("matlock_cli.cli.run_server") as run_server,
        ):
            result = main(["--config", str(self.config), "mcp"])

        self.assertEqual(result, 0, stderr.getvalue())
        run_server.assert_called_once()

    def test_local_oauth_account_and_listener_without_google_credentials(self) -> None:
        repository = initialize_repository(DatabaseConfig(self.base / "index.sqlite3", "test"))
        repository.close()
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "test"\n'
            '[database]\npath = "index.sqlite3"\n'
            '[auth.users]\n"alice@example.test" = ["reader"]\n'
            '[mcp]\nenabled = true\ngoogle_enabled = false\n'
            '[mcp.local]\nenabled = true\ncredential_file = "accounts.json"\n'
            'allowed_redirect_uris = ["http://127.0.0.1:*/callback"]\n'
        )
        result, _, error = self.invoke("check-config")
        self.assertEqual(result, 0, error)
        with patch("matlock_cli.cli.getpass.getpass", return_value="not-a-real-password"):
            result, output, error = self.invoke("local-oauth-account", "ALICE@example.test")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["user_name"], "alice@example.test")
        credentials = self.base / "accounts.json"
        self.assertNotIn("not-a-real-password", credentials.read_text())
        self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
        with patch("matlock_cli.cli.run_local_listeners") as run_listeners:
            result, _, error = self.invoke("mcp")
        self.assertEqual(result, 0, error)
        run_listeners.assert_called_once()
        result, output, error = self.invoke("local-oauth-account", "alice@example.test", "--delete")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["status"], "removed")
        self.assertNotIn("alice@example.test", credentials.read_text())

    def test_local_oauth_account_requires_mapped_user_and_private_matching_passwords(self) -> None:
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "test"\n'
            '[auth.users]\nalice = ["reader"]\n'
            '[mcp]\nenabled = true\ngoogle_enabled = false\n'
            '[mcp.local]\nenabled = true\ncredential_file = "accounts.json"\n'
            'allowed_redirect_uris = ["http://127.0.0.1:*/callback"]\n'
        )
        with patch("matlock_cli.cli.getpass.getpass") as password:
            result, _, error = self.invoke("local-oauth-account", "other")
            self.assertEqual(result, 2)
            self.assertIn("auth.users", error)
            password.assert_not_called()
        with patch("matlock_cli.cli.getpass.getpass", side_effect=["password-one", "password-two"]):
            result, _, error = self.invoke("local-oauth-account", "alice")
            self.assertEqual(result, 2)
            self.assertIn("do not match", error)
        with patch("matlock_cli.cli.getpass.getpass", side_effect=getpass.GetPassWarning()):
            result, _, error = self.invoke("local-oauth-account", "alice")
            self.assertEqual(result, 2)
            self.assertIn("private interactive terminal", error)
        self.assertFalse((self.base / "accounts.json").exists())

    def test_real_local_oauth_listener_and_vault_acl(self) -> None:
        repository = initialize_repository(DatabaseConfig(self.base / "index.sqlite3", "test"))
        repository.close()
        (self.vault / "allowed").mkdir()
        (self.vault / "private").mkdir()
        (self.vault / "allowed" / "note.md").write_text("# Allowed\nfictional content\n")
        (self.vault / "private" / "note.md").write_text("# Private\nfictional content\n")
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "test"\n'
            '[database]\npath = "index.sqlite3"\n[auth]\ntrusted_local = true\n'
        )
        result, _, error = self.invoke("ingest", "--once")
        self.assertEqual(result, 0, error)
        provision_local_account(self.base / "accounts.json", "alice", "not-a-real-password")
        with socket.socket() as first, socket.socket() as second:
            first.bind(("127.0.0.1", 0))
            second.bind(("127.0.0.1", 0))
            local_port, google_port = first.getsockname()[1], second.getsockname()[1]
        base = f"http://127.0.0.1:{local_port}"
        callback = "http://127.0.0.1:9000/callback"
        verifier = "a" * 43
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")

        for google_enabled in (False, True):
            with self.subTest(google_enabled=google_enabled):
                google_settings = (
                    'base_url = "https://mcp.example.test"\n'
                    'google_client_id = "fictional-client"\n'
                    'allowed_emails = ["alice@example.test"]\n'
                    f'allowed_redirect_uris = ["{callback}"]\n'
                    if google_enabled else ""
                )
                self.write_config(
                    '[vault]\nroot = "vault"\nvault_id = "test"\n'
                    '[database]\npath = "index.sqlite3"\n'
                    '[auth.users]\nalice = ["reader"]\n'
                    '[[auth.rules]]\nsubject = "role:reader"\n'
                    'actions = ["search", "read"]\neffect = "allow"\n'
                    'path_prefix = "allowed"\n'
                    f'[mcp]\nenabled = true\ngoogle_enabled = {str(google_enabled).lower()}\n'
                    'enabled_tools = ["metadata_search", "get_document"]\n'
                    f'{google_settings}'
                    f'[mcp.transport]\nport = {google_port}\n'
                    f'[mcp.local]\nenabled = true\nport = {local_port}\n'
                    'credential_file = "accounts.json"\n'
                    f'allowed_redirect_uris = ["{callback}"]\n'
                )
                env = {"PATH": os.defpath}
                if google_enabled:
                    env.update(
                        MATLOCK_GOOGLE_CLIENT_SECRET="fictional-secret",
                        MATLOCK_MCP_SIGNING_KEY="s" * 40,
                    )
                process = subprocess.Popen(
                    [sys.executable, "-m", "matlock_cli", "--config", str(self.config), "mcp"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )

                async def exercise(process: subprocess.Popen[bytes], google_enabled: bool) -> None:
                    async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
                        for _ in range(100):
                            if process.poll() is not None:
                                self.fail("MCP process exited during startup")
                            try:
                                discovery = await client.get(
                                    "/.well-known/oauth-authorization-server"
                                )
                                if discovery.status_code == 200:
                                    break
                            except httpx.ConnectError:
                                pass
                            await asyncio.sleep(0.05)
                        else:
                            self.fail("MCP listener did not become ready")
                        registration = await client.post(
                            "/register",
                            json={
                                "redirect_uris": [callback],
                                "token_endpoint_auth_method": "none",
                                "grant_types": ["authorization_code", "refresh_token"],
                                "response_types": ["code"],
                            },
                        )
                        self.assertEqual(registration.status_code, 201, registration.text)
                        client_id = registration.json()["client_id"]
                        authorization = await client.get(
                            "/authorize",
                            params={
                                "response_type": "code", "client_id": client_id,
                                "redirect_uri": callback, "code_challenge": challenge,
                                "code_challenge_method": "S256", "resource": base + "/mcp",
                            },
                        )
                        self.assertEqual(authorization.status_code, 302)
                        page = await client.get(authorization.headers["location"])
                        fields = dict(
                            re.findall(r'name="(transaction|csrf)" value="([^"]+)"', page.text)
                        )
                        login = await client.post(
                            "/local-login",
                            data={**fields, "username": "alice", "password": "not-a-real-password"},
                            headers={"Origin": base},
                        )
                        self.assertEqual(login.status_code, 303)
                        code = parse_qs(urlsplit(login.headers["location"]).query)["code"][0]
                        response = await client.post(
                            "/token",
                            data={
                                "grant_type": "authorization_code", "client_id": client_id,
                                "code": code, "redirect_uri": callback, "code_verifier": verifier,
                                "resource": base + "/mcp",
                            },
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        token = response.json()["access_token"]
                        transport = StreamableHttpTransport(
                            base + "/mcp", headers={"Authorization": f"Bearer {token}"}
                        )
                        async with Client(transport) as mcp_client:
                            found = await mcp_client.call_tool_mcp("metadata_search", {})
                            self.assertFalse(found.isError)
                            assert found.structuredContent is not None
                            self.assertEqual(found.structuredContent["total_count"], 1)
                            allowed = await mcp_client.call_tool_mcp(
                                "get_document", {"path": "allowed/note.md"}
                            )
                            denied = await mcp_client.call_tool_mcp(
                                "get_document", {"path": "private/note.md"}
                            )
                            self.assertFalse(allowed.isError)
                            self.assertTrue(denied.isError)
                        if google_enabled:
                            public = await client.post(
                                f"http://127.0.0.1:{google_port}/mcp",
                                headers={"Authorization": f"Bearer {token}"},
                                json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {}},
                            )
                            self.assertEqual(public.status_code, 401)
                        else:
                            with self.assertRaises(httpx.ConnectError):
                                await client.get(f"http://127.0.0.1:{google_port}/mcp")

                try:
                    asyncio.run(exercise(process, google_enabled))
                finally:
                    if process.poll() is None:
                        process.terminate()
                    try:
                        _, stderr = process.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        _, stderr = process.communicate(timeout=10)
                        self.fail("MCP process did not stop: " + stderr.decode(errors="replace"))

    def test_cli_init_ingest_search_and_scan_use_one_synthetic_vault(self) -> None:
        self.write_config('[vault]\nroot = "vault"\n[database]\npath = "index.sqlite3"\n')
        result, output, error = self.invoke("init")
        self.assertEqual(result, 0, error)
        vault_id = json.loads(output)["vault_id"]
        (self.vault / "note.md").write_text(
            '# Comet\nbright sparkle, api_key = "not-a-real-secret-value-1234"\n',
            encoding="utf-8",
        )
        self.write_config(
            f'[vault]\nroot = "vault"\nvault_id = "{vault_id}"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[auth]\ntrusted_local = true\n"
        )

        result, output, error = self.invoke("ingest", "--once")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["processed"], 1)

        result, output, error = self.invoke("search", "sparkle", "--mode", "fts")
        self.assertEqual(result, 0, error)
        search_result = json.loads(output)
        self.assertEqual(search_result["total_count"], 1)
        self.assertEqual(search_result["candidates"][0]["document"]["path"], "note.md")

        result, output, error = self.invoke("search", "sparkle", "--path-pattern", "other/*.md")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["total_count"], 0)
        result, output, error = self.invoke(
            "search", "--mode", "metadata", "--path-pattern", "*.md"
        )
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["total_count"], 1)
        result, _, error = self.invoke("search", "--mode", "metadata", "--path-pattern", "")
        self.assertNotEqual(result, 0)
        self.assertIn("path must be a non-empty string", error)
        result, _, error = self.invoke(
            "search", "--mode", "metadata", "--path-pattern", "*", "--path-pattern", "**"
        )
        self.assertNotEqual(result, 0)
        self.assertIn("only once", error)

        result, output, error = self.invoke("scan")
        self.assertEqual(result, 0, error)
        scan_report = json.loads(output)
        self.assertEqual(scan_report["evaluated"], 2)

    def test_path_pattern_is_passed_for_every_search_mode(self) -> None:
        self.write_config('[vault]\nroot = "vault"\n[auth]\ntrusted_local = true\n')
        config = load_config(self.config, env={})
        for mode in ("metadata", "fts", "vector", "semantic", "hybrid"):
            arguments = ["search", "query", "--mode", mode, "--path-pattern", "notes/**/*.md"]
            if mode == "vector":
                arguments += ["--vector", "1", "--embedding-space", "test"]
            with self.subTest(mode=mode):
                request = _search_request(_parser().parse_args(arguments), config)
                self.assertEqual(request.path_pattern, "notes/**/*.md")

    def test_history_diff_restore_and_prune_commands_replay_offline(self) -> None:
        database = self.base / "index.sqlite3"
        repository = initialize_repository(DatabaseConfig(database, "history-vault"))
        repository.close()
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "history-vault"\n'
            '[database]\npath = "index.sqlite3"\n'
            "[auth]\ntrusted_local = true\n"
        )
        note = self.vault / "note.md"
        original = b"# Original\nrestorable comet\n"
        changed = b"# Changed\ncurrent asteroid\n"
        note.write_bytes(original)

        result, output, error = self.invoke("ingest", "--once")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["processed"], 1)
        note.write_bytes(changed)
        result, output, error = self.invoke("ingest", "--once")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["processed"], 1)

        result, output, error = self.invoke("history", "--path", "note.md")
        self.assertEqual(result, 0, error)
        history = json.loads(output)
        self.assertEqual(history["count"], 2)
        original_sha = hashlib.sha256(original).hexdigest()
        changed_sha = hashlib.sha256(changed).hexdigest()
        self.assertEqual(
            [event["snapshot_sha256"] for event in history["events"]],
            [original_sha, changed_sha],
        )

        result, output, error = self.invoke("diff", original_sha, changed_sha)
        self.assertEqual(result, 0, error)
        difference = json.loads(output)["diff"]
        self.assertIn("-restorable comet", difference)
        self.assertIn("+current asteroid", difference)

        result, _, error = self.invoke("restore", "note.md", original_sha)
        self.assertEqual(result, 2)
        self.assertIn("--confirm", error)
        self.assertEqual(note.read_bytes(), changed)

        result, output, error = self.invoke("restore", "note.md", original_sha, "--confirm")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["version"], original_sha)
        self.assertEqual(note.read_bytes(), original)
        result, output, error = self.invoke("search", "restorable", "--mode", "fts")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["total_count"], 1)

        result, output, error = self.invoke("history", "--source", "restore")
        self.assertEqual(result, 0, error)
        restore_events = json.loads(output)["events"]
        self.assertEqual(len(restore_events), 1)
        self.assertEqual(restore_events[0]["restored_from_sha256"], original_sha)

        result, output, error = self.invoke("compact-prune", "--dry-run")
        self.assertEqual(result, 0, error)
        self.assertTrue(json.loads(output)["dry_run"])

    def test_history_commands_require_explicit_trusted_local_access(self) -> None:
        self.write_config('[vault]\nroot = "vault"\n')
        digest = "a" * 64

        commands = (
            ("history",),
            ("diff", digest, digest),
            ("restore", "note.md", digest, "--confirm"),
            ("compact-prune", "--dry-run"),
        )
        for command in commands:
            with self.subTest(command=command[0]):
                result, output, error = self.invoke(*command)

                self.assertEqual(result, 2)
                self.assertEqual(output, "")
                self.assertIn("auth.trusted_local=true", error)
                self.assertFalse((self.base / ".matlock" / "history").exists())

    def test_clone_reassignment_requires_confirmation(self) -> None:
        database = self.base / "index.sqlite3"
        repository = open_repository(_initialize_database(database, "original-vault"))
        repository.close()
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "new-vault"\n[database]\npath = "index.sqlite3"\n'
        )

        result, _, error = self.invoke("init")
        self.assertEqual(result, 2)
        self.assertIn("does not match", error)

        result, output, error = self.invoke("init", "--reassign-clone")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["vault_id"], "new-vault")
        rebound = open_repository(DatabaseConfig(database, "new-vault"))
        rebound.close()

    def test_legacy_binding_requires_explicit_confirmation(self) -> None:
        database = self.base / "legacy.sqlite3"
        repository = open_repository(_initialize_database(database, "old-vault"))
        repository.close()
        with sqlite3.connect(database) as connection:
            connection.execute("DELETE FROM database_metadata WHERE key='vault_id'")
        self.write_config(
            '[vault]\nroot = "vault"\nvault_id = "legacy-vault"\n'
            '[database]\npath = "legacy.sqlite3"\n'
        )

        result, _, error = self.invoke("init")
        self.assertEqual(result, 2)
        self.assertIn("requires --confirm-legacy-index", error)

        result, output, error = self.invoke("init", "--confirm-legacy-index")
        self.assertEqual(result, 0, error)
        self.assertEqual(json.loads(output)["vault_id"], "legacy-vault")


def _initialize_database(path: Path, vault_id: str) -> DatabaseConfig:
    config = DatabaseConfig(path, vault_id)
    initialized = initialize_repository(config)
    initialized.close()
    return config


if __name__ == "__main__":
    unittest.main()
