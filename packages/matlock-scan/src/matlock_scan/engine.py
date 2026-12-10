from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from threading import Event
from typing import Literal

from matlock_db import IndexRepository
from matlock_models import (
    JSONValue,
    ScanItem,
    ScanReport,
    ScanResult,
    ScanStatus,
    json_object_copy,
)

from .config import ScannerConfig
from .heuristics import Finding, HeuristicScanner, SecretHeuristicScanner
from .hooks import (
    AttributeHook,
    Auditor,
    HeuristicRule,
    PostScanHook,
    PreScanHook,
    PromptContextHook,
    RiskPolicyHook,
)
from .prompt import parse_scan_response, render_prompt

_LOG = logging.getLogger("matlock_scan")
_RESULT_NAMESPACE = "secret_scan"
_RISK_THRESHOLD = 5
_ATTRIBUTE_LIMIT = 64 * 1024
_ATTRIBUTE_DEPTH = 16
_HOOK_SLOTS = frozenset({"pre_scan", "prompt_context", "risk_policy", "post_scan"})


class ScanEngine:
    def __init__(
        self,
        repository: IndexRepository,
        *,
        config: ScannerConfig | None = None,
        heuristic_scanner: HeuristicScanner | None = None,
        heuristic_rules: Sequence[HeuristicRule] = (),
        auditor: Auditor | None = None,
        prompt_template: str | None = None,
        pre_scan: PreScanHook | None = None,
        prompt_context: PromptContextHook | None = None,
        risk_policy: RiskPolicyHook | None = None,
        attribute_hooks: Sequence[AttributeHook] = (),
        post_scan: PostScanHook | None = None,
        hook_fingerprints: Mapping[str, str] | None = None,
    ) -> None:
        self.repository = repository
        self.config = ScannerConfig() if config is None else config
        self.heuristic_scanner = (
            SecretHeuristicScanner() if heuristic_scanner is None else heuristic_scanner
        )
        self.heuristic_rules = tuple(heuristic_rules)
        self.auditor = auditor
        self.prompt_template = prompt_template
        self.pre_scan = pre_scan
        self.prompt_context = prompt_context
        self.risk_policy = risk_policy
        self.attribute_hooks = tuple(attribute_hooks)
        self.post_scan = post_scan
        self.hook_fingerprints = dict({} if hook_fingerprints is None else hook_fingerprints)
        self._validate_hooks()
        self._fingerprint = self._make_fingerprint()

    def _validate_hooks(self) -> None:
        if self.auditor is not None and (
            not isinstance(self.prompt_template, str) or "{content}" not in self.prompt_template
        ):
            raise ValueError("an auditor requires a prompt template with {content}")
        if self.auditor is None and self.prompt_template is not None:
            raise ValueError("prompt_template requires an auditor")
        if self.auditor is None and self.prompt_context is not None:
            raise ValueError("prompt_context requires an auditor")
        if set(self.hook_fingerprints) - _HOOK_SLOTS:
            raise ValueError("hook_fingerprints contains an unknown hook slot")
        hooks = {
            "pre_scan": self.pre_scan,
            "prompt_context": self.prompt_context,
            "risk_policy": self.risk_policy,
            "post_scan": self.post_scan,
        }
        for name, slot_hook in hooks.items():
            fingerprint = self.hook_fingerprints.get(name)
            if (slot_hook is None) != (fingerprint is None):
                raise ValueError(f"{name} hook and fingerprint must be supplied together")
            if fingerprint is not None:
                _validate_identity(fingerprint, f"{name} fingerprint")

        rule_names = [rule.name for rule in self.heuristic_rules]
        if len(set(rule_names)) != len(rule_names):
            raise ValueError("heuristic rule names must be unique")
        hook_names = [attribute_hook.name for attribute_hook in self.attribute_hooks]
        if len(set(hook_names)) != len(hook_names):
            raise ValueError("attribute hook namespaces must be unique")
        all_keys: set[str] = set()
        for attribute_hook in self.attribute_hooks:
            collisions = all_keys & attribute_hook.allowlisted_keys
            if collisions:
                raise ValueError("attribute hook allowlists contain duplicate keys")
            all_keys.update(attribute_hook.allowlisted_keys)

    def _make_fingerprint(self) -> str:
        prompt_digest = (
            None
            if self.prompt_template is None
            else hashlib.sha256(self.prompt_template.encode("utf-8")).hexdigest()
        )
        auditor_identity = (
            None
            if self.auditor is None
            else {
                "identity": _validate_identity(self.auditor.identity, "auditor identity"),
                "version": _validate_identity(self.auditor.version, "auditor version"),
            }
        )
        heuristic_identity = {
            "identity": _validate_identity(
                self.heuristic_scanner.identity, "heuristic scanner identity"
            ),
            "version": _validate_identity(
                self.heuristic_scanner.version, "heuristic scanner version"
            ),
        }
        payload = {
            "version": 1,
            "scanner": {
                "identity": self.config.scanner_identity,
                "version": self.config.scanner_version,
            },
            "max_content_bytes": self.config.max_content_bytes,
            "risk_threshold": _RISK_THRESHOLD,
            "prompt_sha256": prompt_digest,
            "auditor": auditor_identity,
            "heuristic_scanner": heuristic_identity,
            "heuristic_rules": [
                {"name": rule.name, "fingerprint": rule.fingerprint}
                for rule in self.heuristic_rules
            ],
            "attribute_hooks": [
                {
                    "name": hook.name,
                    "fingerprint": hook.fingerprint,
                    "allowlisted_keys": sorted(hook.allowlisted_keys),
                }
                for hook in self.attribute_hooks
            ],
            "hooks": self.hook_fingerprints,
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    async def evaluate(self, item: ScanItem) -> ScanResult:
        return await self._evaluate(item, persist=True, run_post=True)

    async def scan_content(
        self,
        content: str,
        *,
        domain: Literal["document", "chunk"] = "document",
    ) -> ScanResult:
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        if domain not in ("document", "chunk"):
            raise ValueError("domain must be 'document' or 'chunk'")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        item = ScanItem(domain, digest, content)
        return await self._evaluate(item, persist=False, run_post=False)

    async def run_pass(
        self,
        limit: int | None = None,
        dry_run: bool = False,
        stop_requested: Callable[[], bool] | Event | None = None,
    ) -> ScanReport:
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 1
        ):
            raise ValueError("limit must be a positive integer or None")
        if not isinstance(dry_run, bool):
            raise ValueError("dry_run must be a bool")
        should_stop = _stop_predicate(stop_requested)
        if not dry_run:
            self.reset_results({"status": ScanStatus.PENDING.value})

        requested = evaluated = clean = blocked = failed = 0
        remaining = limit
        for domain in ("document", "chunk"):
            if remaining == 0 or should_stop():
                break
            cursor: str | None = None
            while remaining is None or remaining > 0:
                page_limit = (
                    self.config.batch_size
                    if remaining is None
                    else min(self.config.batch_size, remaining)
                )
                items = self.repository.unscanned_content(
                    domain,
                    self._fingerprint,
                    page_limit,
                    after_sha256=cursor,
                )
                if not items:
                    break
                requested += len(items)
                cursor = items[-1].sha256
                if remaining is not None:
                    remaining -= len(items)
                for item in items:
                    if should_stop():
                        break
                    result = await self._evaluate(
                        item,
                        persist=not dry_run,
                        run_post=not dry_run,
                    )
                    evaluated += 1
                    if result.status is ScanStatus.CLEAN:
                        clean += 1
                    elif result.status is ScanStatus.BLOCKED:
                        blocked += 1
                    else:
                        failed += 1
                if should_stop() or len(items) < page_limit:
                    break
        return ScanReport(requested, evaluated, clean, blocked, failed, dry_run)

    def reset_results(self, selector: Mapping[str, object], dry_run: bool = False) -> int:
        normalized = dict(selector)
        namespace = normalized.get("namespace", _RESULT_NAMESPACE)
        if namespace != _RESULT_NAMESPACE:
            raise ValueError("scan engine may only reset its configured result namespace")
        normalized["namespace"] = _RESULT_NAMESPACE
        return self.repository.reset_scan_results(normalized, dry_run=dry_run)

    async def _evaluate(
        self,
        item: ScanItem,
        *,
        persist: bool,
        run_post: bool,
    ) -> ScanResult:
        _validate_item(item)
        if persist:
            pending = ScanResult(ScanStatus.PENDING, None, self._fingerprint)
            self._persist(item, pending, self._attribute_values(pending, {}))

        result, attribute_values = await self._evaluate_stages(item)
        if persist:
            self._persist(item, result, self._attribute_values(result, attribute_values))
        if run_post and self.post_scan is not None:
            try:
                post_result = ScanResult(
                    result.status,
                    result.risk,
                    result.fingerprint,
                    result.attributes,
                    result.error_code,
                )
                await self.post_scan(item, post_result)
            except Exception as exc:
                code = _error_code(exc)
                _LOG.error("scan post-hook failed code=%s", code)
                raise RuntimeError(f"scan post-hook failed: {code}") from exc
        return result

    async def _evaluate_stages(self, item: ScanItem) -> tuple[ScanResult, dict[str, object]]:
        stage = "pre_scan"
        try:
            if self.pre_scan is not None:
                reason = await self.pre_scan(item)
                if reason is not None:
                    if not isinstance(reason, str) or not reason.strip():
                        raise ValueError("pre_scan skip reason must be non-empty text")
                    return ScanResult(
                        ScanStatus.SKIPPED,
                        None,
                        self._fingerprint,
                        {"skip_reason": "pre_scan"},
                    ), {}

            stage = "oversize"
            if len(item.content.encode("utf-8")) > self.config.max_content_bytes:
                return ScanResult(
                    ScanStatus.SKIPPED,
                    None,
                    self._fingerprint,
                    {"skip_reason": "oversize"},
                ), {}

            stage = "heuristics"
            findings = list(self.heuristic_scanner.scan(item))
            for rule in self.heuristic_rules:
                findings.extend(await rule.evaluate(item))
            risk = max((finding.risk for finding in findings), default=0)

            if self.auditor is not None:
                stage = "prompt_context"
                context = (
                    ""
                    if self.prompt_context is None
                    else await self.prompt_context(item, tuple(findings))
                )
                stage = "auditor"
                prompt = render_prompt(self.prompt_template or "", item.content, context)
                parsed = parse_scan_response(await self.auditor.audit(prompt))
                findings.extend(parsed.findings)
                risk = max(risk, parsed.risk)

            stage = "risk_policy"
            denied = (
                False
                if self.risk_policy is None
                else await self.risk_policy(item, tuple(findings), risk)
            )
            if not isinstance(denied, bool):
                raise ValueError("risk_policy must return a bool")
            attributes = _finding_attributes(findings, denied)
            stage = "attribute_hooks"
            attribute_values: dict[str, object] = {}
            for hook in self.attribute_hooks:
                values = await hook.evaluate(item)
                copied = _bounded_attributes(values)
                if set(copied) - hook.allowlisted_keys:
                    raise ValueError("attribute hook returned a non-allowlisted key")
                attribute_values[hook.name] = copied

            status = ScanStatus.BLOCKED if risk >= _RISK_THRESHOLD or denied else ScanStatus.CLEAN
            return ScanResult(status, risk, self._fingerprint, attributes), attribute_values
        except Exception as exc:
            code = _error_code(exc)
            _LOG.error("scan evaluation failed stage=%s code=%s", stage, code)
            return (
                ScanResult(
                    ScanStatus.ERROR,
                    None,
                    self._fingerprint,
                    {"failure_stage": stage},
                    code,
                ),
                {},
            )

    def _attribute_values(
        self, result: ScanResult, hook_values: Mapping[str, object]
    ) -> dict[str, object]:
        scan_values: dict[str, object] = {
            "status": result.status.value,
            "risk": result.risk,
            "fingerprint": result.fingerprint,
            **result.attributes,
        }
        if result.error_code is not None:
            scan_values["error_code"] = result.error_code
        values = {_RESULT_NAMESPACE: scan_values, **hook_values}
        namespaces = {_RESULT_NAMESPACE, *(hook.name for hook in self.attribute_hooks)}
        if set(values) - namespaces:
            raise ValueError("scan result contains an unconfigured namespace")
        return values

    def _persist(
        self,
        item: ScanItem,
        result: ScanResult,
        values: Mapping[str, object],
    ) -> None:
        namespaces = (_RESULT_NAMESPACE, *(hook.name for hook in self.attribute_hooks))
        self.repository.replace_attributes(
            item.domain,
            item.sha256,
            values,
            namespaces=namespaces,
        )


