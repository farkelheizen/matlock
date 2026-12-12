from __future__ import annotations

import types
import typing
from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields, is_dataclass
from typing import get_args, get_origin, get_type_hints

from matlock_models import (
    SubDocumentBatch,
    SubDocumentDefinition,
    SubDocumentField,
    SubDocumentScalar,
    SubDocumentType,
)
from matlock_text import MarkdownNode

SubDocumentHook = Callable[[MarkdownNode], Sequence[object]]


def record_fields(record_type: type[object]) -> tuple[SubDocumentField, ...]:
    if not isinstance(record_type, type) or not is_dataclass(record_type):
        raise TypeError("sub-document record type must be a dataclass")
    hints = get_type_hints(record_type)
    result: list[SubDocumentField] = []
    kinds: dict[object, SubDocumentType] = {
        str: "text",
        int: "integer",
        float: "real",
        bool: "boolean",
    }
    for item in fields(record_type):
        annotation = hints[item.name]
        nullable = False
        if get_origin(annotation) in (types.UnionType, typing.Union):
            options = get_args(annotation)
            if len(options) != 2 or type(None) not in options:
                raise TypeError(f"unsupported annotation for {item.name}")
            annotation = next(value for value in options if value is not type(None))
            nullable = True
        kind = kinds.get(annotation)
        if kind is None:
            raise TypeError(f"unsupported annotation for {item.name}")
        result.append(SubDocumentField(item.name, kind, nullable))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class SubDocumentExtractor:
    definition: SubDocumentDefinition
    record_type: type[object]
    hook: SubDocumentHook

    def __post_init__(self) -> None:
        if record_fields(self.record_type) != self.definition.fields:
            raise ValueError("record type does not match the sub-document definition")
        if not callable(self.hook):
            raise TypeError("sub-document hook must be callable")

    def extract(self, ast: MarkdownNode) -> SubDocumentBatch:
        result = self.hook(ast)
        if not isinstance(result, list):
            raise TypeError("sub-document hook must return a list")
        if len(result) > 100_000:
            raise ValueError("sub-document hook returned too many records")
        rows: list[tuple[SubDocumentScalar, ...]] = []
        for item in result:
            if type(item) is not self.record_type:
                raise TypeError("sub-document hook returned an unexpected record type")
            values: list[SubDocumentScalar] = []
            for field in self.definition.fields:
                value: object = getattr(item, field.name)
                if value is not None and type(value) not in (str, int, float, bool):
                    raise TypeError(f"{field.name} has an unsupported value")
                if isinstance(value, (str, int, float, bool)) or value is None:
                    values.append(value)
            rows.append(tuple(values))
        return SubDocumentBatch(self.definition, tuple(rows))
