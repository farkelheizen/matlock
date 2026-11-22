from __future__ import annotations

import re
from pathlib import PureWindowsPath

from .json_value import ModelValidationError

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


def canonical_relative_path(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ModelValidationError("path must be a non-empty string")
    if "\x00" in value or "\\" in value or value.startswith("/"):
        raise ModelValidationError("path must be a canonical relative POSIX path")
    if PureWindowsPath(value).drive:
        raise ModelValidationError("drive-qualified paths are not supported")
    components = value.split("/")
    if any(component in ("", ".", "..") for component in components):
        raise ModelValidationError("path contains an invalid component")
    return value


def canonical_sha256(value: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ModelValidationError("SHA-256 must be 64 lowercase hexadecimal characters")
    return value


def non_empty_string(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModelValidationError(f"{field_name} must be a non-empty string")
    return value
