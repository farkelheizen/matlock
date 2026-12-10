"""In-process MCP example with a deliberately simulated principal; not a server."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path

from fastmcp import Client, FastMCP
from matlock_auth import ACLRule, AuthService, OIDCConfig, OIDCVerifier, PrincipalResolver
from matlock_db import DatabaseConfig, initialize_repository
from matlock_fs import VaultFS
from matlock_ingest import IngestPipeline
from matlock_mcp import ToolSelection, register_tools
from matlock_mcp.controls import current_principal
from matlock_models import Action, Principal
from matlock_vault import VaultService

FIXTURE = Path(__file__).parent / "observatory" / "vault"


async def demonstrate(server: FastMCP) -> None:
    async with Client(server) as client:
        search_result = await client.call_tool(
            "full_text_search",
            {"keyword_query": "sparkles"},
        )
        projects_result = await client.call_tool(
            "get_distinct_metadata_strings",
            {"field": "projects"},
        )
        print(json.dumps(search_result.structured_content, sort_keys=True))
        print(projects_result.content[0].text)


def main() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        shutil.copytree(FIXTURE, root / "vault")
        repository = initialize_repository(DatabaseConfig(root / "index.sqlite3", "demo"))
        try:
            with VaultFS(root / "vault") as filesystem:
                ingest = IngestPipeline(repository, filesystem)
                ingest.run_once()
                auth = AuthService(
                    OIDCVerifier(
                        OIDCConfig(issuer="https://accounts.google.com", audience="demo-client")
                    ),
                    PrincipalResolver({"reader@example.test": {"reader"}}),
                    (
                        ACLRule(
                            subject="role:reader",
                            actions=frozenset({Action.SEARCH, Action.READ}),
                            effect="allow",
                        ),
                    ),
                )
                vault = VaultService(repository, filesystem, ingest.processing_fingerprint(), auth)
                server = FastMCP("simulated-example", tasks=False)
                register_tools(
                    server,
                    vault,
                    ToolSelection(
                        frozenset({"full_text_search", "get_distinct_metadata_strings"})
                    ),
                    auth,
                )

                # This bypasses authentication middleware deliberately; do not use in production.
                principal = Principal(
                    "reader@example.test", "https://accounts.google.com", frozenset({"reader"})
                )
                token = current_principal.set(principal)
                try:
                    asyncio.run(demonstrate(server))
                finally:
                    current_principal.reset(token)
        finally:
            repository.close()


if __name__ == "__main__":
    main()