def _validate_item(item: ScanItem) -> None:
    if not isinstance(item, ScanItem):
        raise TypeError("item must be a ScanItem")
    digest = hashlib.sha256(item.content.encode("utf-8")).hexdigest()
    if digest != item.sha256:
        raise ValueError("scan item content does not match its SHA-256")


def _validate_identity(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _error_code(error: Exception) -> str:
    return type(error).__name__.lower()


def _stop_predicate(
    value: Callable[[], bool] | Event | None,
) -> Callable[[], bool]:
    if value is None:
        return lambda: False
    if isinstance(value, Event):
        return value.is_set
    return value


def _finding_attributes(findings: Sequence[Finding], denied: bool) -> dict[str, JSONValue]:
    attributes: dict[str, JSONValue] = {
        "findings": [{"rule_id": finding.rule_id, "risk": finding.risk} for finding in findings]
    }
    if denied:
        attributes["risk_policy_denied"] = True
    return attributes


def _bounded_attributes(values: Mapping[str, object]) -> dict[str, JSONValue]:
    copied = json_object_copy(values, max_depth=_ATTRIBUTE_DEPTH)
    encoded = json.dumps(
        copied,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > _ATTRIBUTE_LIMIT:
        raise ValueError("attribute hook output exceeds 64 KiB")
    return copied
