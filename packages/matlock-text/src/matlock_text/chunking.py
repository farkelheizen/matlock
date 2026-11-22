from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from matlock_models import Chunk, canonical_relative_path

from .config import ChunkOptions
from .errors import TokenLimitError
from .tokenizer import Tokenizer, token_count

_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*)$")
_SETEXT_HEADING = re.compile(r"^[ \t]*(=+|-+)[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CLOSING_HASHES = re.compile(r"[ \t]+#+[ \t]*$")
_PARAGRAPH_BREAK = re.compile(r"(?:(?:\r\n|\r|\n)[ \t]*){2,}")
_DEFAULT_CHUNK_OPTIONS = ChunkOptions()


@dataclass(frozen=True, slots=True)
class _Section:
    headings: tuple[tuple[int, str], ...]
    body: str


@dataclass(frozen=True, slots=True)
class _FenceBlock:
    opening: str
    body: str
    closing: str


def _line_content(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\r", "\n")):
        return line[:-1]
    return line


def _fence_match(line: str) -> re.Match[str] | None:
    return _FENCE.match(_line_content(line))


def _is_fence_close(line: str, fence_char: str, fence_length: int) -> bool:
    match = _fence_match(line)
    return (
        match is not None
        and match.group(1)[0] == fence_char
        and len(match.group(1)) >= fence_length
        and not match.group(2).strip()
    )


def _sections(body: str) -> list[_Section]:
    sections: list[_Section] = []
    headings: list[tuple[int, str]] = []
    current: list[str] = []
    fence: tuple[str, int] | None = None

    def flush() -> None:
        section_body = "".join(current)
        if section_body.strip():
            sections.append(_Section(tuple(headings), section_body))
        current.clear()

    for line in body.splitlines(keepends=True):
        if fence is not None:
            current.append(line)
            if _is_fence_close(line, *fence):
                fence = None
            continue

        fence_match = _fence_match(line)
        if fence_match is not None:
            fence = (fence_match.group(1)[0], len(fence_match.group(1)))
            current.append(line)
            continue

        content = _line_content(line)
        atx = _ATX_HEADING.fullmatch(content)
        setext = _SETEXT_HEADING.fullmatch(content)
        if atx is not None:
            flush()
            level = len(atx.group(1))
            title = (atx.group(2) or "").strip()
            title = _CLOSING_HASHES.sub("", title).rstrip()
        elif setext is not None and current and _line_content(current[-1]).strip():
            title = _line_content(current.pop()).strip()
            flush()
            level = 1 if setext.group(1).startswith("=") else 2
        else:
            current.append(line)
            continue

        headings[:] = [item for item in headings if item[0] < level]
        headings.append((level, title))
    flush()
    return sections


def _normal_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    start = 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        blocks.append(text[start : match.end()])
        start = match.end()
    if start < len(text):
        blocks.append(text[start:])
    return [block for block in blocks if block.strip()]


def _blocks(text: str) -> list[str | _FenceBlock]:
    lines = text.splitlines(keepends=True)
    blocks: list[str | _FenceBlock] = []
    normal: list[str] = []
    index = 0
    while index < len(lines):
        opening_match = _fence_match(lines[index])
        if opening_match is None:
            normal.append(lines[index])
            index += 1
            continue

        if normal:
            blocks.extend(_normal_blocks("".join(normal)))
            normal.clear()
        opening = lines[index]
        fence_char = opening_match.group(1)[0]
        fence_length = len(opening_match.group(1))
        inner: list[str] = []
        index += 1
        closing: str | None = None
        while index < len(lines):
            if _is_fence_close(lines[index], fence_char, fence_length):
                closing = lines[index]
                index += 1
                break
            inner.append(lines[index])
            index += 1
        if closing is None:
            newline = "\r\n" if opening.endswith("\r\n") else "\n"
            closing = f"{fence_char * fence_length}{newline}"
        blocks.append(_FenceBlock(opening, "".join(inner), closing))
    if normal:
        blocks.extend(_normal_blocks("".join(normal)))
    return blocks


def _boundary(text: str, start: int, end: int) -> int:
    lower_bound = start + max(1, (end - start) // 2)
    for separator in ("\r\n", "\n", "\r", ". ", "! ", "? ", "; ", ", ", " "):
        position = text.rfind(separator, lower_bound, end)
        if position >= lower_bound:
            return position + len(separator)
    return end


def _overlap_start(
    text: str, start: int, end: int, overlap_tokens: int, tokenizer: Tokenizer
) -> int:
    if overlap_tokens == 0:
        return end
    low, high = start, end
    while low < high:
        middle = (low + high) // 2
        if token_count(tokenizer, text[middle:end]) <= overlap_tokens:
            high = middle
        else:
            low = middle + 1
    while low > start and not text[low - 1].isspace():
        low -= 1
    return end if low == start else low


def _split_text(
    text: str,
    tokenizer: Tokenizer,
    budget: int,
    overlap_tokens: int,
    assemble: Callable[[str], str],
) -> list[str]:
    if not text:
        candidate = assemble("")
        if token_count(tokenizer, candidate) > budget:
            raise TokenLimitError("fixed chunk context exceeds the token budget")
        return [candidate]

    pieces: list[str] = []
    start = 0
    while start < len(text):
        low, high = start + 1, len(text)
        best = start
        while low <= high:
            middle = (low + high) // 2
            if token_count(tokenizer, assemble(text[start:middle])) <= budget:
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        if best == start:
            raise TokenLimitError("a single text character exceeds the token budget")
        end = best if best == len(text) else _boundary(text, start, best)
        while end > start and token_count(tokenizer, assemble(text[start:end])) > budget:
            end -= 1
        if end == start:
            raise TokenLimitError("text cannot fit within the token budget")
        pieces.append(assemble(text[start:end]))
        if end >= len(text):
            break
        start = max(start + 1, _overlap_start(text, start, end, overlap_tokens, tokenizer))
    return pieces


def _make_chunk(path: str, ordinal: int, text: str, tokenizer: Tokenizer, max_tokens: int) -> Chunk:
    if token_count(tokenizer, text) > max_tokens:
        raise TokenLimitError("chunk exceeds the maximum token limit")
    chunk_id = hashlib.sha256(f"{path}\0{ordinal}".encode()).hexdigest()
    digest = hashlib.sha256(text.encode()).hexdigest()
    return Chunk(chunk_id, path, ordinal, text, digest)


def _prefix_text(prefix: str, text: str) -> str:
    return prefix + text


def _append_chunk(
    chunks: list[Chunk],
    path: str,
    prefix: str,
    text: str,
    tokenizer: Tokenizer,
    options: ChunkOptions,
) -> None:
    content = (prefix + text).strip()
    if content:
        chunks.append(
            _make_chunk(path, len(chunks), content, tokenizer, options.max_tokens)
        )


def chunk_markdown(
    path: str,
    body: str,
    tokenizer: Tokenizer,
    options: ChunkOptions | None = None,
) -> list[Chunk]:
    options = _DEFAULT_CHUNK_OPTIONS if options is None else options
    canonical_relative_path(path)
    if not isinstance(body, str):
        raise TypeError("body must be a string")
    tokenizer_limit = getattr(tokenizer, "max_input_tokens", None)
    if tokenizer_limit is not None and (
        isinstance(tokenizer_limit, bool)
        or not isinstance(tokenizer_limit, int)
        or tokenizer_limit < options.max_tokens
    ):
        raise TokenLimitError("chunk maximum exceeds the tokenizer input limit")

    chunks: list[Chunk] = []
    for section in _sections(body):
        breadcrumb = "\n".join(f"{'#' * level} {title}" for level, title in section.headings)
        prefix = f"{breadcrumb}\n\n" if breadcrumb else ""
        if token_count(tokenizer, prefix) >= options.target_tokens and section.body.strip():
            raise TokenLimitError("heading breadcrumb exceeds the chunk token budget")
        pending = ""

        for block in _blocks(section.body):
            if isinstance(block, _FenceBlock):
                if pending.strip():
                    _append_chunk(chunks, path, prefix, pending, tokenizer, options)
                    pending = ""
                assemble = partial(_assemble_fence, block, prefix)
                fence_text = assemble(block.body)
                if token_count(tokenizer, fence_text) <= options.target_tokens:
                    _append_chunk(
                        chunks,
                        path,
                        prefix,
                        fence_text[len(prefix) :]
                        if prefix and fence_text.startswith(prefix)
                        else fence_text,
                        tokenizer,
                        options,
                    )
                    continue
                pieces = _split_text(
                    block.body,
                    tokenizer,
                    options.target_tokens,
                    options.overlap_tokens,
                    assemble,
                )
                for piece in pieces:
                    _append_chunk(
                        chunks,
                        path,
                        prefix,
                        piece[len(prefix) :] if prefix and piece.startswith(prefix) else piece,
                        tokenizer,
                        options,
                    )
                continue

            if token_count(tokenizer, prefix + pending + block) <= options.target_tokens:
                pending += block
                continue
            if pending.strip():
                _append_chunk(chunks, path, prefix, pending, tokenizer, options)
                pending = ""
            if token_count(tokenizer, prefix + block) <= options.target_tokens:
                pending = block
            else:
                pieces = _split_text(
                    block,
                    tokenizer,
                    options.target_tokens,
                    options.overlap_tokens,
                    partial(_prefix_text, prefix),
                )
                for piece in pieces:
                    _append_chunk(
                        chunks,
                        path,
                        prefix,
                        piece[len(prefix) :] if prefix else piece,
                        tokenizer,
                        options,
                    )
        if pending.strip():
            _append_chunk(chunks, path, prefix, pending, tokenizer, options)
    return chunks


def _assemble_fence(block: _FenceBlock, prefix: str, inner: str) -> str:
    newline = "" if inner.endswith(("\r", "\n")) else "\n"
    return (prefix + block.opening + inner + newline + block.closing).strip()
