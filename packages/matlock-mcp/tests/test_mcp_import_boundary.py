from __future__ import annotations

import ast
import unittest
from pathlib import Path

_ALLOWED_PACKAGES = {"matlock_auth", "matlock_models", "matlock_vault"}


class MCPImportBoundaryTests(unittest.TestCase):
    def test_mcp_does_not_import_database_or_filesystem_packages(self) -> None:
        package_root = Path(__file__).parents[1] / "src" / "matlock_mcp"
        for source in package_root.glob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    modules = [node.module or ""]
                else:
                    continue
                for module in modules:
                    root = module.split(".", 1)[0]
                    if root.startswith("matlock_"):
                        with self.subTest(source=source.name, module=module):
                            self.assertIn(root, _ALLOWED_PACKAGES)


if __name__ == "__main__":
    unittest.main()
