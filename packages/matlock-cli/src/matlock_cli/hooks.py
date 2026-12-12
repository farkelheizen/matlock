from __future__ import annotations

import hashlib
import importlib
import inspect
import json
from collections.abc import Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any, cast

from matlock_ingest import (
    MetadataHook,
    SubDocumentExtractor,
    SubDocumentHook,
    record_fields,
)
from matlock_mcp import PreCallHook
from matlock_models import SubDocumentDefinition
from matlock_scan import (
    AttributeHook,
    Auditor,
    HeuristicRule,
    PostScanHook,
    PreScanHook,
    PromptContextHook,
    RiskPolicyHook,
)
from matlock_scan.hooks import AttributeEvaluator, HeuristicRuleEvaluator
from matlock_vault import MetadataMergeHook, ReadSanitizeHook

from .config import AppConfig

_MAX_HOOK_MODULE_BYTES = 2 * 1024 * 1024


class HookLoadError(ValueError):
    """Raised when a configured user hook cannot be safely loaded."""


@dataclass(frozen=True, slots=True)
class HookBundle:
    metadata: MetadataHook | None
    metadata_fingerprint: str | None
    metadata_merge: MetadataMergeHook | None
    read_sanitize: ReadSanitizeHook | None
    auditor: Auditor | None
    pre_scan: PreScanHook | None
    prompt_context: PromptContextHook | None
    risk_policy: RiskPolicyHook | None
    post_scan: PostScanHook | None
    attribute_hooks: tuple[AttributeHook, ...]
    heuristic_rules: tuple[HeuristicRule, ...]
    mcp_pre_call: tuple[PreCallHook, ...]
    extractors: tuple[SubDocumentExtractor, ...]
    fingerprints: Mapping[str, str]

    @property
    def scan_fingerprints(self) -> Mapping[str, str]:
        return MappingProxyType(
            {
                name: self.fingerprints[name]
                for name in ("pre_scan", "prompt_context", "risk_policy", "post_scan")
                if name in self.fingerprints
            }
        )


