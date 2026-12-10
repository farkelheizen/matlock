from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Hashable
from typing import Any

import yaml
from matlock_models import (
    JSONObject,
    ModelValidationError,
    ParsedDocument,
    json_object_copy,
)
from yaml.events import (
    AliasEvent,
    MappingEndEvent,
    MappingStartEvent,
    SequenceEndEvent,
    SequenceStartEvent,
)
from yaml.nodes import MappingNode

from .config import TextConfig
from .errors import InvalidMarkdown, TextTooLarge

_OPENING_DELIMITER = re.compile(r"---[ \t]*\Z")
_CLOSING_DELIMITER = re.compile(r"(?:---|\.\.\.)[ \t]*\Z")
_DEFAULT_TEXT_CONFIG = TextConfig()


class _StrictSafeLoader(yaml.SafeLoader):
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[Hashable, Any]:
        if not isinstance(node, MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, "expected a mapping node", node.start_mark
            )
        result: dict[Hashable, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise yaml.constructor.ConstructorError(
                    None, None, "YAML merge keys are not supported", key_node.start_mark
                )
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise yaml.constructor.ConstructorError(
                    None, None, "mapping keys must be unique strings", key_node.start_mark
                )
            result[key] = self.construct_object(value_node, deep=deep)
        return result


class _NoAliasDumper(yaml.SafeDumper):
    def ignore_aliases(self, data: object) -> bool:
        return True


def _line_content(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\r", "\n")):
        return line[:-1]
    return line


def _normalize_yaml(value: object, *, depth: int, max_depth: int) -> object:
    if depth > max_depth:
        raise InvalidMarkdown("frontmatter exceeds maximum nesting depth")
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, list):
        return [_normalize_yaml(item, depth=depth + 1, max_depth=max_depth) for item in value]
    if isinstance(value, dict):
        normalized: dict[str, object] = {}
        for key, child in value.items():
            if not isinstance(key, str):
                raise InvalidMarkdown("frontmatter mapping keys must be strings")
            normalized[key] = _normalize_yaml(child, depth=depth + 1, max_depth=max_depth)
        return normalized
    return value


def _parse_frontmatter(yaml_text: str, config: TextConfig) -> JSONObject:
    depth = 0
    try:
        for event in yaml.parse(yaml_text, Loader=_StrictSafeLoader):
            if isinstance(event, AliasEvent) or getattr(event, "anchor", None) is not None:
                raise InvalidMarkdown("YAML anchors and aliases are not supported")
            if isinstance(event, (MappingStartEvent, SequenceStartEvent)):
                depth += 1
                if depth > config.max_depth + 1:
                    raise InvalidMarkdown("frontmatter exceeds maximum nesting depth")
            elif isinstance(event, (MappingEndEvent, SequenceEndEvent)):
                depth -= 1
        parsed = yaml.load(yaml_text, Loader=_StrictSafeLoader)
    except InvalidMarkdown:
        raise
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise InvalidMarkdown("frontmatter is invalid or ambiguous YAML") from exc
    if parsed is None and not yaml_text.strip():
        return {}
    if not isinstance(parsed, dict):
        raise InvalidMarkdown("frontmatter must be a mapping")
    normalized = _normalize_yaml(parsed, depth=0, max_depth=config.max_depth)
    try:
        return json_object_copy(normalized, max_depth=config.max_depth)
    except ModelValidationError as exc:
        raise InvalidMarkdown("frontmatter contains a non-JSON value") from exc


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def parse_metadata_text(
    text: str, format: str, config: TextConfig | None = None
) -> JSONObject:
    config = _DEFAULT_TEXT_CONFIG if config is None else config
    if not isinstance(text, str):
        raise InvalidMarkdown("metadata must be text")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise InvalidMarkdown("metadata contains invalid Unicode") from exc
    if size > config.max_frontmatter_bytes:
        raise TextTooLarge("metadata input exceeds its configured limit")
    if format == "yaml":
        metadata = _parse_frontmatter(text, config)
    elif format == "json":
        try:
            value = json.loads(text, object_pairs_hook=_unique_json_object)
            metadata = json_object_copy(value, max_depth=config.max_depth)
        except (ValueError, TypeError, RecursionError) as exc:
            raise InvalidMarkdown("metadata is invalid or ambiguous JSON") from exc
    else:
        raise InvalidMarkdown("metadata format must be yaml or json")
    return _validate_bounds(metadata, "", config)[0]


def parse_body(
    path: str, body: str, config: TextConfig | None = None
) -> tuple[JSONObject | None, str]:
    if not isinstance(body, str):
        raise InvalidMarkdown("document body must be text")
    lines = body.removeprefix("\ufeff").splitlines(keepends=True)
    if not lines or _OPENING_DELIMITER.fullmatch(_line_content(lines[0])) is None:
        return None, body
    try:
        parsed = parse_markdown(path, body.encode("utf-8"), config)
    except UnicodeEncodeError as exc:
        raise InvalidMarkdown("document body contains invalid Unicode") from exc
    return parsed.frontmatter, parsed.body


def _validate_bounds(
    metadata: object, body: object, config: TextConfig
) -> tuple[JSONObject, str]:
    if not isinstance(body, str):
        raise InvalidMarkdown("document body must be text")
    try:
        normalized = json_object_copy(metadata, max_depth=config.max_depth)
        metadata_bytes = json.dumps(
            normalized, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        body_bytes = body.encode("utf-8")
    except (ModelValidationError, TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise InvalidMarkdown("document metadata or body is invalid") from exc
    if len(metadata_bytes) > config.max_metadata_bytes or len(body_bytes) > config.max_body_bytes:
        raise TextTooLarge("document metadata or body exceeds its configured limit")
    return normalized, body


def parse_markdown(
    path: str, raw_bytes: bytes, config: TextConfig | None = None
) -> ParsedDocument:
    config = _DEFAULT_TEXT_CONFIG if config is None else config
    if not isinstance(raw_bytes, bytes):
        raise TypeError("raw_bytes must be bytes")
    if len(raw_bytes) > config.max_file_bytes:
        raise TextTooLarge("Markdown file exceeds its configured limit")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InvalidMarkdown("Markdown must be UTF-8 encoded") from exc

    lines = text.splitlines(keepends=True)
    if not lines or _OPENING_DELIMITER.fullmatch(_line_content(lines[0])) is None:
        metadata, body = _validate_bounds({}, text, config)
        return ParsedDocument(path, metadata, body)

    closing_index: int | None = None
    for index, line in enumerate(lines[1:], start=1):
        if _CLOSING_DELIMITER.fullmatch(_line_content(line)) is not None:
            closing_index = index
            break
    if closing_index is None:
        raise InvalidMarkdown("frontmatter has no closing delimiter")

    yaml_text = "".join(lines[1:closing_index])
    try:
        frontmatter_size = len(yaml_text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise InvalidMarkdown("frontmatter contains invalid Unicode") from exc
    if frontmatter_size > config.max_frontmatter_bytes:
        raise TextTooLarge("frontmatter exceeds its configured limit")
    metadata = _parse_frontmatter(yaml_text, config)
    body = "".join(lines[closing_index + 1 :])
    normalized, bounded_body = _validate_bounds(metadata, body, config)
    return ParsedDocument(path, normalized, bounded_body)


def serialize_markdown(
    metadata: object, body: object, config: TextConfig | None = None
) -> bytes:
    config = _DEFAULT_TEXT_CONFIG if config is None else config
    normalized, bounded_body = _validate_bounds(metadata, body, config)
    try:
        frontmatter = yaml.dump(
            normalized,
            Dumper=_NoAliasDumper,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        frontmatter_bytes = frontmatter.encode("utf-8")
        result = ("---\n" + frontmatter + "---\n" + bounded_body).encode("utf-8")
    except (yaml.YAMLError, UnicodeEncodeError, RecursionError) as exc:
        raise InvalidMarkdown("metadata cannot be serialized as safe YAML") from exc
    if len(frontmatter_bytes) > config.max_frontmatter_bytes:
        raise TextTooLarge("serialized frontmatter exceeds its configured limit")
    if len(result) > config.max_file_bytes:
        raise TextTooLarge("serialized Markdown exceeds its configured limit")
    round_trip = parse_markdown("validation.md", result, config)
    if round_trip.frontmatter != normalized:
        raise InvalidMarkdown("serialized metadata did not round-trip")
    if round_trip.body != bounded_body:
        raise InvalidMarkdown("serialized body did not round-trip")
    return result
