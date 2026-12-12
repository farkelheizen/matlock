from __future__ import annotations

import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from matlock_cli import HookLoadError, load_config, load_user_hooks
from matlock_cli.config import AppConfig
from matlock_ingest import DocumentContext
from matlock_models import JSONValue


class HookLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary_directory.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.config_path = self.base / "matlock.toml"
        self.config_path.write_text("", encoding="utf-8")
        self.module_name = f"matlock_hook_fixture_{uuid4().hex}"
        self.module_path = self.base / f"{self.module_name}.py"
        self.module_path.write_text(
            "def metadata(context, values):\n"
            "    values['hooked'] = True\n"
            "    return None\n\n"
            "def invalid_signature():\n"
            "    return None\n\n"
            "async def scan_item(item):\n"
            "    return None\n",
            encoding="utf-8",
        )
        sys.path.insert(0, str(self.base))
        importlib.invalidate_caches()

    def tearDown(self) -> None:
        sys.path.remove(str(self.base))
        sys.modules.pop(self.module_name, None)
        self.temporary_directory.cleanup()

    def config(self, settings: str = "") -> AppConfig:
        self.config_path.write_text(settings, encoding="utf-8")
        return load_config(
            self.config_path,
            env={},
            overrides={"vault.root": str(self.vault), "auth.trusted_local": True},
        )

    def test_loads_only_configured_hook_and_fingerprints_module_source(self) -> None:
        config = self.config(f'[ingest.hooks]\nmetadata = "{self.module_name}:metadata"\n')
        bundle = load_user_hooks(config)
        values: dict[str, JSONValue] = {}
        self.assertIsNotNone(bundle.metadata)
        assert bundle.metadata is not None
        bundle.metadata(DocumentContext("note.md", "body"), values)
        self.assertEqual(values, {"hooked": True})
        self.assertEqual(bundle.metadata_fingerprint, bundle.fingerprints["metadata"])
        self.assertEqual(
            bundle.metadata_fingerprint,
            load_user_hooks(config).metadata_fingerprint,
        )
        self.assertEqual(bundle.scan_fingerprints, {})

    def test_loads_typed_sub_document_extractor(self) -> None:
        self.module_path.write_text(
            "from dataclasses import dataclass\n"
            "@dataclass\n"
            "class Record:\n"
            "    sub_document_id: str\n"
            "    title: str\n"
            "def extract(ast):\n"
            "    return [Record('root', 'title')]\n",
            encoding="utf-8",
        )
        importlib.invalidate_caches()
        config = self.config(
            "[[ingest.extractors]]\n"
            f'hook = "{self.module_name}:extract"\n'
            f'record_type = "{self.module_name}:Record"\n'
            'parser_id = "headings"\n'
            'parser_version = "1"\n'
            'table = "headings"\n'
            "auto_create = true\n"
        )
        bundle = load_user_hooks(config)
        self.assertEqual(len(bundle.extractors), 1)
        self.assertEqual(bundle.extractors[0].definition.parser_name, "headings")
        self.assertEqual(
            [field.name for field in bundle.extractors[0].definition.fields],
            ["sub_document_id", "title"],
        )

    def test_rejects_incompatible_signature_and_sync_async_mismatch(self) -> None:
        config = self.config(f'[ingest.hooks]\nmetadata = "{self.module_name}:invalid_signature"\n')
        with self.assertRaisesRegex(HookLoadError, "incompatible signature"):
            load_user_hooks(config)
        config = self.config(f'[scan.hooks]\npre_scan = "{self.module_name}:metadata"\n')
        with self.assertRaisesRegex(HookLoadError, "must be async"):
            load_user_hooks(config)

    def test_loads_async_scan_hooks_with_distinct_fingerprints(self) -> None:
        config = self.config(f'[scan.hooks]\npre_scan = "{self.module_name}:scan_item"\n')
        bundle = load_user_hooks(config)
        self.assertTrue(callable(bundle.pre_scan))
        self.assertEqual(
            set(bundle.scan_fingerprints),
            {"pre_scan"},
        )
        self.assertEqual(
            bundle.scan_fingerprints["pre_scan"],
            bundle.fingerprints["pre_scan"],
        )

    def test_can_validate_auditor_factory_without_constructing_it(self) -> None:
        self.module_path.write_text(
            "def auditor_factory():\n"
            "    raise RuntimeError('auditor runtime must not start during config check')\n",
            encoding="utf-8",
        )
        (self.base / "scan-prompt.md").write_text("Audit {content}.", encoding="utf-8")
        importlib.invalidate_caches()
        config = self.config(
            f'[scan]\nauditor = "{self.module_name}:auditor_factory"\n'
            'prompt_file = "scan-prompt.md"\n'
        )

        bundle = load_user_hooks(config, initialize_auditor=False)

        self.assertIsNone(bundle.auditor)
        self.assertIn("auditor", bundle.fingerprints)

    def test_does_not_import_modules_for_unconfigured_hooks(self) -> None:
        from unittest.mock import patch

        config = self.config()
        with patch(
            "matlock_cli.hooks.importlib.import_module",
            side_effect=AssertionError("unexpected import"),
        ):
            bundle = load_user_hooks(config)
        self.assertIsNone(bundle.metadata)
        self.assertEqual(bundle.fingerprints, {})


if __name__ == "__main__":
    unittest.main()
