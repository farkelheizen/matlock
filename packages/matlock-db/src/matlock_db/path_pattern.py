from __future__ import annotations

from dataclasses import dataclass

Segment = tuple[str | None, ...] | None


@dataclass(frozen=True, slots=True)
class PathPattern:
    segments: tuple[Segment, ...]
    prefix: str
    exact: bool

    @classmethod
    def compile(cls, pattern: str) -> PathPattern:
        segments: list[Segment] = []
        prefix: list[str] = []
        exact = True
        for segment_index, part in enumerate(pattern.split("/")):
            if segment_index and exact:
                prefix.append("/")
            if part == "**":
                exact = False
                segments.append(None)
                continue
            tokens: list[str | None] = []
            index = 0
            while index < len(part):
                if part.startswith("[*]", index):
                    tokens.append("*")
                    if exact:
                        prefix.append("*")
                    index += 3
                elif part[index] == "*":
                    if not tokens or tokens[-1] is not None:
                        tokens.append(None)
                    exact = False
                    index += 1
                else:
                    tokens.append(part[index])
                    if exact:
                        prefix.append(part[index])
                    index += 1
            segments.append(tuple(tokens))
        return cls(tuple(segments), "".join(prefix), exact)

    def matches(self, path: str) -> bool:
        parts = path.split("/")
        previous = [True] + [False] * len(parts)
        for segment in self.segments:
            current = [False] * (len(parts) + 1)
            if segment is None:
                current[0] = previous[0]
                for index in range(1, len(current)):
                    current[index] = previous[index] or current[index - 1]
            else:
                for index, part in enumerate(parts, 1):
                    current[index] = previous[index - 1] and _matches_segment(segment, part)
            previous = current
        return previous[-1]


def _matches_segment(tokens: tuple[str | None, ...], part: str) -> bool:
    previous = [True] + [False] * len(part)
    for token in tokens:
        current = [False] * (len(part) + 1)
        if token is None:
            current[0] = previous[0]
            for index in range(1, len(current)):
                current[index] = previous[index] or current[index - 1]
        else:
            for index, character in enumerate(part, 1):
                current[index] = previous[index - 1] and character == token
        previous = current
    return previous[-1]


def prefix_upper_bound(prefix: str) -> str | None:
    for index in range(len(prefix) - 1, -1, -1):
        codepoint = ord(prefix[index])
        if codepoint < 0x10FFFF:
            next_codepoint = codepoint + 1
            if next_codepoint == 0xD800:
                next_codepoint = 0xE000
            return prefix[:index] + chr(next_codepoint)
    return None
