from __future__ import annotations

import pytest
from matlock_models import SubDocumentBatch, SubDocumentDefinition, SubDocumentField


def definition() -> SubDocumentDefinition:
    return SubDocumentDefinition(
        "headings",
        "1",
        "headings",
        (
            SubDocumentField("sub_document_id", "text"),
            SubDocumentField("title", "text"),
            SubDocumentField("position", "integer"),
        ),
        "0" * 64,
    )


def test_batch_validates_rows_and_preserves_empty_cache_entries() -> None:
    schema = definition()
    assert SubDocumentBatch(schema, ()).rows == ()
    assert SubDocumentBatch(schema, None).rows is None
    SubDocumentBatch(schema, (("one", "Title", 0),))
    with pytest.raises(ValueError, match="unique"):
        SubDocumentBatch(schema, (("one", "A", 0), ("one", "B", 1)))
    with pytest.raises(ValueError, match="integer"):
        SubDocumentBatch(schema, (("one", "A", True),))


def test_schema_rejects_reserved_or_invalid_identifiers() -> None:
    with pytest.raises(ValueError, match="reserved"):
        SubDocumentField("parser_name", "text")
    with pytest.raises(ValueError, match="safe identifier"):
        SubDocumentDefinition("name", "1", "x;DROP", definition().fields, "0" * 64)
