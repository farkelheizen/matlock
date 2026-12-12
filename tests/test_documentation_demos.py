from __future__ import annotations

import importlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from matlock_cli import load_config

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parents[1] / "docs" / "demos" / "observatory"


def test_documented_offline_commands(tmp_path: Path) -> None:
    quickstart = (ROOT / "docs" / "quickstart.md").read_text()
    search = (ROOT / "docs" / "demos" / "search-modes.md").read_text()
    freshness = (ROOT / "docs" / "demos" / "freshness-and-search.md").read_text()
    commands = [
        document.split("```sh\n", 1)[1].split("\n```", 1)[0]
        for document in (quickstart, search, freshness)
    ]
    env = {key: value for key, value in os.environ.items() if not key.startswith("MATLOCK_")}
    env["TMPDIR"] = str(tmp_path)
    result = subprocess.run(
        ["sh", "-eu", "-c", "\n".join(commands)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = result.stdout.splitlines()
    assert json.loads(lines[0])["status"] == "valid"
    assert json.loads(lines[1])["status"] == "initialized"
    assert json.loads(lines[2])["processed"] == 2
    assert json.loads(lines[3])["total_count"] == 1
    assert json.loads(lines[4])["candidates"][0]["document"]["path"] == "comet.md"
    assert json.loads(lines[5])["candidates"][0]["document"]["path"] == "telescope.md"
    assert lines[6:8] == ["1", "0"]
    assert json.loads(lines[8])["processed"] == 1
    assert lines[9] == "1"


def test_documented_sub_document_header_demo(tmp_path: Path) -> None:
    document = (ROOT / "docs" / "demos" / "sub-document-headers.md").read_text()
    commands = document.split("```sh\n", 1)[1].split("\n```", 1)[0]
    env = {key: value for key, value in os.environ.items() if not key.startswith("MATLOCK_")}
    env["TMPDIR"] = str(tmp_path)
    result = subprocess.run(
        ["sh", "-eu", "-c", commands],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout.splitlines()[-1]) == {
        "headings": ["Journey", "Packing", "Route"],
        "versions": 2,
    }


def test_offline_observatory_demo(tmp_path: Path) -> None:
    shutil.copytree(FIXTURE, tmp_path / "demo")
    demo = tmp_path / "demo"
    env = {key: value for key, value in os.environ.items() if not key.startswith("MATLOCK_")}

    def run(*args: str) -> dict[str, object]:
        result = subprocess.run(
            [sys.executable, "-m", "matlock_cli", "--config", "matlock.toml", *args],
            cwd=demo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    assert run("check-config")["status"] == "valid"
    assert run("init")["status"] == "initialized"
    assert run("ingest", "--once")["processed"] == 2
    result = run("search", "sparkles")
    assert result["total_count"] == 1
    assert result["candidates"][0]["document"]["path"] == "comet.md"
    filtered = run("search", "--mode", "metadata", "--metadata-filter", "category='maintenance'")
    assert filtered["total_count"] == 1
    assert filtered["candidates"][0]["document"]["path"] == "telescope.md"
    (demo / "vault" / "comet.md").write_text("# Comet\nThe comet sparkles tonight.\n")
    assert run("search", "sparkles")["total_count"] == 0
    assert run("ingest", "--once")["processed"] == 1
    assert run("search", "sparkles")["total_count"] == 1


def test_documented_snapshot_recovery_demo(tmp_path: Path) -> None:
    document = (ROOT / "docs" / "demos" / "snapshot-recovery.md").read_text()
    commands = document.split("```sh\n", 1)[1].split("\n```", 1)[0]
    env = {key: value for key, value in os.environ.items() if not key.startswith("MATLOCK_")}
    env["TMPDIR"] = str(tmp_path)
    result = subprocess.run(
        ["sh", "-eu", "-c", commands],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    payloads = [json.loads(line) for line in result.stdout.splitlines()]

    assert payloads[0]["status"] == "initialized"
    assert payloads[1]["processed"] == 2
    assert payloads[2]["processed"] == 1
    assert payloads[3]["total_count"] == 0
    history = payloads[4]
    assert history["count"] == 2
    before_sha = history["events"][0]["snapshot_sha256"]
    after_sha = history["events"][1]["snapshot_sha256"]
    assert before_sha != after_sha
    assert "-The comet sparkles" in payloads[5]["diff"]
    assert "+The comet drifts behind the moon." in payloads[5]["diff"]
    assert payloads[6]["version"] == before_sha
    assert payloads[7]["total_count"] == 1
    assert payloads[8]["count"] == 1
    assert payloads[8]["events"][0]["restored_from_sha256"] == before_sha
    assert payloads[9]["dry_run"] is True


def test_simulated_mcp_demo() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "docs" / "demos" / "simulated_mcp.py")],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = result.stdout.splitlines()
    payload = json.loads(lines[0])
    assert payload["total_count"] == 1
    assert payload["results"][0]["source_file"] == "comet.md"
    assert json.loads(lines[1]) == ["mcp-demo", "observatory"]


def test_local_mcp_demo_requires_loopback_and_supported_auth() -> None:
    demo_path = ROOT / "docs" / "demos" / "local_mcp_concurrency.py"
    spec = spec_from_file_location("local_mcp_concurrency_demo", demo_path)
    assert spec is not None and spec.loader is not None
    demo = module_from_spec(spec)
    spec.loader.exec_module(demo)

    assert demo._is_loopback_host("localhost")
    assert demo._is_loopback_host("127.0.0.1")
    assert demo._is_loopback_host("::1")
    assert not demo._is_loopback_host("0.0.0.0")
    assert not demo._is_loopback_host("192.0.2.1")
    assert demo._authentication_mode(google_enabled=True, bearer_enabled=False) == "OIDC-enabled"
    assert demo._authentication_mode(google_enabled=False, bearer_enabled=True) == "bearer-only"
    with pytest.raises(demo.DemoConfigurationError):
        demo._authentication_mode(google_enabled=False, bearer_enabled=False)


def test_local_mcp_demo_contains_no_machine_paths_or_credential_values() -> None:
    artifacts = (
        ROOT / "docs" / "demos" / "local_mcp_concurrency.py",
        ROOT / "docs" / "demos" / "local-mcp-concurrency.md",
    )
    content = "\n".join(path.read_text() for path in artifacts)
    assert "/Users/" not in content
    assert "/Volumes/" not in content
    assert re.search(
        r"(?im)^\s*(?:client[_ -]?secret|bearer[_ -]?token|password)\s*=\s*['\"]",
        content,
    ) is None


def test_local_mcp_demo_example_profiles_load(tmp_path: Path) -> None:
    guide = (ROOT / "docs" / "demos" / "local-mcp-concurrency.md").read_text()
    examples = re.findall(r"```toml\n(.*?)\n```", guide, re.DOTALL)
    assert len(examples) == 2
    for index, example in enumerate(examples):
        profile_dir = tmp_path / str(index)
        profile_dir.mkdir()
        (profile_dir / "vault").mkdir()
        config_path = profile_dir / "matlock.toml"
        config_path.write_text(example)
        env = {key: value for key, value in os.environ.items() if not key.startswith("MATLOCK_")}
        env.update({
            "MATLOCK_CONFIG": str(config_path),
            "MATLOCK_MCP_BEARER_TOKEN": secrets.token_urlsafe(32),
            "MATLOCK_GOOGLE_CLIENT_ID": "demo.apps.googleusercontent.com",
            "MATLOCK_GOOGLE_CLIENT_SECRET": secrets.token_urlsafe(32),
            "MATLOCK_MCP_SIGNING_KEY": secrets.token_urlsafe(32),
        })
        config = load_config(config_path, env=env)
        assert config.mcp is not None
        assert config.mcp.bearer_enabled is (index == 0)
        assert config.mcp.google_enabled is (index == 1)
        for command, status in (("check-config", "valid"), ("init", "initialized")):
            result = subprocess.run(
                [sys.executable, "-m", "matlock_cli", command],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            assert json.loads(result.stdout)["status"] == status


def test_document_write_demos(tmp_path: Path) -> None:
    guide = (ROOT / "docs" / "demos" / "document-writes.md").read_text()
    commands = guide.split("```sh\n", 1)[1].split("\n```", 1)[0]
    env = {key: value for key, value in os.environ.items() if not key.startswith("MATLOCK_")}
    env["TMPDIR"] = str(tmp_path)
    result = subprocess.run(
        ["sh", "-eu", "-c", commands],
        cwd=ROOT, env=env, capture_output=True, text=True, check=True,
    )
    payloads = [json.loads(line) for line in result.stdout.splitlines()]
    assert payloads[2]["created"] is False
    assert payloads[4]["created"] is False
    assert payloads[5]["created"] is True
    assert payloads[6]["count"] == 3
    assert "operation failed" in result.stderr

    simulation = subprocess.run(
        [sys.executable, str(ROOT / "docs" / "demos" / "document_writes_mcp.py")],
        cwd=ROOT, env=env, capture_output=True, text=True, check=True,
    )
    lines = simulation.stdout.splitlines()
    assert lines[2] == "conflict: re-read and review"
    assert json.loads(lines[5])["reviewed"]["metadata"]["tag"] == "embedded"
    assert json.loads(lines[7])["final"]["body"] == "---\nliteral body\n"


def test_documented_remote_config_validates_without_network(tmp_path: Path) -> None:
    guide = (ROOT / "docs" / "deployment" / "mcp-google-oidc-cloudflare.md").read_text()
    config_text = guide.split("```toml\n", 1)[1].split("\n```", 1)[0]
    (tmp_path / "vault").mkdir()
    config_path = tmp_path / "remote.toml"
    config_path.write_text(config_text)
    config = load_config(
        config_path,
        env={
            "MATLOCK_GOOGLE_CLIENT_SECRET": "fictional-client-secret",
            "MATLOCK_MCP_SIGNING_KEY": "fictional-signing-key-not-for-production",
        },
    )
    assert config.mcp is not None
    assert config.mcp.transport.host == "127.0.0.1"
    assert not config.auth.trusted_local
    assert len(config.auth.rules) == 1


def test_documentation_relative_links_exist() -> None:
    documents = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
    for document in documents:
        for target in re.findall(r"\[[^]]+\]\(([^)]+)\)", document.read_text()):
            path = target.split("#", 1)[0]
            if not path or "://" in path or path.startswith("mailto:"):
                continue
            assert (document.parent / path).exists(), (document, target)


def test_documented_package_imports() -> None:
    exports = {
        "auth": "OIDCConfig OIDCVerifier PrincipalResolver ACLRule AuthService",
        "cli": "main load_config AppConfig build_services ServiceBundle",
        "history": (
            "HistoryConfigurationError HistoryError HistoryEvent HistoryIntegrityError "
            "HistoryLogCorrupt HistoryQuery HistoryStore"
        ),
        "db": (
            "DatabaseConfig IndexRepository SQLiteIndexRepository "
            "initialize_repository open_repository"
        ),
        "fs": "VaultFS MarkdownInventory UnsafePath ConcurrentModification",
        "ingest": "IngestPipeline IngestConfig DocumentContext VaultWatcher",
        "mcp": "MCPServerConfig MCPTransportConfig create_server register_tools run_server",
        "models": (
            "Principal ResourceScope SearchRequest SearchResult IndexedDocument Chunk "
            "IngestReport ScanResult canonical_relative_path canonical_sha256"
        ),
        "scan": "ScanEngine ScannerConfig SecretHeuristicScanner Auditor AttributeHook",
        "text": (
            "parse_markdown serialize_markdown chunk_markdown ChunkOptions "
            "KeywordTokenizer EmbeddingConfig create_embedder"
        ),
        "vault": "VaultService FreshnessBudget ScanDisclosurePolicy DocumentResult WriteResult",
    }
    for package, names in exports.items():
        module = importlib.import_module(f"matlock_{package}")
        for name in names.split():
            assert hasattr(module, name), (package, name)
