from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .heuristics import Finding

MAX_RESPONSE_BYTES = 64 * 1024
_PROMPT_SLOT = re.compile(r"\{(content|context)\}")


@dataclass(frozen=True, slots=True)
class ParsedScanResponse:
    risk: int
    findings: tuple[Finding, ...]


def render_prompt(template: str, content: str, context: str = "") -> str:
    if not isinstance(template, str) or "{content}" not in template:
        raise ValueError("prompt template must include the {content} placeholder")
    if not isinstance(content, str) or not isinstance(context, str):
        raise ValueError("prompt content and context must be strings")
    if context and "{context}" not in template:
        raise ValueError("prompt context requires the {context} placeholder")
    return _PROMPT_SLOT.sub(
        lambda match: content if match.group(1) == "content" else context,
        template,
    )


def parse_scan_response(text: str) -> ParsedScanResponse:
    if not isinstance(text, str):
        raise ValueError("scan response must be text")
    if len(text.encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise ValueError("scan response exceeds the configured limit")
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError("scan response is not valid JSON") from exc
    if not isinstance(value, dict) or set(value) != {"risk", "findings"}:
        raise ValueError("scan response has an invalid shape")
    risk = value["risk"]
    raw_findings = value["findings"]
    if (
        isinstance(risk, bool)
        or not isinstance(risk, int)
        or not 0 <= risk <= 10
        or not isinstance(raw_findings, list)
        or len(raw_findings) > 256
    ):
        raise ValueError("scan response values are invalid")
    findings: list[Finding] = []
    for raw in raw_findings:
        if not isinstance(raw, dict) or set(raw) != {"rule_id", "risk"}:
            raise ValueError("scan response finding has an invalid shape")
        try:
            findings.append(Finding(raw["rule_id"], raw["risk"]))
        except (TypeError, ValueError) as exc:
            raise ValueError("scan response finding is invalid") from exc
    return ParsedScanResponse(risk, tuple(findings))
