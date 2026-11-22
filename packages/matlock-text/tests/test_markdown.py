from __future__ import annotations

import unittest

from matlock_text import (
    InvalidMarkdown,
    TextConfig,
    TextTooLarge,
    parse_markdown,
    serialize_markdown,
)


class MarkdownTests(unittest.TestCase):
    def test_parser_handles_bom_dates_and_preserves_body_line_endings(self) -> None:
        raw = b"\xef\xbb\xbf---\r\ntitle: Notes\r\ncreated: 2026-11-22\r\n---\r\n\r\nBody\r\n"

        document = parse_markdown("notes.md", raw)

        self.assertEqual(document.frontmatter, {"title": "Notes", "created": "2026-11-22"})
        self.assertEqual(document.body, "\r\nBody\r\n")

    def test_parser_without_frontmatter_preserves_text(self) -> None:
        body = "# No frontmatter\r\n\r\nText\n"

        document = parse_markdown("notes.md", body.encode())

        self.assertEqual(document.frontmatter, {})
        self.assertEqual(document.body, body)

    def test_invalid_or_ambiguous_yaml_is_rejected(self) -> None:
        invalid_documents = (
            b"---\na: 1\na: 2\n---\nbody",
            b"---\n? [a, b]\n: value\n---\nbody",
            b"---\nfirst: &value hello\nsecond: *value\n---\nbody",
            b"---\nvalue: !!python/object/apply:os.system ['echo unsafe']\n---\nbody",
            b"---\nvalue: .nan\n---\nbody",
            b"---\n- a sequence is not a metadata mapping\n---\nbody",
            b"---\nbase: {x: 1}\nvalue: {<<: {y: 2}}\n---\nbody",
            b"---\nvalue: &anchored hello\n---\nbody",
        )
        for raw in invalid_documents:
            with self.subTest(raw=raw), self.assertRaises(InvalidMarkdown):
                parse_markdown("notes.md", raw)

    def test_parser_requires_a_closing_frontmatter_delimiter(self) -> None:
        with self.assertRaises(InvalidMarkdown):
            parse_markdown("notes.md", b"---\ntitle: Missing close\n")

    def test_metadata_only_serialization_preserves_body_exactly(self) -> None:
        body = "\n\r\n# Title\r\n\r\nText\n"

        raw = serialize_markdown({"title": "Café", "tags": ["one", "two"]}, body)
        document = parse_markdown("notes.md", raw)

        self.assertEqual(document.frontmatter, {"title": "Café", "tags": ["one", "two"]})
        self.assertEqual(document.body, body)

    def test_text_limits_are_explicit(self) -> None:
        config = TextConfig(
            max_file_bytes=128,
            max_frontmatter_bytes=64,
            max_metadata_bytes=16,
            max_body_bytes=8,
        )
        with self.assertRaises(TextTooLarge):
            parse_markdown("notes.md", b"0123456789", config)
        with self.assertRaises(TextTooLarge):
            serialize_markdown({}, "body too long", config)


if __name__ == "__main__":
    unittest.main()
