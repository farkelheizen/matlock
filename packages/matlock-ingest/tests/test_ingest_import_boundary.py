from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).parents[1] / "src" / "matlock_ingest"
ALLOWED_TOP_LEVEL = set(sys.stdlib_module_names) | {
    "matlock_db",
    "matlock_fs",
    "matlock_history",
    "matlock_models",
    "matlock_text",
    "watchdog",
}


class ImportBoundaryTests(unittest.TestCase):
    def test_package_imports_only_tier_one_and_watcher_dependencies(self) -> None:
        imported: set[str] = set()
        for source in PACKAGE_ROOT.glob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".", 1)[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.add(node.module.split(".", 1)[0])
        self.assertLessEqual(imported - {"matlock_ingest"}, ALLOWED_TOP_LEVEL)


if __name__ == "__main__":
    unittest.main()
