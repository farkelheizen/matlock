from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from types import MappingProxyType

from fastmcp import FastMCP
from matlock_auth import AuthService, OIDCVerifier, PrincipalResolver
from matlock_db import SQLiteIndexRepository, open_repository
from matlock_fs import VaultFS
from matlock_history import HistoryStore
from matlock_ingest import IngestError, IngestPipeline, VaultWatcher
from matlock_mcp import AccessEvents, AccessLog, create_server
from matlock_scan import ScanEngine
from matlock_text import (
    Embedder,
    EmbeddingSpace,
    create_embedder,
    embedding_identity_fingerprint,
)
from matlock_vault import RestoreIndexError, ScanDisclosurePolicy, VaultService

from .config import AppConfig, ConfigurationError
from .hooks import HookBundle, load_user_hooks


@dataclass(slots=True)
class ServiceBundle:
    config: AppConfig
    repository: SQLiteIndexRepository
    filesystem: VaultFS
    history_store: HistoryStore
    vault: VaultService
    ingest: IngestPipeline
    watcher: VaultWatcher
    scanner: ScanEngine
    auth: AuthService | None
    embedder: Embedder | None
    hooks: HookBundle
    mcp_server: FastMCP | None
    _resources: ExitStack

    def close(self) -> None:
        self._resources.close()

    def __enter__(self) -> ServiceBundle:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()


def build_services(
    config: AppConfig,
    *,
    include_mcp: bool = False,
    initialize_scan: bool = True,
    load_embedding: bool | None = None,
) -> ServiceBundle:
    if config.vault.vault_id is None:
        raise ConfigurationError(
            "vault.vault_id is required for normal startup; initialize the index "
            "and configure its ID"
        )
    initialize_scan = initialize_scan or config.scan.disclosure_enabled
    hooks = load_user_hooks(config, initialize_auditor=initialize_scan)
    if include_mcp and config.mcp is None:
        raise ConfigurationError("MCP is not enabled in the application configuration")

    stack = ExitStack()
    resources_transferred = False
    try:
        history_store = stack.enter_context(
            HistoryStore(config.state.directory / "history")
        )
        filesystem = stack.enter_context(VaultFS(config.vault.root))
        embedder = (
            create_embedder(config.embedding)
            if config.embedding is not None and load_embedding is not False
            else None
        )
        identity = None
        embedding_model = None
        embedding_version = None
        if embedder is not None:
            embedding_model = embedder.model_name
            embedding_version = embedder.version
            embedding_space = getattr(embedder, "embedding_space", None)
            if isinstance(embedding_space, EmbeddingSpace):
                identity = embedding_identity_fingerprint(embedding_space)
        repository = open_repository(
            config.database_config(
                config.vault.vault_id,
                embedding_identity=identity,
                embedding_model=embedding_model,
                embedding_version=embedding_version,
            )
        )
        stack.callback(repository.close)
        auth: AuthService | None = None
        if config.auth.oidc is not None:
            auth = AuthService(
                OIDCVerifier(config.auth.oidc),
                PrincipalResolver(config.auth.user_roles),
                config.auth.rules,
            )
        elif config.mcp is not None and config.mcp.bearer_enabled:
            auth = AuthService(
                None,
                PrincipalResolver(config.auth.user_roles),
                config.auth.rules,
            )
        elif not config.auth.trusted_local:
            raise ConfigurationError("remote services require an authentication service")

        ingest = IngestPipeline(
            repository,
            filesystem,
            config=config.ingest,
            text_config=config.text,
            chunk_options=config.chunking,
            tokenizer=None if embedder is None else embedder.tokenizer,
            embedder=embedder,
            metadata_hook=hooks.metadata,
            metadata_hook_fingerprint=hooks.metadata_fingerprint,
            history_store=history_store,
            extractors=hooks.extractors,
        )
        if initialize_scan:
            scanner = ScanEngine(
                repository,
                config=config.scan.config,
                heuristic_rules=hooks.heuristic_rules,
                auditor=hooks.auditor,
                prompt_template=config.scan.prompt_template,
                pre_scan=hooks.pre_scan,
                prompt_context=hooks.prompt_context,
                risk_policy=hooks.risk_policy,
                attribute_hooks=hooks.attribute_hooks,
                post_scan=hooks.post_scan,
                hook_fingerprints=hooks.scan_fingerprints,
            )
        else:
            scanner = ScanEngine(repository)
        def restore_index(path: str) -> None:
            try:
                ingest.process_path(path)
            except IngestError as exc:
                raise RestoreIndexError(exc.failure.error_code) from exc

        disclosure_policy = (
            ScanDisclosurePolicy(scanner.fingerprint) if config.scan.disclosure_enabled else None
        )
        vault = VaultService(
            repository,
            filesystem,
            ingest.processing_fingerprint(),
            auth,
            trusted_local=config.auth.trusted_local,
            text_config=config.text,
            query_embedder=embedder,
            embedding_enabled=config.embedding is not None,
            embedding_space=config.embedding_space,
            freshness_budget=config.freshness_budget,
            disclosure_policy=disclosure_policy,
            attribute_filter_allowlist=MappingProxyType(
                {key: tuple(values) for key, values in config.attribute_filter_allowlist.items()}
            ),
            metadata_merge_hook=hooks.metadata_merge,
            read_sanitize_hook=hooks.read_sanitize,
            history_store=history_store,
            snapshot_failure_policy=config.history.snapshot_failure_policy,
            restore_indexer=restore_index,
        )
        mcp_server: FastMCP | None = None
        if include_mcp:
            assert config.mcp is not None
            assert auth is not None
            access_log = AccessLog(config.state.directory)
            stack.callback(access_log.close)
            mcp_server = create_server(
                vault,
                auth,
                config.mcp,
                hooks.mcp_pre_call,
                events=AccessEvents(access_log=access_log),
            )
        bundle = ServiceBundle(
            config=config,
            repository=repository,
            filesystem=filesystem,
            history_store=history_store,
            vault=vault,
            ingest=ingest,
            watcher=VaultWatcher(ingest),
            scanner=scanner,
            auth=auth,
            embedder=embedder,
            hooks=hooks,
            mcp_server=mcp_server,
            _resources=stack.pop_all(),
        )
        resources_transferred = True
        return bundle
    finally:
        if not resources_transferred:
            stack.close()
