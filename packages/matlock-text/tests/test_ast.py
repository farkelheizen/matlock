from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest
from matlock_text import InvalidMarkdown, TextConfig, TextTooLarge, parse_markdown_ast


def test_ast_preserves_structure_and_ignores_headings_in_fences() -> None:
    ast = parse_markdown_ast("# **Title**\n\n- [ ] task\n  - nested\n\n```\n# no\n```\n")

    assert [node.kind for node in ast.children] == ["heading", "bullet_list", "fence"]
    heading, task_list, fence = ast.children
    assert (heading.tag, heading.start_line, heading.end_line) == ("h1", 1, 1)
    assert heading.children[0].children[1].kind == "strong"
    assert task_list.children[0].children[1].kind == "bullet_list"
    assert fence.content == "# no\n"
    with pytest.raises(FrozenInstanceError):
        heading.kind = "changed"  # type: ignore[misc]


def test_ast_supports_setext_and_validates_body() -> None:
    ast = parse_markdown_ast("Title\n=====\n")
    assert (ast.children[0].kind, ast.children[0].tag) == ("heading", "h1")
    with pytest.raises(InvalidMarkdown):
        parse_markdown_ast("\ud800")
    with pytest.raises(TextTooLarge):
        parse_markdown_ast("abcd", TextConfig(max_body_bytes=3))


def test_ast_rejects_excessive_nesting_instead_of_silently_truncating() -> None:
    parse_markdown_ast("> " * 62 + "# title\n")
    with pytest.raises(TextTooLarge, match="nesting"):
        parse_markdown_ast("> " * 65 + "# title\n")