class _HookLoader:
    def __init__(self) -> None:
        self._modules: dict[str, ModuleType] = {}
        self._source_digests: dict[str, tuple[str, str]] = {}

    def resolve(
        self, reference: str, *, argument_count: int, asynchronous: bool
    ) -> tuple[Any, str]:
        module, target, attribute_path = self._target(reference)
        if not callable(target):
            raise HookLoadError(f"configured hook is not callable: {reference}")
        is_async_callable = inspect.iscoroutinefunction(target) or inspect.iscoroutinefunction(
            type(target).__call__
        )
        if asynchronous != is_async_callable:
            expected = "async" if asynchronous else "synchronous"
            raise HookLoadError(f"configured hook must be {expected}: {reference}")
        try:
            inspect.signature(target).bind(*([object()] * argument_count))
        except (TypeError, ValueError) as exc:
            raise HookLoadError(
                f"configured hook has an incompatible signature: {reference}"
            ) from exc
        implementation_module = inspect.getmodule(target) or module
        callable_name = getattr(target, "__qualname__", attribute_path)
        fingerprint = self._fingerprint(implementation_module, str(callable_name))
        return target, fingerprint

    def resolve_record_type(self, reference: str) -> tuple[type[object], str]:
        module, target, attribute_path = self._target(reference)
        if not isinstance(target, type):
            raise HookLoadError(f"extractor record type must be a class: {reference}")
        implementation_module = inspect.getmodule(target) or module
        name = getattr(target, "__qualname__", attribute_path)
        return target, self._fingerprint(implementation_module, str(name))

    def _target(self, reference: str) -> tuple[ModuleType, object, str]:
        module_name, separator, attribute_path = reference.partition(":")
        if (
            not separator
            or not _valid_dotted_name(module_name)
            or not _valid_dotted_name(attribute_path)
        ):
            raise HookLoadError("configured hooks must use module:function syntax")
        try:
            module = self._modules.get(module_name)
            if module is None:
                module = importlib.import_module(module_name)
                self._modules[module_name] = module
            target: object = module
            for component in attribute_path.split("."):
                target = getattr(target, component)
        except (ImportError, AttributeError) as exc:
            raise HookLoadError(f"cannot resolve configured hook {reference}") from exc
        return module, target, attribute_path

    def _fingerprint(self, module: ModuleType, attribute_path: str) -> str:
        module_name = module.__name__
        source_info = self._source_digests.get(module_name)
        if source_info is None:
            source_path = getattr(module, "__file__", None)
            if not isinstance(source_path, str) or not source_path.endswith(".py"):
                raise HookLoadError(
                    f"configured hook module must have inspectable Python source: {module_name}"
                )
            path = Path(source_path)
            try:
                if path.stat().st_size > _MAX_HOOK_MODULE_BYTES:
                    raise HookLoadError("configured hook module exceeds 2 MiB")
                source_bytes = path.read_bytes()
            except OSError as exc:
                raise HookLoadError(f"cannot read configured hook source: {module_name}") from exc
            source_digest = hashlib.sha256(source_bytes).hexdigest()
            package_name = module_name.partition(".")[0]
            module_version = getattr(module, "__version__", None)
            if not isinstance(module_version, str) or not module_version.strip():
                try:
                    module_version = version(package_name)
                except PackageNotFoundError:
                    module_version = "unversioned"
            source_info = (source_digest, module_version)
            self._source_digests[module_name] = source_info
        source_digest, module_version = source_info
        payload = json.dumps(
            {
                "module": module_name,
                "callable": attribute_path,
                "source_sha256": source_digest,
                "version": module_version,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


def load_user_hooks(config: AppConfig, *, initialize_auditor: bool = True) -> HookBundle:
    loader = _HookLoader()
    fingerprints: dict[str, str] = {}

    metadata: MetadataHook | None = None
    metadata_fingerprint: str | None = None
    if config.hooks.metadata is not None:
        target, metadata_fingerprint = loader.resolve(
            config.hooks.metadata, argument_count=2, asynchronous=False
        )
        metadata = cast(MetadataHook, target)
        fingerprints["metadata"] = metadata_fingerprint

    metadata_merge: MetadataMergeHook | None = None
    if config.hooks.merge_metadata is not None:
        target, fingerprint = loader.resolve(
            config.hooks.merge_metadata, argument_count=6, asynchronous=False
        )
        metadata_merge = cast(MetadataMergeHook, target)
        fingerprints["merge_metadata"] = fingerprint

    read_sanitize: ReadSanitizeHook | None = None
    if config.hooks.read_sanitize is not None:
        target, fingerprint = loader.resolve(
            config.hooks.read_sanitize, argument_count=4, asynchronous=False
        )
        read_sanitize = cast(ReadSanitizeHook, target)
        fingerprints["read_sanitize"] = fingerprint

    scan_callbacks: dict[str, Any] = {}
    scan_signature_sizes = {
        "pre_scan": 1,
        "prompt_context": 2,
        "risk_policy": 3,
        "post_scan": 2,
    }
    for name, argument_count in scan_signature_sizes.items():
        reference = config.scan.hooks.get(name)
        if reference is not None:
            target, fingerprint = loader.resolve(
                reference, argument_count=argument_count, asynchronous=True
            )
            scan_callbacks[name] = target
            fingerprints[name] = fingerprint

    auditor: Auditor | None = None
    if config.scan.auditor is not None:
        target, fingerprint = loader.resolve(
            config.scan.auditor, argument_count=0, asynchronous=False
        )
        fingerprints["auditor"] = fingerprint
        if initialize_auditor:
            instance = target()
            if not _is_auditor(instance):
                raise HookLoadError("auditor factory must return an async auditor")
            auditor = cast(Auditor, instance)

    attribute_hooks: list[AttributeHook] = []
    for options in config.scan.attribute_hooks:
        target, fingerprint = loader.resolve(options.module, argument_count=1, asynchronous=True)
        attribute_hooks.append(
            AttributeHook(
                options.name,
                fingerprint,
                cast(AttributeEvaluator, target),
                options.allowlisted_keys,
            )
        )
        fingerprints[f"attribute:{options.name}"] = fingerprint

    heuristic_rules: list[HeuristicRule] = []
    for name, reference in config.scan.heuristic_rules.items():
        target, fingerprint = loader.resolve(reference, argument_count=1, asynchronous=True)
        heuristic_rules.append(
            HeuristicRule(name, fingerprint, cast(HeuristicRuleEvaluator, target))
        )
        fingerprints[f"heuristic:{name}"] = fingerprint

    mcp_pre_call: list[PreCallHook] = []
    for index, reference in enumerate(config.hooks.mcp_pre_call):
        target, fingerprint = loader.resolve(reference, argument_count=4, asynchronous=False)
        mcp_pre_call.append(cast(PreCallHook, target))
        fingerprints[f"mcp_pre_call:{index}"] = fingerprint

    extractors: list[SubDocumentExtractor] = []
    for extractor_options in config.extractors:
        target, hook_fingerprint = loader.resolve(
            extractor_options.hook, argument_count=1, asynchronous=False
        )
        record_type, record_fingerprint = loader.resolve_record_type(extractor_options.record_type)
        try:
            record_schema = record_fields(record_type)
            payload = json.dumps(
                {
                    "hook": hook_fingerprint,
                    "record_type": record_fingerprint,
                    "ast": "markdown-it-commonmark/v1",
                    "markdown_it_version": version("markdown-it-py"),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            fingerprint = hashlib.sha256(payload).hexdigest()
            definition = SubDocumentDefinition(
                extractor_options.parser_id,
                extractor_options.parser_version,
                extractor_options.table,
                record_schema,
                fingerprint,
                extractor_options.auto_create,
            )
            extractors.append(
                SubDocumentExtractor(definition, record_type, cast(SubDocumentHook, target))
            )
        except (TypeError, ValueError, NameError) as exc:
            raise HookLoadError(
                f"invalid extractor definition: {extractor_options.parser_id}"
            ) from exc
        fingerprints[f"extractor:{extractor_options.parser_id}"] = fingerprint

    return HookBundle(
        metadata=metadata,
        metadata_fingerprint=metadata_fingerprint,
        metadata_merge=metadata_merge,
        read_sanitize=read_sanitize,
        auditor=auditor,
        pre_scan=cast(PreScanHook | None, scan_callbacks.get("pre_scan")),
        prompt_context=cast(PromptContextHook | None, scan_callbacks.get("prompt_context")),
        risk_policy=cast(RiskPolicyHook | None, scan_callbacks.get("risk_policy")),
        post_scan=cast(PostScanHook | None, scan_callbacks.get("post_scan")),
        attribute_hooks=tuple(attribute_hooks),
        heuristic_rules=tuple(heuristic_rules),
        mcp_pre_call=tuple(mcp_pre_call),
        extractors=tuple(extractors),
        fingerprints=MappingProxyType(fingerprints),
    )


def _is_auditor(value: object) -> bool:
    audit = getattr(value, "audit", None)
    if not callable(audit):
        return False
    if not isinstance(getattr(value, "identity", None), str):
        return False
    if not isinstance(getattr(value, "version", None), str):
        return False
    return inspect.iscoroutinefunction(audit)


def _valid_dotted_name(value: str) -> bool:
    return bool(value) and all(part.isidentifier() for part in value.split("."))
