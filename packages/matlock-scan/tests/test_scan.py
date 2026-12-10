from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

from matlock_db import DatabaseConfig, initialize_repository
from matlock_models import (
    Chunk,
    IndexedDocument,
    JSONValue,
    ScanItem,
    ScanResult,
    ScanStatus,
)
from matlock_scan import (
    AttributeHook,
    Finding,
    HeuristicRule,
    ScanEngine,
    ScanJobContext,
    ScannerConfig,
    parse_scan_response,
    render_prompt,
)


def digest(value: str | bytes) -> str:
    data = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def indexed_document(path: str, body: str) -> IndexedDocument:
    return IndexedDocument(
        path=path,
        raw_sha256=digest(body),
        body=body,
        body_sha256=digest(body),
        effective_metadata={"private": "not scanner input"},
        processing_fingerprint=digest("process"),
    )


def indexed_chunk(path: str, ordinal: int, content: str) -> Chunk:
    return Chunk(
        f"{digest(f'{path}:{ordinal}')[:24]}",
        path,
        ordinal,
        content,
        digest(content),
    )


class ScanEngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.repository = initialize_repository(
            DatabaseConfig(Path(self.temp.name) / "index.sqlite3", "scan-test")
        )

    def tearDown(self) -> None:
        self.repository.close()
        self.temp.cleanup()

    def add_document(self, path: str, body: str, chunks: Sequence[str] = ()) -> None:
        document = indexed_document(path, body)
        indexed_chunks = [
            indexed_chunk(path, ordinal, text) for ordinal, text in enumerate(chunks)
        ]
        self.repository.replace_document(document, indexed_chunks)

    def namespace_attributes(
        self, domain: str, sha256: str, namespace: str = "secret_scan"
    ) -> dict[str, JSONValue]:
        value = self.repository.get_attributes(domain, sha256).get(namespace)
        if not isinstance(value, dict):
            raise AssertionError(f"missing attribute namespace: {namespace}")
        return value

    async def test_pass_deduplicates_content_by_domain_and_fingerprint(self) -> None:
        self.add_document("notes/one.md", "same body", ("same chunk",))
        self.add_document("notes/two.md", "same body", ("same chunk",))
        engine = ScanEngine(self.repository)

        report = await engine.run_pass(limit=10)

        self.assertEqual((report.requested, report.evaluated, report.clean), (2, 2, 2))
        self.assertEqual(
            self.namespace_attributes("document", digest("same body"))["status"],
            "clean",
        )
        self.assertEqual(
            self.namespace_attributes("chunk", digest("same chunk"))["status"],
            "clean",
        )
        self.assertEqual((await engine.run_pass(limit=10)).requested, 0)

    async def test_unlimited_pass_and_dry_run_traverse_bounded_pages(self) -> None:
        bodies = ("body one", "body two", "body three")
        for position, body in enumerate(bodies):
            self.add_document(f"notes/{position}.md", body)
        engine = ScanEngine(
            self.repository,
            config=ScannerConfig(batch_size=1),
        )

        report = await engine.run_pass()

        self.assertEqual((report.requested, report.evaluated, report.clean), (3, 3, 3))

        dry_repository = initialize_repository(
            DatabaseConfig(Path(self.temp.name) / "dry.sqlite3", "dry-scan-test")
        )
        try:
            for position, body in enumerate(bodies):
                dry_repository.replace_document(
                    indexed_document(f"dry/{position}.md", body),
                    [],
                )
            dry_engine = ScanEngine(
                dry_repository,
                config=ScannerConfig(batch_size=1),
            )
            dry_report = await dry_engine.run_pass(dry_run=True)
            self.assertEqual(
                (dry_report.requested, dry_report.evaluated, dry_report.clean),
                (3, 3, 3),
            )
            self.assertTrue(
                all(
                    dry_repository.get_attributes("document", digest(body)) == {}
                    for body in bodies
                )
            )
        finally:
            dry_repository.close()

    async def test_heuristic_result_is_blocked_without_persisting_secret_text(self) -> None:
        secret = "password=abcdefghijklmnop"
        engine = ScanEngine(self.repository)

        result = await engine.scan_content(secret)

        self.assertEqual(result.status, ScanStatus.BLOCKED)
        self.assertGreaterEqual(result.risk or 0, 5)
        self.assertNotIn(secret, json.dumps(result.attributes))
        self.assertEqual(
            self.repository.get_attributes("document", digest(secret)),
            {},
        )

    async def test_run_pass_exposes_pending_until_auditor_finishes(self) -> None:
        body = "body-only scanner input"
        self.add_document("private/path.md", body)
        entered = asyncio.Event()
        release = asyncio.Event()

        class DelayedAuditor:
            identity = "test-auditor"
            version = "1"

            async def audit(self, prompt: str) -> str:
                self.assert_prompt(prompt)
                entered.set()
                await release.wait()
                return '{"risk":0,"findings":[]}'

            @staticmethod
            def assert_prompt(prompt: str) -> None:
                if "private/path.md" in prompt or "not scanner input" in prompt:
                    raise AssertionError("scanner input included private metadata")

        engine = ScanEngine(
            self.repository,
            auditor=DelayedAuditor(),
            prompt_template="Scan literal content: {content}",
        )
        task = asyncio.create_task(engine.run_pass(limit=1))
        await asyncio.wait_for(entered.wait(), timeout=1)
        self.assertEqual(
            self.namespace_attributes("document", digest(body))["status"],
            "pending",
        )

        release.set()
        report = await task
        self.assertEqual(report.clean, 1)
        self.assertEqual(
            self.namespace_attributes("document", digest(body))["status"],
            "clean",
        )

    async def test_incomplete_pending_result_is_retried_on_the_next_pass(self) -> None:
        body = "recover pending scan"
        self.add_document("notes/pending.md", body)
        engine = ScanEngine(self.repository)
        self.repository.set_attributes(
            "document",
            digest(body),
            {
                "secret_scan": {
                    "status": "pending",
                    "risk": None,
                    "fingerprint": engine.fingerprint,
                },
                "unrelated": {"retained": True},
            },
        )

        report = await engine.run_pass(limit=1)

        self.assertEqual(report.clean, 1)
        self.assertEqual(
            self.namespace_attributes("document", digest(body))["status"],
            "clean",
        )
        self.assertEqual(
            self.namespace_attributes("document", digest(body), "unrelated"),
            {"retained": True},
        )

    async def test_ordered_async_hooks_and_attribute_allowlist(self) -> None:
        events: list[str] = []
        body = "hook-order body"
        self.add_document("notes/hooks.md", body)

        class TestHeuristics:
            identity = "test-heuristics"
            version = "1"

            def scan(self, item: ScanItem) -> Sequence[Finding]:
                events.append("heuristics")
                return (Finding("test_rule", 2),)

        class TestAuditor:
            identity = "test-auditor"
            version = "1"

            async def audit(self, prompt: str) -> str:
                events.append("auditor")
                if "{literal}" not in prompt:
                    raise AssertionError("content was not substituted literally")
                return '{"risk":3,"findings":[{"rule_id":"model_rule","risk":3}]}'

        async def pre_scan(_item: ScanItem) -> str | None:
            events.append("pre_scan")
            return None

        async def heuristic_rule(_item: ScanItem) -> tuple[Finding, ...]:
            events.append("heuristic_rule")
            return (Finding("injected_rule", 4),)

        async def prompt_context(
            _item: ScanItem, _findings: tuple[Finding, ...]
        ) -> str:
            events.append("prompt_context")
            return "extra context"

        async def risk_policy(
            _item: ScanItem, _findings: tuple[Finding, ...], _risk: int
        ) -> bool:
            events.append("risk_policy")
            return False

        async def attributes(_item: ScanItem) -> dict[str, object]:
            events.append("attribute")
            return {"label": "public"}

        async def post_scan(item: ScanItem, result: ScanResult) -> None:
            events.append("post_scan")
            self.assertEqual(result.status, ScanStatus.CLEAN)
            stored = self.namespace_attributes(item.domain, item.sha256)
            self.assertEqual(stored["status"], "clean")
            findings = result.attributes.get("findings")
            if isinstance(findings, list):
                findings.clear()

        engine = ScanEngine(
            self.repository,
            heuristic_scanner=TestHeuristics(),
            heuristic_rules=(
                HeuristicRule("injected", digest("rule"), heuristic_rule),
            ),
            auditor=TestAuditor(),
            prompt_template="Scan {content} with {context}",
            pre_scan=pre_scan,
            prompt_context=prompt_context,
            risk_policy=risk_policy,
            attribute_hooks=(
                AttributeHook(
                    "project_scan",
                    digest("project-hook"),
                    attributes,
                    frozenset({"label"}),
                ),
            ),
            post_scan=post_scan,
            hook_fingerprints={
                "pre_scan": digest("pre"),
                "prompt_context": digest("context"),
                "risk_policy": digest("risk"),
                "post_scan": digest("post"),
            },
        )

        result = await engine.evaluate(
            ScanItem(
                "document",
                digest(body + " {literal}"),
                body + " {literal}",
            )
        )

        self.assertEqual(result.status, ScanStatus.CLEAN)
        self.assertEqual(result.risk, 4)
        result_findings = result.attributes.get("findings")
        self.assertIsInstance(result_findings, list)
        assert isinstance(result_findings, list)
        self.assertEqual(len(result_findings), 3)
        self.assertEqual(
            events,
            [
                "pre_scan",
                "heuristics",
                "heuristic_rule",
                "prompt_context",
                "auditor",
                "risk_policy",
                "attribute",
                "post_scan",
            ],
        )
        self.assertEqual(
            self.namespace_attributes(
                "document", digest(body + " {literal}"), "project_scan"
            ),
            {"label": "public"},
        )

    async def test_malformed_model_output_persists_error_not_clean(self) -> None:
        body = "content"
        item = ScanItem("document", digest(body), body)

        class BrokenAuditor:
            identity = "broken-auditor"
            version = "1"

            async def audit(self, _prompt: str) -> str:
                return "not json"

        engine = ScanEngine(
            self.repository,
            auditor=BrokenAuditor(),
            prompt_template="Scan {content}",
        )

        result = await engine.evaluate(item)

        self.assertEqual(result.status, ScanStatus.ERROR)
        stored = self.namespace_attributes("document", digest(body))
        self.assertEqual(stored["status"], "error")
        self.assertEqual(stored["error_code"], "valueerror")

    async def test_oversize_and_prescan_skip_are_fail_closed(self) -> None:
        content = "larger than cap"
        engine = ScanEngine(
            self.repository,
            config=ScannerConfig(max_content_bytes=4),
        )

        oversized = await engine.scan_content(content)

        self.assertEqual(oversized.status, ScanStatus.SKIPPED)
        self.assertEqual(oversized.attributes["skip_reason"], "oversize")
        self.assertEqual(self.repository.get_attributes("document", digest(content)), {})

        async def skip(_item: ScanItem) -> str | None:
            return "operator skip"

        skipped_engine = ScanEngine(
            self.repository,
            pre_scan=skip,
            hook_fingerprints={"pre_scan": digest("skip-hook")},
        )
        item = ScanItem("document", digest("small"), "small")
        skipped = await skipped_engine.evaluate(item)
        self.assertEqual(skipped.status, ScanStatus.SKIPPED)
        stored = self.namespace_attributes("document", item.sha256)
        self.assertEqual(stored["skip_reason"], "pre_scan")

    async def test_attribute_failures_clear_owned_namespaces_only(self) -> None:
        body = "attribute output"
        self.add_document("notes/attributes.md", body)
        body_hash = digest(body)
        self.repository.set_attributes(
            "document",
            body_hash,
            {
                "secret_scan": {"status": "blocked"},
                "project_scan": {"label": "stale"},
                "unrelated": {"retained": True},
            },
        )

        async def invalid_attributes(_item: ScanItem) -> dict[str, object]:
            return {"private": "not allowlisted"}

        engine = ScanEngine(
            self.repository,
            attribute_hooks=(
                AttributeHook(
                    "project_scan",
                    digest("new-hook"),
                    invalid_attributes,
                    frozenset({"label"}),
                ),
            ),
        )
        result = await engine.evaluate(ScanItem("document", body_hash, body))

        self.assertEqual(result.status, ScanStatus.ERROR)
        attrs = self.repository.get_attributes("document", body_hash)
        self.assertNotIn("project_scan", attrs)
        self.assertEqual(
            self.namespace_attributes("document", body_hash, "unrelated"),
            {"retained": True},
        )
        self.assertEqual(
            self.namespace_attributes("document", body_hash)["status"],
            "error",
        )

    async def test_attribute_hooks_enforce_output_bounds_and_startup_collisions(self) -> None:
        body = "bounded attributes"
        self.add_document("notes/bounds.md", body)

        async def oversized(_item: ScanItem) -> dict[str, object]:
            return {"label": "x" * (64 * 1024 + 1)}

        engine = ScanEngine(
            self.repository,
            attribute_hooks=(
                AttributeHook(
                    "project_scan",
                    digest("large-hook"),
                    oversized,
                    frozenset({"label"}),
                ),
            ),
        )
        result = await engine.evaluate(ScanItem("document", digest(body), body))
        self.assertEqual(result.status, ScanStatus.ERROR)
        self.assertEqual(
            self.namespace_attributes("document", digest(body))["status"],
            "error",
        )

        async def empty(_item: ScanItem) -> dict[str, object]:
            return {}

        with self.assertRaises(ValueError):
            AttributeHook("secret_scan", digest("reserved"), empty)
        with self.assertRaises(ValueError):
            ScanEngine(
                self.repository,
                attribute_hooks=(
                    AttributeHook("first", digest("one"), empty, frozenset({"key"})),
                    AttributeHook("second", digest("two"), empty, frozenset({"key"})),
                ),
            )

    async def test_dry_run_limit_reset_and_fingerprint_invalidation(self) -> None:
        body = "password=abcdefghijklmnop"
        self.add_document("notes/one.md", body)
        engine = ScanEngine(self.repository)

        dry_run = await engine.run_pass(limit=1, dry_run=True)
        self.assertEqual((dry_run.requested, dry_run.blocked), (1, 1))
        self.assertEqual(self.repository.get_attributes("document", digest(body)), {})

        first = await engine.run_pass(limit=1)
        self.assertEqual(first.blocked, 1)
        self.repository.set_attributes(
            "document", digest(body), {"unrelated": {"keep": True}}
        )
        self.assertEqual(
            engine.reset_results(
                {"status": "blocked", "risk": 8},
                dry_run=True,
            ),
            1,
        )
        attrs = self.repository.get_attributes("document", digest(body))
        self.assertEqual(self.namespace_attributes("document", digest(body))["status"], "blocked")
        self.assertEqual(engine.reset_results({"status": "blocked", "risk": 8}), 1)
        attrs = self.repository.get_attributes("document", digest(body))
        self.assertNotIn("secret_scan", attrs)
        self.assertEqual(attrs["unrelated"], {"keep": True})

        changed = ScanEngine(
            self.repository,
            config=ScannerConfig(scanner_version="2"),
        )
        self.assertNotEqual(engine.fingerprint, changed.fingerprint)
        self.assertEqual((await changed.run_pass(limit=1)).blocked, 1)

    async def test_prompt_parser_and_fingerprint_guards(self) -> None:
        self.assertEqual(
            render_prompt("Use {content}", "literal {content}"),
            "Use literal {content}",
        )
        self.assertEqual(
            render_prompt(
                "Use {content} and {context}",
                "literal {content} {context}",
                "context has {content} {context}",
            ),
            "Use literal {content} {context} and context has {content} {context}",
        )
        parsed = parse_scan_response(
            '{"risk":4,"findings":[{"rule_id":"model","risk":3}]}'
        )
        self.assertEqual((parsed.risk, parsed.findings), (4, (Finding("model", 3),)))
        with self.assertRaises(ValueError):
            parse_scan_response('{"risk":true,"findings":[]}')
        with self.assertRaises(ValueError):
            render_prompt("No placeholder", "content")
        engine = ScanEngine(self.repository)
        item = ScanItem("document", digest("expected"), "different")
        with self.assertRaises(ValueError):
            await engine.evaluate(item)

        class NoopAuditor:
            identity = "noop"
            version = "1"

            async def audit(self, _prompt: str) -> str:
                return '{"risk":0,"findings":[]}'

        first_prompt = ScanEngine(
            self.repository,
            auditor=NoopAuditor(),
            prompt_template="First: {content}",
        )
        second_prompt = ScanEngine(
            self.repository,
            auditor=NoopAuditor(),
            prompt_template="Second: {content}",
        )
        self.assertNotEqual(first_prompt.fingerprint, second_prompt.fingerprint)
        self.assertEqual(ScanJobContext(("notes/a.md",), (0,)).source_paths, ("notes/a.md",))
        with self.assertRaises(ValueError):
            ScanJobContext(("../outside.md",), ())


if __name__ == "__main__":
    unittest.main()
