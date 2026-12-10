from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).parents[1] / "src" / "matlock_db"
ALLOWED_EXTERNAL = {"matlock_models", "sqlite_vec"}


class ImportBoundaryTests(unittest.TestCase):
    def test_database_imports_only_models_and_its_sqlite_backend(self) -> None:
        imported: set[str] = set()
        for source in PACKAGE_ROOT.glob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".", 1)[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.add(node.module.split(".", 1)[0])
        self.assertLessEqual(
            imported - set(sys.stdlib_module_names), ALLOWED_EXTERNAL
        )


if __name__ == "__main__":
    unittest.main()
