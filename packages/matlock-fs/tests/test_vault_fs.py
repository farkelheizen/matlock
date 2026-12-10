from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from matlock_fs import (
    ConcurrentModification,
    FileTooLarge,
    FileUnavailable,
    UnsafePath,
    VaultFS,
)


class VaultFSTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.fs = VaultFS(self.root)

    def tearDown(self) -> None:
        self.fs.close()
        self.temporary.cleanup()

    def test_read_snapshot_hash_and_limit(self) -> None:
        content = b"# Hello\r\n"
        (self.root / "note.md").write_bytes(content)

        snapshot = self.fs.read_file("note.md")

        self.assertEqual(snapshot.raw_bytes, content)
        self.assertEqual(snapshot.raw_sha256, hashlib.sha256(content).hexdigest())
        self.assertEqual(snapshot.version, snapshot.raw_sha256)
        with self.assertRaises(FileTooLarge):
            self.fs.read_file("note.md", max_bytes=2)

    def test_rejects_noncanonical_relative_paths(self) -> None:
        for path in ("../outside.md", "/absolute.md", "C:/outside.md", "a//b.md"):
            with self.subTest(path=path), self.assertRaises(UnsafePath):
                self.fs.read_file(path)

    def test_atomic_create_replace_conflict_and_delete(self) -> None:
        created = self.fs.write_file_atomic(
            "folder/note.md", b"first", create_only=True, create_parents=True
        )
        self.assertEqual(stat.S_IMODE((self.root / "folder").stat().st_mode), 0o700)

        replaced = self.fs.write_file_atomic(
            "folder/note.md", b"second", expected_sha256=created.raw_sha256
        )
        self.assertEqual(replaced.raw_bytes, b"second")
        self.assertNotEqual(created.raw_sha256, replaced.raw_sha256)
        with self.assertRaises(ConcurrentModification):
            self.fs.write_file_atomic(
                "folder/note.md", b"stale", expected_sha256=created.raw_sha256
            )
        with self.assertRaises(ConcurrentModification):
            self.fs.write_file_atomic("folder/note.md", b"duplicate", create_only=True)

        self.fs.delete_file("folder/note.md", replaced.raw_sha256)
        self.assertFalse(self.fs.file_exists("folder/note.md"))

    def test_preserves_existing_file_and_directory_modes(self) -> None:
        folder = self.root / "existing"
        folder.mkdir(mode=0o755)
        os.chmod(folder, 0o755)
        path = folder / "note.md"
        path.write_bytes(b"old")
        os.chmod(path, 0o640)

        result = self.fs.write_file_atomic("existing/note.md", b"new")

        self.assertEqual(result.raw_bytes, b"new")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)

    def test_rejects_symlink_traversal_and_hard_links(self) -> None:
        outside = self.root.parent / f"{self.root.name}-outside"
        outside.write_text("outside")
        (self.root / "link.md").symlink_to(outside)
        (self.root / "linked-dir").symlink_to(outside.parent, target_is_directory=True)
        (self.root / "hard.md").hardlink_to(outside)
        try:
            with self.assertRaises(UnsafePath):
                self.fs.read_file("link.md")
            with self.assertRaises(UnsafePath):
                self.fs.read_file("linked-dir/file.md")
            with self.assertRaises(UnsafePath):
                self.fs.read_file("hard.md")
            inventory = self.fs.list_markdown()
            self.assertFalse(inventory.complete)
            self.assertEqual(inventory.paths, ())
        finally:
            outside.unlink()

    def test_inventory_is_sorted_and_ignores_symlinks(self) -> None:
        (self.root / "z.md").write_text("z")
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "a.md").write_text("a")
        (self.root / "shortcut").symlink_to(nested, target_is_directory=True)

        inventory = self.fs.list_markdown()

        self.assertTrue(inventory.complete)
        self.assertEqual(inventory.paths, ("nested/a.md", "z.md"))

    def test_file_exists_does_not_follow_symlink(self) -> None:
        target = self.root / "target"
        target.write_text("data")
        (self.root / "link").symlink_to(target)

        with self.assertRaises(UnsafePath):
            self.fs.file_exists("link")
        self.assertFalse(self.fs.file_exists("missing"))
        self.assertFalse(self.fs.file_exists("missing/child.md"))

    def test_missing_parent_errors_and_reentrant_writer_lock(self) -> None:
        with self.assertRaises(FileUnavailable):
            self.fs.read_file("missing/child.md")
        with self.assertRaises(FileUnavailable):
            self.fs.write_file_atomic("missing/child.md", b"data")

        with self.fs.write_lock():
            snapshot = self.fs.write_file_atomic("nested.md", b"data")
        self.assertEqual(snapshot.raw_bytes, b"data")

    def test_delete_reports_committed_unlink_when_directory_sync_fails(self) -> None:
        target = self.root / "note.md"
        target.write_bytes(b"data")
        expected = hashlib.sha256(b"data").hexdigest()

        with patch("matlock_fs.vault_fs.os.fsync", side_effect=OSError("sync failed")):
            with self.assertRaisesRegex(FileUnavailable, "delete committed"):
                self.fs.delete_file("note.md", expected)

        self.assertFalse(target.exists())

    def test_temporary_name_never_has_markdown_suffix(self) -> None:
        names: list[str] = []
        replace = os.replace

        def capture(source: str, destination: str, **kwargs: object) -> None:
            names.append(source)
            replace(source, destination, **kwargs)

        with patch("matlock_fs.vault_fs.os.replace", side_effect=capture):
            self.fs.write_file_atomic("note.md", b"data")

        self.assertEqual(len(names), 1)
        self.assertTrue(Path(names[0]).name.startswith(".matlock-tmp-"))
        self.assertFalse(names[0].endswith(".md"))

    def test_failed_write_cleans_new_parent_directories(self) -> None:
        with patch("matlock_fs.vault_fs.os.write", side_effect=OSError("write failed")):
            with self.assertRaises(FileUnavailable):
                self.fs.write_file_atomic("new/nested/note.md", b"data", create_parents=True)

        self.assertFalse((self.root / "new").exists())
