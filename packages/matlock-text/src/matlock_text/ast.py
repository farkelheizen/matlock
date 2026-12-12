from __future__ import annotations

from dataclasses import dataclass, field

from markdown_it import MarkdownIt
from markdown_it.token import Token

from .config import TextConfig
from .errors import InvalidMarkdown, TextTooLarge

_MAX_NODES = 100_000
_MAX_NESTING = 64


@dataclass(frozen=True, slots=True)
class MarkdownNode:
    kind: str
    tag: str
    content: str
    markup: str
    attributes: tuple[tuple[str, str], ...]
    start_line: int | None
    end_line: int | None
    children: tuple[MarkdownNode, ...]


@dataclass(slots=True)
class _Node:
    kind: str
    tag: str = ""
    content: str = ""
    markup: str = ""
    attributes: tuple[tuple[str, str], ...] = ()
    start_line: int | None = None
    end_line: int | None = None
    children: list[_Node] = field(default_factory=list)

    def freeze(self) -> MarkdownNode:
        return MarkdownNode(
            self.kind,
            self.tag,
            self.content,
            self.markup,
            self.attributes,
            self.start_line,
            self.end_line,
            tuple(child.freeze() for child in self.children),
        )


def parse_markdown_ast(body: str, config: TextConfig | None = None) -> MarkdownNode:
    if not isinstance(body, str):
        raise InvalidMarkdown("document body must be text")
    config = TextConfig() if config is None else config
    try:
        body_size = len(body.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise InvalidMarkdown("document body contains invalid Unicode") from exc
    if body_size > config.max_body_bytes:
        raise TextTooLarge("document body exceeds its configured limit")

    parser = MarkdownIt("commonmark", {"maxNesting": _MAX_NESTING + 1})
    root = _Node("document")
    count = 0

    def append_tokens(tokens: list[Token], parent: _Node) -> None:
        nonlocal count
        stack = [parent]
        for token in tokens:
            if token.level >= _MAX_NESTING:
                raise TextTooLarge("Markdown AST exceeds its nesting limit")
            if token.nesting == -1:
                if len(stack) == 1:
                    raise InvalidMarkdown("unbalanced Markdown parser output")
                stack.pop()
                continue
            count += 1
            if count > _MAX_NODES:
                raise TextTooLarge("Markdown AST exceeds its node limit")
            line_map = token.map
            node = _Node(
                kind=token.type.removesuffix("_open"),
                tag=token.tag,
                content=token.content,
                markup=token.markup,
                attributes=tuple(sorted((key, str(value)) for key, value in token.attrs.items())),
                start_line=None if line_map is None else line_map[0] + 1,
                end_line=None if line_map is None else line_map[1],
            )
            stack[-1].children.append(node)
            if token.children:
                append_tokens(token.children, node)
            if token.nesting == 1:
                stack.append(node)
        if len(stack) != 1:
            raise InvalidMarkdown("unbalanced Markdown parser output")

    append_tokens(parser.parse(body), root)
    return root.freeze()
