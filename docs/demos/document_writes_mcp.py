"""Synthetic in-process write example; authentication is intentionally simulated."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from matlock_auth import (
    ACLRule,
    AuthService,
    OIDCConfig,
    OIDCVerifier,
    PrincipalResolver,
    RuleEffect,
)
from matlock_db import DatabaseConfig, initialize_repository
from matlock_fs import VaultFS
from matlock_ingest import IngestPipeline
from matlock_mcp import ToolSelection, register_tools
from matlock_mcp.controls import current_principal
from matlock_models import Action, Principal
from matlock_vault import VaultService


async def demonstrate(server: FastMCP, ingest: IngestPipeline) -> None:
    async with Client(server) as client:
        original = (await client.call_tool("get_document", {"path": "note.md"})).structured_content
        assert original is not None
        print(json.dumps({"reviewed": original}, sort_keys=True))
        version = original["version"]
        result = await client.call_tool(
            "put_document_metadata",
            {"path": "note.md", "expected_version": version, "metadata_yaml": "tag: revised"},
        )
        print(json.dumps(result.structured_content, sort_keys=True))
        ingest.run_once()
        try:
            await client.call_tool(
                "put_document_body",
                {"path": "note.md", "body": "stale", "expected_version": version},
            )
        except ToolError:
            print("conflict: re-read and review")
        else:
            raise RuntimeError("expected stale-version conflict")
        reviewed = (await client.call_tool("get_document", {"path": "note.md"})).structured_content
        assert reviewed is not None
        print(json.dumps({"reviewed": reviewed}, sort_keys=True))
        result = await client.call_tool(
            "put_document_body",
            {
                "path": "note.md",
                "body": "---\ntag: embedded\n---\nNew body\n",
                "expected_version": reviewed["version"],
            },
        )
        print(json.dumps(result.structured_content, sort_keys=True))
        ingest.run_once()
        reviewed = (await client.call_tool("get_document", {"path": "note.md"})).structured_content
        assert reviewed is not None
        print(json.dumps({"reviewed": reviewed}, sort_keys=True))
        result = await client.call_tool(
            "put_document_body",
            {
                "path": "note.md",
                "body": "---\nliteral body\n",
                "literal": True,
                "expected_version": reviewed["version"],
            },
        )
        print(json.dumps(result.structured_content, sort_keys=True))
        ingest.run_once()
        final = (await client.call_tool("get_document", {"path": "note.md"})).structured_content
        print(json.dumps({"final": final}, sort_keys=True))


def main() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "vault").mkdir()
        (root / "vault" / "note.md").write_text("---\ntag: initial\n---\nOriginal\n")
        repository = initialize_repository(DatabaseConfig(root / "index.sqlite3", "demo"))
        try:
            with VaultFS(root / "vault") as filesystem:
                ingest = IngestPipeline(repository, filesystem)
                ingest.run_once()
                auth = AuthService(
                    OIDCVerifier(OIDCConfig(issuer="https://accounts.google.com", audience="demo")),
                    PrincipalResolver({"writer@example.test": {"writer"}}),
                    (
                        ACLRule(
                            "role:writer", frozenset({Action.READ, Action.WRITE}), RuleEffect.ALLOW
                        ),
                    ),
                )
                vault = VaultService(repository, filesystem, ingest.processing_fingerprint(), auth)
                server = FastMCP("write-demo", tasks=False)
                register_tools(
                    server, vault,
                    ToolSelection(frozenset({
                        "get_document", "put_document_metadata", "put_document_body",
                    })),
                    auth,
                )
                principal = Principal(
                    "writer@example.test", "https://accounts.google.com", frozenset({"writer"})
                )
                token = current_principal.set(principal)
                try:
                    asyncio.run(demonstrate(server, ingest))
                finally:
                    current_principal.reset(token)
        finally:
            repository.close()


if __name__ == "__main__":
    main()
