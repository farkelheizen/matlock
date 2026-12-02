from __future__ import annotations

import unittest

from matlock_text import (
    InvalidMarkdown,
    TextConfig,
    TextTooLarge,
    parse_body,
    parse_markdown,
    parse_metadata_text,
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

    def test_metadata_input_formats_are_strict_and_bounded(self) -> None:
        self.assertEqual(parse_metadata_text("date: 2026-01-02\nitems: [1, null]", "yaml"),
                         {"date": "2026-01-02", "items": [1, None]})
        self.assertEqual(parse_metadata_text('{"items":[1,null]}', "json"), {"items": [1, None]})
        for value, format in (
            ("a: 1\na: 2", "yaml"),
            ("1: value", "yaml"),
            ("a: &x 1\nb: *x", "yaml"),
            ("[one]", "yaml"),
            ('{"a":1,"a":2}', "json"),
            ('{"a":NaN}', "json"),
            ("a: 1", "json"),
        ):
            with self.subTest(value=value), self.assertRaises(InvalidMarkdown):
                parse_metadata_text(value, format)
        with self.assertRaises(TextTooLarge):
            parse_metadata_text("abc: value", "yaml", TextConfig(max_frontmatter_bytes=4))
        with self.assertRaises(InvalidMarkdown):
            parse_metadata_text("a: {b: {c: 1}}", "yaml", TextConfig(max_depth=1))

    def test_body_parser_preserves_body_and_rejects_bad_header(self) -> None:
        self.assertEqual(parse_body("a.md", "\ufeffplain\r\n"), (None, "\ufeffplain\r\n"))
        self.assertEqual(
            parse_body("a.md", "---\r\nkey: value\r\n---\r\nbody\r\n"),
            ({"key": "value"}, "body\r\n"),
        )
        with self.assertRaises(InvalidMarkdown):
            parse_body("a.md", "---\nno closing delimiter")


if __name__ == "__main__":
    unittest.main()
