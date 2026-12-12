from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass

from matlock_text import MarkdownNode


@dataclass(frozen=True, slots=True)
class Header:
    sub_document_id: str
    parent_header_id: str | None
    header_text: str
    level: int
    ord_pos: int


def _headings(node: MarkdownNode) -> Iterator[MarkdownNode]:
    if node.kind == "heading":
        yield node
    else:
        for child in node.children:
            yield from _headings(child)


def _text(node: MarkdownNode) -> str:
    if node.kind in ("text", "code_inline", "html_inline"):
        return node.content
    if node.kind in ("softbreak", "hardbreak"):
        return " "
    return "".join(_text(child) for child in node.children)


def extract(ast: MarkdownNode) -> list[Header]:
    results: list[Header] = []
    stack: list[tuple[int, str, tuple[tuple[int, str, int], ...]]] = []
    counts: dict[tuple[str | None, int, str], int] = {}
    for heading in _headings(ast):
        level = int(heading.tag[1:])
        title = _text(heading).strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent_id = stack[-1][1] if stack else None
        path = stack[-1][2] if stack else ()
        occurrence_key = (parent_id, level, title)
        occurrence = counts.get(occurrence_key, 0)
        counts[occurrence_key] = occurrence + 1
        path = (*path, (level, title, occurrence))
        encoded = json.dumps(path, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        header_id = hashlib.sha256(encoded).hexdigest()
        results.append(Header(header_id, parent_id, title, level, len(results)))
        stack.append((level, header_id, path))
    return results
