from __future__ import annotations

from matlock_ingest.header_parser_example import extract
from matlock_text import parse_markdown_ast


def test_header_hierarchy_duplicates_and_fences() -> None:
    ast = parse_markdown_ast(
        "# **Top**\n\n"
        "### Child\n\n"
        "## Child\n\n"
        "## Child\n\n"
        "```\n# Not a header\n```\n\n"
        "Other\n=====\n"
    )
    headers = extract(ast)

    assert [item.header_text for item in headers] == ["Top", "Child", "Child", "Child", "Other"]
    assert [item.level for item in headers] == [1, 3, 2, 2, 1]
    assert [item.ord_pos for item in headers] == list(range(5))
    assert [item.parent_header_id for item in headers] == [
        None,
        headers[0].sub_document_id,
        headers[0].sub_document_id,
        headers[0].sub_document_id,
        None,
    ]
    assert len({item.sub_document_id for item in headers}) == len(headers)
    assert extract(ast) == headers


def test_duplicate_insertion_shifts_later_identifiers() -> None:
    before = extract(parse_markdown_ast("# Top\n\n## Child\n\n### Descendant\n"))
    after = extract(parse_markdown_ast("# Top\n\n## Child\n\n## Child\n\n### Descendant\n"))
    assert before[1].sub_document_id == after[1].sub_document_id
    assert before[2].sub_document_id != after[3].sub_document_id
    assert after[3].parent_header_id == after[2].sub_document_id
