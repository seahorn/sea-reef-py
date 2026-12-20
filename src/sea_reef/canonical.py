"""Canonical JSON encoding, sha256 hashing, and reference/name validation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any, TypeGuard

from sea_reef.errors import ReefError

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
MAX_JSON_DEPTH = 64

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{8,63}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_HEX_ONLY_RE = re.compile(r"^[0-9a-fA-F]+$")


class NotRecordError(ReefError):
    """Raised when bytes reached via a marker are not a JSON object record."""


def is_int64(value: object) -> TypeGuard[int]:
    """Return True if value is an int (not bool) in signed 64-bit range."""
    return (
        isinstance(value, int) and not isinstance(value, bool) and INT64_MIN <= value <= INT64_MAX
    )


def validate_canonical_value(obj: Any, *, base_depth: int = 0) -> None:
    """Validate that obj conforms to sea-reef canonical JSON value rules iteratively."""
    stack: list[tuple[Any, int]] = [(obj, base_depth)]
    while stack:
        cur, parent_depth = stack.pop()
        cur_depth = parent_depth + 1
        if cur_depth > MAX_JSON_DEPTH:
            raise ReefError(
                "reef.bad-record",
                f"record exceeds maximum nesting depth ({MAX_JSON_DEPTH})",
            )
        if cur is None or isinstance(cur, bool):
            continue
        if isinstance(cur, int):
            if not (INT64_MIN <= cur <= INT64_MAX):
                raise ReefError(
                    "reef.bad-record",
                    f"integer out of signed 64-bit range: {cur}",
                )
            continue
        if isinstance(cur, float):
            raise ReefError("reef.bad-record", f"floats are not allowed in records: {cur!r}")
        if isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ReefError("reef.bad-record", "string is not valid UTF-8") from exc
            continue
        if isinstance(cur, list):
            for item in cur:
                stack.append((item, cur_depth))
            continue
        if isinstance(cur, dict):
            for key, value in cur.items():
                if not isinstance(key, str):
                    raise ReefError(
                        "reef.bad-record",
                        f"JSON object keys must be strings, got {type(key).__name__}",
                    )
                if not key.isascii():
                    raise ReefError(
                        "reef.bad-record",
                        f"JSON object keys must be ASCII: {key!r}",
                    )
                stack.append((value, cur_depth))
            continue
        raise ReefError(
            "reef.bad-record",
            f"unsupported value type in canonical JSON: {type(cur).__name__}",
        )


def encode_canonical_json(obj: Any) -> bytes:
    """Validate obj and encode it as canonical UTF-8 JSON with one trailing newline."""
    validate_canonical_value(obj)
    try:
        encoded = json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (ValueError, RecursionError) as exc:
        raise ReefError("reef.bad-record", f"failed to encode canonical JSON: {exc}") from exc
    return encoded.encode("utf-8") + b"\n"


def _make_no_duplicate_keys_hook(label: str) -> Callable[[list[tuple[str, Any]]], dict[str, Any]]:
    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ReefError(
                    "reef.bad-record",
                    f"object {label} contains duplicate JSON key: {key!r}",
                )
            result[key] = value
        return result

    return hook


def parse_canonical_record_bytes(raw: bytes, sha: str | None = None) -> dict[str, Any]:
    """Parse stored record JSON bytes, rejecting BOM, duplicates, and non-canonical form."""
    label = sha if sha is not None else "record"
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ReefError("reef.bad-record", f"object {label} contains a UTF-8 BOM")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise NotRecordError("reef.bad-record", f"object {label} is not valid UTF-8") from exc
    try:
        obj = json.loads(text, object_pairs_hook=_make_no_duplicate_keys_hook(label))
    except ReefError:
        raise
    except json.JSONDecodeError as exc:
        raise NotRecordError("reef.bad-record", f"object {label} is not valid JSON") from exc
    except (ValueError, RecursionError) as exc:
        raise ReefError("reef.bad-record", f"object {label} is not valid JSON") from exc
    if not isinstance(obj, dict):
        raise NotRecordError("reef.bad-record", f"object {label} is not a JSON object")

    try:
        canonical = encode_canonical_json(obj)
    except ReefError as exc:
        raise ReefError(
            "reef.bad-record",
            f"object {label} is not canonical JSON: {exc.message}",
            notes=exc.notes,
        ) from exc
    if canonical != raw:
        raise ReefError("reef.bad-record", f"object {label} is not in canonical JSON form")
    return obj


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase 64-character hex sha256 digest of data."""
    return hashlib.sha256(data).hexdigest()


def is_full_sha(s: str) -> bool:
    """Return True if s is a 64-character lowercase hex sha256 digest."""
    return _FULL_SHA_RE.fullmatch(s) is not None


def is_hex_prefix(s: str) -> bool:
    """Return True if s is an 8-to-63-character lowercase hex prefix."""
    return _HEX_PREFIX_RE.fullmatch(s) is not None


def is_valid_name(s: str) -> bool:
    """Return True if s is a valid goal name (not starting with '.' or '-', not hex-only)."""
    if not s or s.startswith(".") or s.startswith("-"):
        return False
    if _NAME_RE.fullmatch(s) is None:
        return False
    return _HEX_ONLY_RE.fullmatch(s) is None
