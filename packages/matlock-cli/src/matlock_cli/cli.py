from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from importlib.metadata import version
from pathlib import Path
from threading import Event
from uuid import uuid4

from matlock_auth import AuthError
from matlock_db import (
    RepositoryError,
    SchemaError,
    initialize_repository,
    open_repository,
    open_repository_for_binding,
)
from matlock_fs import FileSystemError, VaultFS
from matlock_history import HistoryQuery, HistoryStore
from matlock_ingest import IngestError, IngestPipeline
from matlock_mcp import run_server
from matlock_models import JSONValue, SearchRequest
from matlock_text import parse_metadata_text
from matlock_vault import RestoreIndexError, VaultError

from .config import AppConfig, ConfigurationError, load_config, parse_cli_overrides
from .hooks import HookLoadError, load_user_hooks
from .services import ServiceBundle, build_services


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="matlock")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('matlock-cli')}")
    parser.add_argument("--config", help="configuration TOML path")
    parser.add_argument(
        "--set",
        dest="overrides",
        action="append",
        default=[],
        metavar="SECTION.KEY=TOML_VALUE",
        help="override a configuration value",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    initialize = commands.add_parser("init", help="initialize or explicitly bind an index")
    initialize.add_argument("--vault-id", help="vault identity to persist in index metadata")
    initialize.add_argument(
        "--confirm-legacy-index",
        action="store_true",
        help="confirm this index was populated from the configured vault",
    )
    initialize.add_argument(
        "--reassign-clone",
        action="store_true",
        help="explicitly assign a new vault identity to a cloned index",
    )

    commands.add_parser("check-config", help="validate configuration and configured hooks")

    migrate = commands.add_parser("migrate-index", help="migrate a supported legacy index")
    migrate.add_argument("--confirm", action="store_true")

    search = commands.add_parser("search", help="search the local vault")
    search.add_argument("query", nargs="?", default="")
    search.add_argument(
        "--mode",
        choices=("metadata", "fts", "vector", "semantic", "hybrid"),
        default="fts",
    )
    search.add_argument("--metadata-filter", action="append", default=[], metavar="KEY=TOML_VALUE")
    search.add_argument("--attribute-filter", action="append", default=[], metavar="KEY=TOML_VALUE")
    search.add_argument("--path-pattern", action="append", default=[], metavar="PATTERN")
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--offset", type=int, default=0)
    search.add_argument("--cursor")
    search.add_argument("--vector", type=float, action="append", default=[])
    search.add_argument("--embedding-space")

    ingest = commands.add_parser("ingest", help="index vault files once or continuously")
    ingest_mode = ingest.add_mutually_exclusive_group(required=True)
    ingest_mode.add_argument("--once", action="store_true")
    ingest_mode.add_argument("--watch", action="store_true")

    scan = commands.add_parser("scan", help="scan indexed content")
    scan.add_argument("--limit", type=int)
    scan.add_argument("--dry-run", action="store_true")

    metadata = commands.add_parser("put-document-metadata", help="patch document metadata")
    metadata.add_argument("path")
    metadata.add_argument("--expected-version", required=True)
    metadata.add_argument("--format", choices=("yaml", "json"), required=True)
    metadata.add_argument("--file", required=True, help="input file, or - for stdin")

    body = commands.add_parser("put-document-body", help="create or replace a document body")
    body.add_argument("path")
    body_mode = body.add_mutually_exclusive_group(required=True)
    body_mode.add_argument("--expected-version")
    body_mode.add_argument("--create", action="store_true")
    body.add_argument("--file", required=True, help="input file, or - for stdin")
    body.add_argument("--literal", action="store_true")

    history = commands.add_parser("history", help="list local mutation and ingest history")
    history.add_argument("--path")
    history.add_argument("--from", dest="start_date", metavar="YYYY-MM-DD")
    history.add_argument("--to", dest="end_date", metavar="YYYY-MM-DD")
    history.add_argument("--source", choices=("mcp", "cli", "ingest", "restore"))
    history.add_argument(
        "--op",
        choices=("create", "update", "delete", "observed_write", "observed_delete", "restore"),
    )

    diff = commands.add_parser("diff", help="diff two stored snapshot versions")
    diff.add_argument("before_sha256")
    diff.add_argument("after_sha256")
    diff.add_argument("--before-label", default="before")
    diff.add_argument("--after-label", default="after")

    restore = commands.add_parser("restore", help="restore a stored snapshot and re-index it")
    restore.add_argument("path")
    restore.add_argument("snapshot_sha256")
    restore.add_argument("--confirm", action="store_true")

    compact_prune = commands.add_parser(
        "compact-prune",
        help="compact closed history logs and prune expired unreferenced snapshots",
    )
    compact_prune.add_argument("--dry-run", action="store_true")

    sub_document_prune = commands.add_parser(
        "prune-sub-documents", help="prune unreferenced extraction versions"
    )
    sub_document_prune.add_argument("--min-age-days", type=int, required=True)
    sub_document_prune.add_argument("--limit", type=int, default=100)
    prune_action = sub_document_prune.add_mutually_exclusive_group(required=True)
    prune_action.add_argument("--dry-run", action="store_true")
    prune_action.add_argument("--confirm", action="store_true")

    commands.add_parser("mcp", help="start the authenticated MCP server")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        overrides = parse_cli_overrides(args.overrides)
        config = load_config(
            args.config,
            env=os.environ,
            overrides=overrides,
            initialization_only=args.command == "init",
        )
        return _dispatch(args, config)
    except (ConfigurationError, HookLoadError) as exc:
        print(f"matlock: configuration error: {exc}", file=sys.stderr)
        return 2
    except RestoreIndexError as exc:
        print(
            f"matlock: partial commit: {exc} (error_code={exc.error_code})",
            file=sys.stderr,
        )
        return 1
    except (
        OSError,
        ValueError,
        RepositoryError,
        FileSystemError,
        IngestError,
        VaultError,
        AuthError,
    ) as exc:
        print(f"matlock: operation failed: {exc}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace, config: AppConfig) -> int:
    if args.command == "init":
        _initialize_index(
            config,
            requested_vault_id=args.vault_id,
            confirm_legacy=args.confirm_legacy_index,
            reassign_clone=args.reassign_clone,
        )
        return 0
    if args.command == "check-config":
        load_user_hooks(config, initialize_auditor=False)
        _write_json(
            {
                "config_path": str(config.config_path),
                "vault_root": str(config.vault.root),
                "vault_id": config.vault.vault_id,
                "status": "valid",
            }
        )
        return 0
    if args.command == "migrate-index":
        _require_trusted_local(config)
        if not args.confirm:
            raise ConfigurationError("migrate-index requires --confirm")
        if config.vault.vault_id is None:
            raise ConfigurationError("migrate-index requires vault.vault_id")
        repository = open_repository(config.database_config(config.vault.vault_id))
        try:
            if repository.get_vault_id() != config.vault.vault_id:
                raise ConfigurationError("index vault_id does not match the configured vault")
            with VaultFS(config.vault.root) as filesystem:
                pipeline = IngestPipeline(repository, filesystem, text_config=config.text)
                pipeline.upgrade_legacy_index()
            repository.validate()
        finally:
            repository.close()
        _write_json({"status": "migrated"})
        return 0
    if args.command == "search":
        _require_trusted_local(config)
        request = _search_request(args, config)
        with build_services(config, initialize_scan=config.scan.disclosure_enabled) as services:
            _write_json(services.vault.search(request))
        return 0
    if args.command == "ingest":
        _require_trusted_local(config)
        with build_services(config, initialize_scan=config.scan.disclosure_enabled) as services:
            if args.once:
                _write_json(services.ingest.run_once())
            else:
                _run_watcher(services)
        return 0
    if args.command == "scan":
        _require_trusted_local(config)
        with build_services(config, load_embedding=False) as services:
            scan_report = asyncio.run(
                services.scanner.run_pass(limit=args.limit, dry_run=args.dry_run)
            )
            _write_json(scan_report)
        return 0
    if args.command in ("put-document-metadata", "put-document-body"):
        _require_trusted_local(config)
        limit = (
            config.text.max_frontmatter_bytes
            if args.command == "put-document-metadata"
            else config.text.max_file_bytes
        )
        text = _read_input(args.file, limit)
        with build_services(config, initialize_scan=config.scan.disclosure_enabled) as services:
            if args.command == "put-document-metadata":
                metadata = parse_metadata_text(text, args.format, config.text)
                result = services.vault.put_document_metadata(
                    args.path, args.expected_version, metadata=metadata, source="cli"
                )
            else:
                result = services.vault.put_document_body(
                    args.path, text, args.expected_version, args.literal, source="cli"
                )
        _write_json(result)
        return 0
    if args.command == "history":
        _require_trusted_local(config)
        query = HistoryQuery(
            path=args.path,
            start_date=_history_date(args.start_date, "--from"),
            end_date=_history_date(args.end_date, "--to"),
            source=args.source,
            op=args.op,
        )
        with HistoryStore(config.state.directory / "history") as history_store:
            events = list(history_store.iter_history(query))
        _write_json({"count": len(events), "events": [event.to_dict() for event in events]})
        return 0
    if args.command == "diff":
        _require_trusted_local(config)
        with HistoryStore(config.state.directory / "history") as history_store:
            difference = history_store.diff_versions(
                args.before_sha256,
                args.after_sha256,
                before_label=args.before_label,
                after_label=args.after_label,
            )
        _write_json(
            {
                "before_sha256": args.before_sha256,
                "after_sha256": args.after_sha256,
                "diff": difference,
            }
        )
        return 0
    if args.command == "restore":
        _require_trusted_local(config)
        if not args.confirm:
            raise ConfigurationError("restore requires --confirm")
        with build_services(config) as services:
            result = services.vault.restore_document(args.path, args.snapshot_sha256)
        _write_json(
            {
                "status": "restored",
                "path": result.path,
                "version": result.version,
                "created": result.created,
            }
        )
        return 0
    if args.command == "compact-prune":
        _require_trusted_local(config)
        with HistoryStore(config.state.directory / "history") as history_store:
            compaction_report = history_store.compact_and_prune(
                min_snapshot_age_days=config.history.min_snapshot_age_days,
                min_versions_per_path=config.history.min_versions_per_path,
                dry_run=args.dry_run,
            )
        _write_json(compaction_report)
        return 0
    if args.command == "prune-sub-documents":
        _require_trusted_local(config)
        if config.vault.vault_id is None:
            raise ConfigurationError("prune-sub-documents requires vault.vault_id")
        repository = open_repository(config.database_config(config.vault.vault_id))
        try:
            count = repository.cleanup_sub_documents(
                min_age_days=args.min_age_days, limit=args.limit, dry_run=args.dry_run
            )
        finally:
            repository.close()
        _write_json({"versions": count, "dry_run": args.dry_run})
        return 0
    if args.command == "mcp":
        with build_services(
            config,
            include_mcp=True,
            initialize_scan=config.scan.disclosure_enabled,
        ) as services:
            if services.mcp_server is None or config.mcp is None:
                raise ConfigurationError("MCP server composition was not created")
            run_server(services.mcp_server, config.mcp.transport)
        return 0
    raise ConfigurationError(f"unsupported command: {args.command}")


def _read_input(path: str, limit: int) -> str:
    if path == "-":
        data = sys.stdin.buffer.read(limit + 1)
    else:
        with open(path, "rb") as stream:
            data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input exceeds its configured byte limit")
    return data.decode("utf-8")


def _initialize_index(
    config: AppConfig,
    *,
    requested_vault_id: str | None,
    confirm_legacy: bool,
    reassign_clone: bool,
) -> None:
    database_path = config.database.path
    database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if requested_vault_id is not None and not requested_vault_id.strip():
        raise ConfigurationError("--vault-id must not be empty")
    if confirm_legacy and reassign_clone:
        raise ConfigurationError(
            "--confirm-legacy-index and --reassign-clone are separate confirmations"
        )
    if not database_path.exists() or database_path.stat().st_size == 0:
        vault_id = requested_vault_id or config.vault.vault_id or uuid4().hex
        repository = initialize_repository(config.database_config(vault_id))
        repository.close()
        _write_json({"status": "initialized", "vault_id": vault_id})
        return

    target_id = requested_vault_id or config.vault.vault_id
    current_config_id = target_id or "matlock-binding-probe"
    binding_config = config.database_config(current_config_id)
    repository = open_repository_for_binding(binding_config)
    try:
        try:
            stored_id = repository.get_vault_id()
        except SchemaError as exc:
            raise ConfigurationError(
                "the existing index requires schema migration before vault binding"
            ) from exc
        if stored_id is None:
            if not (confirm_legacy or config.legacy_binding_confirmed):
                raise ConfigurationError(
                    "binding an unbound legacy index requires --confirm-legacy-index "
                    "or MATLOCK_INDEX_VAULT_ATTESTED=true"
                )
            selected_id = target_id or uuid4().hex
            repository.bind_vault_id(
                selected_id,
                explicit_legacy_confirmation=True,
            )
        elif target_id is not None and target_id != stored_id:
            if not reassign_clone:
                raise ConfigurationError(
                    "the configured vault_id does not match the index; "
                    "use --reassign-clone only for a verified clone"
                )
            repository.bind_vault_id(target_id, explicit_clone_confirmation=True)
            selected_id = target_id
        elif reassign_clone:
            selected_id = (
                target_id if target_id is not None and target_id != stored_id else uuid4().hex
            )
            if selected_id == stored_id:
                raise ConfigurationError("clone reassignment must use a new vault_id")
            repository.bind_vault_id(selected_id, explicit_clone_confirmation=True)
        else:
            selected_id = stored_id
    finally:
        repository.close()

    validated = open_repository(config.database_config(selected_id))
    try:
        validated.validate()
    finally:
        validated.close()
    _write_json({"status": "validated", "vault_id": selected_id})


def _search_request(args: argparse.Namespace, config: AppConfig) -> SearchRequest:
    metadata_filters = _parse_filters(args.metadata_filter, "metadata")
    attribute_filters = _parse_filters(args.attribute_filter, "attribute")
    if len(args.path_pattern) > 1:
        raise ConfigurationError("--path-pattern may be specified only once")
    path_pattern = args.path_pattern[0] if args.path_pattern else None
    if args.mode == "vector":
        if not args.vector:
            raise ConfigurationError("vector search requires one or more --vector values")
        embedding_space = args.embedding_space or config.embedding_space
        if embedding_space is None:
            raise ConfigurationError("vector search requires an embedding space")
        return SearchRequest(
            mode="vector",
            query_vector=tuple(args.vector),
            embedding_space=embedding_space,
            metadata_filters=metadata_filters,
            attribute_filters=attribute_filters,
            limit=args.limit,
            offset=args.offset,
            cursor=args.cursor,
            path_pattern=path_pattern,
        )
    if args.vector or args.embedding_space:
        raise ConfigurationError("--vector and --embedding-space are only valid for vector search")
    return SearchRequest(
        query=args.query,
        mode=args.mode,
        metadata_filters=metadata_filters,
        attribute_filters=attribute_filters,
        limit=args.limit,
        offset=args.offset,
        cursor=args.cursor,
        path_pattern=path_pattern,
    )


def _parse_filters(values: Sequence[str], label: str) -> dict[str, JSONValue]:
    filters: dict[str, JSONValue] = {}
    for item in values:
        key, separator, raw_value = item.partition("=")
        if not separator or not key or not raw_value or key in filters:
            raise ConfigurationError(f"{label} filters must use unique KEY=TOML_VALUE assignments")
        try:
            filters[key] = tomllib.loads(f"value = {raw_value}")["value"]
        except tomllib.TOMLDecodeError as exc:
            raise ConfigurationError(f"invalid TOML value in {label} filter {key}") from exc
    return filters


def _history_date(value: str | None, label: str) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ConfigurationError(f"{label} must use YYYY-MM-DD") from exc


def _run_watcher(services: ServiceBundle) -> None:
    stop_event = Event()
    previous_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, lambda _signum, _frame: stop_event.set())
    try:
        services.watcher.run(
            stop_event,
            on_report=lambda report: _write_json(report),
        )
    finally:
        signal.signal(signal.SIGINT, previous_handler)


def _require_trusted_local(config: AppConfig) -> None:
    if not config.auth.trusted_local:
        raise ConfigurationError("local CLI operations require explicit auth.trusted_local=true")


def _write_json(value: object) -> None:
    value = _json_value(value)
    print(json.dumps(value, ensure_ascii=False, default=_json_default, allow_nan=False))


def _json_value(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return {
            item.name: _json_value(getattr(value, item.name))
            for item in fields(value)
            if not item.metadata.get("sensitive", False)
        }
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_value(item) for item in value), key=repr)
    return value


def _json_default(value: object) -> str | int | float | bool | None:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Enum):
        enum_value = value.value
        if enum_value is None or isinstance(enum_value, (str, int, float, bool)):
            return enum_value
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"unsupported JSON output type: {type(value).__name__}")
